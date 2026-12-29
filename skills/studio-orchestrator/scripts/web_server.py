"""零依赖被动本地 Web 预览面板与安全边界（web_server.py）。

本模块仅依赖 Python 3.11+ 标准库及底座模块 ``studio_paths`` / ``contract``：
- 仅绑定 ``127.0.0.1:0`` 动态空闲端口，每项目独立随机令牌与 ``work/server.json``；
- 静态文件严格限定于 ``refs/``、``outputs/`` 与已在 ``project.json`` 登记的 ``deliverables/``；
- 写接口（上传、审批、关闭）强制校验 ``Host``、``Origin`` 与常时间比对的 ``X-Studio-Token``；
- 严禁调用任何 CLI 命令、执行适配器或动态加载领域 Python 代码。
"""

from __future__ import annotations

import base64
import binascii
import copy
import html
import http.client
import json
import mimetypes
import os
import re
import secrets
import signal
import socket
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    from .contract import (
        active_stages,
        append_intake_item,
        compute_file_sha256,
        load_domain,
    )
    from .studio_paths import (
        ProjectLock,
        SecurityError,
        StudioError,
        atomic_write_json,
        ensure_within,
        read_json,
        validate_identifier,
    )
except ImportError:
    from contract import (
        active_stages,
        append_intake_item,
        compute_file_sha256,
        load_domain,
    )
    from studio_paths import (
        ProjectLock,
        SecurityError,
        StudioError,
        atomic_write_json,
        ensure_within,
        read_json,
        validate_identifier,
    )

# 静态前端资源目录与允许暴露的固定文件名白名单
VIEWER_DIR = Path(__file__).resolve().parent.parent / "viewer"
ALLOWED_STATIC_FILES: dict[str, str] = {
    "styles.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
}

# 上传请求与单文件体积上限（20 MB）及审批请求上限（2 MB）
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_REVIEW_BYTES = 2 * 1024 * 1024
MAX_NOTE_LENGTH = 4000

# 允许上传的 MIME 类型到安全扩展名映射（忽略客户端上传原始扩展名）
UPLOAD_MIME_EXT_MAP: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "application/pdf": ".pdf",
    "application/json": ".json",
}

# 允许的参考素材角色集合
ALLOWED_UPLOAD_ROLES: frozenset[str] = frozenset(
    {"hero_subject", "style_ref", "brand_overlay", "reference"}
)

# 允许的门禁决策枚举与单元审批动作枚举
ALLOWED_GATE_DECISIONS: frozenset[str] = frozenset(
    {"approved", "rework_requested", "changes_requested", "rejected"}
)
ALLOWED_UNIT_ACTIONS: frozenset[str] = frozenset(
    {"approve_plan", "revise_plan", "lock", "rework", "accept_stale"}
)

# 下载时强制降级为附件二进制的潜在脚本/主动内容扩展名
_ACTIVE_CONTENT_EXTS: frozenset[str] = frozenset(
    {".html", ".htm", ".xhtml", ".svg", ".xml", ".js", ".mjs", ".cjs"}
)

# 常见媒体类型兜底表（避免不同系统 mimetypes 注册表差异）
_EXT_MIME_FALLBACK: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".pdf": "application/pdf",
}

# 审批记录归档文件名匹配正则
_REVIEW_FILE_RE = re.compile(r"^rev_(\d+)\.json$")

# 脱敏字段规则（确保 /api/state 不泄露任何密钥、令牌或凭证）
_SECRET_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "api_key_env",
        "secret",
        "secret_key",
        "encryption_key",
        "password",
        "passwd",
        "token",
        "access_token",
        "auth_token",
        "refresh_token",
        "id_token",
        "studio_token",
        "authorization",
        "bearer",
        "credential",
        "credentials",
        "private_key",
        "access_key",
        "client_secret",
    }
)
_SECRET_SUBSTRINGS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "credential",
    "private_key",
    "access_key",
    "authorization",
)
_SECRET_SUFFIXES: tuple[str, ...] = (
    "_token",
    "_secret",
    "_password",
    "_api_key",
    "_credential",
)

_TOKEN_META_PLACEHOLDER = '<meta name="studio-token" content="">'
_INDEX_CSP = (
    "default-src 'self'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "style-src 'self'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'"
)


def _utc_now_iso() -> str:
    """返回当前 UTC ISO-8601 时间戳。"""
    return datetime.now(timezone.utc).isoformat()


def _is_secret_key(key: str) -> bool:
    """判断字典键名是否属于敏感凭证字段。"""
    lowered = key.lower()
    if lowered in _SECRET_EXACT_KEYS:
        return True
    if lowered.endswith(_SECRET_SUFFIXES):
        return True
    return any(marker in lowered for marker in _SECRET_SUBSTRINGS)


def _strip_secrets(value: Any) -> Any:
    """递归移除任意嵌套结构中的敏感密钥与令牌字段。"""
    if isinstance(value, dict):
        return {
            k: _strip_secrets(v)
            for k, v in value.items()
            if isinstance(k, str) and not _is_secret_key(k)
        }
    if isinstance(value, list):
        return [_strip_secrets(item) for item in value]
    return copy.deepcopy(value)


def _is_port_open(port: int, timeout_sec: float = 0.3) -> bool:
    """通过回环 TCP 探测指定端口是否仍在监听。"""
    if type(port) is not int or not (1 <= port <= 65535):
        return False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout_sec):
            return True
    except OSError:
        return False


def _remove_server_json_if_owned(project_dir: Path, expected_token: str) -> None:
    """在项目锁保护下，仅当 ``work/server.json`` 仍归属当前实例令牌时删除。"""
    server_json = project_dir / "work" / "server.json"
    try:
        with ProjectLock(project_dir, timeout_sec=2.0):
            if not server_json.is_file():
                return
            current = read_json(server_json)
            if isinstance(current, dict) and current.get("token") == expected_token:
                server_json.unlink(missing_ok=True)
    except (StudioError, OSError, json.JSONDecodeError):
        return


def _resolve_safe_relative_subpath(raw_suffix: str) -> str:
    """解码并校验 ``/files/<bucket>/<subpath>`` 相对子路径，拒绝穿越与非法字符。"""
    if "\x00" in raw_suffix or "\\" in raw_suffix:
        raise SecurityError("文件路径包含非法控制字符或反斜杠")

    decoded = urllib.parse.unquote(raw_suffix)
    if "\x00" in decoded or "\\" in decoded:
        raise SecurityError("解码后的文件路径包含非法字符")
    if not decoded or decoded.startswith("/"):
        raise SecurityError("文件路径为空或为绝对路径")

    parts = decoded.split("/")
    for idx, part in enumerate(parts):
        if part in ("", ".", ".."):
            raise SecurityError("文件路径包含非法目录段")
        if idx == 0 and ":" in part:
            raise SecurityError("文件路径不允许包含盘符前缀")
    return "/".join(parts)


def _guess_safe_content_type(path: Path) -> tuple[str, bool]:
    """根据文件扩展名推断安全的 Content-Type，并返回是否需强制附件下载。"""
    ext = path.suffix.lower()
    if ext in _ACTIVE_CONTENT_EXTS:
        return "application/octet-stream", True
    if ext in _EXT_MIME_FALLBACK:
        return _EXT_MIME_FALLBACK[ext], False
    guessed, _encoding = mimetypes.guess_type(path.name)
    if guessed:
        if guessed.startswith("text/") and "charset=" not in guessed:
            return f"{guessed}; charset=utf-8", False
        return guessed, False
    return "application/octet-stream", False


def _collect_registered_deliverables(project_dir: Path, project: dict[str, Any]) -> set[Path]:
    """收集 ``project.json['deliverables']`` 中已显式登记且位于 ``deliverables/`` 内的绝对路径。"""
    deliverables_dir = (project_dir / "deliverables").resolve()
    registered: set[Path] = set()
    raw_items = project.get("deliverables")
    if not isinstance(raw_items, list):
        return registered

    for entry in raw_items:
        raw_path: str | None = None
        if isinstance(entry, str):
            raw_path = entry
        elif isinstance(entry, dict) and isinstance(entry.get("path"), str):
            raw_path = entry["path"]
        if not raw_path:
            continue
        try:
            candidate = ensure_within(project_dir, raw_path)
        except SecurityError:
            continue
        if candidate.is_relative_to(deliverables_dir):
            registered.add(candidate)
    return registered


def _safe_file_url(
    project_dir: Path,
    raw_path: Any,
    allowed_bucket: str,
    registered_deliverables: set[Path] | None = None,
) -> str | None:
    """将受控项目内相对路径转换为安全的 ``/files/<bucket>/...`` 访问 URL。"""
    if not isinstance(raw_path, str) or not raw_path:
        return None
    bucket_dir = (project_dir / allowed_bucket).resolve()
    try:
        resolved = ensure_within(project_dir, raw_path)
    except SecurityError:
        return None
    if not resolved.is_relative_to(bucket_dir):
        return None
    if allowed_bucket == "deliverables" and registered_deliverables is not None:
        if resolved not in registered_deliverables:
            return None
    rel = resolved.relative_to(bucket_dir).as_posix()
    encoded = "/".join(urllib.parse.quote(part, safe="") for part in rel.split("/"))
    return f"/files/{allowed_bucket}/{encoded}"


def _build_sanitized_state(
    project_dir: Path,
    studio_root: Path | None,
    extra_domains_dir: Path | None,
) -> dict[str, Any]:
    """构建面向前端的只读脱敏项目状态对象（绝不泄露 token 或任何密钥）。"""
    project = read_json(project_dir / "project.json")
    bible = read_json(project_dir / "assets_bible.json")
    if not isinstance(project, dict) or not isinstance(bible, dict):
        raise StudioError("项目契约文件结构无效")

    domain = load_domain(
        project["domain_id"],
        studio_root=studio_root,
        extra_domains_dir=extra_domains_dir,
    )
    active_stage_defs = active_stages(domain)
    project_stage_map = {
        s["id"]: s
        for s in (project.get("stages") or [])
        if isinstance(s, dict) and isinstance(s.get("id"), str)
    }

    merged_stages: list[dict[str, Any]] = []
    domain_stages_out: list[dict[str, Any]] = []
    for stage_def in active_stage_defs:
        stage_id = stage_def["id"]
        proj_stage = project_stage_map.get(stage_id, {})
        stage_summary = _strip_secrets(
            {
                "id": stage_id,
                "title_plain": stage_def.get("title_plain", stage_id),
                "kind": stage_def.get("kind"),
                "ui_widget": stage_def.get("ui_widget"),
                "gate": stage_def.get("gate"),
                "critic": stage_def.get("critic"),
                "supported_capabilities": stage_def.get("supported_capabilities", []),
            }
        )
        domain_stages_out.append(stage_summary)
        merged = copy.deepcopy(stage_summary)
        merged["status"] = proj_stage.get("status", "pending")
        if "approved_review_id" in proj_stage:
            merged["approved_review_id"] = proj_stage["approved_review_id"]
        merged_stages.append(merged)

    groups_out: list[dict[str, Any]] = []
    for grp in project.get("groups") or []:
        if not isinstance(grp, dict):
            continue
        groups_out.append(
            {
                "id": grp.get("id"),
                "order": grp.get("order"),
                "title_plain": grp.get("title_plain") or grp.get("summary_plain") or grp.get("id"),
                "summary_plain": grp.get("summary_plain", ""),
                "spec_pro": _strip_secrets(grp.get("spec_pro", {})),
            }
        )

    registered_deliverables = _collect_registered_deliverables(project_dir, project)

    units_out: list[dict[str, Any]] = []
    for unit in project.get("units") or []:
        if not isinstance(unit, dict):
            continue
        artifacts_out: list[dict[str, Any]] = []
        for art in unit.get("artifacts") or []:
            if not isinstance(art, dict):
                continue
            art_path = art.get("path")
            art_url = _safe_file_url(project_dir, art_path, "outputs") or _safe_file_url(
                project_dir, art_path, "refs"
            )
            artifacts_out.append(
                _strip_secrets(
                    {
                        "id": art.get("id"),
                        "role": art.get("role"),
                        "revision": art.get("revision"),
                        "path": art_path,
                        "media_type": art.get("media_type"),
                        "sha256": art.get("sha256"),
                        "url": art_url,
                    }
                )
            )

        raw_lineage = unit.get("lineage") if isinstance(unit.get("lineage"), dict) else {}
        lineage_out = _strip_secrets(
            {
                "critic_report": raw_lineage.get("critic_report"),
                "pre_stale_status": raw_lineage.get("pre_stale_status"),
                "last_run_id": raw_lineage.get("last_run_id"),
                "auto_retry_count": raw_lineage.get("auto_retry_count"),
                "resolved_adapter": raw_lineage.get("resolved_adapter"),
                "resolved_provider": raw_lineage.get("resolved_provider"),
                "resolved_model": raw_lineage.get("resolved_model"),
                "resolved_seed": raw_lineage.get("resolved_seed"),
            }
        )

        # 优先读取规范字段 dependencies，保留依赖引用 ID 列表供画廊侧边栏关联参考图
        raw_deps = (
            unit.get("dependencies")
            if unit.get("dependencies") is not None
            else (unit.get("deps") or {})
        )
        deps_out = _strip_secrets(raw_deps) if isinstance(raw_deps, dict) else {}

        units_out.append(
            {
                "id": unit.get("id"),
                "group_id": unit.get("group_id"),
                "order": unit.get("order"),
                "stage_id": unit.get("stage_id"),
                "status": unit.get("status"),
                "current_revision": unit.get("current_revision", 0),
                "summary_plain": unit.get("summary_plain", ""),
                "dependencies": deps_out,
                "depends_on": _strip_secrets(unit.get("depends_on", [])),
                "artifacts": artifacts_out,
                "lineage": lineage_out,
                "spec_pro": _strip_secrets(unit.get("spec_pro", {})),
                "ext": _strip_secrets(unit.get("ext", {})),
            }
        )

    refs_out: list[dict[str, Any]] = []
    for ref in bible.get("reference_assets") or []:
        if not isinstance(ref, dict):
            continue
        ref_path = ref.get("path")
        refs_out.append(
            _strip_secrets(
                {
                    "id": ref.get("id"),
                    "path": ref_path,
                    "media_type": ref.get("media_type"),
                    "sha256": ref.get("sha256"),
                    "role": ref.get("role"),
                    "user_note": ref.get("user_note", ""),
                    "url": _safe_file_url(project_dir, ref_path, "refs"),
                }
            )
        )

    pending_intake_items: list[dict[str, Any]] = []
    intake_path = project_dir / "work" / "intake.json"
    if intake_path.is_file():
        try:
            intake_data = read_json(intake_path)
            raw_items = intake_data.get("items") if isinstance(intake_data, dict) else []
            if isinstance(raw_items, list):
                for item in raw_items:
                    if not isinstance(item, dict):
                        continue
                    item_path = item.get("path")
                    item_out = _strip_secrets(item)
                    item_out["url"] = _safe_file_url(project_dir, item_path, "refs")
                    pending_intake_items.append(item_out)
        except (OSError, json.JSONDecodeError):
            pending_intake_items = []

    deliverables_out: list[dict[str, Any]] = []
    for entry in project.get("deliverables") or []:
        if isinstance(entry, str):
            deliverables_out.append(
                {
                    "id": Path(entry).stem,
                    "title_plain": Path(entry).name,
                    "path": entry,
                    "media_type": _guess_safe_content_type(Path(entry))[0],
                    "url": _safe_file_url(
                        project_dir, entry, "deliverables", registered_deliverables
                    ),
                }
            )
        elif isinstance(entry, dict):
            d_path = entry.get("path")
            d_out = _strip_secrets(entry)
            d_out["url"] = _safe_file_url(
                project_dir, d_path, "deliverables", registered_deliverables
            )
            deliverables_out.append(d_out)

    latest_review: dict[str, Any] | None = None
    review_path = project_dir / "review.json"
    if review_path.is_file():
        try:
            raw_rev = read_json(review_path)
            if isinstance(raw_rev, dict):
                latest_review = _strip_secrets(raw_rev)
        except (OSError, json.JSONDecodeError):
            latest_review = None

    return {
        "domain": {
            "domain_id": domain.get("domain_id"),
            "display_name": domain.get("display_name", domain.get("domain_id")),
            "description": domain.get("description", ""),
            "unit_label": domain.get("unit_label", "单元"),
            "group_label": domain.get("group_label", "分组"),
            "stages": domain_stages_out,
        },
        "project_name": project.get("project_name", ""),
        "project_revision": project.get("project_revision", 0),
        "current_stage_id": project.get("current_stage_id"),
        "user_brief_plain": bible.get("user_brief_plain", ""),
        "stages": merged_stages,
        "groups": groups_out,
        "units": units_out,
        "reference_assets": refs_out,
        "pending_intake_items": pending_intake_items,
        "deliverables": deliverables_out,
        "latest_review": latest_review,
    }


def _write_bytes_atomic(dest_path: Path, data: bytes) -> None:
    """在目标目录内原子写入二进制文件（临时文件 + fsync + os.replace）。"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.parent / f".{dest_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with tmp_path.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _allocate_next_review_id(reviews_dir: Path) -> str:
    """扫描 ``reviews/`` 目录分配下一个递增审批编号（``rev_0001`` 起）。"""
    reviews_dir.mkdir(parents=True, exist_ok=True)
    max_seq = 0
    for existing in reviews_dir.iterdir():
        match = _REVIEW_FILE_RE.match(existing.name)
        if match:
            max_seq = max(max_seq, int(match.group(1)))
    return f"rev_{max_seq + 1:04d}"


class _ReviewConflict(Exception):
    """审批提交携带过期或非法 ``base_project_revision``。"""


class _HttpError(Exception):
    """携带 HTTP 状态码与面向用户的错误消息的内部异常。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class _StudioHTTPServer(ThreadingHTTPServer):
    """保存单项目上下文、令牌与空闲计时状态的线程化 HTTP 服务。"""

    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        *,
        project_dir: Path,
        token: str,
        studio_root: Path | None,
        extra_domains_dir: Path | None,
    ) -> None:
        self.project_dir = project_dir
        self.token = token
        self.studio_root = studio_root
        self.extra_domains_dir = extra_domains_dir
        self._activity_lock = threading.Lock()
        self._last_activity = time.monotonic()
        self.handle: StudioServerHandle | None = None
        super().__init__(server_address, request_handler_class)

    def touch_activity(self) -> None:
        """刷新最近一次有效请求时间戳，用于空闲超时看门狗。"""
        with self._activity_lock:
            self._last_activity = time.monotonic()

    def idle_seconds(self) -> float:
        """返回自上次有效请求以来经过的秒数。"""
        with self._activity_lock:
            return time.monotonic() - self._last_activity


class StudioServerHandle:
    """运行中本地被动 Web 预览面板实例句柄。"""

    def __init__(
        self,
        *,
        project_dir: Path,
        port: int,
        token: str,
        server: _StudioHTTPServer,
        server_thread: threading.Thread,
        watchdog_thread: threading.Thread,
    ) -> None:
        self.project_dir = project_dir
        self.port = port
        self.token = token
        self.url = f"http://127.0.0.1:{port}/"
        self._server = server
        self._server_thread = server_thread
        self._watchdog_thread = watchdog_thread
        self._state_lock = threading.Lock()
        self._stopping = False
        self._stopped_event = threading.Event()
        self._stop_reason = "stopped"

    def stop(self, *, reason: str = "stopped") -> None:
        """幂等停止服务、释放端口并清理仍归属本实例的 ``work/server.json``。"""
        with self._state_lock:
            if self._stopped_event.is_set():
                return
            if self._stopping:
                wait_only = True
            else:
                self._stopping = True
                self._stop_reason = reason
                wait_only = False

        if wait_only:
            self._stopped_event.wait(timeout=5.0)
            return

        # 若在 server 线程外调用 shutdown()，立即唤醒 serve_forever()
        if threading.current_thread() is not self._server_thread:
            try:
                self._server.shutdown()
            except Exception:
                pass
        try:
            self._server.server_close()
        except Exception:
            pass

        if threading.current_thread() is not self._server_thread:
            self._server_thread.join(timeout=3.0)

        _remove_server_json_if_owned(self.project_dir, self.token)
        self._stopped_event.set()


def _make_handler_class() -> type[BaseHTTPRequestHandler]:
    """创建绑定被动安全边界策略的 HTTP 请求处理器类。"""

    class StudioRequestHandler(BaseHTTPRequestHandler):
        """只读展示与受控上传/审批的被动请求处理器。"""

        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            """静默默认访问日志，避免污染终端 JSON 输出或意外泄露 URL。"""
            return

        @property
        def _studio_server(self) -> _StudioHTTPServer:
            return self.server  # type: ignore[return-value]

        def _allowed_hosts(self) -> set[str]:
            port = self._studio_server.server_address[1]
            return {f"127.0.0.1:{port}", f"localhost:{port}"}

        def _allowed_origins(self) -> set[str]:
            port = self._studio_server.server_address[1]
            return {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

        def _check_host(self) -> None:
            host = (self.headers.get("Host") or "").strip().lower()
            if host not in self._allowed_hosts():
                raise _HttpError(403, "非法的 Host 请求头")

        def _check_write_auth(self) -> None:
            self._check_host()
            origin = (self.headers.get("Origin") or "").strip()
            # Origin 仅接受精确回环地址与端口，阻止跨站伪造请求
            if origin not in self._allowed_origins():
                raise _HttpError(403, "非法的 Origin 请求头")
            provided_token = self.headers.get("X-Studio-Token") or ""
            expected_token = self._studio_server.token
            if not provided_token or not secrets.compare_digest(
                provided_token.encode("utf-8"), expected_token.encode("utf-8")
            ):
                raise _HttpError(403, "X-Studio-Token 校验失败")

        def _read_body_bytes(self, max_bytes: int, *, allow_empty: bool = False) -> bytes:
            transfer_encoding = (self.headers.get("Transfer-Encoding") or "").strip().lower()
            if transfer_encoding:
                raise _HttpError(400, "不支持分块传输编码")

            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                if allow_empty:
                    self._body_consumed = True
                    return b""
                raise _HttpError(411, "缺少 Content-Length 请求头")
            try:
                content_length = int(raw_len.strip())
            except ValueError as exc:
                raise _HttpError(400, "非法的 Content-Length 请求头") from exc
            if content_length < 0:
                raise _HttpError(400, "Content-Length 不能为负数")
            if content_length > max_bytes:
                raise _HttpError(413, f"请求体超过允许上限（{max_bytes // (1024 * 1024)} MB）")
            if content_length == 0:
                self._body_consumed = True
                return b""
            data = self.rfile.read(content_length)
            self._body_consumed = True
            return data

        def _drain_small_unread_body(self, max_bytes: int = 65536) -> None:
            """丢弃未读取的小体积 POST 请求体，防止 Windows 关连触发 TCP RST。"""
            if getattr(self, "_body_consumed", False):
                return
            if (self.headers.get("Transfer-Encoding") or "").strip():
                return
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return
            try:
                content_length = int(raw_len.strip())
            except ValueError:
                return
            if 0 < content_length <= max_bytes:
                try:
                    self.rfile.read(content_length)
                except OSError:
                    return
                self._body_consumed = True

        def _send_bytes(
            self,
            status: int,
            data: bytes,
            content_type: str,
            *,
            extra_headers: dict[str, str] | None = None,
            close_connection: bool = False,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            if close_connection:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            if data:
                self.wfile.write(data)
            if close_connection:
                self.wfile.flush()

        def _send_json(
            self,
            status: int,
            payload: dict[str, Any],
            *,
            close_connection: bool = False,
        ) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(
                status,
                raw,
                "application/json; charset=utf-8",
                extra_headers={"Cache-Control": "no-store"},
                close_connection=close_connection,
            )

        def do_GET(self) -> None:  # noqa: N802
            try:
                self._check_host()
                self._studio_server.touch_activity()
                parsed = urllib.parse.urlsplit(self.path)
                req_path = parsed.path

                if req_path == "/":
                    self._serve_index()
                    return
                if req_path.startswith("/static/"):
                    self._serve_static(req_path[len("/static/") :])
                    return
                if req_path == "/api/state":
                    state = _build_sanitized_state(
                        self._studio_server.project_dir,
                        self._studio_server.studio_root,
                        self._studio_server.extra_domains_dir,
                    )
                    self._send_json(200, state)
                    return
                if req_path.startswith("/files/"):
                    self._serve_project_file(req_path[len("/files/") :])
                    return

                # 显式拦截敏感契约与工作目录直读请求
                if req_path in ("/project.json", "/assets_bible.json", "/review.json") or (
                    req_path.startswith("/work/") or req_path.startswith("/reviews/")
                ):
                    raise _HttpError(403, "禁止直接访问内部契约或工作目录文件")

                raise _HttpError(404, "未找到请求的资源")
            except _HttpError as exc:
                self._send_json(exc.status, {"error": exc.message}, close_connection=exc.status >= 400)
            except SecurityError as exc:
                self._send_json(403, {"error": str(exc)}, close_connection=True)
            except StudioError as exc:
                self._send_json(500, {"error": str(exc)}, close_connection=True)
            except Exception:
                self._send_json(500, {"error": "服务器内部错误"}, close_connection=True)

        def do_POST(self) -> None:  # noqa: N802
            self._body_consumed = False
            try:
                self._check_write_auth()
                self._studio_server.touch_activity()
                parsed = urllib.parse.urlsplit(self.path)
                req_path = parsed.path

                if req_path == "/api/upload":
                    self._handle_upload()
                    return
                if req_path == "/api/review":
                    self._handle_review()
                    return
                if req_path == "/api/shutdown":
                    self._handle_shutdown()
                    return

                raise _HttpError(404, "未找到请求的接口")
            except _ReviewConflict as exc:
                self._drain_small_unread_body()
                self._send_json(409, {"error": str(exc)}, close_connection=True)
            except _HttpError as exc:
                if exc.status != 413:
                    self._drain_small_unread_body()
                self._send_json(
                    exc.status,
                    {"error": exc.message},
                    close_connection=(exc.status in (400, 403, 409, 411, 413)),
                )
            except SecurityError as exc:
                self._drain_small_unread_body()
                self._send_json(403, {"error": str(exc)}, close_connection=True)
            except StudioError as exc:
                self._drain_small_unread_body()
                self._send_json(400, {"error": str(exc)}, close_connection=True)
            except Exception:
                self._drain_small_unread_body()
                self._send_json(500, {"error": "服务器内部错误"}, close_connection=True)

        def _serve_index(self) -> None:
            index_path = ensure_within(VIEWER_DIR, "index.html")
            if not index_path.is_file():
                raise _HttpError(404, "缺少前端入口页面 index.html")
            html_text = index_path.read_text(encoding="utf-8")
            token_meta = f'<meta name="studio-token" content="{html.escape(self._studio_server.token, quote=True)}">'
            if _TOKEN_META_PLACEHOLDER in html_text:
                rendered = html_text.replace(_TOKEN_META_PLACEHOLDER, token_meta, 1)
            else:
                rendered = html_text.replace("</head>", f"  {token_meta}\n</head>", 1)
            self._send_bytes(
                200,
                rendered.encode("utf-8"),
                "text/html; charset=utf-8",
                extra_headers={
                    "Cache-Control": "no-store",
                    "Content-Security-Policy": _INDEX_CSP,
                },
            )

        def _serve_static(self, raw_name: str) -> None:
            content_type = ALLOWED_STATIC_FILES.get(raw_name)
            if content_type is None:
                raise _HttpError(404, "未找到静态资源")
            asset_path = ensure_within(VIEWER_DIR, raw_name)
            if not asset_path.is_file():
                raise _HttpError(404, "静态资源文件不存在")
            self._send_bytes(
                200,
                asset_path.read_bytes(),
                content_type,
                extra_headers={"Cache-Control": "no-store"},
            )

        def _serve_project_file(self, raw_tail: str) -> None:
            if "/" not in raw_tail:
                raise _HttpError(403, "非法的受控文件路径")
            bucket, raw_suffix = raw_tail.split("/", 1)
            if bucket not in ("refs", "outputs", "deliverables"):
                raise _HttpError(403, "不允许访问该目录")

            rel_subpath = _resolve_safe_relative_subpath(raw_suffix)
            proj_dir = self._studio_server.project_dir
            bucket_dir = (proj_dir / bucket).resolve()
            resolved = ensure_within(bucket_dir, rel_subpath)

            if bucket == "deliverables":
                project = read_json(proj_dir / "project.json")
                if not isinstance(project, dict):
                    raise _HttpError(500, "项目配置损坏")
                registered = _collect_registered_deliverables(proj_dir, project)
                if resolved not in registered:
                    raise _HttpError(403, "该交付文件未在 project.json 中正式登记")

            if not resolved.is_file():
                raise _HttpError(404, "文件不存在")

            content_type, force_attachment = _guess_safe_content_type(resolved)
            extra_headers: dict[str, str] = {"Cache-Control": "no-store"}
            if force_attachment:
                safe_dl_name = re.sub(r'[^A-Za-z0-9._-]', "_", resolved.name)
                extra_headers["Content-Disposition"] = f'attachment; filename="{safe_dl_name}"'
            self._send_bytes(200, resolved.read_bytes(), content_type, extra_headers=extra_headers)

        def _handle_upload(self) -> None:
            raw_body = self._read_body_bytes(MAX_UPLOAD_BYTES)
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise _HttpError(400, "上传请求体不是合法的 UTF-8 JSON") from exc
            if not isinstance(payload, dict):
                raise _HttpError(400, "上传请求体必须是 JSON 对象")

            media_type = str(payload.get("media_type") or "").strip().lower()
            ext = UPLOAD_MIME_EXT_MAP.get(media_type)
            if ext is None:
                raise _HttpError(415, f"不支持的文件类型: {media_type!r}")

            role = str(payload.get("role") or "reference").strip()
            if role not in ALLOWED_UPLOAD_ROLES:
                raise _HttpError(400, f"非法的素材角色: {role!r}")

            user_note = payload.get("user_note", "")
            if not isinstance(user_note, str):
                raise _HttpError(400, "user_note 必须是字符串")
            if len(user_note) > MAX_NOTE_LENGTH:
                raise _HttpError(400, "说明文字过长")

            content_b64 = payload.get("content_base64")
            if not isinstance(content_b64, str) or not content_b64.strip():
                raise _HttpError(400, "缺少文件内容 content_base64")
            cleaned_b64 = "".join(content_b64.split())
            try:
                file_bytes = base64.b64decode(cleaned_b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise _HttpError(400, "content_base64 解码失败") from exc
            if len(file_bytes) == 0:
                raise _HttpError(400, "不允许上传空文件")
            if len(file_bytes) > MAX_UPLOAD_BYTES:
                raise _HttpError(413, "解码后文件超过 20 MB 上限")

            # 服务端生成随机安全文件名，彻底忽略客户端传入的 filename
            asset_id = f"asset_{secrets.token_hex(6)}"
            safe_filename = f"{asset_id}{ext}"
            rel_path = f"refs/{safe_filename}"
            proj_dir = self._studio_server.project_dir
            refs_dir = proj_dir / "refs"
            dest_path = ensure_within(refs_dir, safe_filename)
            _write_bytes_atomic(dest_path, file_bytes)

            try:
                sha256 = compute_file_sha256(dest_path)
                intake_item = {
                    "id": asset_id,
                    "path": rel_path,
                    "media_type": media_type,
                    "sha256": sha256,
                    "role": role,
                    "user_note": user_note,
                }
                created = append_intake_item(proj_dir, intake_item)
            except BaseException:
                dest_path.unlink(missing_ok=True)
                raise

            response_item = dict(created)
            response_item["url"] = f"/files/{rel_path}"
            self._send_json(200, response_item)

        def _handle_review(self) -> None:
            raw_body = self._read_body_bytes(MAX_REVIEW_BYTES)
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise _HttpError(400, "审批请求体不是合法的 UTF-8 JSON") from exc
            if not isinstance(payload, dict):
                raise _HttpError(400, "审批请求体必须是 JSON 对象")

            gate_id_raw = payload.get("gate_id")
            if not isinstance(gate_id_raw, str):
                raise _HttpError(400, "缺少合法的 gate_id")
            gate_id = validate_identifier(gate_id_raw, label="gate_id")

            base_rev = payload.get("base_project_revision")
            if type(base_rev) is not int:
                raise _ReviewConflict("base_project_revision 必须是整数")

            gate_decision = str(payload.get("gate_decision") or "").strip()
            if gate_decision not in ALLOWED_GATE_DECISIONS:
                raise _HttpError(400, f"非法的 gate_decision: {gate_decision!r}")

            global_comment = payload.get("global_comment_plain", "")
            if not isinstance(global_comment, str):
                raise _HttpError(400, "global_comment_plain 必须是字符串")
            if len(global_comment) > MAX_NOTE_LENGTH:
                raise _HttpError(400, "总体审批备注过长")

            raw_unit_decisions = payload.get("unit_decisions", {})
            if raw_unit_decisions is None:
                raw_unit_decisions = {}
            if not isinstance(raw_unit_decisions, dict):
                raise _HttpError(400, "unit_decisions 必须是对象")

            normalized_decisions: dict[str, dict[str, Any]] = {}
            for unit_id, dec in raw_unit_decisions.items():
                if not isinstance(unit_id, str) or not unit_id or not isinstance(dec, dict):
                    raise _HttpError(400, "unit_decisions 项结构非法")
                action = str(dec.get("action") or "").strip()
                if action not in ALLOWED_UNIT_ACTIONS:
                    raise _HttpError(400, f"不支持的单元审批动作: {action!r}")
                entry: dict[str, Any] = {
                    "action": action,
                    "tags": [],
                    "comment_plain": "",
                }
                if "artifact_revision" in dec and dec["artifact_revision"] is not None:
                    if type(dec["artifact_revision"]) is not int:
                        raise _HttpError(400, f"单元 {unit_id!r} 的 artifact_revision 必须是整数")
                    entry["artifact_revision"] = dec["artifact_revision"]
                raw_tags = dec.get("tags", [])
                if not isinstance(raw_tags, list) or not all(isinstance(t, str) for t in raw_tags):
                    raise _HttpError(400, f"单元 {unit_id!r} 的 tags 必须是字符串列表")
                entry["tags"] = [t[:64] for t in raw_tags[:16]]
                comment = dec.get("comment_plain", "")
                if not isinstance(comment, str) or len(comment) > MAX_NOTE_LENGTH:
                    raise _HttpError(400, f"单元 {unit_id!r} 的备注格式非法或过长")
                entry["comment_plain"] = comment
                normalized_decisions[unit_id] = entry

            proj_dir = self._studio_server.project_dir
            with ProjectLock(proj_dir):
                project = read_json(proj_dir / "project.json")
                if not isinstance(project, dict):
                    raise _HttpError(500, "项目配置损坏")
                cur_rev = project.get("project_revision")
                if base_rev != cur_rev:
                    raise _ReviewConflict(
                        f"项目版本已变更（提交版本 {base_rev}，当前版本 {cur_rev}），请刷新页面后重新审核"
                    )

                domain = load_domain(
                    project["domain_id"],
                    studio_root=self._studio_server.studio_root,
                    extra_domains_dir=self._studio_server.extra_domains_dir,
                )
                matched_stage_def = next(
                    (
                        stage_def
                        for stage_def in active_stages(domain)
                        if isinstance(stage_def.get("gate"), dict)
                        and stage_def["gate"].get("id") == gate_id
                    ),
                    None,
                )
                if matched_stage_def is None:
                    raise _HttpError(400, f"未在当前活跃阶段中找到 Gate: {gate_id!r}")
                gate_kind = matched_stage_def["gate"].get("gate_kind")
                for unit_id, dec in normalized_decisions.items():
                    action = dec["action"]
                    if gate_kind == "plan_approval" and action in ("lock", "accept_stale"):
                        raise _HttpError(
                            400,
                            f"plan_approval 门禁不允许对单元 {unit_id!r} 执行动作: {action!r}",
                        )
                    if gate_kind != "plan_approval" and action in ("approve_plan", "revise_plan"):
                        raise _HttpError(
                            400,
                            f"{gate_kind!r} 门禁不允许对单元 {unit_id!r} 执行动作: {action!r}",
                        )

                reviews_dir = proj_dir / "reviews"
                review_id = _allocate_next_review_id(reviews_dir)
                review_record = {
                    "schema_version": "1.0",
                    "review_id": review_id,
                    "gate_id": gate_id,
                    "base_project_revision": base_rev,
                    "submitted_at": _utc_now_iso(),
                    "gate_decision": gate_decision,
                    "global_comment_plain": global_comment,
                    "unit_decisions": normalized_decisions,
                }
                archive_path = ensure_within(reviews_dir, f"{review_id}.json")
                atomic_write_json(archive_path, review_record)
                atomic_write_json(proj_dir / "review.json", review_record)

            copy_instruction = f"已提交 {gate_id} 审核，请读取审批记录 {review_id} 并继续处理"
            self._send_json(
                200,
                {
                    "review_id": review_id,
                    "gate_id": gate_id,
                    "copy_instruction": copy_instruction,
                },
            )

        def _handle_shutdown(self) -> None:
            self._read_body_bytes(4096, allow_empty=True)
            handle = self._studio_server.handle
            self._send_json(200, {"shutting_down": True}, close_connection=True)
            self.wfile.flush()
            if handle is not None:
                threading.Thread(
                    target=handle.stop,
                    kwargs={"reason": "shutdown_requested"},
                    daemon=True,
                ).start()

    return StudioRequestHandler


def start_background_server(
    project_dir: Path,
    *,
    idle_timeout_sec: float = 3600.0,
    studio_root: Path | None = None,
    extra_domains_dir: Path | None = None,
) -> StudioServerHandle:
    """在 ``127.0.0.1:0`` 启动单项目被动 Web 预览后台线程并返回控制句柄。"""
    proj_dir = Path(project_dir).expanduser().resolve()
    if not (proj_dir / "project.json").is_file():
        raise StudioError(f"未找到项目契约 project.json: {proj_dir}")

    token = secrets.token_urlsafe(32)
    handler_cls = _make_handler_class()
    server = _StudioHTTPServer(
        ("127.0.0.1", 0),
        handler_cls,
        project_dir=proj_dir,
        token=token,
        studio_root=studio_root,
        extra_domains_dir=extra_domains_dir,
    )
    port = int(server.server_address[1])

    server_meta = {
        "pid": os.getpid(),
        "port": port,
        "token": token,
        "started_at": _utc_now_iso(),
        "project_dir": str(proj_dir),
    }

    try:
        with ProjectLock(proj_dir):
            atomic_write_json(proj_dir / "work" / "server.json", server_meta)
    except BaseException:
        server.server_close()
        raise

    server_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.1},
        name=f"studio-web-{port}",
        daemon=True,
    )
    handle_holder: dict[str, StudioServerHandle] = {}
    poll_interval = min(0.5, max(0.05, float(idle_timeout_sec) / 4.0))

    def _watchdog() -> None:
        while True:
            handle = handle_holder.get("handle")
            if handle is not None and handle._stopped_event.is_set():
                return
            if idle_timeout_sec > 0 and server.idle_seconds() >= idle_timeout_sec:
                if handle is not None:
                    handle.stop(reason="idle_timeout")
                return
            if handle is not None:
                if handle._stopped_event.wait(timeout=poll_interval):
                    return
            else:
                time.sleep(poll_interval)

    watchdog_thread = threading.Thread(
        target=_watchdog,
        name=f"studio-web-watchdog-{port}",
        daemon=True,
    )
    handle = StudioServerHandle(
        project_dir=proj_dir,
        port=port,
        token=token,
        server=server,
        server_thread=server_thread,
        watchdog_thread=watchdog_thread,
    )
    handle_holder["handle"] = handle
    server.handle = handle

    server_thread.start()
    watchdog_thread.start()
    return handle


def get_server_status(project_dir: Path) -> dict[str, Any]:
    """查询指定项目的 ``work/server.json`` 并通过回环 TCP 探测存活状态。"""
    proj_dir = Path(project_dir).expanduser().resolve()
    server_json = proj_dir / "work" / "server.json"
    if not server_json.is_file():
        return {"running": False, "port": None, "url": None, "pid": None}

    try:
        meta = read_json(server_json)
    except (OSError, json.JSONDecodeError):
        return {"running": False, "port": None, "url": None, "pid": None}

    if not isinstance(meta, dict):
        return {"running": False, "port": None, "url": None, "pid": None}

    port = meta.get("port")
    pid = meta.get("pid")
    if type(port) is int and _is_port_open(port):
        return {
            "running": True,
            "port": port,
            "url": f"http://127.0.0.1:{port}/",
            "pid": pid if type(pid) is int else None,
        }
    return {"running": False, "port": None, "url": None, "pid": None}


def _send_authenticated_shutdown(port: int, token: str) -> bool:
    """使用 ``http.client`` 直连回环地址发送鉴权关闭请求，绕过系统代理。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
    try:
        conn.request(
            "POST",
            "/api/shutdown",
            body=b"",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "X-Studio-Token": token,
                "Content-Length": "0",
            },
        )
        resp = conn.getresponse()
        resp.read()
        return 200 <= resp.status < 300
    except OSError:
        return False
    finally:
        conn.close()


def stop_running_server(project_dir: Path) -> dict[str, Any]:
    """停止指定项目正在运行的本地 Web 面板并清理对应状态文件。"""
    proj_dir = Path(project_dir).expanduser().resolve()
    server_json = proj_dir / "work" / "server.json"
    if not server_json.is_file():
        return {"stopped": False, "running": False, "reason": "not_running"}

    try:
        meta = read_json(server_json)
    except (OSError, json.JSONDecodeError):
        server_json.unlink(missing_ok=True)
        return {"stopped": False, "running": False, "reason": "invalid_metadata"}

    if not isinstance(meta, dict):
        server_json.unlink(missing_ok=True)
        return {"stopped": False, "running": False, "reason": "invalid_metadata"}

    port = meta.get("port")
    pid = meta.get("pid")
    token = meta.get("token") if isinstance(meta.get("token"), str) else ""

    was_live = type(port) is int and _is_port_open(port)
    if was_live and type(port) is int:
        if token:
            _send_authenticated_shutdown(port, token)
        deadline = time.monotonic() + 3.0
        while _is_port_open(port, timeout_sec=0.15) and time.monotonic() < deadline:
            time.sleep(0.05)

        if (
            _is_port_open(port, timeout_sec=0.15)
            and type(pid) is int
            and pid > 0
            and pid != os.getpid()
        ):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            kill_deadline = time.monotonic() + 2.0
            while _is_port_open(port, timeout_sec=0.15) and time.monotonic() < kill_deadline:
                time.sleep(0.05)

    if token:
        _remove_server_json_if_owned(proj_dir, token)
    else:
        with ProjectLock(proj_dir, timeout_sec=2.0):
            server_json.unlink(missing_ok=True)

    still_running = type(port) is int and _is_port_open(port, timeout_sec=0.15)
    return {
        "stopped": was_live and not still_running,
        "running": still_running,
        "port": port if type(port) is int else None,
        "pid": pid if type(pid) is int else None,
    }


def run_server_blocking(
    project_dir: Path,
    *,
    idle_timeout_sec: float = 3600.0,
    studio_root: Path | None = None,
    extra_domains_dir: Path | None = None,
) -> dict[str, Any]:
    """供 ``studio_cli.py serve`` 调用：优先复用存活实例，否则启动并阻塞直至退出。"""
    proj_dir = Path(project_dir).expanduser().resolve()
    status = get_server_status(proj_dir)
    if status.get("running"):
        return {**status, "reused": True}

    handle = start_background_server(
        proj_dir,
        idle_timeout_sec=idle_timeout_sec,
        studio_root=studio_root,
        extra_domains_dir=extra_domains_dir,
    )

    prev_sigterm = None
    installed_sigterm = False
    pending_stop: list[str] = []

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        # 信号处理器内仅置位无锁标志，严禁直接调用 handle.stop() 以防锁重入死锁
        if not pending_stop:
            pending_stop.append("signal_term")

    if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _on_sigterm)
        installed_sigterm = True

    try:
        while not handle._stopped_event.is_set() and not pending_stop:
            handle._stopped_event.wait(timeout=0.25)
        if pending_stop:
            handle.stop(reason=pending_stop[0])
    except KeyboardInterrupt:
        handle.stop(reason="keyboard_interrupt")
    finally:
        if installed_sigterm and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        handle.stop()

    return {
        "running": False,
        "reused": False,
        "port": handle.port,
        "url": handle.url,
        "reason": handle._stop_reason,
    }
