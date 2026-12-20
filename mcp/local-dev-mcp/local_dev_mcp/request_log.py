from contextvars import ContextVar
from datetime import datetime
import json
import logging
from pathlib import Path
import re
import threading
from time import perf_counter

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send


MAX_MCP_BODY_BYTES = 1024 * 1024
MAX_RESPONSE_PREVIEW_BYTES = 4096
MAX_TOOLS_LIST_BYTES = 64 * 1024
START_LOG_TOOLS = {'bash'}
PERMISSION_PRIORITY = {'allow': 1, 'ask:approved': 2, 'ask:denied': 3, 'deny': 4}
IMAGE_TYPE_PATTERN = re.compile(r'"type"\s*:\s*"image"')
IMAGE_DATA_PATTERN = re.compile(r'("data"\s*:\s*")([A-Za-z0-9+/=]{64,})("?)')
DATA_URI_PATTERN = re.compile(r'(data:image/[a-zA-Z0-9.+-]+;base64,)([A-Za-z0-9+/=]{64,})')

logger = logging.getLogger('uvicorn.error')
CURRENT_LOG_CONTEXT: ContextVar[dict[str, object] | None] = ContextVar('mcp_request_log_context', default=None)


def now_iso() -> str:
    """返回带本地时区的毫秒级 ISO 时间戳。"""
    return datetime.now().astimezone().isoformat(timespec='milliseconds')


def record_permission(outcome: str) -> None:
    """在当前请求上下文中记录权限决策，保留最严格的结果。"""
    context = CURRENT_LOG_CONTEXT.get()
    if context is None:
        return
    current = context.get('permission')
    if current is None or PERMISSION_PRIORITY.get(outcome, 0) >= PERMISSION_PRIORITY.get(str(current), 0):
        context['permission'] = outcome


def record_block_reason(reason: str) -> None:
    """在当前请求上下文中记录边界拦截原因。"""
    context = CURRENT_LOG_CONTEXT.get()
    if context is not None:
        context['block_reason'] = reason


def append_prefix(buffer: bytearray, chunk: bytes, limit: int) -> None:
    remaining = limit - len(buffer)
    if remaining > 0:
        buffer.extend(chunk[:remaining])


def json_object(body: bytearray) -> dict:
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def extract_source(scope: Scope) -> dict[str, str]:
    """提取远程来源头摘要（不包含任何鉴权或 Cookie 敏感头）。"""
    headers = Headers(scope=scope)
    source: dict[str, str] = {}
    for field, header_name, limit in (
        ('cf_ip', 'cf-connecting-ip', 64),
        ('cf_ray', 'cf-ray', 64),
        ('user_agent', 'user-agent', 200),
    ):
        value = headers.get(header_name)
        if value:
            source[field] = value[:limit]
    return source


def summarize_arguments(tool: str, arguments: object) -> dict[str, object]:
    """按工具类型提取轻量、安全的入参摘要，避免打印大段文件内容。"""
    if not isinstance(arguments, dict):
        return {}
    summary: dict[str, object] = {}

    def put_str(key: str, limit: int = 500, *, skip_empty: bool = False) -> None:
        value = arguments.get(key)
        if isinstance(value, str) and (not skip_empty or value):
            summary[key] = value[:limit]

    def put_int(key: str) -> None:
        value = arguments.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            summary[key] = value

    def put_true(key: str) -> None:
        if arguments.get(key) is True:
            summary[key] = True

    def put_bytes(arg_key: str, out_key: str) -> None:
        value = arguments.get(arg_key)
        if isinstance(value, str):
            summary[out_key] = len(value.encode('utf-8'))

    if tool == 'read_file':
        put_str('path')
        put_int('start_line')
        put_int('end_line')
        put_true('image_as_text')
    elif tool == 'edit_file':
        put_str('path')
        put_bytes('old_text', 'old_bytes')
        put_bytes('new_text', 'new_bytes')
        put_true('replace_all')
    elif tool == 'write_file':
        put_str('path')
        put_bytes('content', 'content_bytes')
    elif tool == 'move_file':
        put_str('source')
        put_str('destination')
        put_true('overwrite')
    elif tool == 'delete_file':
        put_str('path')
    elif tool == 'find_files':
        put_str('path')
        put_str('query', 200, skip_empty=True)
        put_int('limit')
    elif tool == 'search_text':
        put_str('path')
        put_str('query', 200)
        put_str('glob', 200)
        put_true('regex')
        put_true('case_sensitive')
        put_int('max_results')
    elif tool == 'bash':
        put_str('command', 500)
    else:
        keys = sorted(str(key)[:100] for key in arguments.keys())[:20]
        if keys:
            summary['keys'] = keys
    return summary


def sanitize_result(mcp_method: str | None, result: object) -> object:
    """对日志中的 result 做降噪处理（精简 tools/list，替换图片 base64）。"""
    if not isinstance(result, dict):
        return result
    if mcp_method == 'tools/list' and isinstance(result.get('tools'), list):
        return {
            'tools': [
                item['name'] for item in result['tools']
                if isinstance(item, dict) and isinstance(item.get('name'), str)
            ]
        }
    content = result.get('content')
    if isinstance(content, list):
        cleaned_content = []
        changed = False
        for item in content:
            if (isinstance(item, dict) and item.get('type') == 'image'
                    and isinstance(item.get('data'), str)):
                mime = item.get('mimeType', 'unknown')
                cleaned_item = dict(item)
                cleaned_item['data'] = f'<{mime}, {len(item["data"])} base64 chars>'
                cleaned_content.append(cleaned_item)
                changed = True
            elif (isinstance(item, dict) and item.get('type') == 'text'
                    and isinstance(item.get('text'), str) and DATA_URI_PATTERN.search(item['text'])):
                cleaned_item = dict(item)
                cleaned_item['text'] = DATA_URI_PATTERN.sub(r'\1<image base64 omitted>', item['text'])
                cleaned_content.append(cleaned_item)
                changed = True
            else:
                cleaned_content.append(item)
        if changed:
            cleaned_result = dict(result)
            cleaned_result['content'] = cleaned_content
            return cleaned_result
    return result


def sanitize_preview(preview: str) -> str:
    """对截断后的响应预览脱敏图片 base64，防止日志刷屏。"""
    if IMAGE_TYPE_PATTERN.search(preview):
        preview = IMAGE_DATA_PATTERN.sub(r'\1<image base64 omitted>\3', preview)
    if 'data:image/' in preview:
        preview = DATA_URI_PATTERN.sub(r'\1<image base64 omitted>', preview)
    return preview


def extract_request_details(request_body: bytearray) -> dict[str, object]:
    """从 MCP JSON-RPC 请求体中提取方法、ID、工具名及入参摘要。"""
    details: dict[str, object] = {}
    if not (0 < len(request_body) <= MAX_MCP_BODY_BYTES):
        return details
    request = json_object(request_body)
    method = request.get('method')
    if isinstance(method, str):
        details['mcp_method'] = method[:200]
    request_id = request.get('id')
    if isinstance(request_id, (str, int)) and not isinstance(request_id, bool):
        details['id'] = request_id[:200] if isinstance(request_id, str) else request_id
    params = request.get('params')
    if method == 'tools/call' and isinstance(params, dict) and isinstance(params.get('name'), str):
        tool = params['name'][:200]
        details['tool'] = tool
        args_summary = summarize_arguments(tool, params.get('arguments'))
        if args_summary:
            details['args'] = args_summary
    return details


class RequestLog:
    def __init__(self, app: ASGIApp, audit_log: Path | None = None):
        self.app = app
        self.audit_log = audit_log
        self._audit_lock = threading.Lock()

    def _write_audit(self, serialized: str) -> None:
        if self.audit_log is None:
            return
        try:
            with self._audit_lock:
                self.audit_log.parent.mkdir(parents=True, exist_ok=True)
                with self.audit_log.open('a', encoding='utf-8') as handle:
                    handle.write(serialized + '\n')
        except OSError as error:
            logger.warning('Failed to write audit log %s: %s', self.audit_log, error)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http' or (not logger.isEnabledFor(logging.INFO) and self.audit_log is None):
            await self.app(scope, receive, send)
            return

        start = perf_counter()
        route = scope['path']
        is_mcp = route == '/mcp'
        request_body = bytearray()
        response_body = bytearray()
        response_bytes = 0
        status = None
        start_logged = False
        log_context: dict[str, object] = {}
        context_token = CURRENT_LOG_CONTEXT.set(log_context)

        async def receive_request() -> Message:
            nonlocal start_logged
            message = await receive()
            if message['type'] == 'http.request':
                append_prefix(request_body, message.get('body', b''), MAX_MCP_BODY_BYTES + 1)
                if not message.get('more_body', False) and not start_logged:
                    start_logged = True
                    req_details = extract_request_details(request_body)
                    if req_details.get('tool') in START_LOG_TOOLS and logger.isEnabledFor(logging.INFO):
                        start_entry: dict[str, object] = {'ts': now_iso(), 'tool': req_details['tool']}
                        if 'id' in req_details:
                            start_entry['id'] = req_details['id']
                        if 'args' in req_details:
                            start_entry['args'] = req_details['args']
                        logger.info('RequestStart %s', json.dumps(start_entry, ensure_ascii=False))
            return message

        async def send_response(message: Message) -> None:
            nonlocal status, response_bytes
            if message['type'] == 'http.response.start':
                status = message['status']
            if is_mcp and message['type'] == 'http.response.body':
                chunk = message.get('body', b'')
                response_bytes += len(chunk)
                capture_limit = MAX_TOOLS_LIST_BYTES + 1 if b'"tools/list"' in request_body else MAX_RESPONSE_PREVIEW_BYTES + 1
                append_prefix(response_body, chunk, capture_limit)
            await send(message)

        try:
            await self.app(scope, receive_request if is_mcp else receive, send_response)
        except Exception:
            if status is None:
                status = 500
            raise
        finally:
            CURRENT_LOG_CONTEXT.reset(context_token)
            entry: dict[str, object] = {
                'ts': now_iso(),
                'method': scope['method'],
                'route': route,
                'status': status,
                'duration_ms': round((perf_counter() - start) * 1000, 2),
            }
            source = extract_source(scope)
            if source:
                entry['source'] = source
            if 'block_reason' in log_context:
                entry['block_reason'] = log_context['block_reason']
            if 'permission' in log_context:
                entry['permission'] = log_context['permission']
            if is_mcp:
                entry.update(mcp_details(request_body, response_body, response_bytes))
            serialized = json.dumps(entry, ensure_ascii=False)
            if logger.isEnabledFor(logging.INFO):
                logger.info('Request %s', serialized)
            self._write_audit(serialized)


def mcp_details(request_body: bytearray, response_body: bytearray, response_bytes: int | None = None) -> dict[str, object]:
    details = extract_request_details(request_body)
    mcp_method = details.get('mcp_method')
    total_bytes = len(response_body) if response_bytes is None else response_bytes

    if response_body:
        details['response_bytes'] = total_bytes
        parse_limit = MAX_TOOLS_LIST_BYTES if mcp_method == 'tools/list' else MAX_RESPONSE_PREVIEW_BYTES
        truncated = len(response_body) > parse_limit
        response = {} if truncated else json_object(response_body)
        if 'result' in response:
            result = response['result']
            if isinstance(result, dict) and 'isError' in result:
                details['is_error'] = bool(result['isError'])
            details['result'] = sanitize_result(mcp_method if isinstance(mcp_method, str) else None, result)
        elif 'error' in response:
            details['is_error'] = True
            details['error'] = response['error']
        else:
            preview = response_body[:MAX_RESPONSE_PREVIEW_BYTES].decode('utf-8', errors='replace')
            details['response_preview'] = sanitize_preview(preview)
            if total_bytes > MAX_RESPONSE_PREVIEW_BYTES:
                details['response_truncated'] = True
    return details
