"""M3 Task 1 单元测试：运镜导演、声音设计与后期剪辑三位影视专家 Skill 校验。"""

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

M3_SKILLS: tuple[str, ...] = (
    "film-motion-director",
    "film-sound-designer",
    "film-post-editor",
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


def test_m3_skills_exist_utf8_with_valid_frontmatter() -> None:
    """3 个 M3 专家 SKILL.md 必须存在、采用 UTF-8 编码且 frontmatter 合法。"""
    for skill_name in M3_SKILLS:
        skill_md = SKILLS_DIR / skill_name / "SKILL.md"
        assert skill_md.is_file(), f"缺少 M3 专家 Skill 文件: {skill_md}"
        meta = _parse_frontmatter(skill_md)
        assert meta.get("name") == skill_name
        description = meta.get("description", "")
        assert description and len(description) >= 20


def test_m3_skills_enforce_single_writer_ssot_and_bilingual_contract() -> None:
    """3 个 M3 专家 Skill 必须声明单写者交接、SSOT 与双语契约规范。"""
    for skill_name in M3_SKILLS:
        text = (SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")
        assert "Structured Change Proposal" in text
        assert "studio_cli.py commit" in text
        assert "project.json" in text and "assets_bible.json" in text
        assert "严禁直接修改" in text
        assert "unit.status" in text
        assert "base_project_revision" in text
        assert "summary_plain" in text
        assert "spec_pro" in text
        assert "dependencies" in text


def test_m3_skills_cover_required_domain_terms_and_rules() -> None:
    """验证三位 M3 专家 Skill 覆盖各自的核心术语、能力与约束规则。"""
    required_tokens: dict[str, tuple[str, ...]] = {
        "film-motion-director": (
            "video_production",
            "video_generation",
            "frame_bucket",
            "depends_on",
            "Dolly",
            "Truck",
            "Pedestal",
            "Orbit",
            "Crane",
            "Static Micro-breathe",
            "16fps",
            "24fps",
            "3d_previs",
            "first_frame",
            "last_frame",
            "animatic",
            "Structured Change Proposal",
        ),
        "film-sound-designer": (
            "post_delivery",
            "audio_first",
            "video_first",
            "LUFS",
            "-14 LUFS",
            "-16 LUFS",
            "TTS",
            "Foley",
            "Ambient",
            "BGM",
            "media_compose",
            "audio_track",
            "Structured Change Proposal",
        ),
        "film-post-editor": (
            "post_delivery",
            "media_compose",
            "local_ffmpeg",
            "J-cut",
            "L-cut",
            "lut_path",
            "LUFS",
            "target_lufs",
            "ext.commercial.overlay",
            "headline",
            "subline",
            "logo_ref_id",
            "deliverable_id",
            "depends_on",
            "Structured Change Proposal",
        ),
    }

    for skill_name, tokens in required_tokens.items():
        text = (SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")
        for token in tokens:
            assert token in text, f"{skill_name} 缺少关键术语或规则: {token!r}"


def test_m3_skills_json_blocks_are_valid_and_free_of_forbidden_keys() -> None:
    """每个 SKILL.md 中的 ```json 代码块必须为合法 JSON，且绝不含 'locked' 或 'deps' 键。"""
    import contract

    for skill_name in M3_SKILLS:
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
