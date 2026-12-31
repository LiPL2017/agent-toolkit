"""测试共用辅助函数模块（仅依赖 Python 标准库）。"""

from __future__ import annotations

import json
import re
import struct
import zlib
from pathlib import Path
from typing import Any

_JSON_BLOCK_RE = re.compile(
    r"^[ \t]*```json\s*\n(.*?)\n[ \t]*```", re.DOTALL | re.MULTILINE
)


def make_valid_png(
    rgb: tuple[int, int, int] = (32, 128, 220),
    *,
    width: int = 4,
    height: int = 4,
) -> bytes:
    """构造最小合法 RGB PNG 字节流，仅依赖 Python 标准库。"""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + ctype + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = (b"\x00" + bytes(rgb) * width) * height
    idat = zlib.compress(raw)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def parse_frontmatter(skill_md: Path) -> dict[str, str]:
    """使用纯标准库解析 SKILL.md 顶部的 YAML frontmatter（兼容 LF 与 CRLF）。"""
    text = skill_md.read_text(encoding="utf-8")
    match = re.match(r"\A---\r?\n(.*?)\r?\n---\r?\n", text, flags=re.DOTALL)
    assert match is not None, f"{skill_md} 缺少合法 YAML frontmatter 分隔符 '---'"

    fields: dict[str, str] = {}
    for raw_line in match.group(1).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert ":" in line, f"{skill_md} frontmatter 行格式非法: {raw_line!r}"
        key, val = line.split(":", 1)
        fields[key.strip()] = val.strip().strip('"').strip("'")
    return fields


def extract_json_blocks(markdown_text: str) -> list[dict[str, Any]]:
    """提取 Markdown 中所有 fenced json 代码块并解析为 JSON 对象。"""
    blocks: list[dict[str, Any]] = []
    for match in _JSON_BLOCK_RE.finditer(markdown_text):
        parsed = json.loads(match.group(1))
        assert isinstance(parsed, dict), "每个 ```json 示例块都应解析为 JSON 对象"
        blocks.append(parsed)
    return blocks


def write_text_domain_fixture(
    extra_domains_dir: Path,
    domain_id: str = "text-brief",
) -> Path:
    """在临时目录写入极简非图片（text_generation/markdown）测试领域包。"""
    domain_dir = extra_domains_dir / domain_id
    domain_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "1.0",
        "domain_id": domain_id,
        "display_name": "结构化文本简报",
        "description": "面向非图像文本/Markdown 产物的极简测试领域包，用于验证底座与领域语义解耦。",
        "unit_label": "章节",
        "group_label": "板块",
        "default_engine_profiles": {
            "text_generation": {
                "adapter": "mock_media",
                "alternatives": [],
                "options": {"output_format": "markdown"},
            }
        },
        "stages": [
            {
                "id": "intake",
                "title_plain": "资料与目标收集",
                "kind": "intake",
                "skills": [],
                "ui_widget": "intake_upload",
                "gate": None,
            },
            {
                "id": "plan",
                "title_plain": "提纲与章节规划",
                "kind": "plan",
                "skills": [],
                "ui_widget": "plan_cards",
                "gate": {
                    "id": "gate_1_outline",
                    "title_plain": "提纲确认",
                    "gate_kind": "plan_approval",
                    "blocking": True,
                },
            },
            {
                "id": "draft_production",
                "title_plain": "章节正文生成",
                "kind": "unit_production",
                "skills": [],
                "supported_capabilities": ["text_generation"],
                "critic": {"enabled": False, "max_auto_retries": 0, "rules": []},
                "ui_widget": "gallery_review",
                "gate": {
                    "id": "gate_2_drafts",
                    "title_plain": "章节正文逐节验收与锁版",
                    "gate_kind": "artifact_lock",
                    "blocking": True,
                },
            },
            {
                "id": "final_delivery",
                "title_plain": "成稿汇总与交付",
                "kind": "assemble",
                "skills": [],
                "supported_capabilities": ["text_generation"],
                "ui_widget": "delivery_view",
                "gate": {
                    "id": "gate_3_delivery",
                    "title_plain": "最终交付确认",
                    "gate_kind": "delivery_accept",
                    "blocking": True,
                },
            },
        ],
    }
    (domain_dir / "domain.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return extra_domains_dir


def critic_snapshot(project_dir, uid):
    """模拟审核开始时取得单元的发布快照。"""
    project = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))
    unit = next(u for u in project["units"] if u["id"] == uid)
    return dict(unit_id=uid, run_id=unit["lineage"]["last_run_id"],
                artifact_revision=unit["current_revision"])
