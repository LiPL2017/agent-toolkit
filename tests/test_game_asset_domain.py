"""M4 Task 2 单元测试：game-asset-3d 异构游戏美术与 3D 资产领域包及校验插件。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"
SCRIPTS_DIR = SKILLS_DIR / "studio-orchestrator" / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _parse_frontmatter(skill_md: Path) -> dict[str, str]:
    """使用纯标准库解析 SKILL.md 顶部的 YAML frontmatter。"""
    text = skill_md.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{skill_md} 缺少起始 YAML frontmatter 分隔符 '---'"
    end_idx = text.find("\n---\n", 4)
    assert end_idx != -1, f"{skill_md} 缺少结束 YAML frontmatter 分隔符 '---'"

    fields: dict[str, str] = {}
    for raw_line in text[4:end_idx].splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert ":" in line, f"{skill_md} frontmatter 行格式非法: {raw_line!r}"
        key, val = line.split(":", 1)
        fields[key.strip()] = val.strip().strip('"').strip("'")
    return fields


def _make_game_unit(
    unit_id: str,
    *,
    stage_id: str = "concept_art",
    group_id: str = "faction_ironclad",
    order: int = 1,
    capability: str = "image_generation",
    inputs: dict[str, Any] | list[Any] | None = None,
    game_asset: Any = None,
    include_game_asset_key: bool = True,
    expected_artifacts: Any = None,
    include_expected_artifacts: bool = False,
    depends_on: list[dict[str, Any]] | None = None,
    deliverable_id: str | None = None,
) -> dict[str, Any]:
    """构造无冗余 locked / 废弃 deps 字段的游戏 3D 资产测试单元。"""
    spec_pro: dict[str, Any] = {
        "capability": capability,
        "prompt": f"game asset {unit_id}, clean readable silhouette",
    }
    if inputs is not None:
        spec_pro["inputs"] = inputs

    unit: dict[str, Any] = {
        "id": unit_id,
        "stage_id": stage_id,
        "group_id": group_id,
        "order": order,
        "status": "plan_draft",
        "current_revision": 0,
        "summary_plain": f"{unit_id} 游戏资产测试单元",
        "dependencies": {"global_sections": [], "subjects": [], "references": []},
        "depends_on": list(depends_on or []),
        "spec_pro": spec_pro,
        "artifacts": [],
        "lineage": {},
        "ext": {},
    }
    if include_game_asset_key and game_asset is not None:
        unit["ext"]["game_asset"] = game_asset
    elif include_game_asset_key and game_asset is None:
        unit["ext"] = {}
    if include_expected_artifacts:
        unit["expected_artifacts"] = expected_artifacts
    if deliverable_id is not None:
        unit["deliverable_id"] = deliverable_id
    return unit


def _init_game_project(tmp_path: Path, name: str = "game_proj") -> tuple[Path, dict[str, Any]]:
    """初始化 game-asset-3d 测试项目并返回项目目录与 project 字典。"""
    import contract

    project_dir = tmp_path / name
    project, _bible = contract.init_project(
        project_dir,
        project_name="游戏 3D 资产测试",
        domain_id="game-asset-3d",
        user_brief_plain="铁卫前哨角色与补给箱资产生产",
        studio_root=REPO_ROOT,
        default_adapter="mock_media",
    )
    return project_dir, project


def _commit_units(
    project_dir: Path,
    project: dict[str, Any],
    units: list[dict[str, Any]],
    *,
    groups: list[dict[str, Any]] | None = None,
) -> None:
    """通过单写者受控提案提交单元与可选分组。"""
    import contract

    changes: dict[str, Any] = {"units": units}
    if groups is not None:
        changes["groups"] = groups
    contract.commit_proposal(
        project_dir,
        {
            "scope": "project",
            "base_project_revision": project["project_revision"],
            "changes": changes,
            "summary_plain": "提交游戏 3D 资产测试单元",
        },
    )


def _valid_3d_artifacts() -> list[dict[str, Any]]:
    """返回符合 gallery_review 预览要求的标准 3D 多产物契约。"""
    return [
        {
            "id": "preview",
            "role": "preview",
            "filename": "preview.png",
            "media_type": "image/png",
        },
        {
            "id": "mesh",
            "role": "mesh",
            "filename": "mesh.glb",
            "media_type": "model/gltf-binary",
        },
    ]


def test_game_asset_domain_loads_with_six_active_stages_and_profiles() -> None:
    """contract.load_domain('game-asset-3d') 必须成功加载，包含 6 个活跃阶段与完整引擎配置。"""
    import contract

    domain = contract.load_domain("game-asset-3d", studio_root=REPO_ROOT)
    assert domain["schema_version"] == "1.0"
    assert domain["domain_id"] == "game-asset-3d"
    assert domain["display_name"] == "游戏美术与 3D 资产"
    assert domain["description"] == (
        "面向游戏生产的异构领域包：从概念原画、正交三视图到 PBR 3D 资产多产物包与交付归档，"
        "验证底座零改动跨领域扩展能力。"
    )
    assert domain["unit_label"] == "资产"
    assert domain["group_label"] == "阵营/关卡"

    profiles = domain["default_engine_profiles"]
    assert profiles["image_generation"] == {
        "adapter": "direct_model",
        "execution_mode": "http_api",
        "alternatives": ["colab_media", "mock_media"],
        "options": {"aspect_ratio": "1:1", "resolution": "1024x1024"},
    }
    assert profiles["single_image_edit"] == {
        "adapter": "direct_model",
        "execution_mode": "http_api",
        "alternatives": ["colab_media", "mock_media"],
        "options": {"aspect_ratio": "16:9", "resolution": "1280x720"},
    }
    assert profiles["3d_asset_pack"] == {
        "adapter": "mock_media",
        "alternatives": [],
        "options": {"pack_format": "glb_pbr"},
    }
    assert profiles["asset_bundle"] == {
        "adapter": "mock_media",
        "alternatives": [],
        "options": {"bundle_format": "glb"},
    }

    active = contract.active_stages(domain)
    assert len(active) == 6
    assert [stage["id"] for stage in domain["stages"]] == [
        "intake",
        "plan",
        "concept_art",
        "turnaround_sheet",
        "asset_3d_pack",
        "delivery",
    ]
    for stage in domain["stages"]:
        assert stage.get("status_hint") != "planned"

    stages = {stage["id"]: stage for stage in domain["stages"]}
    assert stages["intake"]["kind"] == "intake"
    assert stages["intake"]["skills"] == ["game-concept-artist"]
    assert stages["intake"]["ui_widget"] == "intake_upload"
    assert stages["intake"]["gate"] is None
    assert stages["intake"]["title_plain"] == "需求与参考设定收集"

    assert stages["plan"]["kind"] == "plan"
    assert stages["plan"]["skills"] == ["game-concept-artist", "game-turnaround-artist"]
    assert stages["plan"]["ui_widget"] == "plan_cards"
    assert stages["plan"]["title_plain"] == "资产清单与规格规划"
    assert stages["plan"]["gate"] == {
        "id": "gate_1_plan",
        "title_plain": "资产规格方案确认（尚未产生生成费用）",
        "gate_kind": "plan_approval",
        "blocking": True,
    }

    assert stages["concept_art"]["kind"] == "unit_production"
    assert stages["concept_art"]["skills"] == ["game-concept-artist"]
    assert stages["concept_art"]["supported_capabilities"] == [
        "image_generation",
        "single_image_edit",
    ]
    assert stages["concept_art"]["critic"] == {
        "enabled": True,
        "max_auto_retries": 2,
        "rules": [
            "universal_artifact_free",
            "game_silhouette_readability",
            "game_faction_style_consistency",
        ],
    }
    assert stages["concept_art"]["ui_widget"] == "gallery_review"
    assert stages["concept_art"]["title_plain"] == "概念原画定稿"
    assert stages["concept_art"]["gate"] == {
        "id": "gate_2_concepts",
        "title_plain": "概念原画验收与锁版",
        "gate_kind": "artifact_lock",
        "blocking": True,
    }

    assert stages["turnaround_sheet"]["kind"] == "unit_production"
    assert stages["turnaround_sheet"]["skills"] == ["game-turnaround-artist"]
    assert stages["turnaround_sheet"]["supported_capabilities"] == [
        "single_image_edit",
        "image_generation",
    ]
    assert stages["turnaround_sheet"]["critic"] == {
        "enabled": True,
        "max_auto_retries": 2,
        "rules": [
            "universal_artifact_free",
            "game_orthographic_alignment",
            "game_unlit_flat_lighting",
        ],
    }
    assert stages["turnaround_sheet"]["ui_widget"] == "gallery_review"
    assert stages["turnaround_sheet"]["title_plain"] == "正交三视图规范"
    assert stages["turnaround_sheet"]["gate"] == {
        "id": "gate_3_turnarounds",
        "title_plain": "三视图比例验收与锁版",
        "gate_kind": "artifact_lock",
        "blocking": True,
    }

    assert stages["asset_3d_pack"]["kind"] == "unit_production"
    assert stages["asset_3d_pack"]["skills"] == ["game-3d-tech-artist"]
    assert stages["asset_3d_pack"]["supported_capabilities"] == ["3d_asset_pack"]
    assert stages["asset_3d_pack"]["critic"] == {
        "enabled": True,
        "max_auto_retries": 2,
        "rules": [
            "universal_artifact_free",
            "game_tri_budget_ok",
            "game_pbr_maps_complete",
        ],
    }
    assert stages["asset_3d_pack"]["ui_widget"] == "gallery_review"
    assert stages["asset_3d_pack"]["title_plain"] == "3D 网格与 PBR 贴图生成"
    assert stages["asset_3d_pack"]["gate"] == {
        "id": "gate_4_3d_assets",
        "title_plain": "3D 资产多产物包验收与锁版",
        "gate_kind": "artifact_lock",
        "blocking": True,
    }

    assert stages["delivery"]["kind"] == "assemble"
    assert stages["delivery"]["skills"] == ["game-3d-tech-artist"]
    assert stages["delivery"]["supported_capabilities"] == ["asset_bundle"]
    assert stages["delivery"]["ui_widget"] == "delivery_view"
    assert stages["delivery"]["title_plain"] == "资产打包与终审交付"
    assert stages["delivery"]["gate"] == {
        "id": "gate_5_final",
        "title_plain": "3D 资产终审交付",
        "gate_kind": "delivery_accept",
        "blocking": True,
    }


def test_all_bound_skills_exist_with_valid_frontmatter() -> None:
    """领域包绑定的 3 个 Skill 均必须存在且 YAML frontmatter 合规。"""
    import contract

    domain = contract.load_domain("game-asset-3d", studio_root=REPO_ROOT)
    bound_skills: set[str] = set()
    for stage in domain["stages"]:
        bound_skills.update(stage.get("skills", []))
    assert bound_skills == {
        "game-concept-artist",
        "game-turnaround-artist",
        "game-3d-tech-artist",
    }

    for skill_name in sorted(bound_skills):
        skill_md = SKILLS_DIR / skill_name / "SKILL.md"
        assert skill_md.is_file(), f"缺少绑定 Skill 文件: {skill_md}"
        meta = _parse_frontmatter(skill_md)
        assert meta.get("name") == skill_name
        assert len(meta.get("description", "")) >= 20


def test_init_commit_and_validate_valid_character_and_prop_assets(tmp_path: Path) -> None:
    """init_project + commit_proposal + validate_project：合法角色/道具 3D 资产通过校验。"""
    import contract

    project_dir, project = _init_game_project(tmp_path, "valid_assets")
    groups = [
        {
            "id": "faction_ironclad",
            "order": 1,
            "summary_plain": "铁卫前哨阵营角色与道具",
            "spec_pro": {"faction": "ironclad"},
        }
    ]
    units = [
        _make_game_unit(
            "hero_01_concept",
            stage_id="concept_art",
            order=1,
            capability="image_generation",
            game_asset={
                "asset_class": "character",
                "target_engine": "ue5",
            },
        ),
        _make_game_unit(
            "hero_01_turnaround",
            stage_id="turnaround_sheet",
            order=2,
            capability="single_image_edit",
            inputs={"image": "outputs/hero_01_concept/v001/primary.png"},
            depends_on=[{"unit_id": "hero_01_concept", "artifact_id": "primary"}],
            game_asset={
                "asset_class": "character",
                "turnaround_views": ["front", "back", "left", "right", "three_quarter"],
            },
        ),
        _make_game_unit(
            "hero_01_3d",
            stage_id="asset_3d_pack",
            order=3,
            capability="3d_asset_pack",
            depends_on=[{"unit_id": "hero_01_turnaround", "artifact_id": "primary"}],
            include_expected_artifacts=True,
            expected_artifacts=_valid_3d_artifacts(),
            game_asset={
                "asset_class": "character",
                "target_engine": "ue5",
                "tri_budget": 45000,
                "texture_res": 2048,
                "lod_levels": 3,
                "rig_type": "humanoid",
                "pbr_maps": ["albedo", "normal", "roughness", "metallic", "ao", "emissive"],
                "turnaround_views": ["front", "back", "left", "right"],
            },
        ),
        _make_game_unit(
            "prop_01_3d",
            stage_id="asset_3d_pack",
            order=4,
            capability="3d_asset_pack",
            include_expected_artifacts=True,
            expected_artifacts=[
                {
                    "id": "preview",
                    "role": "preview",
                    "filename": "preview.webp",
                    "media_type": "image/webp",
                },
                {
                    "id": "primary",
                    "role": "primary",
                    "filename": "crate.FBX",
                    "media_type": "application/octet-stream",
                },
            ],
            game_asset={
                "asset_class": "prop",
                "target_engine": "godot",
                "tri_budget": 2400,
                "texture_res": 1024,
                "lod_levels": 0,
                "rig_type": "static",
                "pbr_maps": ["albedo", "normal", "roughness", "metallic", "opacity"],
                "turnaround_views": ["front", "top", "bottom"],
            },
        ),
        _make_game_unit(
            "bundle_01",
            stage_id="delivery",
            order=5,
            capability="asset_bundle",
            deliverable_id="ironclad_pack",
            depends_on=[
                {"unit_id": "hero_01_3d", "artifact_id": "mesh"},
                {"unit_id": "prop_01_3d", "artifact_id": "primary"},
            ],
        ),
    ]

    _commit_units(project_dir, project, units, groups=groups)
    assert contract.validate_project(project_dir, studio_root=REPO_ROOT) == []


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("asset_class", "Hero"),
        ("asset_class", "monster"),
        ("asset_class", ["character"]),
        ("asset_class", {"kind": "character"}),
        ("asset_class", 123),
        ("target_engine", "cryengine"),
        ("target_engine", ["ue5"]),
        ("target_engine", {"name": "ue5"}),
        ("rig_type", "rigid_socket"),
        ("rig_type", ["humanoid"]),
        ("rig_type", {"type": "static"}),
    ],
)
def test_validator_blocks_invalid_enum_fields_without_type_error(
    tmp_path: Path,
    field: str,
    bad_value: Any,
) -> None:
    """非法 asset_class / target_engine / rig_type（含 unhashable list/dict）应被拦截且不抛 TypeError。"""
    import contract

    project_dir, project = _init_game_project(tmp_path, "bad_enum")
    _commit_units(
        project_dir,
        project,
        [_make_game_unit("u_enum", game_asset={field: bad_value})],
    )
    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    assert any(field in err for err in errors), f"期望拦截 {field}={bad_value!r}，实际 errors={errors}"


def test_validator_blocks_non_dict_game_asset_ext(tmp_path: Path) -> None:
    """ext.game_asset 非字典对象时必须拦截。"""
    import contract

    project_dir, project = _init_game_project(tmp_path, "bad_ext_type")
    _commit_units(
        project_dir,
        project,
        [_make_game_unit("u_bad_ext", game_asset=["not", "a", "dict"])],
    )
    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    assert any("ext.game_asset" in err for err in errors)


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("tri_budget", 0),
        ("tri_budget", -100),
        ("tri_budget", 500001),
        ("tri_budget", True),
        ("tri_budget", False),
        ("tri_budget", 1000.5),
        ("tri_budget", "1000"),
        ("texture_res", 1000),
        ("texture_res", 1500),
        ("texture_res", 128),
        ("texture_res", 8192),
        ("texture_res", True),
        ("texture_res", 1024.0),
        ("lod_levels", -1),
        ("lod_levels", 7),
        ("lod_levels", True),
        ("lod_levels", False),
        ("lod_levels", 2.0),
        ("lod_levels", ["LOD0", "LOD1"]),
    ],
)
def test_validator_blocks_invalid_numeric_budgets_and_bools(
    tmp_path: Path,
    field: str,
    bad_value: Any,
) -> None:
    """非法 tri_budget / texture_res / lod_levels（含 bool、float、越界与非 2 幂次）必须拦截。"""
    import contract

    project_dir, project = _init_game_project(tmp_path, "bad_num")
    _commit_units(
        project_dir,
        project,
        [_make_game_unit("u_num", game_asset={field: bad_value})],
    )
    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    assert any(field in err for err in errors), f"期望拦截 {field}={bad_value!r}，实际 errors={errors}"


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("pbr_maps", []),
        ("pbr_maps", "albedo"),
        ("pbr_maps", ["albedo", "diffuse"]),
        ("pbr_maps", ["albedo", ["normal"]]),
        ("pbr_maps", [{"map": "albedo"}]),
        ("turnaround_views", []),
        ("turnaround_views", "front"),
        ("turnaround_views", ["front", "isometric"]),
        ("turnaround_views", ["front", {"view": "back"}]),
        ("turnaround_views", [123]),
    ],
)
def test_validator_blocks_invalid_or_empty_list_enums(
    tmp_path: Path,
    field: str,
    bad_value: Any,
) -> None:
    """非法或空的 pbr_maps / turnaround_views 必须拦截且不抛 TypeError。"""
    import contract

    project_dir, project = _init_game_project(tmp_path, "bad_list")
    _commit_units(
        project_dir,
        project,
        [_make_game_unit("u_list", game_asset={field: bad_value})],
    )
    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    assert any(field in err for err in errors), f"期望拦截 {field}={bad_value!r}，实际 errors={errors}"


@pytest.mark.parametrize(
    ("expected_artifacts", "expected_keyword"),
    [
        (None, "expected_artifacts"),
        ([], "expected_artifacts"),
        (
            [{"id": "mesh", "role": "mesh", "filename": "mesh.glb", "media_type": "model/gltf-binary"}],
            "preview",
        ),
        (
            [
                {"id": "preview", "role": "preview", "filename": "preview.bin", "media_type": "application/octet-stream"},
                {"id": "mesh", "role": "mesh", "filename": "mesh.glb", "media_type": "model/gltf-binary"},
            ],
            "preview",
        ),
        (
            [{"id": "preview", "role": "preview", "filename": "preview.png", "media_type": "image/png"}],
            "mesh",
        ),
        (
            [
                {"id": "preview", "role": "preview", "filename": "preview.png", "media_type": "image/png"},
                {"id": "mesh", "role": "mesh", "filename": "mesh.zip", "media_type": "application/zip"},
            ],
            "mesh",
        ),
        (
            [
                {"id": "preview", "role": "preview", "filename": "preview.png", "media_type": "image/png"},
                {"id": "other", "role": "secondary", "filename": "mesh.obj", "media_type": "text/plain"},
            ],
            "mesh",
        ),
        (
            ["not-a-dict"],
            "preview",
        ),
    ],
)
def test_validator_blocks_3d_pack_missing_preview_or_mesh(
    tmp_path: Path,
    expected_artifacts: Any,
    expected_keyword: str,
) -> None:
    """asset_3d_pack 单元缺少 preview 图片或有效网格文件时必须拦截。"""
    import contract

    project_dir, project = _init_game_project(tmp_path, "bad_pack")
    _commit_units(
        project_dir,
        project,
        [
            _make_game_unit(
                "u_pack",
                stage_id="asset_3d_pack",
                capability="3d_asset_pack",
                include_expected_artifacts=True,
                expected_artifacts=expected_artifacts,
            )
        ],
    )
    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    assert any(expected_keyword in err for err in errors), (
        f"期望错误包含 {expected_keyword!r}，实际 errors={errors}"
    )


def test_validator_blocks_3d_pack_when_mesh_precedes_preview(tmp_path: Path) -> None:
    """asset_3d_pack 将 mesh.glb 置于 preview.png 之前时必须拦截（gallery_review 仅内联渲染索引 0）。"""
    import contract

    project_dir, project = _init_game_project(tmp_path, "mesh_before_preview")
    _commit_units(
        project_dir,
        project,
        [
            _make_game_unit(
                "u_pack_order",
                stage_id="asset_3d_pack",
                capability="3d_asset_pack",
                include_expected_artifacts=True,
                expected_artifacts=[
                    {
                        "id": "primary",
                        "role": "primary",
                        "filename": "mesh.glb",
                        "media_type": "model/gltf-binary",
                    },
                    {
                        "id": "preview",
                        "role": "preview",
                        "filename": "preview.png",
                        "media_type": "image/png",
                    },
                ],
            )
        ],
    )
    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    assert any("expected_artifacts[0]" in err and "gallery_review" in err for err in errors), (
        f"期望拦截索引 0 非预览图并提示 gallery_review，实际 errors={errors}"
    )


@pytest.mark.parametrize(
    ("inputs", "expected_keyword"),
    [
        (None, "inputs"),
        ({}, "inputs.image"),
        ({"image": "   "}, "inputs.image"),
        ({"image": 123}, "inputs.image"),
        ({"image": "outputs/a.png", "ref_image": "refs/b.png"}, "ref_image"),
        ({"image": "outputs/a.png", "ref_images": ["refs/b.png"]}, "ref_images"),
    ],
)
def test_validator_blocks_invalid_single_image_edit_inputs(
    tmp_path: Path,
    inputs: Any,
    expected_keyword: str,
) -> None:
    """single_image_edit 缺失 inputs.image 或携带 ref_image / ref_images 时必须拦截。"""
    import contract

    project_dir, project = _init_game_project(tmp_path, "bad_edit")
    _commit_units(
        project_dir,
        project,
        [
            _make_game_unit(
                "u_edit",
                stage_id="turnaround_sheet",
                capability="single_image_edit",
                inputs=inputs,
            )
        ],
    )
    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    assert any(expected_keyword in err for err in errors), (
        f"期望错误包含 {expected_keyword!r}，实际 errors={errors}"
    )
