"""三段式执行适配器抽象基类与 §5.3 标准化元数据构造工具。

本模块仅依赖 Python 3.11+ 标准库，为所有可插拔执行后端（``direct_model``、
``colab_media``、``colab_blender``、``local_ffmpeg`` 等）提供统一协议与元数据契约规范。
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import shutil
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

_ALLOWED_GPUS: frozenset[str] = frozenset({"l4", "a100"})
_DEFAULT_GPU = "l4"
_SESSION_SANITIZE_RE = re.compile(r"[^a-z0-9]+")


class AdapterError(Exception):
    """执行适配器编译、调度或产物校验失败异常。"""


class BaseAdapter(ABC):
    """可插拔执行引擎适配器抽象基类。"""

    adapter_id: str = ""
    execution_mode: str = ""
    is_paid: bool = False

    @abstractmethod
    def prepare_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        items: list[dict[str, Any]],
        profile: dict[str, Any],
    ) -> dict[str, Any]:
        """将抽象执行单元编译为后端原生任务文件并写入 ``run_dir``。

        返回摘要字典，至少包含：
        - ``native_files``: 相对于 ``run_dir`` 的已写入原生任务文件列表
        - ``estimated_dispatches``: 预估外部/本地调度次数
        """

    @abstractmethod
    def execute_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        manifest: dict[str, Any],
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """执行 ``manifest`` 中的批次任务（或执行 ``dry_run`` 演练）。

        返回结构：
        ``{"status": "succeeded" | "partial_succeeded" | "failed" | "dry_run", "items": {...}}``
        其中每个 ``unit_id`` 对应：
        ``{"item_status": "succeeded" | "failed", "provider": str, "model": str | None,
        "seed": int | None, "raw_outputs": {artifact_id: relative_path_under_run_dir},
        "raw_meta_path": str | None, "error": str | None}``
        """


def build_standard_meta(
    *,
    unit_id: str,
    run_id: str,
    revision: int,
    adapter: str,
    provider: str,
    model: str | None,
    seed: int | None,
    prompt: str | None,
    full_prompt: str | None,
    requested: dict[str, Any],
    resolved: dict[str, Any],
    inputs: dict[str, Any],
    artifacts: list[dict[str, Any]],
    generated_at: str | None,
    synced_at: str,
) -> dict[str, Any]:
    """按架构规范 §5.3 构造不可变标准化 ``meta.json`` 字典。

    显式保留可空字段（``model``、``seed``、``prompt``、``full_prompt``、``generated_at``），
    绝不伪造缺失的后端推理元数据。
    """
    if not isinstance(requested, dict):
        raise AdapterError("requested 必须是字典对象")
    if not isinstance(resolved, dict):
        raise AdapterError("resolved 必须是字典对象")
    if not isinstance(inputs, dict):
        raise AdapterError("inputs 必须是字典对象")
    if not isinstance(artifacts, list) or not all(isinstance(a, dict) for a in artifacts):
        raise AdapterError("artifacts 必须是由字典组成的列表")

    return {
        "id": unit_id,
        "run_id": run_id,
        "revision": revision,
        "adapter": adapter,
        "provider": provider,
        "model": model,
        "seed": seed,
        "prompt": prompt,
        "full_prompt": full_prompt,
        "requested": copy.deepcopy(requested),
        "resolved": copy.deepcopy(resolved),
        "inputs": copy.deepcopy(inputs),
        "artifacts": copy.deepcopy(artifacts),
        "generated_at": generated_at,
        "synced_at": synced_at,
    }


def ensure_within(root: Path, target: str | Path) -> Path:
    """校验目标路径解析后严格位于 ``root`` 目录之内，防止路径穿越与空字节注入。"""
    if not isinstance(target, (str, Path)):
        raise AdapterError(f"非法路径类型: {type(target).__name__}")
    raw_target = str(target)
    if not raw_target.strip() or "\x00" in raw_target:
        raise AdapterError(f"非法或空路径: {raw_target!r}")
    root_resolved = Path(root).expanduser().resolve()
    target_path = Path(raw_target.strip()) if isinstance(target, str) else target
    target_resolved = (
        target_path.resolve()
        if target_path.is_absolute()
        else (root_resolved / target_path).resolve()
    )
    if not target_resolved.is_relative_to(root_resolved):
        raise AdapterError(f"路径越界拒绝访问: {raw_target!r}")
    return target_resolved


def safe_child_path(base_dir: Path, relative_name: str, label: str) -> Path:
    """校验相对文件名不越出目标目录且不指向目录本身。"""
    if not isinstance(relative_name, str) or not relative_name.strip() or "\x00" in relative_name:
        raise AdapterError(f"非法的{label}: {relative_name!r}")
    base_resolved = Path(base_dir).expanduser().resolve()
    candidate = ensure_within(base_resolved, relative_name)
    if candidate == base_resolved:
        raise AdapterError(f"{label}不能指向目录本身: {relative_name!r}")
    return candidate


def safe_unit_dir(raw_root: Path, unit_id: str) -> Path:
    """校验 ``unit_id`` 为单个安全目录名并返回 ``raw/<unit_id>`` 路径。"""
    if (
        not isinstance(unit_id, str)
        or not unit_id
        or unit_id in (".", "..")
        or "/" in unit_id
        or "\\" in unit_id
        or "\x00" in unit_id
    ):
        raise AdapterError(f"非法的 unit_id: {unit_id!r}")
    return safe_child_path(raw_root, unit_id, label="unit_id")


def write_json_lf(path: Path, data: Any) -> None:
    """以 UTF-8 编码和 LF 换行符原子写入 JSON 文件（同目录临时文件 + fsync + os.replace）。"""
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


def atomic_copy_file(src: Path, dst: Path) -> None:
    """以同目录临时文件 + fsync + os.replace 方式原子复制文件。"""
    src_path = Path(src)
    dst_path = Path(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.parent / f".{dst_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with src_path.open("rb") as in_fh, tmp_path.open("wb") as out_fh:
            shutil.copyfileobj(in_fh, out_fh, length=65536)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.replace(tmp_path, dst_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def get_options(profile: dict[str, Any] | None) -> dict[str, Any]:
    """安全提取 ``profile['options']`` 字典。"""
    if not isinstance(profile, dict):
        return {}
    options = profile.get("options")
    return options if isinstance(options, dict) else {}


def resolve_studio_root(explicit_root: Path | None = None) -> Path:
    """解析受信任 ``STUDIO_ROOT`` 根目录并验证领域包锚点存在。"""
    if explicit_root is not None:
        candidate = Path(explicit_root).expanduser().resolve()
    else:
        env_home = os.environ.get("STUDIO_HOME", "").strip()
        if env_home:
            candidate = Path(env_home).expanduser().resolve()
        else:
            candidate = Path(__file__).resolve().parents[1]
    if not (candidate / "domains" / "film-commercial" / "domain.json").is_file():
        raise AdapterError(
            f"无效的 STUDIO_ROOT（缺少 domains/film-commercial/domain.json）: {candidate}"
        )
    return candidate


def reject_high_mem(*containers: dict[str, Any] | None) -> None:
    """严禁任何 ``high_mem`` / ``high-mem`` 配置进入 Colab GPU 调度（兼容单 profile 与多容器校验）。"""
    for container in containers:
        if not isinstance(container, dict):
            continue
        for target in (container, get_options(container)):
            for key in ("high_mem", "high-mem"):
                if target.get(key):
                    raise AdapterError(f"严禁启用 {key} 模式（禁止使用 --high-mem）")


def validate_gpu_value(raw_gpu: Any, default_gpu: str = _DEFAULT_GPU) -> str:
    """校验 GPU 型号仅允许 ``l4`` 或 ``a100``，禁止 T4 与 high-mem 变体。"""
    if raw_gpu is None:
        return default_gpu
    if not isinstance(raw_gpu, str):
        raise AdapterError(f"非法的 GPU 配置类型: {raw_gpu!r}")
    normalized = raw_gpu.strip().lower()
    if "high-mem" in normalized or "high_mem" in normalized:
        raise AdapterError(f"严禁使用 high-mem GPU 配置: {raw_gpu!r}")
    if normalized not in _ALLOWED_GPUS:
        raise AdapterError(
            f"不支持的 GPU 型号 {raw_gpu!r}（仅允许 'l4' 或 'a100'，严禁回退 T4）"
        )
    return normalized


def sanitize_session_name(run_id: str, suffix: str) -> str:
    """生成仅包含小写字母、数字与短横线的 Colab 会话名。"""
    raw = f"studio-{run_id}-{suffix}".lower()
    cleaned = _SESSION_SANITIZE_RE.sub("-", raw).strip("-")
    return cleaned or "studio-colab"


def build_item_result(
    *,
    item_status: str,
    provider: str,
    model: str | None = None,
    seed: int | None = None,
    raw_outputs: dict[str, str] | None = None,
    raw_meta_path: str | None = None,
    error: str | None = None,
    full_prompt: str | None = None,
    include_full_prompt: bool = False,
) -> dict[str, Any]:
    """构造符合 ``BaseAdapter.execute_batch`` 契约的单单元结果字典。"""
    result: dict[str, Any] = {
        "item_status": item_status,
        "provider": provider,
        "model": model,
        "seed": seed,
    }
    if include_full_prompt:
        result["full_prompt"] = full_prompt
    result["raw_outputs"] = raw_outputs if raw_outputs is not None else {}
    result["raw_meta_path"] = raw_meta_path
    result["error"] = error
    return result


def is_finite_number(value: Any) -> bool:
    """判断值是否为非布尔有限数值（``int`` 或 ``float``）。"""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )
