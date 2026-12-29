"""本地 FFmpeg 后期合成执行适配器（``local_ffmpeg``）。

本模块仅依赖 Python 3.11+ 标准库，实现视频片段拼接、3D LUT 调色、音频响度归一化
（``loudnorm``）以及品牌 Logo / 标题 / 副标题叠加（``overlay`` / ``drawtext``）。

安全与契约要点：
- 所有输入/输出路径经 ``Path.resolve().is_relative_to()`` 严格校验，拒绝路径穿越与缺失文件；
- 严禁使用 ``shell=True``，所有 FFmpeg 命令以 argv ``list[str]`` 形式传给 ``subprocess.run``；
- 对 filtergraph 文本与文件路径执行严格转义，拒绝空字节 ``\\x00``，防止滤镜语法注入；
- 零费用本地确定性工具（``is_paid = False``）：执行失败统一标记为 ``failed``，不计入付费 ``unknown``；
- 绝不编造 ``model`` 或 ``seed`` 元数据，统一保留 ``None``；
- ``execute_batch`` 始终从 ``manifest["items"]`` 重新校验并编译命令，不盲信外部修改过的 ``ffmpeg_plan.json``。
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .base import AdapterError, BaseAdapter

_ALLOWED_POSITIONS: frozenset[str] = frozenset(
    {
        "bottom_center",
        "top_center",
        "top_left",
        "top_right",
        "bottom_left",
        "bottom_right",
        "center",
        "center_lower",
    }
)

_DEFAULT_POSITION = "bottom_center"
_DEFAULT_TARGET_LUFS = -14.0
_MIN_TARGET_LUFS = -30.0
_MAX_TARGET_LUFS = -5.0
_DEFAULT_TIMEOUT_SEC = 300.0
_MAX_ERROR_TAIL_LEN = 400

_DEFAULT_PRIMARY_ARTIFACT: dict[str, str] = {
    "id": "primary",
    "role": "primary",
    "filename": "primary.mp4",
    "media_type": "video/mp4",
}

# drawtext 主标题 / 副标题位置表达式映射
_DRAWTEXT_HEADLINE_POS: dict[str, str] = {
    "bottom_center": "x=(w-text_w)/2:y=h-th-96",
    "top_center": "x=(w-text_w)/2:y=56",
    "top_left": "x=48:y=56",
    "top_right": "x=w-tw-48:y=56",
    "bottom_left": "x=48:y=h-th-96",
    "bottom_right": "x=w-tw-48:y=h-th-96",
    "center": "x=(w-text_w)/2:y=(h-text_h)/2-20",
    "center_lower": "x=(w-text_w)/2:y=h*0.72",
}

_DRAWTEXT_SUBLINE_POS: dict[str, str] = {
    "bottom_center": "x=(w-text_w)/2:y=h-th-52",
    "top_center": "x=(w-text_w)/2:y=108",
    "top_left": "x=48:y=108",
    "top_right": "x=w-tw-48:y=108",
    "bottom_left": "x=48:y=h-th-52",
    "bottom_right": "x=w-tw-48:y=h-th-52",
    "center": "x=(w-text_w)/2:y=(h-text_h)/2+30",
    "center_lower": "x=(w-text_w)/2:y=h*0.72+52",
}

# Logo 叠加滤镜位置表达式映射
_OVERLAY_LOGO_POS: dict[str, str] = {
    "bottom_center": "(W-w)/2:H-h-48",
    "top_center": "(W-w)/2:48",
    "top_left": "48:48",
    "top_right": "W-w-48:48",
    "bottom_left": "48:H-h-48",
    "bottom_right": "W-w-48:H-h-48",
    "center": "(W-w)/2:(H-h)/2",
    "center_lower": "(W-w)/2:H*0.72-h/2",
}


def _ensure_within(root: Path, target: str | Path) -> Path:
    """校验目标路径解析后严格位于 ``root`` 目录内，防止路径穿越与空字节注入。"""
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


def _safe_child_path(base_dir: Path, relative_name: str, label: str) -> Path:
    """校验相对文件名不越出目标目录且不指向目录本身。"""
    if not isinstance(relative_name, str) or not relative_name.strip() or "\x00" in relative_name:
        raise AdapterError(f"非法的{label}: {relative_name!r}")
    base_resolved = base_dir.resolve()
    candidate = _ensure_within(base_resolved, relative_name)
    if candidate == base_resolved:
        raise AdapterError(f"{label}不能指向目录本身: {relative_name!r}")
    return candidate


def _safe_unit_dir(raw_root: Path, unit_id: str) -> Path:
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
    return _safe_child_path(raw_root, unit_id, label="unit_id")


def _validate_existing_input_file(proj_dir: Path, raw_path: Any, label: str) -> Path:
    """校验输入文件路径位于项目目录内且真实存在为普通文件。"""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise AdapterError(f"{label} 必须是非空字符串路径: {raw_path!r}")
    proj_resolved = proj_dir.resolve()
    resolved = _ensure_within(proj_resolved, raw_path)
    if resolved == proj_resolved or not resolved.is_file():
        raise AdapterError(f"{label} 引用的文件不存在: {raw_path!r}")
    return resolved


def _escape_filter_value(value: str) -> str:
    """对 FFmpeg filtergraph 选项值执行严格转义，防止语法破坏与注入。"""
    if not isinstance(value, str):
        raise AdapterError(f"filter 文本必须是字符串: {value!r}")
    if "\x00" in value:
        raise AdapterError("filter 文本包含非法空字节 \\x00")
    # 换行统一替换为空格，避免破坏单行 filtergraph 参数结构
    sanitized = value.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    # 必须最先转义反斜杠，以免二次转义后续生成的转义前缀；
    # 单引号包裹场景下将 ' 替换为 '\'' 以匹配 FFmpeg av_get_token 规则
    return (
        sanitized.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "'\\''")
        .replace(",", "\\,")
        .replace(";", "\\;")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )


def _escape_filter_path(path: Path) -> str:
    """将路径规范化为 POSIX 绝对路径后执行 FFmpeg filter 转义（覆盖 Windows 盘符冒号）。"""
    return _escape_filter_value(path.resolve().as_posix())


def _is_finite_number(value: Any) -> bool:
    """判断值是否为非布尔有限数值（``int`` 或 ``float``）。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _format_num(value: float) -> str:
    """将浮点数格式化为无科学计数法且去除多余尾零的紧凑字符串。"""
    text = f"{float(value):.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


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


def _get_options(profile: dict[str, Any] | None) -> dict[str, Any]:
    """安全提取 ``profile['options']`` 字典。"""
    if not isinstance(profile, dict):
        return {}
    options = profile.get("options")
    return options if isinstance(options, dict) else {}


def _resolve_timeout_sec(profile: dict[str, Any] | None) -> float:
    """从引擎配置提取并校验 ``timeout_sec``（默认 300 秒，须为有限正数）。"""
    options = _get_options(profile)
    raw = options.get("timeout_sec")
    if raw is None:
        return _DEFAULT_TIMEOUT_SEC
    if not _is_finite_number(raw) or float(raw) <= 0.0:
        raise AdapterError(f"timeout_sec 必须是有限正数: {raw!r}")
    return float(raw)


def _resolve_target_lufs(params: dict[str, Any], profile: dict[str, Any] | None) -> float:
    """按 params -> profile.options -> 默认值 -14.0 解析并校验 ``target_lufs``。"""
    options = _get_options(profile)
    if "target_lufs" in params and params["target_lufs"] is not None:
        raw = params["target_lufs"]
    elif "target_lufs" in options and options["target_lufs"] is not None:
        raw = options["target_lufs"]
    else:
        raw = _DEFAULT_TARGET_LUFS

    if not _is_finite_number(raw):
        raise AdapterError(f"target_lufs 必须是有限非布尔数值: {raw!r}")
    value = float(raw)
    if value < _MIN_TARGET_LUFS or value > _MAX_TARGET_LUFS:
        raise AdapterError(
            f"target_lufs 超出允许范围 [{_MIN_TARGET_LUFS}, {_MAX_TARGET_LUFS}]: {raw!r}"
        )
    return value


def _resolve_clips(proj_dir: Path, inputs: dict[str, Any], unit_id: str) -> list[Path]:
    """校验并解析输入视频片段列表（兼容单视频 ``inputs.video`` 别名）。"""
    if "clips" in inputs and inputs["clips"] is not None:
        raw_clips = inputs["clips"]
        if not isinstance(raw_clips, list) or not raw_clips:
            raise AdapterError(f"单元 {unit_id!r} 的 inputs.clips 必须是非空路径列表")
        return [
            _validate_existing_input_file(proj_dir, entry, label=f"单元 {unit_id!r} clips[{idx}]")
            for idx, entry in enumerate(raw_clips)
        ]

    if "video" in inputs and inputs["video"] is not None:
        return [
            _validate_existing_input_file(proj_dir, inputs["video"], label=f"单元 {unit_id!r} video")
        ]

    raise AdapterError(f"单元 {unit_id!r} 缺少非空的 inputs.clips（或 inputs.video）")


def _resolve_overlays(
    proj_dir: Path, params: dict[str, Any], unit_id: str
) -> list[dict[str, Any]]:
    """校验并归一化 ``params.overlays``（或单字典 ``params.overlay``）。"""
    raw_overlays = params.get("overlays")
    raw_single = params.get("overlay")

    if raw_overlays is not None:
        if not isinstance(raw_overlays, list):
            raise AdapterError(f"单元 {unit_id!r} 的 params.overlays 必须是字典列表")
        raw_list = raw_overlays
    elif raw_single is not None:
        if not isinstance(raw_single, dict):
            raise AdapterError(f"单元 {unit_id!r} 的 params.overlay 必须是字典")
        raw_list = [raw_single]
    else:
        return []

    resolved: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_list):
        if not isinstance(entry, dict):
            raise AdapterError(f"单元 {unit_id!r} 的 overlays[{idx}] 必须是字典")

        position = entry.get("position", _DEFAULT_POSITION)
        if position is None:
            position = _DEFAULT_POSITION
        if not isinstance(position, str) or position not in _ALLOWED_POSITIONS:
            raise AdapterError(
                f"单元 {unit_id!r} 的 overlays[{idx}].position 非法: {position!r}"
            )

        headline = entry.get("headline")
        if headline is not None:
            if not isinstance(headline, str):
                raise AdapterError(f"单元 {unit_id!r} 的 overlays[{idx}].headline 必须是字符串")
            if "\x00" in headline:
                raise AdapterError(f"单元 {unit_id!r} 的 overlays[{idx}].headline 包含非法空字节")

        subline = entry.get("subline")
        if subline is not None:
            if not isinstance(subline, str):
                raise AdapterError(f"单元 {unit_id!r} 的 overlays[{idx}].subline 必须是字符串")
            if "\x00" in subline:
                raise AdapterError(f"单元 {unit_id!r} 的 overlays[{idx}].subline 包含非法空字节")

        logo_path: Path | None = None
        if entry.get("logo_path") is not None:
            logo_path = _validate_existing_input_file(
                proj_dir,
                entry["logo_path"],
                label=f"单元 {unit_id!r} overlays[{idx}].logo_path",
            )

        in_sec_raw = entry.get("in_sec")
        out_sec_raw = entry.get("out_sec")
        in_sec: float | None = None
        out_sec: float | None = None

        if in_sec_raw is not None:
            if not _is_finite_number(in_sec_raw) or float(in_sec_raw) < 0.0:
                raise AdapterError(
                    f"单元 {unit_id!r} 的 overlays[{idx}].in_sec 必须为 >= 0 的有限非布尔数值: {in_sec_raw!r}"
                )
            in_sec = float(in_sec_raw)

        if out_sec_raw is not None:
            if not _is_finite_number(out_sec_raw) or float(out_sec_raw) < 0.0:
                raise AdapterError(
                    f"单元 {unit_id!r} 的 overlays[{idx}].out_sec 必须为 >= 0 的有限非布尔数值: {out_sec_raw!r}"
                )
            out_sec = float(out_sec_raw)

        if in_sec is not None and out_sec is not None and not (0.0 <= in_sec < out_sec):
            raise AdapterError(
                f"单元 {unit_id!r} 的 overlays[{idx}] 时间区间非法（要求 0 <= in_sec < out_sec）: "
                f"in_sec={in_sec_raw!r}, out_sec={out_sec_raw!r}"
            )

        resolved.append(
            {
                "headline": headline if headline else None,
                "subline": subline if subline else None,
                "logo_path": logo_path,
                "position": position,
                "in_sec": in_sec,
                "out_sec": out_sec,
            }
        )
    return resolved


def _build_enable_clause(in_sec: float | None, out_sec: float | None) -> str:
    """根据 ``in_sec`` 与 ``out_sec`` 构造 FFmpeg ``:enable='...'`` 片段。"""
    if in_sec is not None and out_sec is not None:
        return f":enable='between(t,{_format_num(in_sec)},{_format_num(out_sec)})'"
    if in_sec is not None:
        return f":enable='gte(t,{_format_num(in_sec)})'"
    if out_sec is not None:
        return f":enable='lte(t,{_format_num(out_sec)})'"
    return ""


def _pick_primary_artifact(item: dict[str, Any]) -> dict[str, Any]:
    """选择主预期产物定义（优先 ``role == 'primary'``，默认 ``primary.mp4``）。"""
    expected = item.get("expected_artifacts")
    if isinstance(expected, list) and expected:
        for art in expected:
            if isinstance(art, dict) and art.get("role") == "primary":
                return art
        if isinstance(expected[0], dict):
            return expected[0]
    return dict(_DEFAULT_PRIMARY_ARTIFACT)


def _compile_unit_command(
    proj_dir: Path,
    run_dir: Path,
    item: dict[str, Any],
    default_profile: dict[str, Any] | None,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> dict[str, Any]:
    """校验单元输入并编译完整 FFmpeg argv 命令与元数据摘要。"""
    unit_id = str(item.get("unit_id") or "")
    unit_raw_dir = _safe_unit_dir(run_dir / "raw", unit_id)

    art_spec = _pick_primary_artifact(item)
    artifact_id = str(art_spec.get("id") or "primary")
    primary_filename = str(art_spec.get("filename") or f"{artifact_id}.mp4")
    output_path = _safe_child_path(unit_raw_dir, primary_filename, label="artifact filename")
    if output_path.parent == unit_raw_dir.resolve() and output_path.name.lower() == "raw.meta.json":
        raise AdapterError(f"产物文件名不得使用保留文件名: {primary_filename!r}")

    spec_pro = item.get("spec_pro")
    if not isinstance(spec_pro, dict):
        raise AdapterError(f"单元 {unit_id!r} 的 spec_pro 必须是字典")
    inputs = spec_pro.get("inputs")
    if not isinstance(inputs, dict):
        raise AdapterError(f"单元 {unit_id!r} 的 spec_pro.inputs 必须是字典")
    params = spec_pro.get("params")
    if params is None:
        params = {}
    elif not isinstance(params, dict):
        raise AdapterError(f"单元 {unit_id!r} 的 spec_pro.params 必须是字典")

    effective_profile = (
        item.get("profile") if isinstance(item.get("profile"), dict) else default_profile
    )
    timeout_sec = _resolve_timeout_sec(effective_profile)
    target_lufs = _resolve_target_lufs(params, effective_profile)
    clip_paths = _resolve_clips(proj_dir, inputs, unit_id)

    audio_path: Path | None = None
    if inputs.get("audio_track") is not None:
        audio_path = _validate_existing_input_file(
            proj_dir, inputs["audio_track"], label=f"单元 {unit_id!r} audio_track"
        )

    raw_lut = inputs.get("lut_path") if inputs.get("lut_path") is not None else params.get("lut_path")
    lut_path: Path | None = None
    if raw_lut is not None:
        lut_path = _validate_existing_input_file(
            proj_dir, raw_lut, label=f"单元 {unit_id!r} lut_path"
        )

    overlays = _resolve_overlays(proj_dir, params, unit_id)

    # 1. 按固定顺序构造输入参数：clips -> audio_track -> overlay logo_path
    cmd: list[str] = [ffmpeg_bin, "-y"]
    for clip_path in clip_paths:
        cmd.extend(["-i", str(clip_path.resolve())])

    next_input_idx = len(clip_paths)
    audio_input_idx: int | None = None
    if audio_path is not None:
        audio_input_idx = next_input_idx
        cmd.extend(["-i", str(audio_path.resolve())])
        next_input_idx += 1

    logo_input_indices: dict[int, int] = {}
    for ov_idx, ov in enumerate(overlays):
        if ov["logo_path"] is not None:
            logo_input_indices[ov_idx] = next_input_idx
            cmd.extend(["-i", str(ov["logo_path"].resolve())])
            next_input_idx += 1

    # 2. 构造视频与音频滤镜链
    video_filters: list[str] = []
    if len(clip_paths) > 1:
        concat_inputs = "".join(f"[{idx}:v]" for idx in range(len(clip_paths)))
        video_filters.append(f"{concat_inputs}concat=n={len(clip_paths)}:v=1:a=0[vcat]")
        current_v = "[vcat]"
    else:
        current_v = "[0:v]"

    step = 0
    if lut_path is not None:
        escaped_lut = _escape_filter_path(lut_path)
        next_v = f"[v{step}]"
        video_filters.append(f"{current_v}lut3d=file='{escaped_lut}'{next_v}")
        current_v = next_v
        step += 1

    for ov_idx, ov in enumerate(overlays):
        enable_clause = _build_enable_clause(ov["in_sec"], ov["out_sec"])
        pos = ov["position"]

        if ov_idx in logo_input_indices:
            logo_idx = logo_input_indices[ov_idx]
            logo_pos = _OVERLAY_LOGO_POS[pos]
            next_v = f"[v{step}]"
            video_filters.append(f"{current_v}[{logo_idx}:v]overlay={logo_pos}{enable_clause}{next_v}")
            current_v = next_v
            step += 1

        if ov["headline"] is not None:
            escaped_headline = _escape_filter_value(ov["headline"])
            head_pos = _DRAWTEXT_HEADLINE_POS[pos]
            next_v = f"[v{step}]"
            video_filters.append(
                f"{current_v}drawtext=text='{escaped_headline}':{head_pos}"
                f":fontsize=42:fontcolor=white{enable_clause}:expansion=none{next_v}"
            )
            current_v = next_v
            step += 1

        if ov["subline"] is not None:
            escaped_subline = _escape_filter_value(ov["subline"])
            sub_pos = _DRAWTEXT_SUBLINE_POS[pos]
            next_v = f"[v{step}]"
            video_filters.append(
                f"{current_v}drawtext=text='{escaped_subline}':{sub_pos}"
                f":fontsize=26:fontcolor=white@0.88{enable_clause}:expansion=none{next_v}"
            )
            current_v = next_v
            step += 1

    filter_parts: list[str] = []
    if video_filters:
        # 将最后一个视频滤镜输出标签重命名为 [vout]
        last_expr = video_filters[-1]
        if last_expr.endswith(current_v):
            video_filters[-1] = last_expr[: -len(current_v)] + "[vout]"
        filter_parts.extend(video_filters)
    elif audio_input_idx is not None:
        # 仅包含音频滤镜时显式通过 null 产出 [vout]，保持 -map [vout] 一致
        filter_parts.append("[0:v]null[vout]")

    if audio_input_idx is not None:
        filter_parts.append(
            f"[{audio_input_idx}:a]loudnorm=I={_format_num(target_lufs)}:TP=-1.5:LRA=11[aout]"
        )

    if filter_parts:
        cmd.extend(["-filter_complex", ";".join(filter_parts), "-map", "[vout]"])
    else:
        cmd.extend(["-map", "0:v:0"])

    if audio_input_idx is not None:
        cmd.extend(["-map", "[aout]"])

    cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p"])
    if audio_input_idx is not None:
        cmd.extend(["-c:a", "aac", "-shortest"])

    cmd.append(str(output_path.resolve()))

    return {
        "unit_id": unit_id,
        "artifact_id": artifact_id,
        "primary_filename": primary_filename,
        "unit_raw_dir": unit_raw_dir,
        "output_path": output_path,
        "timeout_sec": timeout_sec,
        "prompt": spec_pro.get("prompt"),
        "command": cmd,
        "resolved": {
            "target_lufs": target_lufs,
            "clips_count": len(clip_paths),
            "has_audio": audio_path is not None,
            "has_lut": lut_path is not None,
            "overlay_count": len(overlays),
        },
    }


def _build_item_result(
    *,
    item_status: str,
    raw_outputs: dict[str, str] | None = None,
    raw_meta_path: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """构造符合 ``BaseAdapter.execute_batch`` 契约的单单元结果字典。"""
    return {
        "item_status": item_status,
        "provider": "local_ffmpeg",
        "model": None,
        "seed": None,
        "raw_outputs": raw_outputs if raw_outputs is not None else {},
        "raw_meta_path": raw_meta_path,
        "error": error,
    }


class LocalFfmpegAdapter(BaseAdapter):
    """基于本机 FFmpeg 子进程的零费用后期合成适配器。"""

    adapter_id: str = "local_ffmpeg"
    execution_mode: str = "subprocess"
    is_paid: bool = False

    def _which_ffmpeg(self) -> str | None:
        """定位本机 ``ffmpeg`` 可执行文件路径；可被测试桩替换。"""
        return shutil.which("ffmpeg")

    def _run_subprocess(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """封装 ``subprocess.run``（严禁 ``shell=True``），便于离线单元测试打桩。"""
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

    def prepare_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        items: list[dict[str, Any]],
        profile: dict[str, Any],
    ) -> dict[str, Any]:
        """预检输入并编译 FFmpeg 命令计划，原子写入 ``run_dir / "ffmpeg_plan.json"``。"""
        proj_dir = Path(project_dir).expanduser().resolve()
        target_run_dir = Path(run_dir).expanduser().resolve()
        target_run_dir.mkdir(parents=True, exist_ok=True)

        compiled_units: list[dict[str, Any]] = []
        for item in items:
            compiled = _compile_unit_command(
                proj_dir,
                target_run_dir,
                item,
                profile,
                ffmpeg_bin="ffmpeg",
            )
            compiled_units.append(
                {
                    "unit_id": compiled["unit_id"],
                    "artifact_id": compiled["artifact_id"],
                    "output_filename": compiled["primary_filename"],
                    "timeout_sec": compiled["timeout_sec"],
                    "command": compiled["command"],
                    "resolved": compiled["resolved"],
                }
            )

        plan_doc = {
            "adapter": self.adapter_id,
            "execution_mode": self.execution_mode,
            "units": compiled_units,
        }
        _write_json_lf(_ensure_within(target_run_dir, "ffmpeg_plan.json"), plan_doc)
        return {
            "native_files": ["ffmpeg_plan.json"],
            "estimated_dispatches": len(items),
        }

    def execute_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        manifest: dict[str, Any],
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """从 ``manifest["items"]`` 重新校验并编译命令后执行 FFmpeg 后期合成。"""
        proj_dir = Path(project_dir).expanduser().resolve()
        target_run_dir = Path(run_dir).expanduser().resolve()
        default_profile = manifest.get("profile") if isinstance(manifest.get("profile"), dict) else {}
        items = manifest.get("items") or []

        # 始终从 manifest 重新按安全边界编译，绝不信任外部可能被篡改的 ffmpeg_plan.json
        compiled_list = [
            _compile_unit_command(
                proj_dir,
                target_run_dir,
                item,
                default_profile,
                ffmpeg_bin="ffmpeg",
            )
            for item in items
        ]
        commands = [list(c["command"]) for c in compiled_list]

        if dry_run:
            return {
                "status": "dry_run",
                "commands": commands,
                "items": {
                    c["unit_id"]: _build_item_result(item_status="succeeded")
                    for c in compiled_list
                },
            }

        ffmpeg_bin = self._which_ffmpeg()
        if not ffmpeg_bin:
            return {
                "status": "failed",
                "commands": commands,
                "items": {
                    c["unit_id"]: _build_item_result(
                        item_status="failed",
                        error="ffmpeg_not_found",
                    )
                    for c in compiled_list
                },
            }

        resolved_commands: list[list[str]] = []
        results_items: dict[str, dict[str, Any]] = {}
        succeeded_count = 0
        failed_count = 0

        for compiled in compiled_list:
            unit_id: str = compiled["unit_id"]
            artifact_id: str = compiled["artifact_id"]
            primary_filename: str = compiled["primary_filename"]
            unit_raw_dir: Path = compiled["unit_raw_dir"]
            output_path: Path = compiled["output_path"]
            timeout_sec: float = compiled["timeout_sec"]

            cmd = [ffmpeg_bin, *compiled["command"][1:]]
            resolved_commands.append(cmd)

            output_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                proc = self._run_subprocess(cmd, cwd=proj_dir, timeout=timeout_sec)
            except subprocess.TimeoutExpired as exc:
                failed_count += 1
                results_items[unit_id] = _build_item_result(
                    item_status="failed",
                    error=f"ffmpeg_timeout:{exc.timeout}",
                )
                continue
            except OSError as exc:
                failed_count += 1
                results_items[unit_id] = _build_item_result(
                    item_status="failed",
                    error=f"ffmpeg_oserror:{exc}",
                )
                continue

            if proc.returncode != 0:
                raw_tail = (proc.stderr or proc.stdout or "").strip()
                tail = raw_tail[-_MAX_ERROR_TAIL_LEN:]
                err_msg = f"ffmpeg_exit_{proc.returncode}:{tail}" if tail else f"ffmpeg_exit_{proc.returncode}"
                failed_count += 1
                results_items[unit_id] = _build_item_result(
                    item_status="failed",
                    error=err_msg,
                )
                continue

            if not output_path.is_file() or output_path.stat().st_size == 0:
                failed_count += 1
                results_items[unit_id] = _build_item_result(
                    item_status="failed",
                    error=f"missing_or_empty_output:{primary_filename}",
                )
                continue

            raw_meta = {
                "id": unit_id,
                "provider": "local_ffmpeg",
                "model": None,
                "seed": None,
                "prompt": compiled["prompt"],
                "command": cmd,
                "resolved": compiled["resolved"],
                "generated_at": datetime.now(timezone.utc).isoformat(),
            }
            raw_meta_file = _ensure_within(unit_raw_dir, "raw.meta.json")
            _write_json_lf(raw_meta_file, raw_meta)

            succeeded_count += 1
            results_items[unit_id] = _build_item_result(
                item_status="succeeded",
                raw_outputs={artifact_id: (Path("raw") / unit_id / primary_filename).as_posix()},
                raw_meta_path=(Path("raw") / unit_id / "raw.meta.json").as_posix(),
                error=None,
            )

        if failed_count == 0 and succeeded_count > 0:
            overall_status = "succeeded"
        elif succeeded_count == 0:
            overall_status = "failed"
        else:
            overall_status = "partial_succeeded"

        return {
            "status": overall_status,
            "commands": resolved_commands,
            "items": results_items,
        }
