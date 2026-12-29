"""执行批次（Run）生命周期引擎与受信任适配器加载器。

本模块仅依赖 Python 3.11+ 标准库，串联 ``studio_paths``、``contract``、``state_machine``
与 ``adapters.base``，提供：
- 受信任注册表加载适配器（``load_adapter``）
- 待处理 Intake 刹车（T24）、活跃与未同步互斥检查（T19）
- 编译快照与轮次级 ``authorization_id`` 配额继承（``compile_run`` / ``authorize_run`` / ``cancel_run``）
- 批次执行与 ``host_native`` 挂起/登记/``unknown`` 恢复（``execute_run`` / ``register_output`` / ``mark_run_unknown``）
- 幂等同步（T10）、失败不采纳旧版（T09）、迟到批次归档（T20）、在途漂移标脏（T07/T21）与无 Critic 自动推进
"""

from __future__ import annotations

import copy
import importlib
import json
import os
import re
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

try:
    from .contract import (
        active_stages,
        compute_audit_hash,
        compute_dependency_hash,
        compute_file_sha256,
        compute_input_hash,
        has_pending_intake,
        load_contracts_with_recovery,
        load_domain,
        mark_stale_unlocked,
    )
    from .state_machine import reconcile_stages, transition_unit
    from .studio_paths import (
        ProjectLock,
        SecurityError,
        StudioError,
        atomic_write_json,
        ensure_within,
        read_json,
        resolve_studio_root,
        validate_identifier,
    )
except ImportError:
    from contract import (
        active_stages,
        compute_audit_hash,
        compute_dependency_hash,
        compute_file_sha256,
        compute_input_hash,
        has_pending_intake,
        load_contracts_with_recovery,
        load_domain,
        mark_stale_unlocked,
    )
    from state_machine import reconcile_stages, transition_unit
    from studio_paths import (
        ProjectLock,
        SecurityError,
        StudioError,
        atomic_write_json,
        ensure_within,
        read_json,
        resolve_studio_root,
        validate_identifier,
    )

# 受信任执行适配器注册表：严禁从用户 project.json 加载任意 Python 路径
TRUSTED_ADAPTER_REGISTRY: dict[str, str] = {
    "mock_media": "adapters.mock_media:MockMediaAdapter",
    "direct_model": "adapters.direct_model:DirectModelAdapter",
    "colab_media": "adapters.colab_media:ColabMediaAdapter",
    "local_ffmpeg": "adapters.local_ffmpeg:LocalFfmpegAdapter",
    "colab_blender": "adapters.colab_blender:ColabBlenderAdapter",
}

SCHEMA_VERSION = "1.0"
ELIGIBLE_RUN_UNIT_STATUSES: frozenset[str] = frozenset(
    {"pending", "rework", "critic_retry"}
)
ACTIVE_RUN_STATUSES: frozenset[str] = frozenset(
    {"prepared", "running", "awaiting_host", "unknown"}
)
TERMINAL_ITEM_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "cancelled"}
)

_RUN_DIR_RE = re.compile(r"^run_(\d+)$")
_AUTH_ID_RE = re.compile(r"^auth_(\d+)$")
_CAMEL_UPPER_BOUNDARY_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_LOWER_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INVALID_API_KEY_ENV_SENTINEL = "__INVALID_API_KEY_ENV__"
_INVALID_URL_SENTINEL = "__INVALID_URL__"
_URL_FIELDS: frozenset[str] = frozenset({"base_url", "api_url", "endpoint", "endpoint_url"})
_SECRET_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "password",
        "passwd",
        "token",
        "access_token",
        "auth_token",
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


class RunLifecycleError(StudioError):
    """执行批次编译、互斥锁、状态约束或同步校验失败异常。"""


class PendingIntakeError(RunLifecycleError):
    """存在未移交的待处理 Intake，阻止编译或执行批次（T24）。"""


class AuthorizationError(RunLifecycleError):
    """付费执行缺少有效预算授权、作用域不匹配或配额耗尽异常。"""


def _utc_now_iso() -> str:
    """返回 UTC ISO-8601 时间戳字符串。"""
    return datetime.now(timezone.utc).isoformat()


def _import_studio_module(module_path: str, studio_root: Path | None = None) -> Any:
    """在校验受信任 ``STUDIO_ROOT`` 边界后导入 ``adapters.*`` 模块。"""
    if not module_path.startswith("adapters."):
        raise SecurityError(f"仅允许从 adapters 包加载模块: {module_path!r}")

    root = resolve_studio_root(studio_root)
    rel_py = Path(*module_path.split(".")).with_suffix(".py")
    module_file = ensure_within(root, rel_py)
    if not module_file.is_file():
        raise RunLifecycleError(f"受信任适配器模块文件不存在: {module_file}")

    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)

    module = importlib.import_module(module_path)
    loaded_file = getattr(module, "__file__", None)
    if not loaded_file:
        raise SecurityError(f"适配器模块缺少来源文件路径: {module_path!r}")
    ensure_within(root, Path(loaded_file))
    return module


def load_adapter(adapter_id: str, studio_root: Path | None = None) -> Any:
    """按受信任标识符从 ``TRUSTED_ADAPTER_REGISTRY`` 加载并实例化适配器。"""
    validated_id = validate_identifier(adapter_id, label="adapter_id")
    target = TRUSTED_ADAPTER_REGISTRY.get(validated_id)
    if target is None or ":" not in target:
        raise SecurityError(f"未注册或不受信任的适配器标识: {validated_id!r}")

    module_path, class_name = target.split(":", 1)
    base_module = _import_studio_module("adapters.base", studio_root=studio_root)
    base_cls = getattr(base_module, "BaseAdapter")

    module = _import_studio_module(module_path, studio_root=studio_root)
    adapter_cls = getattr(module, class_name, None)
    if not isinstance(adapter_cls, type) or not issubclass(adapter_cls, base_cls):
        raise RunLifecycleError(
            f"适配器类 {target!r} 未继承 BaseAdapter"
        )
    return adapter_cls()


def _load_build_standard_meta(studio_root: Path | None = None) -> Any:
    """从受信任 ``STUDIO_ROOT`` 获取 ``build_standard_meta`` 构造函数。"""
    base_module = _import_studio_module("adapters.base", studio_root=studio_root)
    return getattr(base_module, "build_standard_meta")


def _normalize_secret_key_name(key: str) -> str:
    """将短横线与 camelCase 键名归一化为小写 snake_case。"""
    step = _CAMEL_UPPER_BOUNDARY_RE.sub(r"\1_\2", key)
    step = _CAMEL_LOWER_BOUNDARY_RE.sub(r"\1_\2", step)
    return re.sub(r"[-_\s]+", "_", step).strip("_").lower()


def _strip_url_credentials(raw_url: str) -> str | None:
    """校验并剥离 HTTP/HTTPS URL 中的 userinfo、query 与 fragment；非法或非 HTTP(S) URL 返回 ``None``。"""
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


def _is_secret_key(key: str) -> bool:
    """判断配置键名是否属于敏感凭证字段（支持短横线与 camelCase 归一化，放行 ``api_key_env``）。"""
    normalized = _normalize_secret_key_name(key)
    if normalized == "api_key_env":
        return False
    if normalized in _SECRET_EXACT_KEYS or normalized.endswith("_token"):
        return True
    return any(marker in normalized for marker in _SECRET_SUBSTRINGS)


def _sanitize_profile(value: Any) -> Any:
    """递归移除引擎配置中的敏感凭证字段并剥离/丢弃非法 URL，返回安全深拷贝。"""
    if isinstance(value, dict):
        sanitized: dict[Any, Any] = {}
        for k, v in value.items():
            if isinstance(k, str):
                if _is_secret_key(k):
                    continue
                normalized = _normalize_secret_key_name(k)
                if normalized == "api_key_env":
                    if v is None:
                        continue
                    if isinstance(v, str) and (
                        v == _INVALID_API_KEY_ENV_SENTINEL or _ENV_VAR_NAME_RE.fullmatch(v)
                    ):
                        sanitized[k] = v
                    else:
                        # 用非敏感哨兵占位，避免非法值泄漏且防止运行时静默回退至默认环境变量
                        sanitized[k] = _INVALID_API_KEY_ENV_SENTINEL
                    continue
                if normalized in _URL_FIELDS and isinstance(v, str):
                    cleaned_url = _strip_url_credentials(v)
                    # 非法或非 http(s) URL 替换为哨兵，防止泄漏凭证且阻止运行时静默回退至公网默认端点
                    sanitized[k] = (
                        cleaned_url if cleaned_url is not None else _INVALID_URL_SENTINEL
                    )
                    continue
            sanitized[k] = _sanitize_profile(v)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_profile(item) for item in value]
    return copy.deepcopy(value)


def _atomic_copy_file(src: Path, dst: Path) -> None:
    """以同目录临时文件 + fsync + os.replace 方式原子复制文件。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.parent / f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with src.open("rb") as in_fh, tmp_path.open("wb") as out_fh:
            shutil.copyfileobj(in_fh, out_fh, length=65536)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.replace(tmp_path, dst)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _resolve_run_paths(project_dir: Path, run_id: str) -> tuple[Path, Path]:
    """校验 ``run_id`` 并返回受控的 ``(run_dir, manifest_path)``。"""
    validated_run_id = validate_identifier(run_id, label="run_id")
    runs_root = Path(project_dir) / "work" / "runs"
    run_dir = ensure_within(runs_root, validated_run_id)
    manifest_path = ensure_within(run_dir, "manifest.json")
    return run_dir, manifest_path


def _load_manifest(project_dir: Path, run_id: str) -> tuple[Path, Path, dict[str, Any]]:
    """读取并校验指定 ``run_id`` 的 ``manifest.json``。"""
    run_dir, manifest_path = _resolve_run_paths(project_dir, run_id)
    if not manifest_path.is_file():
        raise RunLifecycleError(f"未找到执行批次清单: {run_id!r}")
    manifest = read_json(manifest_path)
    if not isinstance(manifest, dict):
        raise RunLifecycleError(f"执行批次清单格式无效: {manifest_path}")
    return run_dir, manifest_path, manifest


def _allocate_run_id(runs_root: Path) -> str:
    """扫描 ``work/runs/`` 分配递增的 ``run_XXXX`` 编号。"""
    max_seq = 0
    if runs_root.is_dir():
        for entry in runs_root.iterdir():
            if not entry.is_dir():
                continue
            match = _RUN_DIR_RE.match(entry.name)
            if match:
                max_seq = max(max_seq, int(match.group(1)))
    return f"run_{max_seq + 1:04d}"


def _load_authorizations(project_dir: Path) -> tuple[Path, dict[str, Any]]:
    """读取 ``work/authorizations.json``，不存在时返回空结构。"""
    auth_path = Path(project_dir) / "work" / "authorizations.json"
    if not auth_path.is_file():
        return auth_path, {"schema_version": SCHEMA_VERSION, "authorizations": []}
    data = read_json(auth_path)
    if not isinstance(data, dict) or not isinstance(data.get("authorizations"), list):
        raise AuthorizationError(f"work/authorizations.json 结构损坏: {auth_path}")
    return auth_path, data


def _find_authorization(
    auth_data: dict[str, Any], authorization_id: str
) -> dict[str, Any] | None:
    """在授权记录列表中查找指定 ``authorization_id``。"""
    for record in auth_data.get("authorizations") or []:
        if isinstance(record, dict) and record.get("authorization_id") == authorization_id:
            return record
    return None


def _allocate_auth_id(auth_data: dict[str, Any]) -> str:
    """分配递增的 ``auth_XXXX`` 编号。"""
    max_seq = 0
    for record in auth_data.get("authorizations") or []:
        if not isinstance(record, dict):
            continue
        raw_id = record.get("authorization_id")
        if isinstance(raw_id, str):
            match = _AUTH_ID_RE.match(raw_id)
            if match:
                max_seq = max(max_seq, int(match.group(1)))
    return f"auth_{max_seq + 1:04d}"


def _extract_profile_model(profile: dict[str, Any] | None) -> str | None:
    """从引擎配置（顶层或 ``options`` 内）提取模型标识，缺失时返回 ``None``。"""
    if not isinstance(profile, dict):
        return None
    options = profile.get("options") if isinstance(profile.get("options"), dict) else {}
    model = profile.get("model") or options.get("model")
    return str(model) if isinstance(model, str) and model else None


def _validate_authorization_scope_and_quota(
    auth_record: dict[str, Any],
    *,
    stage_id: str,
    adapter_id: str,
    unit_ids: list[str],
    cost: int,
    models: list[str | None] | None = None,
) -> None:
    """校验预算授权的阶段、适配器、模型、单元范围与剩余配额。"""
    auth_id = auth_record.get("authorization_id")
    if auth_record.get("stage_id") != stage_id:
        raise AuthorizationError(
            f"授权 {auth_id!r} 阶段不匹配: 期望 {auth_record.get('stage_id')!r}，实际 {stage_id!r}"
        )
    if auth_record.get("adapter") != adapter_id:
        raise AuthorizationError(
            f"授权 {auth_id!r} 适配器不匹配: 期望 {auth_record.get('adapter')!r}，实际 {adapter_id!r}"
        )
    raw_allowed_models = auth_record.get("allowed_models")
    if isinstance(raw_allowed_models, list):
        allowed_models_set = {
            str(m) for m in raw_allowed_models if isinstance(m, str) and m
        }
    else:
        auth_model = auth_record.get("model")
        allowed_models_set = (
            {auth_model} if isinstance(auth_model, str) and auth_model else set()
        )
    if allowed_models_set and models is not None:
        mismatched = [m for m in models if m not in allowed_models_set]
        if mismatched:
            raise AuthorizationError(
                f"授权 {auth_id!r} 模型不匹配: 允许 {sorted(allowed_models_set)!r}，实际 {mismatched!r}"
            )
    allowed_units = set(auth_record.get("allowed_unit_ids") or [])
    outside = [uid for uid in unit_ids if uid not in allowed_units]
    if outside:
        raise AuthorizationError(
            f"授权 {auth_id!r} 未覆盖以下单元: {outside!r}"
        )
    used = int(auth_record.get("used_dispatches", 0))
    limit = int(auth_record.get("max_dispatches", 0))
    if used + cost > limit:
        raise AuthorizationError(
            f"授权 {auth_id!r} 配额不足: 已用 {used}/{limit}，本次需扣减 {cost}"
        )


def _freeze_budget_auth(auth_record: dict[str, Any]) -> dict[str, Any]:
    """构造写入 ``manifest['budget_auth']`` 的不可变授权引用快照。"""
    return {
        "authorization_id": auth_record["authorization_id"],
        "free_exempt": False,
        "max_dispatches": int(auth_record["max_dispatches"]),
        "stage_id": auth_record["stage_id"],
        "allowed_unit_ids": list(auth_record["allowed_unit_ids"]),
        "adapter": auth_record["adapter"],
        "model": auth_record.get("model"),
        "allowed_models": list(auth_record.get("allowed_models") or []),
    }


def _extract_input_paths(inputs: Any, unit_id: str, out: list[str]) -> None:
    """递归收集 ``unit.spec_pro.inputs`` 中的全部路径字符串。"""
    if isinstance(inputs, str):
        out.append(inputs)
    elif isinstance(inputs, list):
        for entry in inputs:
            _extract_input_paths(entry, unit_id, out)
    elif isinstance(inputs, dict):
        for entry in inputs.values():
            _extract_input_paths(entry, unit_id, out)


def _validate_unit_inputs(project_dir: Path, unit: dict[str, Any]) -> None:
    """校验单元引用的全部输入路径位于项目内且文件或目录真实存在。"""
    unit_id = str(unit.get("id", "<unknown>"))
    spec_pro = unit.get("spec_pro") or {}
    if "inputs" not in spec_pro:
        return
    raw_paths: list[str] = []
    _extract_input_paths(spec_pro.get("inputs"), unit_id, raw_paths)
    proj_resolved = Path(project_dir).expanduser().resolve()
    for raw_path in raw_paths:
        resolved = ensure_within(project_dir, raw_path)
        if resolved == proj_resolved or not (resolved.is_file() or resolved.is_dir()):
            raise RunLifecycleError(
                f"单元 {unit_id!r} 引用的输入路径不存在或为项目根目录: {raw_path!r}"
            )


def _check_exclusivity(runs_root: Path, eligible_ids: set[str]) -> None:
    """T19 互斥检查：拦截仍在活跃批次或成功未同步批次中的单元。"""
    if not runs_root.is_dir():
        return

    for manifest_path in sorted(runs_root.glob("*/manifest.json")):
        if not manifest_path.is_file():
            continue
        existing = read_json(manifest_path)
        if not isinstance(existing, dict):
            continue
        run_id = existing.get("run_id") or manifest_path.parent.name
        run_status = existing.get("status")
        for item in existing.get("items") or []:
            if not isinstance(item, dict):
                continue
            uid = item.get("unit_id")
            if uid not in eligible_ids:
                continue
            item_status = item.get("item_status")
            synced = bool(item.get("synced", False))

            if run_status in ACTIVE_RUN_STATUSES:
                raise RunLifecycleError(
                    f"单元 {uid!r} 仍被活跃批次 {run_id!r}（status={run_status!r}）占用，禁止重复编译"
                )
            if run_status in ("succeeded", "partial_succeeded") and (
                (item_status == "succeeded" and not synced)
                or item_status in ACTIVE_RUN_STATUSES
            ):
                raise RunLifecycleError(
                    f"单元 {uid!r} 在批次 {run_id!r} 中存在未同步成功产物或活跃子项"
                    f"（item_status={item_status!r}, synced={synced!r}），请先执行 sync"
                )


def _safe_slug_segment(raw: str, fallback: str) -> str:
    """将标识符清洗为仅包含字母、数字、下划线与短横线的安全文件名片段。"""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", raw)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or fallback


def _default_expected_artifacts(capability: str) -> list[dict[str, str]]:
    """根据能力类型为单元推导默认预期产物清单。"""
    if capability == "text_generation":
        return [
            {
                "id": "primary",
                "role": "primary",
                "filename": "primary.md",
                "media_type": "text/markdown",
            }
        ]
    if capability in ("video_generation", "media_compose"):
        return [
            {
                "id": "primary",
                "role": "primary",
                "filename": "primary.mp4",
                "media_type": "video/mp4",
            }
        ]
    if capability == "audio_generation":
        return [
            {
                "id": "primary",
                "role": "primary",
                "filename": "primary.wav",
                "media_type": "audio/wav",
            }
        ]
    if capability == "3d_previs":
        return [
            {
                "id": "animatic",
                "role": "primary",
                "filename": "animatic.mp4",
                "media_type": "video/mp4",
            },
            {
                "id": "preview_grid",
                "role": "preview",
                "filename": "preview_grid.png",
                "media_type": "image/png",
            },
            {
                "id": "first_frame",
                "role": "first_frame",
                "filename": "first_frame.png",
                "media_type": "image/png",
            },
            {
                "id": "last_frame",
                "role": "last_frame",
                "filename": "last_frame.png",
                "media_type": "image/png",
            },
        ]
    return [
        {
            "id": "primary",
            "role": "primary",
            "filename": "primary.png",
            "media_type": "image/png",
        }
    ]


def _derive_manifest_status(items: list[dict[str, Any]]) -> str:
    """基于全部子项状态推导批次顶层状态（非终态与 unknown 优先，绝不误判为 partial_succeeded）。"""
    statuses = [str(item.get("item_status")) for item in items]
    if not statuses:
        return "failed"
    if any(st == "unknown" for st in statuses):
        return "unknown"
    if any(st == "running" for st in statuses):
        return "running"
    if any(st == "awaiting_host" for st in statuses):
        return "awaiting_host"
    if any(st == "prepared" for st in statuses):
        return "prepared"
    if all(st == "succeeded" for st in statuses):
        return "succeeded"
    if all(st == "failed" for st in statuses):
        return "failed"
    if all(st == "cancelled" for st in statuses):
        return "cancelled"
    return "partial_succeeded"


def _reconcile_contracts_unlocked(
    proj_dir: Path, project: dict[str, Any], bible: dict[str, Any]
) -> None:
    """在已持有项目写锁的前提下修复带外 ``assets_bible.json`` 漂移（避免锁重入）。"""
    actual_hash = compute_audit_hash(bible)
    if (
        bible.get("audit_hash") == project.get("synced_bible_hash")
        and actual_hash == bible.get("audit_hash")
    ):
        return
    bible["audit_hash"] = actual_hash
    mark_stale_unlocked(proj_dir, project, bible)
    project["synced_bible_hash"] = actual_hash
    project["project_revision"] = int(project.get("project_revision", 0)) + 1
    atomic_write_json(proj_dir / "assets_bible.json", bible)
    atomic_write_json(proj_dir / "project.json", project)


def compile_run(
    project_dir: Path,
    stage_id: str | None = None,
    unit_ids: list[str] | None = None,
    *,
    inherit_authorization_id: str | None = None,
    studio_root: Path | None = None,
    extra_domains_dir: Path | None = None,
) -> dict[str, Any]:
    """编译不可变执行批次快照（``work/runs/<run_id>/manifest.json``）。"""
    proj_dir = Path(project_dir)

    # 锁外预检 T24 与双契约自动恢复，避免 ProjectLock 非重入死锁
    if has_pending_intake(proj_dir):
        raise PendingIntakeError("存在待处理的 work/intake.json，禁止编译执行批次")
    load_contracts_with_recovery(proj_dir)

    with ProjectLock(proj_dir):
        if has_pending_intake(proj_dir):
            raise PendingIntakeError("存在待处理的 work/intake.json，禁止编译执行批次")

        project = read_json(proj_dir / "project.json")
        bible = read_json(proj_dir / "assets_bible.json")
        _reconcile_contracts_unlocked(proj_dir, project, bible)

        domain = load_domain(
            project["domain_id"],
            studio_root=studio_root,
            extra_domains_dir=extra_domains_dir,
        )
        active_stage_ids = {s["id"] for s in active_stages(domain)}
        target_stage_id = stage_id or project.get("current_stage_id")
        if target_stage_id not in active_stage_ids:
            raise RunLifecycleError(f"目标阶段不在当前活跃阶段列表中: {target_stage_id!r}")

        wanted_ids = set(unit_ids) if unit_ids is not None else None
        eligible_units = [
            u
            for u in (project.get("units") or [])
            if isinstance(u, dict)
            and u.get("stage_id") == target_stage_id
            and u.get("status") in ELIGIBLE_RUN_UNIT_STATUSES
            and (wanted_ids is None or u.get("id") in wanted_ids)
        ]
        if not eligible_units:
            raise RunLifecycleError(
                f"阶段 {target_stage_id!r} 下没有可编译的执行单元"
            )

        eligible_ids = {u["id"] for u in eligible_units}
        runs_root = proj_dir / "work" / "runs"
        _check_exclusivity(runs_root, eligible_ids)

        engine_profiles = project.get("engine_profiles") or {}
        resolved_adapter_id: str | None = None
        resolved_execution_mode: str | None = None
        resolved_is_paid: bool | None = None
        resolved_adapter: Any = None
        resolved_profile_sanitized: dict[str, Any] = {}
        unit_profiles_sanitized: dict[str, dict[str, Any]] = {}

        for unit in eligible_units:
            _validate_unit_inputs(proj_dir, unit)
            capability = (unit.get("spec_pro") or {}).get("capability")
            if not isinstance(capability, str) or not capability:
                raise RunLifecycleError(
                    f"单元 {unit.get('id')!r} 缺少有效的 spec_pro.capability"
                )
            profile = engine_profiles.get(capability)
            if not isinstance(profile, dict):
                raise RunLifecycleError(
                    f"engine_profiles 缺少能力 {capability!r} 的配置"
                )
            adapter_id = profile.get("adapter")
            adapter = load_adapter(adapter_id, studio_root=studio_root)
            execution_mode = profile.get("execution_mode", adapter.execution_mode)
            # 仅允许将免费适配器升级为付费，严禁 profile.is_paid=false 降级受信任付费适配器
            is_paid = bool(adapter.is_paid) or bool(profile.get("is_paid", False))
            sanitized_profile = _sanitize_profile(profile)
            unit_profiles_sanitized[unit["id"]] = sanitized_profile

            if resolved_adapter_id is None:
                resolved_adapter_id = adapter_id
                resolved_execution_mode = execution_mode
                resolved_is_paid = is_paid
                resolved_adapter = adapter
                resolved_profile_sanitized = sanitized_profile
            elif (
                adapter_id != resolved_adapter_id
                or execution_mode != resolved_execution_mode
                or is_paid != resolved_is_paid
            ):
                raise RunLifecycleError(
                    "单次 compile_run 不支持混合不同的 adapter/execution_mode/is_paid 配置"
                )

        assert resolved_adapter_id is not None
        assert resolved_execution_mode is not None
        assert resolved_is_paid is not None

        budget_auth: dict[str, Any] | None
        if inherit_authorization_id is not None:
            auth_id = validate_identifier(inherit_authorization_id, label="authorization_id")
            _, auth_data = _load_authorizations(proj_dir)
            auth_record = _find_authorization(auth_data, auth_id)
            if auth_record is None:
                raise AuthorizationError(f"未找到可继承的预算授权: {auth_id!r}")
            _validate_authorization_scope_and_quota(
                auth_record,
                stage_id=target_stage_id,
                adapter_id=resolved_adapter_id,
                unit_ids=[u["id"] for u in eligible_units],
                cost=len(eligible_units),
                models=[
                    _extract_profile_model(unit_profiles_sanitized[u["id"]])
                    for u in eligible_units
                ],
            )
            budget_auth = _freeze_budget_auth(auth_record)
        elif not resolved_is_paid:
            budget_auth = {"authorization_id": "free_mock", "free_exempt": True}
        else:
            budget_auth = None

        items: list[dict[str, Any]] = []
        for unit in eligible_units:
            base_revision = int(unit.get("current_revision", 0))
            capability = unit["spec_pro"]["capability"]
            raw_expected = unit.get("expected_artifacts")
            expected_artifacts = (
                copy.deepcopy(raw_expected)
                if isinstance(raw_expected, list) and raw_expected
                else _default_expected_artifacts(capability)
            )
            items.append(
                {
                    "unit_id": unit["id"],
                    "base_revision": base_revision,
                    "target_revision": base_revision + 1,
                    "capability": capability,
                    "dependency_hash": compute_dependency_hash(
                        proj_dir, project, bible, unit
                    ),
                    "input_hash": compute_input_hash(proj_dir, project, bible, unit),
                    "spec_pro": copy.deepcopy(unit.get("spec_pro") or {}),
                    "profile": copy.deepcopy(unit_profiles_sanitized[unit["id"]]),
                    "summary_plain": str(unit.get("summary_plain") or ""),
                    "expected_artifacts": expected_artifacts,
                    "item_status": "prepared",
                    "job_ref": None,
                    "raw_outputs": {},
                    "raw_meta_path": None,
                    "registered_outputs": {},
                    "provider": None,
                    "model": None,
                    "seed": None,
                    "synced": False,
                    "error": None,
                }
            )

        run_id = _allocate_run_id(runs_root)
        run_dir = ensure_within(runs_root, run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        try:
            prepare_summary = resolved_adapter.prepare_batch(
                proj_dir, run_dir, items, resolved_profile_sanitized
            )
            manifest: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "run_id": run_id,
                "stage_id": target_stage_id,
                "adapter": resolved_adapter_id,
                "execution_mode": resolved_execution_mode,
                "is_paid": resolved_is_paid,
                "profile": resolved_profile_sanitized,
                "budget_auth": budget_auth,
                "status": "prepared",
                "project_revision_at_compile": project.get("project_revision"),
                "prepare_summary": prepare_summary,
                "created_at": _utc_now_iso(),
                "items": items,
            }
            atomic_write_json(run_dir / "manifest.json", manifest)
            return manifest
        except BaseException:
            # 准备阶段失败时清理未落盘 manifest 的临时目录，避免污染 run_id 空间
            shutil.rmtree(run_dir, ignore_errors=True)
            raise


def authorize_run(
    project_dir: Path,
    run_id: str,
    *,
    max_dispatches: int,
    note: str = "",
) -> dict[str, Any]:
    """为 ``prepared`` 批次创建并冻结轮次级预算授权记录。"""
    if type(max_dispatches) is not int or max_dispatches <= 0:
        raise AuthorizationError(f"max_dispatches 必须是正整数: {max_dispatches!r}")

    proj_dir = Path(project_dir)
    with ProjectLock(proj_dir):
        _, manifest_path, manifest = _load_manifest(proj_dir, run_id)
        if manifest.get("status") != "prepared":
            raise RunLifecycleError(
                f"仅允许为 prepared 批次授权，当前状态为 {manifest.get('status')!r}"
            )
        existing_auth = manifest.get("budget_auth")
        if (
            isinstance(existing_auth, dict)
            and existing_auth.get("free_exempt") is not True
            and existing_auth.get("authorization_id")
        ):
            raise AuthorizationError(
                f"批次 {run_id!r} 已冻结预算授权 {existing_auth['authorization_id']!r}，禁止重复授权"
            )

        auth_path, auth_data = _load_authorizations(proj_dir)
        auth_id = _allocate_auth_id(auth_data)
        profile = manifest.get("profile") or {}
        manifest_items = manifest.get("items") or []
        raw_item_models = [
            _extract_profile_model(
                item.get("profile") if isinstance(item.get("profile"), dict) else profile
            )
            for item in manifest_items
        ]
        allowed_models = sorted({m for m in raw_item_models if m is not None})
        unique_models = set(raw_item_models)
        model = next(iter(unique_models)) if len(unique_models) == 1 else None

        auth_record: dict[str, Any] = {
            "authorization_id": auth_id,
            "stage_id": manifest["stage_id"],
            "allowed_unit_ids": [item["unit_id"] for item in manifest_items],
            "adapter": manifest["adapter"],
            "model": model,
            "allowed_models": allowed_models,
            "max_dispatches": max_dispatches,
            "used_dispatches": 0,
            "note": note,
            "created_at": _utc_now_iso(),
        }
        auth_data["authorizations"].append(auth_record)
        manifest["budget_auth"] = _freeze_budget_auth(auth_record)

        # 先落盘授权账本再冻结清单引用，防止异常中断产生悬空 authorization_id
        atomic_write_json(auth_path, auth_data)
        atomic_write_json(manifest_path, manifest)
        return copy.deepcopy(auth_record)


def cancel_run(project_dir: Path, run_id: str) -> dict[str, Any]:
    """取消尚未执行的 ``prepared`` 批次并释放单元互斥占用。"""
    proj_dir = Path(project_dir)
    with ProjectLock(proj_dir):
        _, manifest_path, manifest = _load_manifest(proj_dir, run_id)
        if manifest.get("status") != "prepared":
            raise RunLifecycleError(
                f"仅允许取消 prepared 批次，当前状态为 {manifest.get('status')!r}"
            )
        manifest["status"] = "cancelled"
        manifest["cancelled_at"] = _utc_now_iso()
        for item in manifest.get("items") or []:
            item["item_status"] = "cancelled"
        atomic_write_json(manifest_path, manifest)
        return manifest


def execute_run(
    project_dir: Path,
    run_id: str,
    *,
    dry_run: bool = False,
    studio_root: Path | None = None,
) -> dict[str, Any]:
    """执行已编译批次（或以 ``dry_run=True`` 无副作用预览）。"""
    proj_dir = Path(project_dir)

    if dry_run:
        run_dir, _, manifest = _load_manifest(proj_dir, run_id)
        adapter = load_adapter(manifest["adapter"], studio_root=studio_root)
        return adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=True)

    with ProjectLock(proj_dir):
        if has_pending_intake(proj_dir):
            raise PendingIntakeError("存在待处理的 work/intake.json，禁止执行批次")

        run_dir, manifest_path, manifest = _load_manifest(proj_dir, run_id)
        if manifest.get("status") != "prepared":
            raise RunLifecycleError(
                f"仅允许执行 prepared 批次（拒绝重复执行），当前状态为 {manifest.get('status')!r}"
            )

        project_path = proj_dir / "project.json"
        project = read_json(project_path)
        units_by_id = {
            u["id"]: u
            for u in (project.get("units") or [])
            if isinstance(u, dict) and "id" in u
        }
        items = manifest.get("items") or []
        for item in items:
            uid = item["unit_id"]
            if uid not in units_by_id:
                raise RunLifecycleError(f"执行时在 project.json 中未找到单元: {uid!r}")

        # 非 host_native 先加载受信任适配器，避免适配器异常时误扣付费配额
        adapter = None
        if manifest.get("execution_mode") != "host_native":
            adapter = load_adapter(manifest["adapter"], studio_root=studio_root)

        # 付费批次必须验证授权范围与剩余配额，并立即扣减（unknown 状态永不退还）
        if manifest.get("is_paid"):
            budget_auth = manifest.get("budget_auth")
            if (
                not isinstance(budget_auth, dict)
                or budget_auth.get("free_exempt") is True
                or not isinstance(budget_auth.get("authorization_id"), str)
                or not budget_auth["authorization_id"]
            ):
                raise AuthorizationError(f"付费批次 {run_id!r} 缺少有效预算授权")

            auth_id = budget_auth["authorization_id"]
            auth_path, auth_data = _load_authorizations(proj_dir)
            auth_record = _find_authorization(auth_data, auth_id)
            if auth_record is None:
                raise AuthorizationError(f"未找到预算授权记录: {auth_id!r}")

            _validate_authorization_scope_and_quota(
                auth_record,
                stage_id=manifest["stage_id"],
                adapter_id=manifest["adapter"],
                unit_ids=[item["unit_id"] for item in items],
                cost=len(items),
                models=[
                    _extract_profile_model(
                        item.get("profile")
                        if isinstance(item.get("profile"), dict)
                        else manifest.get("profile")
                    )
                    for item in items
                ],
            )
            auth_record["used_dispatches"] = int(auth_record.get("used_dispatches", 0)) + len(items)
            atomic_write_json(auth_path, auth_data)

        for item in items:
            unit = units_by_id[item["unit_id"]]
            lineage = unit.setdefault("lineage", {})
            lineage["dispatch_count"] = int(lineage.get("dispatch_count", 0)) + 1
        project["project_revision"] = int(project.get("project_revision", 0)) + 1

        now_iso = _utc_now_iso()
        if manifest.get("execution_mode") == "host_native":
            manifest["status"] = "awaiting_host"
            manifest["started_at"] = now_iso
            for item in items:
                item["item_status"] = "awaiting_host"
            atomic_write_json(manifest_path, manifest)
            atomic_write_json(project_path, project)
            return manifest

        assert adapter is not None
        manifest["status"] = "running"
        manifest["started_at"] = now_iso
        for item in items:
            item["item_status"] = "running"
        # 执行前先落盘 running 状态，防止中途崩溃引发双倍派发
        atomic_write_json(manifest_path, manifest)
        atomic_write_json(project_path, project)

        try:
            result = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=False)
        except Exception as exc:
            manifest["status"] = "unknown"
            manifest["error"] = str(exc)
            for item in items:
                if item.get("item_status") == "running":
                    item["item_status"] = "unknown"
                    item["error"] = str(exc)
            atomic_write_json(manifest_path, manifest)
            raise RunLifecycleError(f"批次 {run_id!r} 执行中断，已标记为 unknown: {exc}") from exc

        result_items = result.get("items") or {}
        for item in items:
            uid = item["unit_id"]
            item_res = result_items.get(uid)
            if not isinstance(item_res, dict):
                item["item_status"] = "failed"
                item["error"] = "adapter_missing_item_result"
                continue
            item["item_status"] = item_res.get("item_status", "failed")
            item["raw_outputs"] = copy.deepcopy(item_res.get("raw_outputs") or {})
            item["raw_meta_path"] = item_res.get("raw_meta_path")
            item["provider"] = item_res.get("provider")
            item["model"] = item_res.get("model")
            item["seed"] = item_res.get("seed")
            if item_res.get("full_prompt") is not None:
                item["full_prompt"] = item_res.get("full_prompt")
            item["error"] = item_res.get("error")

        manifest["status"] = _derive_manifest_status(items)
        manifest["finished_at"] = _utc_now_iso()
        atomic_write_json(manifest_path, manifest)
        return manifest


def register_output(
    project_dir: Path,
    run_id: str,
    unit_id: str,
    artifact_id: str,
    file_path: Path,
    *,
    seed: int | None = None,
    model: str | None = None,
    provider: str = "host",
) -> dict[str, Any]:
    """登记 ``host_native`` 批次外部生成产物，支持幂等重传并拒绝哈希冲突覆盖。"""
    proj_dir = Path(project_dir)
    src_path = Path(file_path)
    if not src_path.is_file():
        raise RunLifecycleError(f"待登记产物文件不存在: {src_path}")
    if src_path.stat().st_size == 0:
        raise RunLifecycleError(f"待登记产物文件为空（0 字节），拒绝登记: {src_path}")

    with ProjectLock(proj_dir):
        run_dir, manifest_path, manifest = _load_manifest(proj_dir, run_id)
        if manifest.get("execution_mode") != "host_native":
            raise RunLifecycleError(
                f"register_output 仅适用于 host_native 批次，当前为 {manifest.get('execution_mode')!r}"
            )
        if manifest.get("status") != "awaiting_host":
            raise RunLifecycleError(
                f"register_output 仅适用于 awaiting_host 状态，当前为 {manifest.get('status')!r}"
            )

        item = next(
            (i for i in (manifest.get("items") or []) if i.get("unit_id") == unit_id),
            None,
        )
        if item is None:
            raise RunLifecycleError(f"批次 {run_id!r} 中未找到单元: {unit_id!r}")

        expected_artifacts = item.get("expected_artifacts") or []
        artifact_spec = next(
            (a for a in expected_artifacts if a.get("id") == artifact_id),
            None,
        )
        if artifact_spec is None:
            raise RunLifecycleError(
                f"单元 {unit_id!r} 未声明预期产物: {artifact_id!r}"
            )

        src_sha = compute_file_sha256(src_path)
        registered_outputs = item.setdefault("registered_outputs", {})
        if artifact_id in registered_outputs:
            existing_sha = registered_outputs[artifact_id].get("sha256")
            if existing_sha == src_sha:
                return manifest
            raise RunLifecycleError(
                f"单元 {unit_id!r} 的产物 {artifact_id!r} 已被不同内容登记（冲突拒绝覆盖）"
            )

        raw_root = ensure_within(run_dir, "raw")
        unit_raw_dir = ensure_within(raw_root, unit_id)
        expected_filename = str(artifact_spec["filename"])
        dest_path = ensure_within(unit_raw_dir, expected_filename)
        _atomic_copy_file(src_path, dest_path)

        rel_path = dest_path.relative_to(run_dir.resolve()).as_posix()
        registered_outputs[artifact_id] = {
            "artifact_id": artifact_id,
            "path": rel_path,
            "sha256": src_sha,
            "size_bytes": dest_path.stat().st_size,
            "seed": seed,
            "model": model,
            "provider": provider,
            "registered_at": _utc_now_iso(),
        }
        item.setdefault("raw_outputs", {})[artifact_id] = rel_path
        item["provider"] = provider
        if model is not None:
            item["model"] = model
        if seed is not None:
            item["seed"] = seed

        expected_ids = {str(a["id"]) for a in expected_artifacts}
        if expected_ids.issubset(registered_outputs.keys()):
            item["item_status"] = "succeeded"

        all_items = manifest.get("items") or []
        if all(i.get("item_status") in TERMINAL_ITEM_STATUSES for i in all_items):
            manifest["status"] = _derive_manifest_status(all_items)
            manifest["finished_at"] = _utc_now_iso()

        atomic_write_json(manifest_path, manifest)
        return manifest


def mark_run_unknown(
    project_dir: Path,
    run_id: str,
    unit_id: str | None = None,
    *,
    error: str = "interrupted",
) -> dict[str, Any]:
    """将中断或状态不明的批次/子项标记为 ``unknown``（不退还配额，禁止盲目重跑）。"""
    proj_dir = Path(project_dir)
    with ProjectLock(proj_dir):
        _, manifest_path, manifest = _load_manifest(proj_dir, run_id)
        if manifest.get("status") not in ("running", "awaiting_host", "unknown"):
            raise RunLifecycleError(
                f"仅允许将 running/awaiting_host 批次标记为 unknown，当前为 {manifest.get('status')!r}"
            )

        items = manifest.get("items") or []
        if unit_id is not None:
            target = next((i for i in items if i.get("unit_id") == unit_id), None)
            if target is None:
                raise RunLifecycleError(f"批次 {run_id!r} 中未找到单元: {unit_id!r}")
            if target.get("item_status") not in ("awaiting_host", "running", "unknown"):
                raise RunLifecycleError(
                    f"仅允许将 awaiting_host/running 子项标记为 unknown，当前为 {target.get('item_status')!r}"
                )
            target["item_status"] = "unknown"
            target["error"] = error
        else:
            for item in items:
                if item.get("item_status") in ("awaiting_host", "running"):
                    item["item_status"] = "unknown"
                    item["error"] = error

        manifest["status"] = "unknown"
        manifest["error"] = error
        atomic_write_json(manifest_path, manifest)
        return manifest


def _load_optional_raw_meta(
    run_dir: Path, raw_root: Path, raw_meta_rel: Any
) -> tuple[Path | None, dict[str, Any]]:
    """若 ``raw.meta.json`` 存在且位于 ``raw/`` 目录内，返回其路径与字典内容。"""
    if not isinstance(raw_meta_rel, str) or not raw_meta_rel:
        return None, {}
    meta_path = ensure_within(run_dir, raw_meta_rel)
    if not meta_path.is_relative_to(raw_root.resolve()) or not meta_path.is_file():
        return None, {}
    try:
        data = read_json(meta_path)
    except (OSError, json.JSONDecodeError):
        return meta_path, {}
    return meta_path, data if isinstance(data, dict) else {}


def sync_run(
    project_dir: Path,
    run_id: str,
    *,
    studio_root: Path | None = None,
    extra_domains_dir: Path | None = None,
) -> dict[str, Any]:
    """将成功产物幂等同步至正式版本目录，执行过期归档、在途漂移标脏与无 Critic 自动推进。"""
    proj_dir = Path(project_dir)
    build_standard_meta = _load_build_standard_meta(studio_root=studio_root)

    with ProjectLock(proj_dir):
        run_dir, manifest_path, manifest = _load_manifest(proj_dir, run_id)
        project_path = proj_dir / "project.json"
        project = read_json(project_path)
        bible = read_json(proj_dir / "assets_bible.json")
        domain = load_domain(
            project["domain_id"],
            studio_root=studio_root,
            extra_domains_dir=extra_domains_dir,
        )

        units_by_id = {
            u["id"]: u
            for u in (project.get("units") or [])
            if isinstance(u, dict) and "id" in u
        }
        stage_defs_by_id = {s["id"]: s for s in active_stages(domain)}
        raw_root = ensure_within(run_dir, "raw")
        proj_resolved = proj_dir.resolve()

        published: list[str] = []
        already_synced: list[str] = []
        archived_outdated: list[str] = []
        staled_inflight: list[str] = []
        skipped: list[str] = []

        project_changed = False
        manifest_changed = False

        for item in manifest.get("items") or []:
            uid = str(item["unit_id"])

            # 1. T10 幂等优先：已同步条目直接跳过，绝不重复升版或误判版本冲突
            if item.get("synced") is True:
                already_synced.append(uid)
                continue

            # 2. T09 失败/未知条目不采纳也不覆盖旧版
            if item.get("item_status") != "succeeded":
                skipped.append(uid)
                continue

            unit = units_by_id.get(uid)
            if unit is None:
                raise RunLifecycleError(f"同步时在 project.json 中未找到单元: {uid!r}")

            # 3. 校验全部预期原始产物位于 raw/ 且非空
            expected_artifacts = item.get("expected_artifacts") or []
            raw_outputs = item.get("raw_outputs") or {}
            verified_raw: list[tuple[dict[str, Any], Path]] = []
            for art_spec in expected_artifacts:
                art_id = str(art_spec["id"])
                raw_rel = raw_outputs.get(art_id)
                if not isinstance(raw_rel, str) or not raw_rel:
                    raise RunLifecycleError(
                        f"单元 {uid!r} 缺少预期原始产物记录: {art_id!r}"
                    )
                raw_file = ensure_within(run_dir, raw_rel)
                if not raw_file.is_relative_to(raw_root.resolve()):
                    raise SecurityError(
                        f"原始产物越出 raw/ 目录: {raw_rel!r}"
                    )
                if not raw_file.is_file() or raw_file.stat().st_size == 0:
                    raise RunLifecycleError(
                        f"单元 {uid!r} 的原始产物缺失或为空: {raw_rel!r}"
                    )
                verified_raw.append((art_spec, raw_file))

            raw_meta_src, raw_meta = _load_optional_raw_meta(
                run_dir, raw_root, item.get("raw_meta_path")
            )

            # 4. T20 版本冲突保护：迟到过期批次仅归档，绝不覆盖更新版本
            if int(item["base_revision"]) != int(unit.get("current_revision", 0)):
                archive_dir = ensure_within(
                    proj_dir, Path("outputs") / uid / f"archived_{run_id}"
                )
                for art_spec, raw_file in verified_raw:
                    dst = ensure_within(archive_dir, str(art_spec["filename"]))
                    _atomic_copy_file(raw_file, dst)
                if raw_meta_src is not None:
                    _atomic_copy_file(
                        raw_meta_src, ensure_within(archive_dir, "raw.meta.json")
                    )
                item["synced"] = True
                archived_outdated.append(uid)
                manifest_changed = True
                continue

            # 5. 正式发布新版本产物与标准化 meta.json
            target_rev = int(item["target_revision"])
            ver_dir = ensure_within(
                proj_dir, Path("outputs") / uid / f"v{target_rev:03d}"
            )
            ver_dir.mkdir(parents=True, exist_ok=True)

            published_artifacts: list[dict[str, Any]] = []
            for art_spec, raw_file in verified_raw:
                dst = ensure_within(ver_dir, str(art_spec["filename"]))
                _atomic_copy_file(raw_file, dst)
                published_artifacts.append(
                    {
                        "id": str(art_spec["id"]),
                        "role": str(art_spec.get("role", "primary")),
                        "path": dst.relative_to(proj_resolved).as_posix(),
                        "media_type": str(art_spec.get("media_type", "")),
                        "sha256": compute_file_sha256(dst),
                        "size_bytes": dst.stat().st_size,
                    }
                )

            if raw_meta_src is not None:
                _atomic_copy_file(
                    raw_meta_src, ensure_within(ver_dir, "raw.meta.json")
                )

            spec_pro = item.get("spec_pro") or {}
            raw_inputs = spec_pro.get("inputs")
            meta_inputs: dict[str, Any]
            if isinstance(raw_inputs, dict):
                meta_inputs = raw_inputs
            elif raw_inputs is not None:
                meta_inputs = {"items": raw_inputs}
            else:
                meta_inputs = {}

            item_profile = (
                item.get("profile")
                if isinstance(item.get("profile"), dict)
                else (manifest.get("profile") or {})
            )
            profile_options = item_profile.get("options")
            resolved_cfg = (
                raw_meta.get("resolved")
                if isinstance(raw_meta.get("resolved"), dict)
                else (profile_options if isinstance(profile_options, dict) else {})
            )
            raw_full_prompt = raw_meta.get("full_prompt")
            item_full_prompt = item.get("full_prompt")
            resolved_full_prompt = (
                raw_full_prompt
                if isinstance(raw_full_prompt, str) and raw_full_prompt
                else (
                    item_full_prompt
                    if isinstance(item_full_prompt, str) and item_full_prompt
                    else spec_pro.get("full_prompt", spec_pro.get("prompt"))
                )
            )
            meta_payload = build_standard_meta(
                unit_id=uid,
                run_id=run_id,
                revision=target_rev,
                adapter=manifest["adapter"],
                provider=str(item.get("provider") or "unknown"),
                model=item.get("model"),
                seed=item.get("seed"),
                prompt=spec_pro.get("prompt"),
                full_prompt=resolved_full_prompt,
                requested=spec_pro.get("params") if isinstance(spec_pro.get("params"), dict) else {},
                resolved=resolved_cfg,
                inputs=meta_inputs,
                artifacts=published_artifacts,
                generated_at=raw_meta.get("generated_at"),
                synced_at=_utc_now_iso(),
            )
            atomic_write_json(ver_dir / "meta.json", meta_payload)

            lineage = unit.setdefault("lineage", {})
            unit["artifacts"] = published_artifacts
            unit["current_revision"] = target_rev
            lineage["last_run_id"] = run_id
            lineage["dependency_hash_used"] = item["dependency_hash"]
            lineage["input_hash_used"] = item["input_hash"]
            lineage["exempted_dependency_hash"] = None
            lineage["pre_stale_status"] = None
            lineage["published_count"] = int(lineage.get("published_count", 0)) + 1
            lineage["resolved_adapter"] = meta_payload["adapter"]
            lineage["resolved_provider"] = meta_payload["provider"]
            lineage["resolved_model"] = meta_payload["model"]
            lineage["resolved_seed"] = meta_payload["seed"]
            unit["status"] = "generated"
            item["synced"] = True

            # assemble 阶段主产物同步发布至 deliverables/，并按 id 幂等更新 project["deliverables"]
            stage_def = stage_defs_by_id.get(unit.get("stage_id"))
            if isinstance(stage_def, dict) and stage_def.get("kind") == "assemble" and published_artifacts:
                primary_art = next(
                    (a for a in published_artifacts if a.get("role") == "primary"),
                    published_artifacts[0],
                )
                raw_deliv_id = unit.get("deliverable_id")
                deliverable_id = (
                    raw_deliv_id.strip()
                    if isinstance(raw_deliv_id, str) and raw_deliv_id.strip()
                    else uid
                )
                safe_proj = _safe_slug_segment(
                    str(project.get("project_name") or "project"), "project"
                )
                safe_deliv = _safe_slug_segment(deliverable_id, "deliverable")
                ext = Path(primary_art["path"]).suffix or ".bin"
                deliv_filename = f"{safe_proj}_{safe_deliv}_v{target_rev:03d}{ext}"
                deliv_dir = ensure_within(proj_dir, "deliverables")
                dst_deliv = ensure_within(deliv_dir, deliv_filename)
                _atomic_copy_file(proj_dir / primary_art["path"], dst_deliv)

                deliverable_entry = {
                    "id": deliverable_id,
                    "unit_id": uid,
                    "title_plain": str(unit.get("summary_plain") or deliverable_id),
                    "path": dst_deliv.relative_to(proj_resolved).as_posix(),
                    "media_type": primary_art["media_type"],
                    "revision": target_rev,
                    "sha256": primary_art["sha256"],
                }
                deliverables = project.setdefault("deliverables", [])
                replaced = False
                for idx, existing in enumerate(deliverables):
                    if isinstance(existing, dict) and existing.get("id") == deliverable_id:
                        deliverables[idx] = deliverable_entry
                        replaced = True
                        break
                if not replaced:
                    deliverables.append(deliverable_entry)

            published.append(uid)
            project_changed = True
            manifest_changed = True

            # 6. T07/T21 在途上游漂移检测：保留真实历史 dependency_hash_used，立即标脏
            cur_dep = compute_dependency_hash(proj_dir, project, bible, unit)
            if cur_dep != item["dependency_hash"]:
                transition_unit(unit, "stale", reason="inflight_drift")
                staled_inflight.append(uid)
            else:
                # 7. 无 Critic 阶段自动推进 generated -> awaiting_human
                critic_cfg = stage_def.get("critic") if isinstance(stage_def, dict) else None
                critic_enabled = (
                    bool(critic_cfg.get("enabled"))
                    if isinstance(critic_cfg, dict)
                    else False
                )
                if not critic_enabled:
                    transition_unit(unit, "awaiting_human", reason="critic_disabled")

        if project_changed:
            reconcile_stages(project, domain, project_dir=proj_dir, bible=bible)
            project["project_revision"] = int(project.get("project_revision", 0)) + 1
            # 先写 project.json 再写 manifest.json，避免中断导致已发布版本丢失
            atomic_write_json(project_path, project)

        if manifest_changed:
            atomic_write_json(manifest_path, manifest)

        return {
            "run_id": run_id,
            "published": published,
            "already_synced": already_synced,
            "archived_outdated": archived_outdated,
            "staled_inflight": staled_inflight,
            "skipped": skipped,
        }
