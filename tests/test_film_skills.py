"""M2 Task 2 单元测试：三位影视商业广告专家 Skill 的规范、红线约束与提案模板校验。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"
SCRIPTS_DIR = SKILLS_DIR / "studio-orchestrator" / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

SPECIALIST_SKILLS: tuple[str, ...] = (
    "film-commercial-director",
    "film-art-director",
    "film-cinematographer",
)

_JSON_BLOCK_RE = re.compile(r"^[ \t]*```json\s*\n(.*?)\n[ \t]*```", re.DOTALL | re.MULTILINE)


def _parse_frontmatter(skill_md: Path) -> dict[str, str]:
    """用纯标准库解析 SKILL.md 顶部的简单 YAML frontmatter。"""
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


def _extract_json_blocks(markdown_text: str) -> list[dict]:
    """提取 Markdown 中所有 fenced json 代码块并解析为 JSON 对象。"""
    blocks: list[dict] = []
    for match in _JSON_BLOCK_RE.finditer(markdown_text):
        parsed = json.loads(match.group(1))
        assert isinstance(parsed, dict)
        blocks.append(parsed)
    return blocks


def test_film_skills_exist_with_valid_frontmatter_and_match_domain_active_stages() -> None:
    """全部 6 个专家 SKILL.md 必须存在、frontmatter 合规，并与 domain.json 活跃阶段声明完全对齐。"""
    import contract

    domain = contract.load_domain("film-commercial", studio_root=REPO_ROOT)
    declared_active_skills: set[str] = set()
    for stage in contract.active_stages(domain):
        declared_active_skills.update(stage.get("skills") or [])

    all_expected_skills = set(SPECIALIST_SKILLS) | {
        "film-motion-director",
        "film-sound-designer",
        "film-post-editor",
    }
    assert declared_active_skills == all_expected_skills

    for skill_name in sorted(all_expected_skills):
        skill_md = SKILLS_DIR / skill_name / "SKILL.md"
        assert skill_md.is_file(), f"缺少专家 Skill 文件: {skill_md}"
        meta = _parse_frontmatter(skill_md)
        assert meta.get("name") == skill_name
        assert meta.get("description") and len(meta["description"]) >= 20


def test_all_film_skills_enforce_proposal_handoff_and_dual_language_contract() -> None:
    """所有专家 Skill 必须声明 Change Proposal 交接、禁止直写契约与双语字段规范。"""
    for skill_name in SPECIALIST_SKILLS:
        text = (SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")
        # 交接协议与单写者边界
        assert "studio_cli.py commit" in text
        assert "project.json" in text and "assets_bible.json" in text
        assert "严禁直接修改" in text
        assert "base_project_revision" in text
        # 双语契约
        assert "summary_plain" in text
        assert "spec_pro" in text
        # 禁止冗余 locked 布尔
        assert "locked" in text


def test_director_art_director_and_cinematographer_domain_hard_rules() -> None:
    """验证各专家 Skill 覆盖对应的核心方法论、字段契约与行业红线。"""
    director_text = (SKILLS_DIR / "film-commercial-director" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    for token in (
        "USP",
        "Packshot",
        "ext.commercial.overlay",
        "logo_ref_id",
        "in_sec",
        "out_sec",
        "commercial_no_rendered_small_text",
        "commercial_overlay_safe_space",
        "commercial_product_fidelity",
        '"scope": "project"',
        '"scope": "unit"',
    ):
        assert token in director_text, f"film-commercial-director 缺少关键规则: {token!r}"

    art_text = (SKILLS_DIR / "film-art-director" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    for token in (
        "decoded_visuals",
        "global_sections.global_style",
        "reference_assets",
        "subjects",
        "lighting_rig",
        "color_grade_lut",
        "preserve_constraints",
        '"scope": "bible"',
        '"scope": "group"',
        "dependency_hash",
        "stale",
    ):
        assert token in art_text, f"film-art-director 缺少关键规则: {token!r}"

    cine_text = (SKILLS_DIR / "film-cinematographer" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    for token in (
        "single_image_edit",
        "image_generation",
        "inputs.image",
        "person_swap_edit",
        "dependencies",
        "24mm",
        "50mm",
        "85mm",
        "100mm",
        "f/8",
        "太暗了",
        "看不清材质细节",
        "主体变形",
        "底部没地方放字",
        "不够高级",
        '"scope": "unit"',
    ):
        assert token in cine_text, f"film-cinematographer 缺少关键规则: {token!r}"


def test_documented_proposal_templates_parse_and_commit_cleanly_through_validator(
    tmp_path: Path,
) -> None:
    """三位专家 SKILL.md 中的 JSON 提案模板必须可解析，并能通过真实 commit + validator 校验。"""
    import contract

    # 1. 所有代码块均为合法 JSON，且提案块无冗余 locked 字段
    proposals_by_skill: dict[str, list[dict]] = {}
    for skill_name in SPECIALIST_SKILLS:
        text = (SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")
        blocks = _extract_json_blocks(text)
        assert blocks, f"{skill_name} 至少应包含一个 JSON 提案模板"
        proposals_by_skill[skill_name] = blocks
        for block in blocks:
            if "scope" in block:
                assert block["scope"] in contract.VALID_PROPOSAL_SCOPES
                assert "base_project_revision" in block
                assert "changes" in block

    # 2. 端到端串联美术 -> 导演 -> 摄影提案，确认完全满足 contract + film-commercial validator
    project_dir = tmp_path / "template_smoke"
    contract.init_project(
        project_dir,
        project_name="template_smoke",
        domain_id="film-commercial",
        user_brief_plain="智能手表广告模板联调",
        studio_root=REPO_ROOT,
        default_adapter="mock_media",
    )
    watch_ref = project_dir / "refs" / "asset_001_watch_front.png"
    logo_ref = project_dir / "refs" / "asset_002_brand_logo_white.png"
    watch_ref.write_bytes(b"watch-bytes")
    logo_ref.write_bytes(b"logo-bytes")
    watch_sha = contract.compute_file_sha256(watch_ref)
    logo_sha = contract.compute_file_sha256(logo_ref)

    def _next_rev() -> int:
        return json.loads((project_dir / "project.json").read_text(encoding="utf-8"))[
            "project_revision"
        ]

    # 提交美术指导的 bible 提案（global_style / subjects / reference_assets）
    for proposal in proposals_by_skill["film-art-director"]:
        if proposal.get("scope") == "bible":
            copied = json.loads(json.dumps(proposal))
            copied["base_project_revision"] = _next_rev()
            if copied.get("target_id") == "root":
                copied["changes"]["reference_assets"][0]["sha256"] = watch_sha
                copied["changes"]["reference_assets"][1]["sha256"] = logo_sha
            contract.commit_proposal(project_dir, copied)

    # 提交导演的 project 初始方案骨架与 unit 微调提案
    for proposal in proposals_by_skill["film-commercial-director"]:
        copied = json.loads(json.dumps(proposal))
        copied["base_project_revision"] = _next_rev()
        contract.commit_proposal(project_dir, copied)

    # 提交美术指导的 group 基线提案（sc_01 已由导演骨架创建）
    for proposal in proposals_by_skill["film-art-director"]:
        if proposal.get("scope") == "group":
            copied = json.loads(json.dumps(proposal))
            copied["base_project_revision"] = _next_rev()
            contract.commit_proposal(project_dir, copied)

    # 提交摄影指导的 unit 提案（映射 target_id 到已存在的 shot_01_kf 验证字段与校验器）
    for proposal in proposals_by_skill["film-cinematographer"]:
        if proposal.get("scope") == "unit":
            copied = json.loads(json.dumps(proposal))
            copied["base_project_revision"] = _next_rev()
            copied["target_id"] = "shot_01_kf"
            contract.commit_proposal(project_dir, copied)

    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    assert errors == [], f"模板提案联调校验失败: {errors!r}"
