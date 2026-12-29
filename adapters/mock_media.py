"""纯 Python 标准库离线占位执行适配器（``mock_media``）。

仅使用 ``hashlib``、``json``、``pathlib``、``struct``、``zlib`` 与 ``datetime``，
支持零成本生成合法 PNG（64x36 RGB）、UTF-8 Markdown 文本与其他格式占位字节，
以及 ``dry_run`` 预览与 ``fail_unit_ids`` 故障注入。
"""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .base import AdapterError, BaseAdapter

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_MOCK_PNG_WIDTH = 64
_MOCK_PNG_HEIGHT = 36
_DEFAULT_EXPECTED_ARTIFACTS: list[dict[str, str]] = [
    {
        "id": "primary",
        "role": "primary",
        "filename": "primary.png",
        "media_type": "image/png",
    }
]


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    """构造单个带长度与 CRC32 校验码的 PNG Chunk。"""
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack("!I", len(data)) + chunk_type + data + struct.pack("!I", crc)


def _generate_deterministic_png(unit_id: str, revision: int, seed: int | None) -> bytes:
    """基于 ``unit_id:revision:seed`` 的 SHA-256 摘要生成确定性 64x36 RGB PNG 字节流。"""
    seed_token = f"{unit_id}:{revision}:{seed}".encode("utf-8")
    digest = hashlib.sha256(seed_token).digest()
    r, g, b = digest[0], digest[1], digest[2]

    # IHDR: 64x36, 8-bit, RGB(2), zlib(0), adaptive filter(0), non-interlaced(0)
    ihdr_data = struct.pack("!IIBBBBB", _MOCK_PNG_WIDTH, _MOCK_PNG_HEIGHT, 8, 2, 0, 0, 0)

    # 每行前导 filter byte 0 + 64 像素 RGB 三元组
    scanline = b"\x00" + bytes((r, g, b)) * _MOCK_PNG_WIDTH
    raw_image = scanline * _MOCK_PNG_HEIGHT
    idat_data = zlib.compress(raw_image, level=6)

    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr_data)
        + _png_chunk(b"IDAT", idat_data)
        + _png_chunk(b"IEND", b"")
    )


def _generate_markdown_bytes(
    unit_id: str,
    revision: int,
    prompt: str | None,
    summary_plain: str,
) -> bytes:
    """生成包含单元标题、白话摘要与提示词的 UTF-8 Markdown 占位文本。"""
    lines = [f"# {unit_id} (v{revision})", ""]
    if summary_plain:
        lines.append(f"Summary: {summary_plain}")
        lines.append("")
    if prompt is not None:
        lines.append(f"Prompt: {prompt}")
        lines.append("")
    return "\n".join(lines).encode("utf-8")


def _extract_fail_unit_ids(container: dict[str, Any] | None) -> set[str]:
    """从配置容器的 ``options.fail_unit_ids`` 提取待注入失败的单元 ID 集合。"""
    if not isinstance(container, dict):
        return set()
    options = container.get("options")
    if not isinstance(options, dict):
        return set()
    raw_ids = options.get("fail_unit_ids")
    if not isinstance(raw_ids, list):
        return set()
    return {str(uid) for uid in raw_ids if isinstance(uid, str) and uid}


def _safe_child_path(base_dir: Path, relative_name: str, label: str) -> Path:
    """校验相对文件名不越出目标目录，防止路径穿越。"""
    if not relative_name or "\x00" in relative_name:
        raise AdapterError(f"非法的{label}: {relative_name!r}")
    base_resolved = base_dir.resolve()
    candidate = (base_resolved / relative_name).resolve()
    if not candidate.is_relative_to(base_resolved) or candidate == base_resolved:
        raise AdapterError(f"{label}越界拒绝写入: {relative_name!r}")
    return candidate


def _safe_unit_dir(raw_root: Path, unit_id: str) -> Path:
    """校验 ``unit_id`` 为单个安全目录名并返回 ``raw/<unit_id>`` 路径。"""
    if (
        not unit_id
        or unit_id in (".", "..")
        or "/" in unit_id
        or "\\" in unit_id
        or "\x00" in unit_id
    ):
        raise AdapterError(f"非法的 unit_id: {unit_id!r}")
    return _safe_child_path(raw_root, unit_id, label="unit_id")


def _write_json_lf(path: Path, data: Any) -> None:
    """以 UTF-8 编码和统一 LF 换行符写入 JSON 文件。"""
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def _default_filename_for_artifact(artifact_id: str, media_type: str) -> str:
    """当预期产物未显式指定文件名时，根据 ``media_type`` 推导安全默认文件名。"""
    if media_type == "image/png":
        return f"{artifact_id}.png"
    if media_type.startswith("text/"):
        return f"{artifact_id}.md"
    return f"{artifact_id}.bin"


class MockMediaAdapter(BaseAdapter):
    """纯标准库离线 Mock 执行适配器（零外部依赖、零真实费用）。"""

    adapter_id: str = "mock_media"
    execution_mode: str = "in_process"
    is_paid: bool = False

    def prepare_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        items: list[dict[str, Any]],
        profile: dict[str, Any],
    ) -> dict[str, Any]:
        """将待执行单元编译为 ``run_dir / "mock_jobs.json"`` 原生任务清单。"""
        del project_dir  # 离线 mock 无需读取外部项目文件，保持签名一致
        target_run_dir = Path(run_dir)
        target_run_dir.mkdir(parents=True, exist_ok=True)

        jobs: list[dict[str, Any]] = []
        for item in items:
            spec_pro = item.get("spec_pro") or {}
            jobs.append(
                {
                    "unit_id": item["unit_id"],
                    "target_revision": item.get("target_revision", int(item.get("base_revision", 0)) + 1),
                    "capability": item.get("capability") or spec_pro.get("capability"),
                    "prompt": spec_pro.get("prompt"),
                    "summary_plain": item.get("summary_plain", ""),
                    "expected_artifacts": item.get("expected_artifacts") or _DEFAULT_EXPECTED_ARTIFACTS,
                }
            )

        jobs_payload = {
            "adapter": self.adapter_id,
            "execution_mode": self.execution_mode,
            "profile": profile,
            "jobs": jobs,
        }
        jobs_path = target_run_dir / "mock_jobs.json"
        _write_json_lf(jobs_path, jobs_payload)
        return {
            "native_files": ["mock_jobs.json"],
            "estimated_dispatches": len(items),
        }

    def execute_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        manifest: dict[str, Any],
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """执行离线 Mock 产物生成；支持 ``dry_run`` 与 ``fail_unit_ids`` 故障注入。"""
        del project_dir
        target_run_dir = Path(run_dir)
        items = manifest.get("items") or []
        global_fail_ids = _extract_fail_unit_ids(manifest.get("profile"))

        results_items: dict[str, dict[str, Any]] = {}
        succeeded_count = 0
        failed_count = 0

        for item in items:
            unit_id = str(item["unit_id"])
            spec_pro = item.get("spec_pro") or {}
            params = spec_pro.get("params") or {}
            raw_seed = params.get("seed")
            seed: int | None = raw_seed if isinstance(raw_seed, int) and not isinstance(raw_seed, bool) else None
            revision = int(item.get("target_revision") or (int(item.get("base_revision", 0)) + 1))
            prompt = spec_pro.get("prompt")
            summary_plain = str(item.get("summary_plain") or "")

            item_fail_ids = global_fail_ids | _extract_fail_unit_ids(item.get("profile"))
            is_injected_failure = unit_id in item_fail_ids

            if dry_run:
                results_items[unit_id] = {
                    "item_status": "failed" if is_injected_failure else "succeeded",
                    "provider": "mock_local",
                    "model": "mock-v1",
                    "seed": seed,
                    "raw_outputs": {},
                    "raw_meta_path": None,
                    "error": "injected_mock_failure" if is_injected_failure else None,
                }
                continue

            if is_injected_failure:
                failed_count += 1
                results_items[unit_id] = {
                    "item_status": "failed",
                    "provider": "mock_local",
                    "model": "mock-v1",
                    "seed": seed,
                    "raw_outputs": {},
                    "raw_meta_path": None,
                    "error": "injected_mock_failure",
                }
                continue

            raw_root = target_run_dir / "raw"
            unit_raw_dir = _safe_unit_dir(raw_root, unit_id)
            unit_raw_dir.mkdir(parents=True, exist_ok=True)

            expected_artifacts = item.get("expected_artifacts") or _DEFAULT_EXPECTED_ARTIFACTS
            raw_outputs: dict[str, str] = {}

            for artifact in expected_artifacts:
                artifact_id = str(artifact.get("id") or "primary")
                media_type = str(artifact.get("media_type") or "")
                filename = str(
                    artifact.get("filename")
                    or _default_filename_for_artifact(artifact_id, media_type)
                )
                out_path = _safe_child_path(unit_raw_dir, filename, label="artifact filename")
                out_path.parent.mkdir(parents=True, exist_ok=True)

                if media_type == "image/png" or filename.lower().endswith(".png"):
                    payload_bytes = _generate_deterministic_png(unit_id, revision, seed)
                elif media_type.startswith("text/"):
                    payload_bytes = _generate_markdown_bytes(
                        unit_id,
                        revision,
                        prompt if isinstance(prompt, str) or prompt is None else str(prompt),
                        summary_plain,
                    )
                else:
                    payload_bytes = (
                        f"mock_media:{unit_id}:v{revision}:{artifact_id}:{media_type}\n"
                    ).encode("utf-8")

                out_path.write_bytes(payload_bytes)
                raw_outputs[artifact_id] = (Path("raw") / unit_id / filename).as_posix()

            generated_at = datetime.now(timezone.utc).isoformat()
            raw_meta = {
                "id": unit_id,
                "provider": "mock_local",
                "model": "mock-v1",
                "seed": seed,
                "prompt": prompt,
                "generated_at": generated_at,
            }
            raw_meta_file = unit_raw_dir / "raw.meta.json"
            _write_json_lf(raw_meta_file, raw_meta)

            succeeded_count += 1
            results_items[unit_id] = {
                "item_status": "succeeded",
                "provider": "mock_local",
                "model": "mock-v1",
                "seed": seed,
                "raw_outputs": raw_outputs,
                "raw_meta_path": (Path("raw") / unit_id / "raw.meta.json").as_posix(),
                "error": None,
            }

        if dry_run:
            overall_status = "dry_run"
        elif failed_count == 0:
            overall_status = "succeeded"
        elif succeeded_count == 0:
            overall_status = "failed"
        else:
            overall_status = "partial_succeeded"

        return {
            "status": overall_status,
            "items": results_items,
        }
