"""Colab Blender 3D 灰模预演执行适配器（``colab_blender``）。

本模块仅依赖 Python 3.11+ 标准库，作为路线 B 3D 预演（``3d_previs`` 能力）的受信任桥接层，
调用既有 ``skills/colab-blender-previs/scripts/run_blender_colab.py``（严禁修改该目录），
严格遵守以下安全与契约规则：
- 所有输入与输出路径经 ``_ensure_within`` 校验，拒绝路径穿越与空字节；严禁 ``shell=True``；
- GPU 硬规则：仅允许 ``{"l4", "a100"}``（默认 ``"l4"``），严禁 ``t4`` 与任何
  ``high_mem`` / ``high-mem`` 模式，且始终显式传递 ``--no-fallback``；
- 全部传给 ``run_blender_colab.py`` 的路径参数必须为绝对路径；
- 付费失败安全：子进程非零退出、超时或 ``OSError`` 时标记 ``item_status="unknown"``
  （绝不自动重发付费 CU），并中止后续未执行单元；
- 多产物收集与真实元数据保留：支持默认 4 产物（``animatic.mp4``、``preview_grid.png``、
  ``first_frame.png``、``last_frame.png``）及声明的可选 Depth 产物，绝不编造 ``seed`` 或 ``model``。
"""

from __future__ import annotations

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

_ALLOWED_GPUS: frozenset[str] = frozenset({"l4", "a100"})
_DEFAULT_GPU = "l4"
_RESOLUTION_PRESETS: frozenset[str] = frozenset(
    {"16:9", "9:16", "1:1", "4:3", "2.39:1", "720p", "1080p"}
)
_RESOLUTION_DIM_RE = re.compile(r"^(\d+)[xX](\d+)$")
_MIN_RESOLUTION_DIM = 64
_SESSION_SANITIZE_RE = re.compile(r"[^a-z0-9-]+")
_GRID_LAYOUT_RE = re.compile(r"^\d+[xX]\d+$")
_MAX_ERROR_TAIL_LEN = 400

# 默认必选预演产物映射（当单元未显式声明 expected_artifacts 时使用）
_DEFAULT_PREVIS_ARTIFACTS: tuple[dict[str, str], ...] = (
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
)


def _ensure_within(root: Path, target: str | Path) -> Path:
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


def _validate_safe_identifier(value: Any, label: str) -> str:
    """校验单个安全标识符，禁止空值、首尾空白、路径分隔符、``..`` 与空字节。"""
    if not isinstance(value, str) or not value or value != value.strip():
        raise AdapterError(f"非法的{label}: {value!r}")
    if (
        value in (".", "..")
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or ".." in value
    ):
        raise AdapterError(f"非法的{label}（禁止路径分隔符、.. 或空字节）: {value!r}")
    return value


def _safe_unit_dir(raw_root: Path, unit_id: str) -> Path:
    """校验 ``unit_id`` 为单个安全目录名并返回 ``raw/<unit_id>``。"""
    validated = _validate_safe_identifier(unit_id, "unit_id")
    return _ensure_within(raw_root, validated)


def _safe_child_path(base_dir: Path, relative_name: str, label: str) -> Path:
    """校验相对文件名不越出目标目录且不指向目录本身。"""
    if (
        not isinstance(relative_name, str)
        or not relative_name.strip()
        or "\x00" in relative_name
    ):
        raise AdapterError(f"非法的{label}: {relative_name!r}")
    base_resolved = base_dir.resolve()
    candidate = _ensure_within(base_resolved, relative_name)
    if candidate == base_resolved:
        raise AdapterError(f"{label}不能指向目录本身: {relative_name!r}")
    return candidate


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


def _get_options(profile: dict[str, Any] | None) -> dict[str, Any]:
    """安全提取 ``profile['options']`` 字典。"""
    if not isinstance(profile, dict):
        return {}
    options = profile.get("options")
    return options if isinstance(options, dict) else {}


def _reject_high_mem(*containers: dict[str, Any] | None) -> None:
    """严禁任何 ``high_mem`` / ``high-mem`` 配置进入 Colab Blender 调度。"""
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in ("high_mem", "high-mem"):
            if container.get(key):
                raise AdapterError(f"严禁启用 {key} 模式（禁止使用 --high-mem）")


def _validate_gpu_value(raw_gpu: Any) -> str:
    """校验 GPU 型号仅允许 ``l4`` 或 ``a100``，严禁 ``t4`` 与 high-mem 变体。"""
    if raw_gpu is None:
        return _DEFAULT_GPU
    if not isinstance(raw_gpu, str):
        raise AdapterError(f"非法的 GPU 配置类型: {raw_gpu!r}")
    normalized = raw_gpu.strip().lower()
    if "high-mem" in normalized or "high_mem" in normalized:
        raise AdapterError(f"严禁使用 high-mem GPU 配置: {raw_gpu!r}")
    if normalized not in _ALLOWED_GPUS:
        raise AdapterError(
            f"不支持的 GPU 型号 {raw_gpu!r}（仅允许 'l4' 或 'a100'，严禁回退 t4）"
        )
    return normalized


def _resolve_gpu(
    item_profile: dict[str, Any] | None,
    batch_profile: dict[str, Any] | None,
    params: dict[str, Any] | None = None,
) -> str:
    """按优先级解析并校验 GPU 规格：item.options -> item -> profile.options -> profile -> l4。"""
    item_opts = _get_options(item_profile)
    batch_opts = _get_options(batch_profile)
    _reject_high_mem(item_profile, item_opts, batch_profile, batch_opts, params)

    for candidate in (
        item_opts.get("gpu"),
        item_profile.get("gpu") if isinstance(item_profile, dict) else None,
        batch_opts.get("gpu"),
        batch_profile.get("gpu") if isinstance(batch_profile, dict) else None,
    ):
        if candidate is not None:
            return _validate_gpu_value(candidate)
    return _DEFAULT_GPU


def _sanitize_session_name(run_id: str, unit_id: str) -> str:
    """将会话名消毒为 ``studio-<run_id>-<unit_id>``（仅小写字母、数字与短横线）。"""
    raw = f"studio-{run_id}-{unit_id}".lower().replace("_", "-")
    cleaned = _SESSION_SANITIZE_RE.sub("-", raw)
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")
    return cleaned or "studio-blender"


def _pick_optional_param(
    key: str,
    params: dict[str, Any],
    item_opts: dict[str, Any],
    batch_opts: dict[str, Any],
) -> Any:
    """按 ``spec_pro.params -> item.profile.options -> profile.options`` 顺序读取可选参数。"""
    for container in (params, item_opts, batch_opts):
        if key in container and container[key] is not None:
            return container[key]
    return None


def _validate_positive_int(value: Any, label: str) -> int:
    """校验参数为正整数（拒绝布尔值）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise AdapterError(f"参数 {label} 必须是正整数: {value!r}")
    return value


def _validate_passthrough_params(
    params: dict[str, Any],
    item_opts: dict[str, Any],
    batch_opts: dict[str, Any],
) -> dict[str, Any]:
    """校验并提取透传给 ``run_blender_colab.py`` 的可选渲染参数。"""
    resolved: dict[str, Any] = {}

    resolution = _pick_optional_param("resolution", params, item_opts, batch_opts)
    if resolution is not None:
        if not isinstance(resolution, str) or not resolution.strip():
            raise AdapterError(f"参数 resolution 必须是非空字符串: {resolution!r}")
        cleaned_res = resolution.strip()
        if any(ch in cleaned_res for ch in ("\r", "\n", "\x00")):
            raise AdapterError(f"参数 resolution 包含非法控制字符: {resolution!r}")
        lower_res = cleaned_res.lower()
        if lower_res not in _RESOLUTION_PRESETS:
            dim_match = _RESOLUTION_DIM_RE.fullmatch(cleaned_res)
            if not dim_match:
                raise AdapterError(
                    f"参数 resolution 格式非法（仅允许预设 {sorted(_RESOLUTION_PRESETS)} 或 WxH）: {resolution!r}"
                )
            width, height = int(dim_match.group(1)), int(dim_match.group(2))
            if width < _MIN_RESOLUTION_DIM or height < _MIN_RESOLUTION_DIM:
                raise AdapterError(
                    f"参数 resolution 分辨率过小（宽高须 >= {_MIN_RESOLUTION_DIM}）: {resolution!r}"
                )
        resolved["resolution"] = cleaned_res

    for int_key in ("fps", "frames", "samples"):
        raw_val = _pick_optional_param(int_key, params, item_opts, batch_opts)
        if raw_val is not None:
            resolved[int_key] = _validate_positive_int(raw_val, int_key)

    grid_layout = _pick_optional_param("grid_layout", params, item_opts, batch_opts)
    if grid_layout is not None:
        if not isinstance(grid_layout, str) or not _GRID_LAYOUT_RE.fullmatch(
            grid_layout.strip()
        ):
            raise AdapterError(
                f"参数 grid_layout 格式非法（应为 ROWSxCOLS，如 1x3 / 2x2）: {grid_layout!r}"
            )
        resolved["grid_layout"] = grid_layout.strip().lower()

    export_depth = _pick_optional_param("export_depth", params, item_opts, batch_opts)
    if export_depth is not None:
        if not isinstance(export_depth, bool):
            raise AdapterError(f"参数 export_depth 必须是布尔值: {export_depth!r}")
        resolved["export_depth"] = export_depth

    return resolved


def _resolve_expected_artifacts(item: dict[str, Any]) -> list[dict[str, str]]:
    """解析并校验单元预期产物清单；未提供时回退至默认 4 项预演产物。"""
    raw_expected = item.get("expected_artifacts")
    if raw_expected is None or (isinstance(raw_expected, list) and not raw_expected):
        return [dict(art) for art in _DEFAULT_PREVIS_ARTIFACTS]
    if not isinstance(raw_expected, list):
        raise AdapterError("expected_artifacts 必须是字典列表")

    artifacts: list[dict[str, str]] = []
    for entry in raw_expected:
        if not isinstance(entry, dict):
            raise AdapterError(f"expected_artifacts 包含非字典条目: {entry!r}")
        art_id = _validate_safe_identifier(entry.get("id"), "artifact id")
        filename = entry.get("filename")
        if not isinstance(filename, str) or not filename.strip():
            raise AdapterError(f"产物 {art_id!r} 缺少有效的 filename")
        role = str(entry.get("role") or art_id)
        media_type = str(entry.get("media_type") or "")
        artifacts.append(
            {
                "id": art_id,
                "role": role,
                "filename": filename.strip(),
                "media_type": media_type,
            }
        )
    return artifacts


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


def _resolve_unit_plan(
    proj_dir: Path,
    run_dir: Path,
    run_id: str,
    item: dict[str, Any],
    batch_profile: dict[str, Any] | None,
) -> dict[str, Any]:
    """对单个 ``3d_previs`` 执行单元做全量安全边界、GPU 与参数校验。"""
    if not isinstance(item, dict) or "unit_id" not in item:
        raise AdapterError(f"执行单元格式非法: {item!r}")

    unit_id = _validate_safe_identifier(str(item["unit_id"]), "unit_id")
    unit_raw_dir = _safe_unit_dir(run_dir / "raw", unit_id)

    spec_pro = item.get("spec_pro") if isinstance(item.get("spec_pro"), dict) else {}
    raw_inputs = spec_pro.get("inputs")
    if not isinstance(raw_inputs, dict):
        raise AdapterError(f"单元 {unit_id!r} 缺少有效的 spec_pro.inputs 对象")
    params = spec_pro.get("params") if isinstance(spec_pro.get("params"), dict) else {}

    item_profile = item.get("profile") if isinstance(item.get("profile"), dict) else None
    item_opts = _get_options(item_profile)
    batch_opts = _get_options(batch_profile)

    gpu = _resolve_gpu(item_profile, batch_profile, params)

    # 校验必填输入 scene（项目内且为文件）
    raw_scene = raw_inputs.get("scene")
    if not isinstance(raw_scene, str) or not raw_scene.strip():
        raise AdapterError(f"单元 {unit_id!r} 缺少必填输入 spec_pro.inputs.scene")
    scene_path = _ensure_within(proj_dir, raw_scene)
    if scene_path == proj_dir.resolve() or not scene_path.is_file():
        raise AdapterError(f"单元 {unit_id!r} 引用的场景文件不存在或不是文件: {raw_scene!r}")

    # 校验可选输入 assets_dir（项目内且为目录）
    assets_dir_path: Path | None = None
    if "assets_dir" in raw_inputs and raw_inputs["assets_dir"] is not None:
        raw_assets = raw_inputs["assets_dir"]
        if not isinstance(raw_assets, str) or not raw_assets.strip():
            raise AdapterError(f"单元 {unit_id!r} 的 assets_dir 必须是非空字符串")
        candidate_assets = _ensure_within(proj_dir, raw_assets)
        if not candidate_assets.is_dir():
            raise AdapterError(
                f"单元 {unit_id!r} 引用的 assets_dir 不存在或不是目录: {raw_assets!r}"
            )
        assets_dir_path = candidate_assets

    # 校验可选输入 config（项目内且为文件）
    config_path: Path | None = None
    if "config" in raw_inputs and raw_inputs["config"] is not None:
        raw_config = raw_inputs["config"]
        if not isinstance(raw_config, str) or not raw_config.strip():
            raise AdapterError(f"单元 {unit_id!r} 的 config 必须是非空字符串")
        candidate_config = _ensure_within(proj_dir, raw_config)
        if candidate_config == proj_dir.resolve() or not candidate_config.is_file():
            raise AdapterError(
                f"单元 {unit_id!r} 引用的 config 不存在或不是文件: {raw_config!r}"
            )
        config_path = candidate_config

    raw_shot = params.get("shot") if params.get("shot") is not None else unit_id
    shot = _validate_safe_identifier(raw_shot, "shot")
    shot_output_dir = _ensure_within(proj_dir, Path("outputs") / shot)

    expected_artifacts = _resolve_expected_artifacts(item)
    unit_raw_resolved = unit_raw_dir.resolve()
    for art in expected_artifacts:
        _safe_child_path(shot_output_dir, art["filename"], label="artifact filename")
        dst_path = _safe_child_path(unit_raw_dir, art["filename"], label="artifact filename")
        if dst_path.parent == unit_raw_resolved and dst_path.name.lower() == "raw.meta.json":
            raise AdapterError(f"产物文件名不得使用保留文件名: {art['filename']!r}")

    passthrough = _validate_passthrough_params(params, item_opts, batch_opts)
    session = _sanitize_session_name(run_id, unit_id)

    return {
        "unit_id": unit_id,
        "shot": shot,
        "gpu": gpu,
        "session": session,
        "scene_path": scene_path,
        "assets_dir_path": assets_dir_path,
        "config_path": config_path,
        "shot_output_dir": shot_output_dir,
        "unit_raw_dir": unit_raw_dir,
        "params": passthrough,
        "expected_artifacts": expected_artifacts,
    }


def _build_command(
    *,
    runner_path: Path,
    proj_dir: Path,
    plan: dict[str, Any],
) -> list[str]:
    """构造传给 ``run_blender_colab.py`` 的绝对路径 CLI 参数列表（显式携带 ``--no-fallback``）。"""
    cmd = [
        sys.executable,
        str(runner_path.resolve()),
        "--project-dir",
        str(proj_dir.resolve()),
        "--scene",
        str(plan["scene_path"].resolve()),
        "--shot",
        str(plan["shot"]),
        "--gpu",
        str(plan["gpu"]),
        "--session",
        str(plan["session"]),
        "--no-fallback",
    ]
    if plan["assets_dir_path"] is not None:
        cmd.extend(["--assets-dir", str(plan["assets_dir_path"].resolve())])
    if plan["config_path"] is not None:
        cmd.extend(["--config", str(plan["config_path"].resolve())])

    params: dict[str, Any] = plan["params"]
    if "resolution" in params:
        cmd.extend(["--resolution", str(params["resolution"])])
    if "fps" in params:
        cmd.extend(["--fps", str(params["fps"])])
    if "frames" in params:
        cmd.extend(["--frames", str(params["frames"])])
    if "samples" in params:
        cmd.extend(["--samples", str(params["samples"])])
    if "grid_layout" in params:
        cmd.extend(["--grid-layout", str(params["grid_layout"])])
    if "export_depth" in params:
        cmd.append("--depth" if params["export_depth"] else "--no-depth")
    return cmd


class ColabBlenderAdapter(BaseAdapter):
    """Colab Blender 3D 灰模预演适配器（路线 B，仅允许 L4/A100 且禁止自动回退 T4）。"""

    adapter_id: str = "colab_blender"
    execution_mode: str = "subprocess"
    is_paid: bool = True

    def __init__(self, studio_root: Path | None = None) -> None:
        self._studio_root = studio_root

    def _run_subprocess(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """封装 ``subprocess.run``（严禁 ``shell=True``），便于单元测试桩化注入。"""
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )

    def _resolve_runner_path(self) -> Path:
        """定位受信任 ``STUDIO_ROOT`` 下的 ``run_blender_colab.py`` 脚本路径。"""
        root = _resolve_studio_root(self._studio_root)
        runner = _ensure_within(
            root,
            Path("skills")
            / "colab-blender-previs"
            / "scripts"
            / "run_blender_colab.py",
        )
        if not runner.is_file():
            raise AdapterError(f"未找到 run_blender_colab.py 脚本: {runner}")
        return runner.resolve()

    def prepare_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        items: list[dict[str, Any]],
        profile: dict[str, Any],
    ) -> dict[str, Any]:
        """逐单元校验安全边界、GPU 与渲染参数，并原子写入 ``blender_batches.json``。"""
        proj_dir = Path(project_dir).expanduser().resolve()
        target_run_dir = Path(run_dir).expanduser().resolve()
        target_run_dir.mkdir(parents=True, exist_ok=True)
        run_id = target_run_dir.name

        # 顶层 profile 也必须立即拦截 t4 与 high_mem/high-mem
        _resolve_gpu(None, profile)

        units_doc: list[dict[str, Any]] = []
        for item in items:
            plan = _resolve_unit_plan(proj_dir, target_run_dir, run_id, item, profile)
            units_doc.append(
                {
                    "unit_id": plan["unit_id"],
                    "shot": plan["shot"],
                    "gpu": plan["gpu"],
                    "session": plan["session"],
                    "scene": plan["scene_path"].relative_to(proj_dir).as_posix(),
                    "assets_dir": (
                        plan["assets_dir_path"].relative_to(proj_dir).as_posix()
                        if plan["assets_dir_path"] is not None
                        else None
                    ),
                    "config": (
                        plan["config_path"].relative_to(proj_dir).as_posix()
                        if plan["config_path"] is not None
                        else None
                    ),
                    "params": dict(plan["params"]),
                    "expected_artifacts": [dict(a) for a in plan["expected_artifacts"]],
                }
            )

        batches_doc = {
            "adapter": self.adapter_id,
            "run_id": run_id,
            "units": units_doc,
        }
        _write_json_lf(_ensure_within(target_run_dir, "blender_batches.json"), batches_doc)
        return {
            "native_files": ["blender_batches.json"],
            "estimated_dispatches": len(items),
        }

    def execute_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        manifest: dict[str, Any],
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """预检全部单元并串行调用 ``run_blender_colab.py``，校验拷贝多产物与真实元数据。"""
        proj_dir = Path(project_dir).expanduser().resolve()
        target_run_dir = Path(run_dir).expanduser().resolve()
        run_id = str(manifest.get("run_id") or target_run_dir.name)
        batch_profile = (
            manifest.get("profile") if isinstance(manifest.get("profile"), dict) else {}
        )
        items = manifest.get("items")
        if not isinstance(items, list) or not items:
            raise AdapterError("manifest.items 不能为空")

        # 顶层 profile 预检与 runner 定位
        _resolve_gpu(None, batch_profile)
        runner_path = self._resolve_runner_path()

        # 先完成全部单元的预检与命令构造，防止后续单元非法时前置单元已消耗付费 CU
        plans: list[dict[str, Any]] = []
        commands: list[list[str]] = []
        for item in items:
            plan = _resolve_unit_plan(proj_dir, target_run_dir, run_id, item, batch_profile)
            cmd = _build_command(runner_path=runner_path, proj_dir=proj_dir, plan=plan)
            plan["cmd"] = cmd
            plans.append(plan)
            commands.append(cmd)

        if dry_run:
            dry_items = {
                plan["unit_id"]: _build_item_result(
                    item_status="succeeded",
                    provider=f"colab_{plan['gpu']}_blender",
                )
                for plan in plans
            }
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

        for plan in plans:
            uid: str = plan["unit_id"]
            gpu: str = plan["gpu"]
            provider = f"colab_{gpu}_blender"

            if abort_remaining:
                failed_count += 1
                results_items[uid] = _build_item_result(
                    item_status="failed",
                    provider=provider,
                    error="previous_unit_failed",
                )
                continue

            try:
                proc = self._run_subprocess(plan["cmd"], cwd=proj_dir)
            except subprocess.TimeoutExpired as exc:
                unknown_count += 1
                results_items[uid] = _build_item_result(
                    item_status="unknown",
                    provider=provider,
                    error=f"colab_blender_timeout:{exc.timeout}",
                )
                abort_remaining = True
                continue
            except OSError as exc:
                unknown_count += 1
                results_items[uid] = _build_item_result(
                    item_status="unknown",
                    provider=provider,
                    error=f"colab_blender_oserror:{exc}",
                )
                abort_remaining = True
                continue

            if proc.returncode != 0:
                stderr_tail = (proc.stderr or proc.stdout or "").strip()[
                    -_MAX_ERROR_TAIL_LEN:
                ]
                err_text = (
                    f"colab_blender_exit_{proc.returncode}:{stderr_tail}"
                    if stderr_tail
                    else f"colab_blender_exit_{proc.returncode}"
                )
                unknown_count += 1
                results_items[uid] = _build_item_result(
                    item_status="unknown",
                    provider=provider,
                    error=err_text,
                )
                abort_remaining = True
                continue

            shot_output_dir: Path = plan["shot_output_dir"]
            unit_raw_dir: Path = plan["unit_raw_dir"]
            expected_artifacts: list[dict[str, str]] = plan["expected_artifacts"]

            # 拷贝前先完整校验全部预期产物均存在且非空，避免写入半成品目录
            verified_pairs: list[tuple[str, str, Path, Path]] = []
            missing_name: str | None = None
            for art in expected_artifacts:
                filename = art["filename"]
                src_path = _safe_child_path(
                    shot_output_dir, filename, label="artifact filename"
                )
                dst_path = _safe_child_path(
                    unit_raw_dir, filename, label="artifact filename"
                )
                if not src_path.is_file() or src_path.stat().st_size == 0:
                    missing_name = filename
                    break
                verified_pairs.append((art["id"], filename, src_path, dst_path))

            if missing_name is not None:
                failed_count += 1
                results_items[uid] = _build_item_result(
                    item_status="failed",
                    provider=provider,
                    error=f"missing_or_empty_output:{missing_name}",
                )
                continue

            raw_outputs: dict[str, str] = {}
            for art_id, filename, src_path, dst_path in verified_pairs:
                _atomic_copy_file(src_path, dst_path)
                raw_outputs[art_id] = (Path("raw") / uid / filename).as_posix()

            # 读取 render.meta.json（若存在）并原样保留真实关键字段，不编造 seed / model
            src_meta = _ensure_within(shot_output_dir, "render.meta.json")
            raw_meta: dict[str, Any] = {}
            if src_meta.is_file():
                try:
                    parsed = json.loads(src_meta.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        raw_meta = dict(parsed)
                except (OSError, json.JSONDecodeError):
                    raw_meta = {}

            raw_meta.setdefault("shot", plan["shot"])
            raw_meta.setdefault("gpu", gpu)
            raw_meta["adapter"] = self.adapter_id
            raw_meta["provider"] = provider

            raw_model = raw_meta.get("model")
            model = raw_model if isinstance(raw_model, str) and raw_model else None
            raw_seed = raw_meta.get("seed")
            seed = (
                raw_seed
                if isinstance(raw_seed, int) and not isinstance(raw_seed, bool)
                else None
            )
            raw_meta["model"] = model
            raw_meta["seed"] = seed

            dst_meta = _ensure_within(unit_raw_dir, "raw.meta.json")
            _write_json_lf(dst_meta, raw_meta)
            raw_meta_rel = (Path("raw") / uid / "raw.meta.json").as_posix()

            succeeded_count += 1
            results_items[uid] = _build_item_result(
                item_status="succeeded",
                provider=provider,
                model=model,
                seed=seed,
                full_prompt=None,
                raw_outputs=raw_outputs,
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
