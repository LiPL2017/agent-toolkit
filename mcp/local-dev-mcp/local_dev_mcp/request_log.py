import json
import logging
from time import perf_counter

from starlette.types import ASGIApp, Message, Receive, Scope, Send


MAX_MCP_BODY_BYTES = 1024 * 1024
MAX_RESPONSE_PREVIEW_BYTES = 4096
logger = logging.getLogger('uvicorn.error')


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


class RequestLog:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http' or not logger.isEnabledFor(logging.INFO):
            await self.app(scope, receive, send)
            return

        start = perf_counter()
        route = scope['path']
        is_mcp = route == '/mcp'
        request_body = bytearray()
        response_body = bytearray()
        status = None

        async def receive_request() -> Message:
            message = await receive()
            if message['type'] == 'http.request':
                append_prefix(request_body, message.get('body', b''), MAX_MCP_BODY_BYTES + 1)
            return message

        async def send_response(message: Message) -> None:
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            if is_mcp and message['type'] == 'http.response.body':
                append_prefix(response_body, message.get('body', b''), MAX_RESPONSE_PREVIEW_BYTES + 1)
            await send(message)

        try:
            await self.app(scope, receive_request if is_mcp else receive, send_response)
        except Exception:
            if status is None:
                status = 500
            raise
        finally:
            entry = {'method': scope['method'], 'route': route, 'status': status,
                     'duration_ms': round((perf_counter() - start) * 1000, 2)}
            if is_mcp:
                entry.update(mcp_details(request_body, response_body))
            logger.info('Request %s', json.dumps(entry, ensure_ascii=False))


def mcp_details(request_body: bytearray, response_body: bytearray) -> dict:
    details = {}
    if 0 < len(request_body) <= MAX_MCP_BODY_BYTES:
        request = json_object(request_body)
        method = request.get('method')
        if isinstance(method, str):
            details['mcp_method'] = method[:200]
        request_id = request.get('id')
        if isinstance(request_id, (str, int)):
            details['id'] = request_id[:200] if isinstance(request_id, str) else request_id
        params = request.get('params')
        if method == 'tools/call' and isinstance(params, dict) and isinstance(params.get('name'), str):
            details['tool'] = params['name'][:200]

    if response_body:
        truncated = len(response_body) > MAX_RESPONSE_PREVIEW_BYTES
        response = {} if truncated else json_object(response_body)
        if 'result' in response:
            details['result'] = response['result']
        elif 'error' in response:
            details['error'] = response['error']
        else:
            details['response_preview'] = response_body[:MAX_RESPONSE_PREVIEW_BYTES].decode('utf-8', errors='replace')
            if truncated:
                details['response_truncated'] = True
    return details
