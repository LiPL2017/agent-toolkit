"""M4 Task 1 单元测试：游戏概念设计、三视图设定与 3D 资产技术美术三位专家 Skill 校验。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"
SCRIPTS_DIR = SKILLS_DIR / "studio-orchestrator" / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

M4_GAME_SKILLS: tuple[str, ...] = (
    "game-concept-artist",
    "game-turnaround-artist",
    "game-3d-tech-artist",
)

_JSON_BLOCK_RE = re.compile(
    r"^[ \t]*```json\s*\n(.*?)\n[ \t]*```", re.DOTALL | re.MULTILINE
)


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


def _extract_json_blocks(markdown_text: str) -> list[dict[str, Any]]:
    """提取 Markdown 中所有 fenced json 代码块并解析为 JSON 对象。"""
    blocks: list[dict[str, Any]] = []
    for match in _JSON_BLOCK_RE.finditer(markdown_text):
        parsed = json.loads(match.group(1))
        assert isinstance(parsed, dict), "每个 ```json 示例块都应解析为 JSON 对象"
        blocks.append(parsed)
    return blocks


def _assert_no_forbidden_keys(obj: Any, *, skill_name: str, path: str = "$") -> None:
    """递归校验 JSON 对象树中绝不包含冗余 'locked' 键或废弃 'deps' 键。"""
    if isinstance(obj, dict):
        for forbidden in ("locked", "deps"):
            assert forbidden not in obj, (
                f"{skill_name} 的 JSON 示例在 {path} 处包含禁止字段 {forbidden!r}"
            )
        for key, val in obj.items():
            _assert_no_forbidden_keys(val, skill_name=skill_name, path=f"{path}.{key}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_forbidden_keys(item, skill_name=skill_name, path=f"{path}[{idx}]")


def test_game_skills_exist_utf8_with_valid_frontmatter() -> None:
    """3 个 M4 游戏专家 SKILL.md 必须存在、采用 UTF-8 编码且 frontmatter 合法。"""
    for skill_name in M4_GAME_SKILLS:
        skill_md = SKILLS_DIR / skill_name / "SKILL.md"
        assert skill_md.is_file(), f"缺少 M4 游戏专家 Skill 文件: {skill_md}"
        meta = _parse_frontmatter(skill_md)
        assert meta.get("name") == skill_name
        description = meta.get("description", "")
        assert description and len(description) >= 20


def test_game_skills_enforce_single_writer_ssot_and_bilingual_contract() -> None:
    """3 个 M4 游戏专家 Skill 必须声明单写者交接、SSOT 与双语契约规范。"""
    for skill_name in M4_GAME_SKILLS:
        text = (SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")
        assert "Structured Change Proposal" in text
        assert "studio_cli.py commit" in text
        assert "project.json" in text and "assets_bible.json" in text
        assert "严禁直接修改" in text
        assert "unit.status" in text
        assert "base_project_revision" in text
        assert "summary_plain" in text
        assert "spec_pro" in text
        assert "ext.game_asset" in text
        assert "dependencies" in text
        assert "depends_on" in text


def test_game_skills_cover_required_domain_terms_and_rules() -> None:
    """验证三位 M4 游戏专家 Skill 覆盖各自的核心术语、阶段能力与领域红线。"""
    required_tokens: dict[str, tuple[str, ...]] = {
        "game-concept-artist": (
            "game-asset-3d",
            "intake",
            "plan",
            "concept_art",
            "image_generation",
            "single_image_edit",
            "Faction/Level Art Bible",
            "Silhouette",
            "Value Grouping",
            "metal",
            "cloth",
            "stone",
            "emissive",
            "Hero",
            "Prop",
            "asset_class",
            "target_engine",
            "tri_budget",
            "texture_res",
            "lod_levels",
        ),
        "game-turnaround-artist": (
            "game-asset-3d",
            "turnaround_sheet",
            "single_image_edit",
            "image_generation",
            "front",
            "back",
            "left",
            "right",
            "three_quarter",
            "A-pose",
            "T-pose",
            "unlit",
            "flat lighting",
            "scale bar",
            "proportion ticks",
            "depends_on",
            "turnaround_views",
        ),
        "game-3d-tech-artist": (
            "game-asset-3d",
            "asset_3d_pack",
            "3d_asset_pack",
            "delivery",
            "asset_bundle",
            "tri_budget",
            "lod_levels",
            "albedo",
            "normal",
            "roughness",
            "metallic",
            "ao",
            "emissive",
            "256",
            "4096",
            "ue5",
            "unity",
            "godot",
            "blender",
            "generic_gltf",
            "rig_type",
            "expected_artifacts",
            "preview.png",
            "image/png",
            "mesh.glb",
            "model/gltf-binary",
            "gallery_review",
            "deliverable_id",
            "depends_on",
        ),
    }

    for skill_name, tokens in required_tokens.items():
        text = (SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")
        for token in tokens:
            assert token in text, f"{skill_name} 缺少关键术语或规则: {token!r}"


def test_game_skills_json_blocks_are_valid_and_free_of_forbidden_keys() -> None:
    """每个 SKILL.md 中的 ```json 代码块必须为合法 JSON，且绝不含 'locked' 或 'deps' 键。"""
    import contract

    for skill_name in M4_GAME_SKILLS:
        text = (SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")
        blocks = _extract_json_blocks(text)
        assert blocks, f"{skill_name} 至少应包含一个 ```json 提案示例"
        for block in blocks:
            _assert_no_forbidden_keys(block, skill_name=skill_name)
            if "scope" in block:
                assert block["scope"] in contract.VALID_PROPOSAL_SCOPES
                assert isinstance(block.get("base_project_revision"), int)
                assert isinstance(block.get("changes"), dict)
                assert isinstance(block.get("summary_plain"), str) and block["summary_plain"]


def test_game_3d_tech_artist_json_examples_include_preview_mesh_and_deliverable() -> None:
    """game-3d-tech-artist 示例须包含 preview+mesh 双产物契约、turnaround 依赖及 deliverable_id。"""
    text = (SKILLS_DIR / "game-3d-tech-artist" / "SKILL.md").read_text(encoding="utf-8")
    blocks = _extract_json_blocks(text)

    found_3d_pack_artifacts = False
    found_turnaround_dep = False
    found_deliverable_unit = False

    for block in blocks:
        changes = block.get("changes") or {}
        units = changes.get("units") if isinstance(changes, dict) else None
        if not isinstance(units, list):
            continue
        for unit in units:
            if not isinstance(unit, dict):
                continue
            stage_id = unit.get("stage_id")
            if stage_id == "asset_3d_pack":
                expected = unit.get("expected_artifacts") or []
                roles = {item.get("role"): item for item in expected if isinstance(item, dict)}
                if "preview" in roles and "mesh" in roles:
                    assert roles["preview"].get("filename") == "preview.png"
                    assert roles["preview"].get("media_type") == "image/png"
                    assert roles["mesh"].get("filename") == "mesh.glb"
                    assert roles["mesh"].get("media_type") == "model/gltf-binary"
                    found_3d_pack_artifacts = True
                deps_on = unit.get("depends_on") or []
                if any(
                    isinstance(d, dict) and d.get("artifact_id") == "primary" and d.get("unit_id")
                    for d in deps_on
                ):
                    found_turnaround_dep = True
            elif stage_id == "delivery":
                if isinstance(unit.get("deliverable_id"), str) and unit["deliverable_id"].strip():
                    found_deliverable_unit = True

    assert found_3d_pack_artifacts, "game-3d-tech-artist 缺少包含 preview.png 与 mesh.glb 的 expected_artifacts 示例"
    assert found_turnaround_dep, "game-3d-tech-artist 缺少显式引用上游 turnaround_sheet 的 depends_on 示例"
    assert found_deliverable_unit, "game-3d-tech-artist 缺少声明顶层 deliverable_id 的 delivery 单元示例"


def test_game_skills_unit_examples_pass_domain_validator_and_critic_rules() -> None:
    """三位专家 Skill 的单元 JSON 示例必须通过 game-asset-3d 校验器，且 Critic 规则 ID 与 domain.json 对齐。"""
    import importlib.util

    domain_dir = REPO_ROOT / "domains" / "game-asset-3d"
    domain = json.loads((domain_dir / "domain.json").read_text(encoding="utf-8"))
    spec = importlib.util.spec_from_file_location("game_asset_validator", domain_dir / "validator.py")
    assert spec is not None and spec.loader is not None
    validator_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator_mod)

    checked_units = 0
    for skill_name in M4_GAME_SKILLS:
        text = (SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")
        for block in _extract_json_blocks(text):
            units = (block.get("changes") or {}).get("units")
            if not isinstance(units, list):
                continue
            for unit in units:
                checked_units += 1
                errors = validator_mod.validate_domain(REPO_ROOT, {"units": [unit]}, {}, domain)
                assert errors == [], f"{skill_name} 单元 {unit.get('id')!r} 未通过 validate_domain: {errors}"

    assert checked_units == 6

    stage_rules = {
        stage["id"]: stage["critic"]["rules"]
        for stage in domain["stages"]
        if isinstance(stage.get("critic"), dict)
    }
    expected_skill_rules = {
        "game-concept-artist": stage_rules["concept_art"],
        "game-turnaround-artist": stage_rules["turnaround_sheet"],
        "game-3d-tech-artist": stage_rules["asset_3d_pack"],
    }
    for skill_name, rules in expected_skill_rules.items():
        text = (SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")
        for rule_id in rules:
            assert rule_id in text, f"{skill_name} 缺少 domain.json Critic 规则 ID: {rule_id!r}"

