"""Colab GPU 执行适配器（``colab_media``）与冻结引擎初始化工具。

本模块仅依赖 Python 3.11+ 标准库，严格遵循架构规范 §5.4：
- 受信任脚本注册表（``TRUSTED_COLAB_SCRIPTS``）：严禁将 ``options.script_id`` 或
  ``options.script`` 解释为任意本地文件系统路径；
- 冻结引擎自举与双 SHA-256 指纹校验（``bootstrap_colab_engines`` / ``verify_frozen_engine``）：
  强制校验 ``work/engines/<script>`` 与 ``work/engines/requirements.txt`` 的真实哈希，
  拒绝残留 ``REPLACE_WITH_YOUR_`` 占位符，杜绝未配置或被篡改脚本消耗付费 CU；
- T12 混合能力串行分批：在同一 ``colab_media`` run 中按 ``script_id`` 拆分为有序串行任务批，
  所有任务显式写入 ``overwrite: true``，``single_image_edit`` 严格拒绝双参考图字段，
  调用 ``run_colab.py`` 时全部路径参数均为绝对路径，严禁 ``--high-mem`` 或回退 T4；
- 原始 ``.meta.json`` 保留与字段归一化（``model_id -> model``、``gpu_profile -> provider``、
  保留 ``seed`` 与 ``full_prompt``）。
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from .base import AdapterError, BaseAdapter

# 受信任 Colab 渲染脚本注册表：仅允许按逻辑 ID 映射到固定模板文件名
TRUSTED_COLAB_SCRIPTS: dict[str, dict[str, str]] = {
    "render_images": {
        "template": "render_images.py",
        "mode": "images",
        "tasks_key": "images",
    },
    "render_image_edit": {
        "template": "render_image_edit.py",
        "mode": "images",
        "tasks_key": "images",
    },
    "render_videos": {
        "template": "render_videos.py",
        "mode": "videos",
        "tasks_key": "videos",
    },
}

# 能力到默认受信任脚本 ID 的映射
CAPABILITY_DEFAULT_SCRIPT_ID: dict[str, str] = {
    "image_generation": "render_images",
    "single_image_edit": "render_image_edit",
    "person_swap_edit": "render_image_edit",
    "video_generation": "render_videos",
}

_ALLOWED_GPUS: frozenset[str] = frozenset({"l4", "a100"})
_DEFAULT_GPU = "l4"
_DEFAULT_BOOTSTRAP_CAPABILITIES: tuple[str, ...] = (
    "image_generation",
    "single_image_edit",
)
_PLACEHOLDER_MARKER = "REPLACE_WITH_YOUR_"
_MODEL_ID_RE = re.compile(r'^(MODEL_ID\s*=\s*)(["\'])(?:\\.|(?!\2).)*\2', re.MULTILINE)
_SESSION_SANITIZE_RE = re.compile(r"[^a-z0-9-]+")
_SINGLE_ASSET_KEYS: tuple[str, ...] = (
    "image",
    "ref_image",
    "start_frame",
    "end_frame",
    "video",
    "ref_video",
    "audio",
    "depth_image",
)
_LIST_ASSET_KEYS: tuple[str, ...] = ("ref_images", "ref_videos")
_DEFAULT_IMAGE_ARTIFACT: dict[str, str] = {
    "id": "primary",
    "role": "primary",
    "filename": "primary.png",
    "media_type": "image/png",
}
_DEFAULT_VIDEO_ARTIFACT: dict[str, str] = {
    "id": "primary",
    "role": "primary",
    "filename": "primary.mp4",
    "media_type": "video/mp4",
}


def _ensure_within(root: Path, target: str | Path) -> Path:
    """校验目标路径解析后严格位于 ``root`` 目录之内，防止路径穿越。"""
    if not isinstance(target, (str, Path)):
        raise AdapterError(f"非法路径类型: {type(target).__name__}")
    raw_target = str(target)
    if "\x00" in raw_target:
        raise AdapterError("路径包含非法空字节")
    root_resolved = Path(root).expanduser().resolve()
    target_path = Path(target)
    target_resolved = (
        target_path.resolve()
        if target_path.is_absolute()
        else (root_resolved / target_path).resolve()
    )
    if not target_resolved.is_relative_to(root_resolved):
        raise AdapterError(f"路径越界拒绝访问: {raw_target!r}")
    return target_resolved


def _compute_file_sha256(path: Path) -> str:
    """分块计算文件真实 SHA-256 指纹（带 ``sha256:`` 前缀，与 ``contract.py`` 一致）。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _write_json_lf(path: Path, data: Any) -> None:
    """以 UTF-8 编码和 LF 换行符原子写入 JSON 文件。"""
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


def _safe_unit_dir(raw_root: Path, unit_id: str) -> Path:
    """校验 ``unit_id`` 为单个安全目录名并返回 ``raw/<unit_id>``。"""
    if (
        not unit_id
        or unit_id in (".", "..")
        or "/" in unit_id
        or "\\" in unit_id
        or "\x00" in unit_id
    ):
        raise AdapterError(f"非法的 unit_id: {unit_id!r}")
    return _ensure_within(raw_root, unit_id)


def _safe_child_path(base_dir: Path, relative_name: str, label: str) -> Path:
    """校验相对文件名不越出目标目录且不指向目录本身。"""
    if not relative_name or "\x00" in relative_name:
        raise AdapterError(f"非法的{label}: {relative_name!r}")
    base_resolved = base_dir.resolve()
    candidate = _ensure_within(base_resolved, relative_name)
    if candidate == base_resolved:
        raise AdapterError(f"{label}不能指向目录本身: {relative_name!r}")
    return candidate


def _resolve_studio_root(explicit_root: Path | None = None) -> Path:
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


def _load_studio_paths_module(studio_root: Path | None = None) -> tuple[Any, Path]:
    """从受信任 ``STUDIO_ROOT`` 加载 ``studio_paths`` 以复用项目写锁与原子 JSON 写入。"""
    root = _resolve_studio_root(studio_root)
    sp_path = _ensure_within(
        root, Path("skills") / "studio-orchestrator" / "scripts" / "studio_paths.py"
    )
    existing = sys.modules.get("studio_paths")
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file and Path(existing_file).resolve() == sp_path.resolve():
            return existing, root

    spec = importlib.util.spec_from_file_location("_studio_paths_colab_bootstrap", sp_path)
    if spec is None or spec.loader is None:
        raise AdapterError(f"无法加载 studio_paths 模块: {sp_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, root


def _get_options(profile: dict[str, Any] | None) -> dict[str, Any]:
    """安全提取 ``profile['options']`` 字典。"""
    if not isinstance(profile, dict):
        return {}
    options = profile.get("options")
    return options if isinstance(options, dict) else {}


def _reject_high_mem(profile: dict[str, Any] | None) -> None:
    """严禁任何 ``high_mem`` / ``high-mem`` 配置进入 Colab GPU 调度。"""
    if not isinstance(profile, dict):
        return
    options = _get_options(profile)
    for container in (profile, options):
        for key in ("high_mem", "high-mem"):
            if container.get(key):
                raise AdapterError(f"严禁启用 {key} 模式（禁止使用 --high-mem）")


def _validate_gpu_value(raw_gpu: Any) -> str:
    """校验 GPU 型号仅允许 ``l4`` 或 ``a100``，禁止 T4 与 high-mem 变体。"""
    if raw_gpu is None:
        return _DEFAULT_GPU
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


def _resolve_gpu(profile: dict[str, Any] | None) -> str:
    """从引擎配置提取并校验 GPU 规格（默认 ``l4``）。"""
    _reject_high_mem(profile)
    if not isinstance(profile, dict):
        return _DEFAULT_GPU
    options = _get_options(profile)
    raw_gpu = options.get("gpu") if "gpu" in options and options["gpu"] is not None else profile.get("gpu")
    return _validate_gpu_value(raw_gpu)


def _resolve_script_id(profile: dict[str, Any] | None, capability: str) -> str:
    """解析受信任 ``script_id``，显式禁止 ``options.script`` 任意路径与未注册标识。"""
    options = _get_options(profile)
    if "script" in options and options["script"] is not None:
        raise AdapterError("禁止通过 options.script 指定任意脚本路径，请使用受信任的 options.script_id")
    if isinstance(profile, dict) and "script" in profile and profile["script"] is not None:
        raise AdapterError("禁止通过 script 字段指定任意脚本路径，请使用受信任的 options.script_id")

    raw_id = None
    if "script_id" in options and options["script_id"] is not None:
        raw_id = options["script_id"]
    elif isinstance(profile, dict) and profile.get("script_id") is not None:
        raw_id = profile.get("script_id")

    if raw_id is not None:
        if not isinstance(raw_id, str) or raw_id not in TRUSTED_COLAB_SCRIPTS:
            raise AdapterError(f"未注册或不受信任的 Colab script_id: {raw_id!r}")
        return raw_id

    default_id = CAPABILITY_DEFAULT_SCRIPT_ID.get(capability)
    if default_id is None:
        raise AdapterError(f"能力 {capability!r} 没有对应的默认受信任 Colab script_id")
    return default_id


def _replace_model_id(script_text: str, model_id: str) -> str:
    """安全替换冻结引擎模板中的 ``MODEL_ID = "..."`` 常量定义。"""
    if not isinstance(model_id, str) or not model_id.strip():
        raise AdapterError(f"model_override 必须是非空字符串: {model_id!r}")
    cleaned = model_id.strip()
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise AdapterError(f"model_override 包含非法控制字符: {model_id!r}")
    updated, count = _MODEL_ID_RE.subn(
        lambda m: f"{m.group(1)}{json.dumps(cleaned)}",
        script_text,
        count=1,
    )
    if count != 1:
        raise AdapterError("引擎模板中未找到 MODEL_ID 赋值语句，无法应用 model_override")
    return updated


def _validate_and_relativize_asset(proj_dir: Path, raw_path: Any, unit_id: str) -> str:
    """校验输入资产路径位于项目目录内并转换为项目相对 POSIX 路径。"""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise AdapterError(f"单元 {unit_id!r} 存在无效的输入资产路径: {raw_path!r}")
    proj_resolved = proj_dir.resolve()
    resolved = _ensure_within(proj_resolved, raw_path.strip())
    if resolved == proj_resolved or not resolved.is_file():
        raise AdapterError(f"单元 {unit_id!r} 引用的输入文件不存在: {raw_path!r}")
    return resolved.relative_to(proj_resolved).as_posix()


def _validate_nested_inputs(proj_dir: Path, raw_inputs: Any, unit_id: str) -> None:
    """递归校验 ``spec_pro.inputs`` 中出现的全部路径不越界且存在。"""
    if raw_inputs is None:
        return
    if isinstance(raw_inputs, str):
        _validate_and_relativize_asset(proj_dir, raw_inputs, unit_id)
    elif isinstance(raw_inputs, list):
        for entry in raw_inputs:
            _validate_nested_inputs(proj_dir, entry, unit_id)
    elif isinstance(raw_inputs, dict):
        for entry in raw_inputs.values():
            _validate_nested_inputs(proj_dir, entry, unit_id)


def _map_task_inputs(
    proj_dir: Path,
    unit_id: str,
    capability: str,
    raw_inputs: Any,
) -> dict[str, Any]:
    """按能力契约校验输入路径并生成原生 ``tasks.json`` 资产字段。"""
    if capability == "single_image_edit":
        if isinstance(raw_inputs, dict):
            if ("ref_image" in raw_inputs and raw_inputs["ref_image"] is not None) or (
                "ref_images" in raw_inputs and raw_inputs["ref_images"] is not None
            ):
                raise AdapterError(
                    f"single_image_edit 单元 {unit_id!r} 严禁传入 ref_image/ref_images，"
                    "双参考换人请使用 person_swap_edit"
                )
            image_raw = raw_inputs.get("image")
            return {"image": _validate_and_relativize_asset(proj_dir, image_raw, unit_id)}
        if isinstance(raw_inputs, list):
            if len(raw_inputs) != 1:
                raise AdapterError(
                    f"single_image_edit 单元 {unit_id!r} 仅允许 1 张输入图片，收到 {len(raw_inputs)} 个"
                )
            return {"image": _validate_and_relativize_asset(proj_dir, raw_inputs[0], unit_id)}
        if isinstance(raw_inputs, str):
            return {"image": _validate_and_relativize_asset(proj_dir, raw_inputs, unit_id)}
        raise AdapterError(f"single_image_edit 单元 {unit_id!r} 缺少有效的输入 image")

    _validate_nested_inputs(proj_dir, raw_inputs, unit_id)
    mapped: dict[str, Any] = {}
    if capability == "person_swap_edit":
        if isinstance(raw_inputs, dict):
            for key in ("image", "ref_image"):
                if isinstance(raw_inputs.get(key), str) and raw_inputs[key].strip():
                    mapped[key] = _validate_and_relativize_asset(proj_dir, raw_inputs[key], unit_id)
            if isinstance(raw_inputs.get("ref_images"), list):
                mapped["ref_images"] = [
                    _validate_and_relativize_asset(proj_dir, p, unit_id)
                    for p in raw_inputs["ref_images"]
                ]
        return mapped

    if capability == "video_generation":
        if isinstance(raw_inputs, dict):
            for key in _SINGLE_ASSET_KEYS:
                if isinstance(raw_inputs.get(key), str) and raw_inputs[key].strip():
                    mapped[key] = _validate_and_relativize_asset(proj_dir, raw_inputs[key], unit_id)
            for key in _LIST_ASSET_KEYS:
                if isinstance(raw_inputs.get(key), list):
                    mapped[key] = [
                        _validate_and_relativize_asset(proj_dir, p, unit_id)
                        for p in raw_inputs[key]
                    ]
        elif isinstance(raw_inputs, list) and raw_inputs:
            mapped["image"] = _validate_and_relativize_asset(proj_dir, raw_inputs[0], unit_id)
        return mapped

    # image_generation 文生图仅做路径安全校验，不注入额外参考图键
    return mapped


def _sanitize_session_name(run_id: str, script_id: str) -> str:
    """生成唯一且仅包含小写字母、数字与短横线的 Colab 会话名。"""
    raw = f"studio-{run_id}-{script_id}".lower().replace("_", "-")
    cleaned = _SESSION_SANITIZE_RE.sub("-", raw).strip("-")
    return cleaned or "studio-colab"


def _pick_primary_artifact(item: dict[str, Any], mode: str) -> dict[str, Any]:
    """选择主预期产物定义（优先 ``role == 'primary'``）。"""
    expected = item.get("expected_artifacts")
    if isinstance(expected, list) and expected:
        for art in expected:
            if isinstance(art, dict) and art.get("role") == "primary":
                return art
        if isinstance(expected[0], dict):
            return expected[0]
    return _DEFAULT_VIDEO_ARTIFACT if mode == "videos" else _DEFAULT_IMAGE_ARTIFACT


def _build_item_result(
    *,
    item_status: str,
    provider: str,
    model: str | None = None,
    seed: int | None = None,
    full_prompt: str | None = None,
    raw_outputs: dict[str, str] | None = None,
    raw_meta_path: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """构造符合 ``BaseAdapter.execute_batch`` 契约的单单元结果字典。"""
    return {
        "item_status": item_status,
        "provider": provider,
        "model": model,
        "seed": seed,
        "full_prompt": full_prompt,
        "raw_outputs": raw_outputs if raw_outputs is not None else {},
        "raw_meta_path": raw_meta_path,
        "error": error,
    }


def bootstrap_colab_engines(
    project_dir: Path,
    *,
    capabilities: list[str] | None = None,
    model_overrides: dict[str, str] | None = None,
    gpu: str = _DEFAULT_GPU,
    studio_root: Path | None = None,
) -> dict[str, Any]:
    """初始化并冻结 ``work/engines/`` 脚本与依赖，记录双 SHA-256 指纹到 ``project.json``。"""
    normalized_gpu = _validate_gpu_value(gpu)
    studio_paths, root = _load_studio_paths_module(studio_root=studio_root)
    templates_dir = _ensure_within(
        root, Path("skills") / "colab-media-pipeline" / "templates"
    )
    if not templates_dir.is_dir():
        raise AdapterError(f"受信任 Colab 模板目录不存在: {templates_dir}")

    target_caps = (
        list(capabilities)
        if capabilities is not None
        else list(_DEFAULT_BOOTSTRAP_CAPABILITIES)
    )
    if not target_caps:
        raise AdapterError("capabilities 不能为空")
    for cap in target_caps:
        if cap not in CAPABILITY_DEFAULT_SCRIPT_ID:
            raise AdapterError(f"不支持的 Colab 引擎能力: {cap!r}")

    overrides = dict(model_overrides) if model_overrides is not None else {}
    allowed_override_keys = {
        key
        for cap in target_caps
        for key in (cap, CAPABILITY_DEFAULT_SCRIPT_ID[cap])
    }
    unknown_keys = sorted(str(k) for k in overrides if k not in allowed_override_keys)
    if unknown_keys:
        raise AdapterError(
            f"model_overrides 包含未知或未请求的能力/script_id 键: {unknown_keys!r}"
        )

    # 校验能力与映射 script_id 之间、以及共享模板的能力之间不存在冲突覆盖
    script_override_map: dict[str, str] = {}
    for cap in target_caps:
        script_id = CAPABILITY_DEFAULT_SCRIPT_ID[cap]
        has_cap = cap in overrides
        has_script = script_id in overrides
        if has_cap and has_script and overrides[cap] != overrides[script_id]:
            raise AdapterError(
                f"model_overrides 中能力 {cap!r} 与其映射脚本 {script_id!r} 配置冲突: "
                f"{overrides[cap]!r} vs {overrides[script_id]!r}"
            )
        chosen = overrides[cap] if has_cap else overrides.get(script_id)
        if chosen is not None:
            if script_id in script_override_map and script_override_map[script_id] != chosen:
                raise AdapterError(
                    f"共享脚本 {script_id!r} 收到冲突的 model_override: "
                    f"{script_override_map[script_id]!r} vs {chosen!r}"
                )
            script_override_map[script_id] = chosen

    proj_dir = Path(project_dir).expanduser().resolve()
    project_path = _ensure_within(proj_dir, "project.json")

    with studio_paths.ProjectLock(proj_dir):
        if not project_path.is_file():
            raise AdapterError(f"未找到 project.json: {project_path}")
        project = studio_paths.read_json(project_path)
        if not isinstance(project, dict):
            raise AdapterError(f"project.json 格式无效: {project_path}")

        engines_dir = _ensure_within(proj_dir, Path("work") / "engines")
        engines_dir.mkdir(parents=True, exist_ok=True)

        req_template = _ensure_within(templates_dir, "requirements.example.txt")
        if not req_template.is_file():
            raise AdapterError(f"缺少受信任依赖模板: {req_template}")
        req_path = _ensure_within(engines_dir, "requirements.txt")
        if not req_path.exists():
            _atomic_copy_file(req_template, req_path)
        req_fingerprint = _compute_file_sha256(req_path)

        engine_profiles = project.setdefault("engine_profiles", {})
        if not isinstance(engine_profiles, dict):
            raise AdapterError("project.json 中的 engine_profiles 必须是对象字典")

        cap_summary: dict[str, dict[str, Any]] = {}
        processed_scripts: dict[str, tuple[Path, str, bool]] = {}
        any_needs_model = False

        for cap in target_caps:
            script_id = CAPABILITY_DEFAULT_SCRIPT_ID[cap]
            if script_id not in processed_scripts:
                template_name = TRUSTED_COLAB_SCRIPTS[script_id]["template"]
                src_template = _ensure_within(templates_dir, template_name)
                if not src_template.is_file():
                    raise AdapterError(f"缺少受信任脚本模板: {src_template}")
                dst_script = _ensure_within(engines_dir, template_name)
                if not dst_script.exists():
                    _atomic_copy_file(src_template, dst_script)
                if script_id in script_override_map:
                    original_text = dst_script.read_text(encoding="utf-8")
                    patched_text = _replace_model_id(original_text, script_override_map[script_id])
                    tmp_path = dst_script.parent / f".{dst_script.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
                    try:
                        with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
                            fh.write(patched_text)
                            fh.flush()
                            os.fsync(fh.fileno())
                        os.replace(tmp_path, dst_script)
                    except BaseException:
                        tmp_path.unlink(missing_ok=True)
                        raise

                content = dst_script.read_text(encoding="utf-8")
                needs_model = _PLACEHOLDER_MARKER in content
                script_fp = _compute_file_sha256(dst_script)
                processed_scripts[script_id] = (dst_script, script_fp, needs_model)

            dst_script, script_fp, needs_model = processed_scripts[script_id]
            if needs_model:
                any_needs_model = True

            existing = engine_profiles.get(cap)
            new_profile: dict[str, Any] = {
                "adapter": "colab_media",
                "execution_mode": "subprocess",
                "options": {
                    "script_id": script_id,
                    "gpu": normalized_gpu,
                    "engine_fingerprint": script_fp,
                    "requirements_fingerprint": req_fingerprint,
                },
            }
            if isinstance(existing, dict) and isinstance(existing.get("alternatives"), list):
                new_profile["alternatives"] = copy.deepcopy(existing["alternatives"])
            engine_profiles[cap] = new_profile

            cap_summary[cap] = {
                "script_id": script_id,
                "script_path": str(dst_script),
                "engine_fingerprint": script_fp,
                "needs_model_config": needs_model,
            }

        project["project_revision"] = int(project.get("project_revision", 0)) + 1
        studio_paths.atomic_write_json(project_path, project)

        return {
            "project_dir": str(proj_dir),
            "engines_dir": str(engines_dir),
            "gpu": normalized_gpu,
            "requirements_path": str(req_path),
            "requirements_fingerprint": req_fingerprint,
            "needs_model_config": any_needs_model,
            "capabilities": cap_summary,
            "project_revision": project["project_revision"],
        }


class ColabMediaAdapter(BaseAdapter):
    """Colab GPU 远端渲染适配器（支持冻结指纹校验与 T12 混合能力串行分批）。"""

    adapter_id: str = "colab_media"
    execution_mode: str = "subprocess"
    is_paid: bool = True

    def __init__(self, studio_root: Path | None = None) -> None:
        self._studio_root = studio_root

    def _run_subprocess(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """封装 ``subprocess.run`` 以便离线单元测试安全注入桩函数。"""
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=timeout,
        )

    def _resolve_run_colab_path(self) -> Path:
        """定位受信任 ``STUDIO_ROOT`` 下的 ``run_colab.py`` 脚本路径。"""
        root = _resolve_studio_root(self._studio_root)
        run_colab = _ensure_within(
            root, Path("skills") / "colab-media-pipeline" / "scripts" / "run_colab.py"
        )
        if not run_colab.is_file():
            raise AdapterError(f"未找到 run_colab.py 脚本: {run_colab}")
        return run_colab.resolve()

    def verify_frozen_engine(
        self,
        project_dir: Path,
        script_id: str,
        profile: dict[str, Any],
    ) -> tuple[Path, Path]:
        """校验受信任脚本 ID、GPU 规格、双 SHA-256 指纹与模型占位符。"""
        if not isinstance(script_id, str) or script_id not in TRUSTED_COLAB_SCRIPTS:
            raise AdapterError(f"未注册或不受信任的 Colab script_id: {script_id!r}")

        options = _get_options(profile)
        if "script" in options and options["script"] is not None:
            raise AdapterError("禁止通过 options.script 指定任意脚本路径，请使用 options.script_id")
        if isinstance(profile, dict) and "script" in profile and profile["script"] is not None:
            raise AdapterError("禁止通过 script 字段指定任意脚本路径，请使用 options.script_id")

        _resolve_gpu(profile)

        expected_engine_fp = options.get("engine_fingerprint")
        expected_req_fp = options.get("requirements_fingerprint")
        if not isinstance(expected_engine_fp, str) or not expected_engine_fp.strip():
            raise AdapterError(f"引擎 {script_id!r} 缺少 options.engine_fingerprint，拒绝执行")
        if not isinstance(expected_req_fp, str) or not expected_req_fp.strip():
            raise AdapterError(f"引擎 {script_id!r} 缺少 options.requirements_fingerprint，拒绝执行")

        proj_dir = Path(project_dir).expanduser().resolve()
        engines_dir = _ensure_within(proj_dir, Path("work") / "engines")
        template_name = TRUSTED_COLAB_SCRIPTS[script_id]["template"]
        script_path = _ensure_within(engines_dir, template_name)
        req_path = _ensure_within(engines_dir, "requirements.txt")

        if not script_path.is_file():
            raise AdapterError(f"冻结引擎脚本不存在: {script_path}")
        if not req_path.is_file():
            raise AdapterError(f"冻结依赖文件不存在: {req_path}")

        actual_engine_fp = _compute_file_sha256(script_path)
        if actual_engine_fp != expected_engine_fp:
            raise AdapterError(
                f"冻结引擎脚本指纹不匹配（疑似被篡改）: {template_name} "
                f"期望 {expected_engine_fp}，实际 {actual_engine_fp}"
            )

        actual_req_fp = _compute_file_sha256(req_path)
        if actual_req_fp != expected_req_fp:
            raise AdapterError(
                f"冻结依赖文件指纹不匹配（疑似被篡改）: requirements.txt "
                f"期望 {expected_req_fp}，实际 {actual_req_fp}"
            )

        script_text = script_path.read_text(encoding="utf-8")
        if _PLACEHOLDER_MARKER in script_text:
            raise AdapterError(
                f"冻结引擎 {template_name} 仍包含未配置的占位模型 ({_PLACEHOLDER_MARKER})，"
                "拒绝消耗付费 GPU 资源"
            )

        return script_path.resolve(), req_path.resolve()

    def prepare_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        items: list[dict[str, Any]],
        profile: dict[str, Any],
    ) -> dict[str, Any]:
        """按受信任 ``script_id`` 拆分为有序串行任务批并写入 ``tasks.<script_id>.json`` 与 ``colab_batches.json``。"""
        proj_dir = Path(project_dir).expanduser().resolve()
        target_run_dir = Path(run_dir).expanduser().resolve()
        target_run_dir.mkdir(parents=True, exist_ok=True)

        # 顶层 profile 也必须拒绝任意 options.script 与 high-mem 配置
        top_opts = _get_options(profile)
        if "script" in top_opts and top_opts["script"] is not None:
            raise AdapterError("禁止通过 options.script 指定任意脚本路径，请使用受信任的 options.script_id")
        if isinstance(profile, dict) and "script" in profile and profile["script"] is not None:
            raise AdapterError("禁止通过 script 字段指定任意脚本路径，请使用受信任的 options.script_id")
        _reject_high_mem(profile)

        grouped: dict[str, dict[str, Any]] = {}
        for item in items:
            unit_id = str(item["unit_id"])
            _safe_unit_dir(target_run_dir / "raw", unit_id)
            spec_pro = item.get("spec_pro") or {}
            capability = str(item.get("capability") or spec_pro.get("capability") or "")
            item_profile = (
                item.get("profile") if isinstance(item.get("profile"), dict) else profile
            )

            script_id = _resolve_script_id(item_profile, capability)
            gpu = _resolve_gpu(item_profile)
            script_meta = TRUSTED_COLAB_SCRIPTS[script_id]

            mapped_inputs = _map_task_inputs(
                proj_dir,
                unit_id,
                capability,
                spec_pro.get("inputs"),
            )
            task_entry: dict[str, Any] = {
                "id": unit_id,
                "prompt": str(spec_pro.get("prompt") or ""),
                "overwrite": True,
            }
            task_entry.update(mapped_inputs)

            params = spec_pro.get("params") if isinstance(spec_pro.get("params"), dict) else {}
            raw_seed = params.get("seed")
            if isinstance(raw_seed, int) and not isinstance(raw_seed, bool):
                task_entry["seed"] = raw_seed

            if script_id not in grouped:
                grouped[script_id] = {
                    "script_id": script_id,
                    "mode": script_meta["mode"],
                    "tasks_key": script_meta["tasks_key"],
                    "gpu": gpu,
                    "tasks": [],
                    "unit_ids": [],
                }
            elif grouped[script_id]["gpu"] != gpu:
                raise AdapterError(
                    f"同一 script_id {script_id!r} 分批内存在冲突 GPU 配置: "
                    f"{grouped[script_id]['gpu']!r} vs {gpu!r}"
                )

            grouped[script_id]["tasks"].append(task_entry)
            grouped[script_id]["unit_ids"].append(unit_id)

        native_files: list[str] = []
        batches: list[dict[str, Any]] = []
        for idx, (script_id, group) in enumerate(grouped.items(), start=1):
            tasks_filename = f"tasks.{script_id}.json"
            tasks_path = _ensure_within(target_run_dir, tasks_filename)
            _write_json_lf(tasks_path, {group["tasks_key"]: group["tasks"]})
            native_files.append(tasks_filename)

            raw_batch_rel = (Path("raw_colab") / script_id).as_posix()
            batches.append(
                {
                    "batch_id": f"batch_{idx:02d}_{script_id}",
                    "script_id": script_id,
                    "mode": group["mode"],
                    "tasks_file": tasks_filename,
                    "raw_batch_dir": raw_batch_rel,
                    "unit_ids": list(group["unit_ids"]),
                    "gpu": group["gpu"],
                }
            )

        batches_doc = {
            "adapter": self.adapter_id,
            "run_id": target_run_dir.name,
            "batches": batches,
        }
        _write_json_lf(_ensure_within(target_run_dir, "colab_batches.json"), batches_doc)
        native_files.append("colab_batches.json")

        return {
            "native_files": native_files,
            "estimated_dispatches": len(items),
            "batch_count": len(batches),
        }

    def execute_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        manifest: dict[str, Any],
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """校验全部冻结引擎指纹后，按序串行调用 ``run_colab.py`` 并归一化原始产物与元数据。"""
        proj_dir = Path(project_dir).expanduser().resolve()
        target_run_dir = Path(run_dir).expanduser().resolve()
        run_id = str(manifest.get("run_id") or target_run_dir.name)

        batches_path = _ensure_within(target_run_dir, "colab_batches.json")
        if not batches_path.is_file():
            raise AdapterError(f"缺少 colab_batches.json: {batches_path}")
        batches_doc = json.loads(batches_path.read_text(encoding="utf-8"))
        batches = batches_doc.get("batches") if isinstance(batches_doc, dict) else None
        if not isinstance(batches, list) or not batches:
            raise AdapterError(f"colab_batches.json 缺少有效的 batches 列表: {batches_path}")

        items_by_id: dict[str, dict[str, Any]] = {
            str(it["unit_id"]): it
            for it in (manifest.get("items") or [])
            if isinstance(it, dict) and "unit_id" in it
        }
        run_colab_path = self._resolve_run_colab_path()

        # 先完成全部批次的冻结引擎指纹与路径预检，避免第 2 批被篡改时第 1 批已产生费用
        prepared_batches: list[dict[str, Any]] = []
        commands: list[list[str]] = []
        for batch in batches:
            if not isinstance(batch, dict):
                raise AdapterError("colab_batches.json 包含非对象批次条目")
            script_id = batch.get("script_id")
            if not isinstance(script_id, str) or script_id not in TRUSTED_COLAB_SCRIPTS:
                raise AdapterError(f"colab_batches.json 包含未注册 script_id: {script_id!r}")
            expected_mode = TRUSTED_COLAB_SCRIPTS[script_id]["mode"]
            mode = str(batch.get("mode") or expected_mode)
            if mode != expected_mode:
                raise AdapterError(f"批次 {script_id!r} 的 mode 不匹配: {mode!r} != {expected_mode!r}")

            unit_ids = [str(uid) for uid in (batch.get("unit_ids") or [])]
            if not unit_ids:
                raise AdapterError(f"批次 {script_id!r} 的 unit_ids 不能为空")

            ref_item = items_by_id.get(unit_ids[0])
            batch_profile = (
                ref_item.get("profile")
                if isinstance(ref_item, dict) and isinstance(ref_item.get("profile"), dict)
                else (manifest.get("profile") or {})
            )
            batch_opts = _get_options(batch_profile)
            ref_cap = (
                str(ref_item.get("capability") or (ref_item.get("spec_pro") or {}).get("capability") or "")
                if isinstance(ref_item, dict)
                else ""
            )
            ref_script_id = _resolve_script_id(batch_profile, ref_cap)
            if ref_script_id != script_id:
                raise AdapterError(
                    f"批次 {script_id!r} 首单元 {unit_ids[0]!r} 的 script_id 不匹配: {ref_script_id!r}"
                )

            profile_gpu = _resolve_gpu(batch_profile)
            if batch.get("gpu") is not None:
                batch_gpu = _validate_gpu_value(batch.get("gpu"))
                if batch_gpu != profile_gpu:
                    raise AdapterError(
                        f"批次 {script_id!r} 的 GPU 与单元配置不一致: "
                        f"{batch_gpu!r} != {profile_gpu!r}"
                    )
            else:
                batch_gpu = profile_gpu

            for uid in unit_ids[1:]:
                other_item = items_by_id.get(uid)
                other_prof = (
                    other_item.get("profile")
                    if isinstance(other_item, dict) and isinstance(other_item.get("profile"), dict)
                    else batch_profile
                )
                other_cap = (
                    str(other_item.get("capability") or (other_item.get("spec_pro") or {}).get("capability") or "")
                    if isinstance(other_item, dict)
                    else ""
                )
                other_script_id = _resolve_script_id(other_prof, other_cap)
                if other_script_id != script_id:
                    raise AdapterError(
                        f"批次 {script_id!r} 内单元 {uid!r} script_id 不一致: {other_script_id!r}"
                    )
                other_gpu = _resolve_gpu(other_prof)
                if other_gpu != batch_gpu:
                    raise AdapterError(
                        f"批次 {script_id!r} 内单元 {uid!r} GPU 不一致: {other_gpu!r} != {batch_gpu!r}"
                    )
                other_opts = _get_options(other_prof)
                if (
                    other_opts.get("engine_fingerprint") != batch_opts.get("engine_fingerprint")
                    or other_opts.get("requirements_fingerprint") != batch_opts.get("requirements_fingerprint")
                ):
                    raise AdapterError(f"批次 {script_id!r} 内存在不一致的冻结指纹配置")

            script_path, req_path = self.verify_frozen_engine(proj_dir, script_id, batch_profile)

            tasks_path = _ensure_within(target_run_dir, str(batch["tasks_file"]))
            if not tasks_path.is_file():
                raise AdapterError(f"批次任务文件不存在: {tasks_path}")
            raw_batch_dir = _ensure_within(target_run_dir, str(batch["raw_batch_dir"]))

            # 预检每个单元的输出目录与预期文件名，杜绝派发付费 GPU 后才因越界文件名失败
            media_ext = ".mp4" if mode == "videos" else ".png"
            for uid in unit_ids:
                unit_raw_dir = _safe_unit_dir(target_run_dir / "raw", uid)
                item = items_by_id.get(uid, {})
                art_spec = _pick_primary_artifact(item, mode)
                art_id = str(art_spec.get("id") or "primary")
                expected_filename = str(art_spec.get("filename") or f"{art_id}{media_ext}")
                _safe_child_path(unit_raw_dir, expected_filename, label="artifact filename")
                _ensure_within(raw_batch_dir, f"{uid}{media_ext}")
                _ensure_within(raw_batch_dir, f"{uid}.meta.json")

            session_name = _sanitize_session_name(run_id, script_id)

            cmd = [
                sys.executable,
                str(run_colab_path.resolve()),
                "--project-dir",
                str(proj_dir.resolve()),
                "--mode",
                mode,
                "--script",
                str(script_path.resolve()),
                "--tasks",
                str(tasks_path.resolve()),
                "--requirements",
                str(req_path.resolve()),
                "--output-dir",
                str(raw_batch_dir.resolve()),
                "--gpu",
                batch_gpu,
                "--session",
                session_name,
            ]
            commands.append(cmd)
            prepared_batches.append(
                {
                    "script_id": script_id,
                    "mode": mode,
                    "gpu": batch_gpu,
                    "unit_ids": unit_ids,
                    "raw_batch_dir": raw_batch_dir,
                    "cmd": cmd,
                }
            )

        if dry_run:
            dry_items: dict[str, dict[str, Any]] = {}
            for pb in prepared_batches:
                for uid in pb["unit_ids"]:
                    dry_items[uid] = _build_item_result(
                        item_status="succeeded",
                        provider=f"colab_{pb['gpu']}",
                    )
            return {
                "status": "dry_run",
                "commands": commands,
                "items": dry_items,
            }

        results_items: dict[str, dict[str, Any]] = {}
        succeeded_count = 0
        failed_count = 0
        unknown_count = 0
        abort_remaining = False

        for pb in prepared_batches:
            unit_ids = pb["unit_ids"]
            mode = pb["mode"]
            batch_gpu = pb["gpu"]
            raw_batch_dir: Path = pb["raw_batch_dir"]
            cmd: list[str] = pb["cmd"]

            if abort_remaining:
                for uid in unit_ids:
                    failed_count += 1
                    results_items[uid] = _build_item_result(
                        item_status="failed",
                        provider=f"colab_{batch_gpu}",
                        error="previous_batch_failed",
                    )
                continue

            raw_batch_dir.mkdir(parents=True, exist_ok=True)
            try:
                proc = self._run_subprocess(cmd, cwd=proj_dir)
            except subprocess.TimeoutExpired as exc:
                for uid in unit_ids:
                    unknown_count += 1
                    results_items[uid] = _build_item_result(
                        item_status="unknown",
                        provider=f"colab_{batch_gpu}",
                        error=f"colab_subprocess_timeout:{exc.timeout}",
                    )
                abort_remaining = True
                continue
            except OSError as exc:
                for uid in unit_ids:
                    unknown_count += 1
                    results_items[uid] = _build_item_result(
                        item_status="unknown",
                        provider=f"colab_{batch_gpu}",
                        error=f"colab_subprocess_oserror:{exc}",
                    )
                abort_remaining = True
                continue

            if proc.returncode != 0:
                stderr_tail = (proc.stderr or proc.stdout or "").strip()[-400:]
                err_text = (
                    f"colab_exit_{proc.returncode}:{stderr_tail}"
                    if stderr_tail
                    else f"colab_exit_{proc.returncode}"
                )
                for uid in unit_ids:
                    unknown_count += 1
                    results_items[uid] = _build_item_result(
                        item_status="unknown",
                        provider=f"colab_{batch_gpu}",
                        error=err_text,
                    )
                abort_remaining = True
                continue

            media_ext = ".mp4" if mode == "videos" else ".png"
            for uid in unit_ids:
                item = items_by_id.get(uid, {})
                art_spec = _pick_primary_artifact(item, mode)
                art_id = str(art_spec.get("id") or "primary")
                expected_filename = str(art_spec.get("filename") or f"{art_id}{media_ext}")

                unit_raw_dir = _safe_unit_dir(target_run_dir / "raw", uid)
                dst_media = _safe_child_path(unit_raw_dir, expected_filename, label="artifact filename")
                src_media = _ensure_within(raw_batch_dir, f"{uid}{media_ext}")
                src_meta = _ensure_within(raw_batch_dir, f"{uid}.meta.json")

                if not src_media.is_file() or src_media.stat().st_size == 0:
                    failed_count += 1
                    results_items[uid] = _build_item_result(
                        item_status="failed",
                        provider=f"colab_{batch_gpu}",
                        error=f"missing_or_empty_output:{src_media.name}",
                    )
                    continue

                _atomic_copy_file(src_media, dst_media)
                raw_meta: dict[str, Any] = {}
                raw_meta_rel: str | None = None
                if src_meta.is_file():
                    dst_meta = _ensure_within(unit_raw_dir, "raw.meta.json")
                    _atomic_copy_file(src_meta, dst_meta)
                    raw_meta_rel = (Path("raw") / uid / "raw.meta.json").as_posix()
                    try:
                        parsed_meta = json.loads(dst_meta.read_text(encoding="utf-8"))
                        if isinstance(parsed_meta, dict):
                            raw_meta = parsed_meta
                    except (OSError, json.JSONDecodeError):
                        raw_meta = {}

                raw_model = raw_meta.get("model_id")
                model = raw_model if isinstance(raw_model, str) and raw_model else None
                raw_seed = raw_meta.get("seed")
                seed = raw_seed if isinstance(raw_seed, int) and not isinstance(raw_seed, bool) else None
                raw_full_prompt = raw_meta.get("full_prompt")
                full_prompt = raw_full_prompt if isinstance(raw_full_prompt, str) else None
                gpu_profile = str(raw_meta.get("gpu_profile") or batch_gpu).strip().lower()
                provider = f"colab_{gpu_profile}" if gpu_profile else f"colab_{batch_gpu}"

                succeeded_count += 1
                results_items[uid] = _build_item_result(
                    item_status="succeeded",
                    provider=provider,
                    model=model,
                    seed=seed,
                    full_prompt=full_prompt,
                    raw_outputs={art_id: (Path("raw") / uid / expected_filename).as_posix()},
                    raw_meta_path=raw_meta_rel,
                    error=None,
                )

        if unknown_count > 0:
            overall_status = "unknown"
        elif failed_count == 0 and succeeded_count > 0:
            overall_status = "succeeded"
        elif succeeded_count == 0:
            overall_status = "failed"
        else:
            overall_status = "partial_succeeded"

        return {
            "status": overall_status,
            "commands": commands,
            "items": results_items,
        }
