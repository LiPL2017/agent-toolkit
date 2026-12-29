"""游戏美术与 3D 资产领域（game-asset-3d）专属结构与产物契约校验插件。

由受信任的 ``contract.validate_project`` 从 ``STUDIO_ROOT/domains/game-asset-3d/validator.py``
动态加载，仅依赖 Python 3.11+ 标准库。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

# 允许的游戏资产类别枚举
_VALID_ASSET_CLASSES: frozenset[str] = frozenset(
    {"character", "prop", "weapon", "environment", "vehicle", "vfx_mesh"}
)

# 允许的目标实时引擎枚举
_VALID_TARGET_ENGINES: frozenset[str] = frozenset(
    {"ue5", "unity", "godot", "blender", "generic_gltf"}
)

# 允许的 2 的幂次贴图分辨率枚举
_VALID_TEXTURE_RES: frozenset[int] = frozenset({256, 512, 1024, 2048, 4096})

# 允许的 PBR 贴图通道枚举
_VALID_PBR_MAPS: frozenset[str] = frozenset(
    {"albedo", "normal", "roughness", "metallic", "ao", "emissive", "opacity"}
)

# 允许的正交三视图视角枚举
_VALID_TURNAROUND_VIEWS: frozenset[str] = frozenset(
    {"front", "back", "left", "right", "top", "bottom", "three_quarter"}
)

# 允许的骨骼绑定类型枚举
_VALID_RIG_TYPES: frozenset[str] = frozenset(
    {"none", "static", "humanoid", "quadruped", "prop_rig"}
)

# 允许的三维网格文件扩展名枚举
_VALID_MESH_EXTS: frozenset[str] = frozenset({".glb", ".gltf", ".fbx", ".obj"})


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


def _check_str_enum_list(
    unit_id: str,
    field_name: str,
    value: Any,
    valid_values: frozenset[str],
    errors: list[str],
) -> None:
    """校验字段为非空字符串列表且每项均落在合法枚举集合内。"""
    if not isinstance(value, list) or not value:
        errors.append(
            f"单元 {unit_id!r} 的 ext.game_asset.{field_name} 必须是非空列表，实际为 {value!r}"
        )
        return

    for item_idx, item in enumerate(value):
        if not isinstance(item, str) or item not in valid_values:
            errors.append(
                f"单元 {unit_id!r} 的 ext.game_asset.{field_name}[{item_idx}] 非法: {item!r} "
                f"（合法值：{sorted(valid_values)}）"
            )


def _check_game_asset_ext(
    unit_id: str,
    game_asset: Any,
    errors: list[str],
) -> None:
    """校验单个单元的 ext.game_asset 游戏资产规格字段。"""
    if game_asset is None:
        return
    if not isinstance(game_asset, dict):
        errors.append(f"单元 {unit_id!r} 的 ext.game_asset 必须是字典对象")
        return

    for field_name, valid_values in (
        ("asset_class", _VALID_ASSET_CLASSES),
        ("target_engine", _VALID_TARGET_ENGINES),
        ("rig_type", _VALID_RIG_TYPES),
    ):
        value = game_asset.get(field_name)
        if value is not None and (not isinstance(value, str) or value not in valid_values):
            errors.append(
                f"单元 {unit_id!r} 的 ext.game_asset.{field_name} 非法: {value!r} "
                f"（合法值：{sorted(valid_values)}）"
            )

    tri_budget = game_asset.get("tri_budget")
    if tri_budget is not None and not (type(tri_budget) is int and 1 <= tri_budget <= 500000):
        errors.append(
            f"单元 {unit_id!r} 的 ext.game_asset.tri_budget 必须是 1..500000 之间的整数，"
            f"实际为 {tri_budget!r}"
        )

    texture_res = game_asset.get("texture_res")
    if texture_res is not None and not (
        type(texture_res) is int and texture_res in _VALID_TEXTURE_RES
    ):
        errors.append(
            f"单元 {unit_id!r} 的 ext.game_asset.texture_res 必须是合法 2 幂次整数 "
            f"{sorted(_VALID_TEXTURE_RES)}，实际为 {texture_res!r}"
        )

    lod_levels = game_asset.get("lod_levels")
    if lod_levels is not None and not (type(lod_levels) is int and 0 <= lod_levels <= 6):
        errors.append(
            f"单元 {unit_id!r} 的 ext.game_asset.lod_levels 必须是 0..6 之间的整数，"
            f"实际为 {lod_levels!r}"
        )

    pbr_maps = game_asset.get("pbr_maps")
    if pbr_maps is not None:
        _check_str_enum_list(unit_id, "pbr_maps", pbr_maps, _VALID_PBR_MAPS, errors)

    turnaround_views = game_asset.get("turnaround_views")
    if turnaround_views is not None:
        _check_str_enum_list(
            unit_id, "turnaround_views", turnaround_views, _VALID_TURNAROUND_VIEWS, errors
        )


def _check_asset_3d_pack_artifacts(
    unit_id: str,
    expected_artifacts: Any,
    errors: list[str],
) -> None:
    """校验 asset_3d_pack 单元必须同时声明预览图与三维网格文件产物，保障画廊可审阅性。"""
    if not isinstance(expected_artifacts, list) or not expected_artifacts:
        errors.append(
            f"单元 {unit_id!r}（stage_id='asset_3d_pack'）必须提供非空 expected_artifacts 列表，"
            "且同时包含预览图（role='preview'）与网格文件（role='mesh'/'primary'）"
        )
        return

    # 零改动的 gallery_review 面板默认将第 0 项产物作为内联预览图渲染
    first_item = expected_artifacts[0]
    if not isinstance(first_item, dict) or not (
        first_item.get("role") == "preview"
        and isinstance(first_item.get("media_type"), str)
        and first_item["media_type"].startswith("image/")
    ):
        errors.append(
            f"单元 {unit_id!r}（stage_id='asset_3d_pack'）的 expected_artifacts[0] 必须是预览图"
            "（role='preview' 且 media_type 以 'image/' 开头），"
            "因为未改动的 gallery_review 面板默认将索引 0 作为内联预览图渲染"
        )

    has_preview = False
    has_mesh = False
    for item_idx, item in enumerate(expected_artifacts):
        if not isinstance(item, dict):
            errors.append(
                f"单元 {unit_id!r} 的 expected_artifacts[{item_idx}] 必须是字典对象"
            )
            continue

        role = item.get("role")
        media_type = item.get("media_type")
        filename = item.get("filename")

        if role == "preview" and isinstance(media_type, str) and media_type.startswith("image/"):
            has_preview = True

        if (
            isinstance(role, str)
            and role in ("mesh", "primary")
            and isinstance(filename, str)
            and Path(filename).suffix.lower() in _VALID_MESH_EXTS
        ):
            has_mesh = True

    if not has_preview:
        errors.append(
            f"单元 {unit_id!r}（stage_id='asset_3d_pack'）的 expected_artifacts 缺少至少 1 个预览图条目"
            "（role='preview' 且 media_type 以 'image/' 开头）"
        )
    if not has_mesh:
        errors.append(
            f"单元 {unit_id!r}（stage_id='asset_3d_pack'）的 expected_artifacts 缺少至少 1 个网格文件条目"
            f"（role='mesh' 或 'primary' 且 filename 后缀属于 {sorted(_VALID_MESH_EXTS)}）"
        )


def validate_domain(
    project_dir: Path,
    project: dict[str, Any],
    bible: dict[str, Any],
    domain: dict[str, Any],
) -> list[str]:
    """执行 game-asset-3d 领域专属校验并返回错误消息列表。"""
    del project_dir, bible, domain  # 保留参数以满足受信任钩子签名
    errors: list[str] = []

    units = project.get("units")
    if not isinstance(units, list):
        return errors

    for idx, unit in enumerate(units):
        if not isinstance(unit, dict):
            continue
        unit_id = str(unit.get("id", f"#{idx}"))

        spec_pro = unit.get("spec_pro")
        if isinstance(spec_pro, dict) and spec_pro.get("capability") == "single_image_edit":
            _check_single_image_edit_inputs(unit_id, spec_pro, errors)

        ext = unit.get("ext")
        if isinstance(ext, dict) and "game_asset" in ext:
            _check_game_asset_ext(unit_id, ext.get("game_asset"), errors)

        if unit.get("stage_id") == "asset_3d_pack":
            _check_asset_3d_pack_artifacts(unit_id, unit.get("expected_artifacts"), errors)

    return errors
