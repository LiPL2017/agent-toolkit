"""剧情短片领域（film-narrative）专属结构与叙事连贯性校验插件。

由受信任的 ``contract.validate_project`` 从 ``STUDIO_ROOT/domains/film-narrative/validator.py``
动态加载，仅依赖 Python 3.11+ 标准库。
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

# 允许的视线方向枚举
_VALID_EYELINES: frozenset[str] = frozenset(
    {"left", "right", "center", "offscreen_left", "offscreen_right"}
)

# 允许的 180° 轴线机位侧枚举
_VALID_AXIS_SIDES: frozenset[str] = frozenset({"A", "B", "neutral"})

# 需要显式声明跨轴动机的相邻轴线切换对
_CROSS_AXIS_PAIRS: frozenset[tuple[str, str]] = frozenset({("A", "B"), ("B", "A")})


def _check_single_image_edit_inputs(
    unit_id: str,
    spec_pro: dict[str, Any],
    errors: list[str],
) -> None:
    """校验 single_image_edit 必须提供非空 inputs.image 且禁用双参考替换槽位。"""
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
            )


def _check_state_carryover(
    unit_id: str,
    state_carryover: Any,
    errors: list[str],
) -> None:
    """校验 ext.narrative.state_carryover 为键值规范的物理状态字典。"""
    if not isinstance(state_carryover, dict):
        errors.append(
            f"单元 {unit_id!r} 的 ext.narrative.state_carryover 必须是字典对象"
        )
        return

    for key, value in state_carryover.items():
        if not isinstance(key, str) or not key.strip():
            errors.append(
                f"单元 {unit_id!r} 的 ext.narrative.state_carryover 存在非法空键: {key!r}"
            )
            continue

        if isinstance(value, str):
            if not value.strip():
                errors.append(
                    f"单元 {unit_id!r} 的 ext.narrative.state_carryover[{key!r}] 字符串值不能为空"
                )
        elif isinstance(value, list):
            for item_idx, item in enumerate(value):
                if not isinstance(item, str) or not item.strip():
                    errors.append(
                        f"单元 {unit_id!r} 的 ext.narrative.state_carryover[{key!r}][{item_idx}] "
                        f"必须是非空字符串，实际为 {item!r}"
                    )
        else:
            errors.append(
                f"单元 {unit_id!r} 的 ext.narrative.state_carryover[{key!r}] "
                "必须是非空字符串或由非空字符串组成的列表"
            )


def _check_narrative_ext(
    unit_id: str,
    narrative: Any,
    valid_unit_ids: set[str],
    errors: list[str],
) -> dict[str, Any] | None:
    """校验单个单元的 ext.narrative 剧情连续性字段，合法字典时返回原对象供跨镜校验。"""
    if narrative is None:
        return None
    if not isinstance(narrative, dict):
        errors.append(f"单元 {unit_id!r} 的 ext.narrative 必须是字典对象")
        return None

    eyeline = narrative.get("eyeline_direction")
    if eyeline is not None and (not isinstance(eyeline, str) or eyeline not in _VALID_EYELINES):
        errors.append(
            f"单元 {unit_id!r} 的 ext.narrative.eyeline_direction 非法: {eyeline!r} "
            f"（合法值：{sorted(_VALID_EYELINES)}）"
        )

    axis_side = narrative.get("screen_axis_side")
    if axis_side is not None and (not isinstance(axis_side, str) or axis_side not in _VALID_AXIS_SIDES):
        errors.append(
            f"单元 {unit_id!r} 的 ext.narrative.screen_axis_side 非法: {axis_side!r} "
            f"（合法值：{sorted(_VALID_AXIS_SIDES)}）"
        )

    axis_motivated = narrative.get("axis_crossing_motivated")
    if axis_motivated is not None and not isinstance(axis_motivated, bool):
        errors.append(
            f"单元 {unit_id!r} 的 ext.narrative.axis_crossing_motivated 必须是布尔值，"
            f"实际为 {axis_motivated!r}"
        )

    state_carryover = narrative.get("state_carryover")
    if state_carryover is not None:
        _check_state_carryover(unit_id, state_carryover, errors)

    prev_shot_id = narrative.get("prev_shot_id")
    if prev_shot_id is not None:
        if not isinstance(prev_shot_id, str):
            errors.append(
                f"单元 {unit_id!r} 的 ext.narrative.prev_shot_id 必须是字符串，实际为 {prev_shot_id!r}"
            )
        elif prev_shot_id.strip():
            if prev_shot_id == unit_id:
                errors.append(
                    f"单元 {unit_id!r} 的 ext.narrative.prev_shot_id 不得指向自身"
                )
            elif prev_shot_id not in valid_unit_ids:
                errors.append(
                    f"单元 {unit_id!r} 的 ext.narrative.prev_shot_id 指向不存在的单元: {prev_shot_id!r}"
                )

    return narrative


def _safe_order_key(value: Any) -> int:
    """将单元 order 字段规范化为可比较整数（排除 bool）。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return 0


def _check_axis_continuity(
    grouped_units: dict[tuple[str, str], list[tuple[int, int, str, dict[str, Any]]]],
    errors: list[str],
) -> None:
    """按 (stage_id, group_id) 分组并按 (order, idx) 排序检查相邻单元 180° 轴线连续性。"""
    for (stage_id, group_id), items in grouped_units.items():
        ordered = sorted(items, key=lambda entry: (entry[0], entry[1]))
        for idx in range(1, len(ordered)):
            _, _, prev_id, prev_narrative = ordered[idx - 1]
            _, _, curr_id, curr_narrative = ordered[idx]
            prev_side = prev_narrative.get("screen_axis_side")
            curr_side = curr_narrative.get("screen_axis_side")
            if (
                not isinstance(prev_side, str)
                or not isinstance(curr_side, str)
                or (prev_side, curr_side) not in _CROSS_AXIS_PAIRS
            ):
                continue
            if curr_narrative.get("axis_crossing_motivated") is not True:
                errors.append(
                    f"阶段 {stage_id!r} 场次 {group_id!r} 中相邻镜头 "
                    f"{prev_id!r}（{prev_side}）→ {curr_id!r}（{curr_side}）发生 180° 轴线跨越，"
                    "但后镜未显式标记 ext.narrative.axis_crossing_motivated: true 说明戏剧动机"
                )


def validate_domain(
    project_dir: Path,
    project: dict[str, Any],
    bible: dict[str, Any],
    domain: dict[str, Any],
) -> list[str]:
    """执行 film-narrative 领域专属校验并返回错误消息列表。"""
    del project_dir, bible, domain  # 保留参数以满足受信任钩子签名
    errors: list[str] = []

    units = project.get("units")
    if not isinstance(units, list):
        return errors

    valid_unit_ids = {
        unit["id"]
        for unit in units
        if isinstance(unit, dict) and isinstance(unit.get("id"), str) and unit["id"]
    }

    # 按 (stage_id, group_id) 隔离检查轴线，防止同一场次首帧与视频镜头互相误报跨轴
    grouped_units: dict[tuple[str, str], list[tuple[int, int, str, dict[str, Any]]]] = defaultdict(
        list
    )

    for idx, unit in enumerate(units):
        if not isinstance(unit, dict):
            continue
        unit_id = str(unit.get("id", f"#{idx}"))
        spec_pro = unit.get("spec_pro")
        if isinstance(spec_pro, dict) and spec_pro.get("capability") == "single_image_edit":
            _check_single_image_edit_inputs(unit_id, spec_pro, errors)

        ext = unit.get("ext")
        if not isinstance(ext, dict) or "narrative" not in ext:
            continue
        narrative = _check_narrative_ext(unit_id, ext.get("narrative"), valid_unit_ids, errors)
        if narrative is None:
            continue

        stage_id = unit.get("stage_id")
        group_id = unit.get("group_id")
        if isinstance(stage_id, str) and stage_id and isinstance(group_id, str) and group_id:
            grouped_units[(stage_id, group_id)].append(
                (_safe_order_key(unit.get("order", 0)), idx, unit_id, narrative)
            )

    _check_axis_continuity(grouped_units, errors)
    return errors
