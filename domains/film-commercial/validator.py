"""产品广告领域（film-commercial）专属结构与红线校验插件。

由受信任的 ``contract.validate_project`` 从 ``STUDIO_ROOT/domains/film-commercial/validator.py``
动态加载，仅依赖 Python 3.11+ 标准库及 ``studio_paths`` 路径边界工具。
"""

from __future__ import annotations

import math
import re
import sys
from pathlib import Path
from typing import Any

try:
    from studio_paths import SecurityError, ensure_within
except ImportError:
    _scripts_dir = str(
        Path(__file__).resolve().parents[2] / "skills" / "studio-orchestrator" / "scripts"
    )
    if _scripts_dir not in sys.path:
        sys.path.insert(0, _scripts_dir)
    from studio_paths import SecurityError, ensure_within

# 显式禁止在生成提示词中要求模型渲染 Logo、小号营销文字、水印、二维码或价格标签
_FORBIDDEN_PROMPT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\brender\s+(?:the\s+|a\s+|brand\s+|small\s+)*(?:logo|small\s+text|headline(?:\s+text)?|price(?:\s+tag)?|qr\s*code)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\badd\s+(?:the\s+|a\s+|brand\s+)*(?:logo|watermark|headline(?:\s+text)?|price\s+tag|qr\s*code)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bdraw\s+(?:the\s+|a\s+|brand\s+)*(?:text|small\s+text|logo|qr\s*code)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"渲染\s*(?:品牌\s*)?(?:logo|小号?文字|文字|标题文字|二维码|价格标签)",
        re.IGNORECASE,
    ),
    re.compile(
        r"画上\s*(?:品牌\s*)?(?:logo|小号?文字|文字|标题文字|二维码)",
        re.IGNORECASE,
    ),
    re.compile(
        r"生成\s*(?:二维码|品牌\s*logo)",
        re.IGNORECASE,
    ),
    re.compile(r"价格标签"),
)

# 切分句子的标点与转折词边界，防止前一句的否定词误掩盖后一句的正向违禁指令
_CLAUSE_BOUNDARY_RE = re.compile(r"[,;.!?\n，；。！？]|\bbut\b|\bhowever\b|但是|但|而是", re.IGNORECASE)

# 紧邻命中片段之前的英文否定前缀
_EN_NEGATION_RE = re.compile(
    r"(?:^|\b)(?:no|not|never|without|avoid|don't|do\s+not|cannot|can't)\s+"
    r"(?:ever\s+|directly\s+|explicitly\s+)?$",
    re.IGNORECASE,
)

# 紧邻命中片段之前的中文否定前缀（避免裸用“不”导致“不错”等词误判，并容许衔接动作动词以放行“不要渲染价格标签”等）
_ZH_NEGATION_RE = re.compile(
    r"(?:不要|禁止|严禁|不得|切勿|避免|不能|不可|无需|无须|不含|请勿|绝不|决不|不准|不许|没有|无)\s*"
    r"(?:在?(?:画面|图片|图|镜头|角落|底部|顶部|右上角|左上角|右下角|左下角)中?)?"
    r"(?:直接|强行|自行|额外|再)?"
    r"(?:渲染|画上|添加|增加|加上|生成|出现|显示|展示|绘制|印上|贴上|标注)?\s*$"
)


def _is_finite_number(value: Any) -> bool:
    """判断值是否为有限数值（显式排除 bool）。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_negated_match(text: str, match_start: int) -> bool:
    """判断违禁匹配是否紧跟在同一子句的显式否定修饰之后。"""
    prefix_window = text[:match_start]
    boundaries = list(_CLAUSE_BOUNDARY_RE.finditer(prefix_window))
    clause_prefix = prefix_window[boundaries[-1].end() :] if boundaries else prefix_window
    return bool(
        _EN_NEGATION_RE.search(clause_prefix) or _ZH_NEGATION_RE.search(clause_prefix)
    )


def _check_prompt_red_lines(unit_id: str, prompt: str, errors: list[str]) -> None:
    """校验提示词不得要求生图模型直接渲染 Logo、小字、水印、二维码或价格标签。"""
    for pattern in _FORBIDDEN_PROMPT_PATTERNS:
        for match in pattern.finditer(prompt):
            if _is_negated_match(prompt, match.start()):
                continue
            errors.append(
                f"单元 {unit_id!r} 的 prompt 触犯商业广告红线（禁止要求模型直接渲染 {match.group(0)!r}），"
                "请剥离至 ext.commercial.overlay 后期合成"
            )
            return


def _check_single_image_edit_inputs(
    unit_id: str,
    spec_pro: dict[str, Any],
    errors: list[str],
) -> None:
    """校验 single_image_edit 必须提供非空 inputs.image 且禁用双参考人物替换槽位。"""
    inputs = spec_pro.get("inputs")
    if not isinstance(inputs, dict):
        errors.append(
            f"单元 {unit_id!r} 使用 single_image_edit 能力时 spec_pro.inputs 必须是包含非空字符串 'image' 的字典对象"
        )
        return

    image = inputs.get("image")
    if not isinstance(image, str) or not image.strip():
        errors.append(
            f"单元 {unit_id!r} 使用 single_image_edit 能力时必须提供非空字符串 spec_pro.inputs.image"
        )

    for forbidden_key in ("ref_image", "ref_images"):
        if forbidden_key in inputs and inputs.get(forbidden_key) not in (None, "", []):
            errors.append(
                f"单元 {unit_id!r} 的 single_image_edit 不允许携带 {forbidden_key!r}"
                "（person_swap_edit 双参考模式禁止用于商品单图编辑）"
            )


def _check_overlay(
    project_dir: Path,
    unit_id: str,
    overlay: Any,
    valid_ref_ids: set[str],
    errors: list[str],
) -> None:
    """校验 ext.commercial.overlay 的素材引用、旧路径越界及时间区间合法性。"""
    if not isinstance(overlay, dict):
        return

    logo_ref_id = overlay.get("logo_ref_id")
    if isinstance(logo_ref_id, str) and logo_ref_id.strip():
        if logo_ref_id not in valid_ref_ids:
            errors.append(
                f"单元 {unit_id!r} 的 ext.commercial.overlay.logo_ref_id 未在 "
                f"assets_bible.reference_assets 中登记: {logo_ref_id!r}"
            )

    logo_path = overlay.get("logo_path")
    if isinstance(logo_path, str) and logo_path.strip():
        try:
            ensure_within(project_dir, logo_path)
        except SecurityError as exc:
            errors.append(
                f"单元 {unit_id!r} 的 ext.commercial.overlay.logo_path 越界 {logo_path!r}: {exc}"
            )

    has_in = "in_sec" in overlay and overlay["in_sec"] is not None
    has_out = "out_sec" in overlay and overlay["out_sec"] is not None
    if has_in and not has_out:
        in_sec = overlay["in_sec"]
        if not (_is_finite_number(in_sec) and in_sec >= 0):
            errors.append(
                f"单元 {unit_id!r} 的 ext.commercial.overlay.in_sec 非法: "
                f"in_sec={in_sec!r}（须为大于等于 0 的有限数值）"
            )
    elif has_out and not has_in:
        out_sec = overlay["out_sec"]
        if not (_is_finite_number(out_sec) and out_sec >= 0):
            errors.append(
                f"单元 {unit_id!r} 的 ext.commercial.overlay.out_sec 非法: "
                f"out_sec={out_sec!r}（须为大于等于 0 的有限数值）"
            )
    elif has_in and has_out:
        in_sec = overlay["in_sec"]
        out_sec = overlay["out_sec"]
        if not _is_finite_number(in_sec) or not _is_finite_number(out_sec):
            errors.append(
                f"单元 {unit_id!r} 的 ext.commercial.overlay 时间参数必须是有限数值: "
                f"in_sec={in_sec!r}, out_sec={out_sec!r}"
            )
        elif not (0 <= in_sec < out_sec):
            errors.append(
                f"单元 {unit_id!r} 的 ext.commercial.overlay 时间区间非法: "
                f"in_sec={in_sec!r}, out_sec={out_sec!r}（须满足 0 <= in_sec < out_sec）"
            )


def validate_domain(
    project_dir: Path,
    project: dict[str, Any],
    bible: dict[str, Any],
    domain: dict[str, Any],
) -> list[str]:
    """执行 film-commercial 领域专属校验并返回错误消息列表。"""
    del domain  # 当前规则基于双契约本身校验，保留参数满足受信任钩子签名
    errors: list[str] = []
    proj_dir = Path(project_dir)

    ref_assets = bible.get("reference_assets")
    valid_ref_ids = (
        {
            asset["id"]
            for asset in ref_assets
            if isinstance(asset, dict) and isinstance(asset.get("id"), str) and asset["id"]
        }
        if isinstance(ref_assets, list)
        else set()
    )

    units = project.get("units")
    if not isinstance(units, list):
        return errors

    for idx, unit in enumerate(units):
        if not isinstance(unit, dict):
            continue
        unit_id = str(unit.get("id", f"#{idx}"))
        spec_pro = unit.get("spec_pro")
        if isinstance(spec_pro, dict):
            prompt = spec_pro.get("prompt", "")
            if isinstance(prompt, str) and prompt:
                _check_prompt_red_lines(unit_id, prompt, errors)
            if spec_pro.get("capability") == "single_image_edit":
                _check_single_image_edit_inputs(unit_id, spec_pro, errors)

        ext = unit.get("ext")
        if isinstance(ext, dict):
            commercial = ext.get("commercial")
            if isinstance(commercial, dict) and "overlay" in commercial:
                _check_overlay(proj_dir, unit_id, commercial.get("overlay"), valid_ref_ids, errors)

    return errors
