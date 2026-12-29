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
