"""通用自动化生产工作流底座：受信任根目录解析、路径安全校验、原子 JSON 读写与项目互斥锁。

本模块仅依赖 Python 3.11+ 标准库，严格保障 Windows 与 POSIX 跨平台行为一致。
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# 合法标识符正则：小写字母或数字开头，后接小写字母、数字、下划线或短横线
_IDENTIFIER_RE = re.compile(r"[a-z0-9][a-z0-9_-]*", re.ASCII)

# 敏感键名 camelCase 边界切分正则
_CAMEL_UPPER_BOUNDARY_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_LOWER_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")

# 敏感配置字段规则（精确键、子串、后缀并集，统一用于配置快照与 Web 面板脱敏）
_SECRET_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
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


class StudioError(Exception):
    """通用 Studio 底座异常基类。"""


class SecurityError(StudioError):
    """安全边界校验失败（非法标识符、路径穿越或越界访问）。"""


class LockTimeoutError(StudioError):
    """获取项目级互斥写锁超时。"""


def utc_now_iso() -> str:
    """返回当前 UTC ISO-8601 时间戳字符串。"""
    return datetime.now(timezone.utc).isoformat()


def normalize_secret_key_name(key: str) -> str:
    """将短横线、空白与 camelCase 键名归一化为小写 ``snake_case``。"""
    step = _CAMEL_UPPER_BOUNDARY_RE.sub(r"\1_\2", key)
    step = _CAMEL_LOWER_BOUNDARY_RE.sub(r"\1_\2", step)
    return re.sub(r"[-_\s]+", "_", step).strip("_").lower()


def is_secret_key(key: str, *, allow_api_key_env: bool = False) -> bool:
    """判断配置或响应键名是否属于敏感凭证字段。

    支持短横线、空白与 camelCase 归一化；当键名归一化为 ``api_key_env`` 时，
    仅在 ``allow_api_key_env=True``（如适配器配置快照保留环境变量名引用）时放行。
    """
    normalized = normalize_secret_key_name(key)
    if normalized == "api_key_env":
        return not allow_api_key_env
    if normalized in _SECRET_EXACT_KEYS or normalized.endswith(_SECRET_SUFFIXES):
        return True
    return any(marker in normalized for marker in _SECRET_SUBSTRINGS)


def strip_url_credentials(raw_url: str) -> str | None:
    """校验并剥离 HTTP/HTTPS URL 中的 userinfo、query 与 fragment。

    仅接受包含合法主机名与端口的 ``http``/``https`` URL，非法或非 HTTP(S) URL 返回 ``None``。
    """
    stripped = raw_url.strip()
    if not stripped:
        return None
    parsed = urlsplit(stripped)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def validate_identifier(value: str, label: str = "id") -> str:
    """校验领域 ID、适配器名、项目 slug 等受信任标识符。

    仅允许匹配 ``^[a-z0-9][a-z0-9_-]*$`` 的纯小写 ASCII 字符串，
    防止路径穿越或任意模块名注入。
    """
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value):
        raise SecurityError(f"非法的 {label} 标识符: {value!r}")
    return value


def _is_valid_studio_root(candidate: Path) -> bool:
    """判断目录是否为合法的受信任 STUDIO_ROOT。"""
    return (candidate / "domains" / "film-commercial" / "domain.json").is_file()


def resolve_studio_root(explicit_root: str | Path | None = None) -> Path:
    """解析并校验受信任的 STUDIO_ROOT 根目录。

    优先级：显式参数 ``explicit_root`` > 环境变量 ``STUDIO_HOME`` > 脚本所在路径向上反推。
    """
    if explicit_root is not None:
        candidate = Path(explicit_root).expanduser().resolve()
        if not _is_valid_studio_root(candidate):
            raise StudioError(
                f"无效的 --studio-root 目录（缺少 domains/film-commercial/domain.json）: {candidate}"
            )
        return candidate

    env_home = os.environ.get("STUDIO_HOME", "").strip()
    if env_home:
        candidate = Path(env_home).expanduser().resolve()
        if not _is_valid_studio_root(candidate):
            raise StudioError(
                f"无效的 STUDIO_HOME 目录（缺少 domains/film-commercial/domain.json）: {candidate}"
            )
        return candidate

    script_path = Path(__file__).resolve()
    for parent in script_path.parents:
        if _is_valid_studio_root(parent):
            return parent

    raise StudioError("无法定位受信任的 STUDIO_ROOT（未找到 domains/film-commercial/domain.json）")


def resolve_default_project_dir(project_slug: str, base_dir: Path | None = None) -> Path:
    """解析默认用户项目工作目录。

    先通过 ``validate_identifier`` 校验 ``project_slug``；
    若环境变量 ``STUDIO_PROJECTS_DIR`` 非空则返回 ``Path(env).resolve() / project_slug``，
    否则返回 ``(base_dir.resolve() 或 cwd.resolve()) / "projects" / project_slug``。
    """
    slug = validate_identifier(project_slug, label="project_slug")
    env_dir = os.environ.get("STUDIO_PROJECTS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve() / slug

    anchor = Path(base_dir).expanduser().resolve() if base_dir is not None else Path.cwd().resolve()
    return anchor / "projects" / slug


def ensure_within(root: Path, target: str | Path) -> Path:
    """校验目标路径解析后严格位于 ``root`` 目录之内，否则抛出 ``SecurityError``。

    相对路径会先拼接至 ``root`` 再 ``resolve()``，同时使用 ``is_relative_to()`` 杜绝兄弟目录前缀绕过。
    """
    if not isinstance(target, (str, Path)):
        raise SecurityError(f"非法路径类型: {type(target).__name__}")

    raw_target = str(target)
    if "\x00" in raw_target:
        raise SecurityError("路径包含非法空字节")

    root_resolved = Path(root).expanduser().resolve()
    target_path = Path(target)
    if target_path.is_absolute():
        target_resolved = target_path.resolve()
    else:
        target_resolved = (root_resolved / target_path).resolve()

    if not target_resolved.is_relative_to(root_resolved):
        raise SecurityError(f"路径越界拒绝访问: {raw_target!r} 不在受控根目录 {root_resolved} 内")
    return target_resolved


def atomic_write_json(path: Path, data: Any) -> None:
    """以 UTF-8 编码原子写入 JSON 文件（同目录临时文件 + flush/fsync + os.replace）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def read_json(path: Path) -> Any:
    """以 UTF-8 编码读取并解析 JSON 文件。"""
    with Path(path).open("r", encoding="utf-8") as fh:
        return json.load(fh)


class ProjectLock:
    """基于 ``<project_dir>/work/.lock`` 独占锁文件的跨平台项目级互斥锁上下文管理器。"""

    def __init__(
        self,
        project_dir: Path,
        timeout_sec: float = 5.0,
        poll_sec: float = 0.02,
    ) -> None:
        self.project_dir = Path(project_dir)
        self.lock_path = self.project_dir / "work" / ".lock"
        self.timeout_sec = max(0.0, float(timeout_sec))
        self.poll_sec = max(0.001, float(poll_sec))
        self._acquired = False

    def acquire(self) -> None:
        """以原子 ``O_CREAT | O_EXCL`` 创建锁文件，超时则抛出 ``LockTimeoutError``。"""
        if self._acquired:
            return

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout_sec
        metadata = json.dumps(
            {
                "pid": os.getpid(),
                "token": uuid.uuid4().hex,
                "acquired_at": time.time(),
            },
            ensure_ascii=False,
        ).encode("utf-8")

        while True:
            try:
                # O_CREAT | O_EXCL 在 NTFS 与 POSIX 上均为原子互斥创建，写完立即关闭句柄避免 Windows 删除受阻
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, metadata)
                except BaseException:
                    os.close(fd)
                    self.lock_path.unlink(missing_ok=True)
                    raise
                os.close(fd)
                self._acquired = True
                return
            except FileExistsError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LockTimeoutError(
                        f"等待项目写锁超时（{self.timeout_sec:.2f}s）: {self.lock_path}"
                    )
                time.sleep(min(self.poll_sec, remaining))

    def release(self) -> None:
        """释放当前持有的项目写锁。"""
        if not self._acquired:
            return
        self._acquired = False
        self.lock_path.unlink(missing_ok=True)

    def __enter__(self) -> ProjectLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()
