"""Task 4 单元测试：三段式适配器基类、标准元数据契约与纯标准库 mock_media 适配器。"""

from __future__ import annotations

import json
import struct
import sys
import zlib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _parse_png_chunks(raw_bytes: bytes) -> list[tuple[bytes, bytes]]:
    """解析并校验 PNG 签名、Chunk 长度与 CRC32，返回 ``[(chunk_type, data), ...]``。"""
    assert raw_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    pos = 8
    chunks: list[tuple[bytes, bytes]] = []
    while pos < len(raw_bytes):
        length = struct.unpack("!I", raw_bytes[pos : pos + 4])[0]
        chunk_type = raw_bytes[pos + 4 : pos + 8]
        data_start = pos + 8
        data_end = data_start + length
        data = raw_bytes[data_start:data_end]
        stored_crc = struct.unpack("!I", raw_bytes[data_end : data_end + 4])[0]
        computed_crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        assert stored_crc == computed_crc, f"Chunk {chunk_type!r} CRC 校验失败"
        chunks.append((chunk_type, data))
        pos = data_end + 4
    return chunks


def test_base_adapter_is_abstract_and_mock_attributes() -> None:
    """BaseAdapter 不可直接实例化，MockMediaAdapter 声明正确的类属性。"""
    from adapters.base import BaseAdapter
    from adapters.mock_media import MockMediaAdapter

    with pytest.raises(TypeError):
        BaseAdapter()  # type: ignore[abstract]

    adapter = MockMediaAdapter()
    assert adapter.adapter_id == "mock_media"
    assert adapter.execution_mode == "in_process"
    assert adapter.is_paid is False


def test_mock_media_generates_valid_png_and_markdown(tmp_path: Path) -> None:
    """验证 mock_media 生成合法 PNG（IHDR/IDAT/IEND + 确定性色彩）、Markdown 与 raw.meta.json。"""
    from adapters.mock_media import MockMediaAdapter

    project_dir = tmp_path / "proj"
    run_dir = project_dir / "work" / "runs" / "run_0001"
    project_dir.mkdir(parents=True)
    run_dir.mkdir(parents=True)

    items = [
        {
            "unit_id": "shot_01_kf",
            "base_revision": 0,
            "target_revision": 1,
            "capability": "image_generation",
            "summary_plain": "钛金属表壳极近特写",
            "spec_pro": {
                "capability": "image_generation",
                "prompt": "Macro close-up of brushed titanium watch",
                "params": {"seed": 42081},
            },
            "expected_artifacts": [
                {
                    "id": "primary",
                    "role": "primary",
                    "filename": "primary.png",
                    "media_type": "image/png",
                }
            ],
        },
        {
            "unit_id": "sec_01",
            "base_revision": 0,
            "target_revision": 1,
            "capability": "text_generation",
            "summary_plain": "市场趋势核心结论",
            "spec_pro": {
                "capability": "text_generation",
                "prompt": "Summarize Q4 AI hardware adoption trends",
                "params": {"seed": 77},
            },
            "expected_artifacts": [
                {
                    "id": "primary",
                    "role": "primary",
                    "filename": "primary.md",
                    "media_type": "text/markdown",
                }
            ],
        },
        {
            "unit_id": "asset_bin",
            "base_revision": 0,
            "target_revision": 1,
            "capability": "custom_bin",
            "summary_plain": "通用二进制回退产物",
            "spec_pro": {
                "capability": "custom_bin",
                "prompt": "Generate placeholder asset",
                "params": {},
            },
            "expected_artifacts": [
                {
                    "id": "blob",
                    "role": "primary",
                    "filename": "blob.bin",
                    "media_type": "application/octet-stream",
                }
            ],
        },
    ]
    profile = {"adapter": "mock_media", "options": {"aspect_ratio": "16:9"}}

    adapter = MockMediaAdapter()
    prep = adapter.prepare_batch(project_dir, run_dir, items, profile)
    assert prep["native_files"] == ["mock_jobs.json"]
    assert prep["estimated_dispatches"] == 3
    jobs_file = run_dir / "mock_jobs.json"
    assert jobs_file.is_file()
    jobs_data = json.loads(jobs_file.read_text(encoding="utf-8"))
    assert [j["unit_id"] for j in jobs_data["jobs"]] == ["shot_01_kf", "sec_01", "asset_bin"]

    manifest = {
        "run_id": "run_0001",
        "adapter": "mock_media",
        "execution_mode": "in_process",
        "profile": profile,
        "items": items,
    }
    result = adapter.execute_batch(project_dir, run_dir, manifest, dry_run=False)
    assert result["status"] == "succeeded"

    # 1) 验证 PNG 结构、宽高、解压扫描线与确定性颜色
    shot_res = result["items"]["shot_01_kf"]
    assert shot_res["item_status"] == "succeeded"
    assert shot_res["provider"] == "mock_local"
    assert shot_res["model"] == "mock-v1"
    assert shot_res["seed"] == 42081
    assert shot_res["error"] is None
    assert shot_res["raw_outputs"] == {"primary": "raw/shot_01_kf/primary.png"}
    assert shot_res["raw_meta_path"] == "raw/shot_01_kf/raw.meta.json"

    png_bytes = (run_dir / shot_res["raw_outputs"]["primary"]).read_bytes()
    chunks = _parse_png_chunks(png_bytes)
    assert [c[0] for c in chunks] == [b"IHDR", b"IDAT", b"IEND"]
    width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(
        "!IIBBBBB", chunks[0][1]
    )
    assert (width, height, bit_depth, color_type, comp, filt, interlace) == (64, 36, 8, 2, 0, 0, 0)
    raw_scanlines = zlib.decompress(chunks[1][1])
    assert len(raw_scanlines) == 36 * (1 + 64 * 3)
    assert chunks[2][1] == b""

    # 相同 unit_id:revision:seed 产物确定一致；不同 seed 颜色不同
    run_dir_2 = project_dir / "work" / "runs" / "run_0002"
    run_dir_2.mkdir(parents=True)
    res_same = adapter.execute_batch(project_dir, run_dir_2, manifest, dry_run=False)
    assert (run_dir_2 / res_same["items"]["shot_01_kf"]["raw_outputs"]["primary"]).read_bytes() == png_bytes

    manifest_diff_seed = {
        **manifest,
        "items": [
            {
                **items[0],
                "spec_pro": {**items[0]["spec_pro"], "params": {"seed": 99999}},
            }
        ],
    }
    run_dir_3 = project_dir / "work" / "runs" / "run_0003"
    run_dir_3.mkdir(parents=True)
    res_diff = adapter.execute_batch(project_dir, run_dir_3, manifest_diff_seed, dry_run=False)
    assert (run_dir_3 / res_diff["items"]["shot_01_kf"]["raw_outputs"]["primary"]).read_bytes() != png_bytes

    # 2) 验证 Markdown 文本与 raw.meta.json
    sec_res = result["items"]["sec_01"]
    assert sec_res["item_status"] == "succeeded"
    md_text = (run_dir / sec_res["raw_outputs"]["primary"]).read_text(encoding="utf-8")
    assert "# sec_01 (v1)" in md_text
    assert "Summarize Q4 AI hardware adoption trends" in md_text
    assert "市场趋势核心结论" in md_text

    raw_meta = json.loads((run_dir / sec_res["raw_meta_path"]).read_text(encoding="utf-8"))
    assert raw_meta["id"] == "sec_01"
    assert raw_meta["provider"] == "mock_local"
    assert raw_meta["model"] == "mock-v1"
    assert raw_meta["seed"] == 77
    assert raw_meta["prompt"] == "Summarize Q4 AI hardware adoption trends"
    assert isinstance(raw_meta["generated_at"], str) and raw_meta["generated_at"]

    # 3) 验证其他 media_type 的确定性 UTF-8 占位字节
    bin_res = result["items"]["asset_bin"]
    assert bin_res["item_status"] == "succeeded"
    bin_bytes = (run_dir / bin_res["raw_outputs"]["blob"]).read_bytes()
    assert len(bin_bytes) > 0
    assert "asset_bin" in bin_bytes.decode("utf-8")


def test_mock_media_dry_run_writes_nothing(tmp_path: Path) -> None:
    """dry_run=True 时返回 dry_run 状态，且不在 run_dir/raw 下写入任何文件。"""
    from adapters.mock_media import MockMediaAdapter

    project_dir = tmp_path / "proj"
    run_dir = project_dir / "work" / "runs" / "run_0001"
    run_dir.mkdir(parents=True)

    manifest = {
        "run_id": "run_0001",
        "profile": {"options": {}},
        "items": [
            {
                "unit_id": "shot_01_kf",
                "base_revision": 0,
                "target_revision": 1,
                "summary_plain": "试跑镜头",
                "spec_pro": {"prompt": "dry run prompt", "params": {"seed": 1}},
                "expected_artifacts": [
                    {
                        "id": "primary",
                        "role": "primary",
                        "filename": "primary.png",
                        "media_type": "image/png",
                    }
                ],
            }
        ],
    }

    adapter = MockMediaAdapter()
    result = adapter.execute_batch(project_dir, run_dir, manifest, dry_run=True)
    assert result["status"] == "dry_run"
    assert "shot_01_kf" in result["items"]
    assert not (run_dir / "raw").exists()
    assert list(run_dir.iterdir()) == []


def test_mock_media_fault_injection_partial_and_full_failure(tmp_path: Path) -> None:
    """fail_unit_ids 故障注入应精确触发 partial_succeeded 或 failed，且失败单元不落盘产物。"""
    from adapters.mock_media import MockMediaAdapter

    project_dir = tmp_path / "proj"
    items = [
        {
            "unit_id": "shot_01_kf",
            "base_revision": 0,
            "target_revision": 1,
            "summary_plain": "镜头 1",
            "spec_pro": {"prompt": "shot 1", "params": {"seed": 10}},
            "expected_artifacts": [
                {"id": "primary", "role": "primary", "filename": "primary.png", "media_type": "image/png"}
            ],
        },
        {
            "unit_id": "shot_02_kf",
            "base_revision": 0,
            "target_revision": 1,
            "summary_plain": "镜头 2",
            "spec_pro": {"prompt": "shot 2", "params": {"seed": 20}},
            "expected_artifacts": [
                {"id": "primary", "role": "primary", "filename": "primary.png", "media_type": "image/png"}
            ],
        },
    ]

    adapter = MockMediaAdapter()

    # 部分失败：仅 shot_02_kf 失败
    run_partial = project_dir / "work" / "runs" / "run_partial"
    run_partial.mkdir(parents=True)
    res_partial = adapter.execute_batch(
        project_dir,
        run_partial,
        {
            "run_id": "run_partial",
            "profile": {"options": {"fail_unit_ids": ["shot_02_kf"]}},
            "items": items,
        },
        dry_run=False,
    )
    assert res_partial["status"] == "partial_succeeded"
    assert res_partial["items"]["shot_01_kf"]["item_status"] == "succeeded"
    assert (run_partial / "raw" / "shot_01_kf" / "primary.png").is_file()
    assert res_partial["items"]["shot_02_kf"]["item_status"] == "failed"
    assert res_partial["items"]["shot_02_kf"]["error"] == "injected_mock_failure"
    assert res_partial["items"]["shot_02_kf"]["raw_outputs"] == {}
    assert res_partial["items"]["shot_02_kf"]["raw_meta_path"] is None
    assert not (run_partial / "raw" / "shot_02_kf").exists()

    # 全部失败：全局 + per-item fail_unit_ids 组合触发 failed
    run_full_fail = project_dir / "work" / "runs" / "run_fail"
    run_full_fail.mkdir(parents=True)
    items_with_per_item = [
        items[0],
        {**items[1], "profile": {"options": {"fail_unit_ids": ["shot_02_kf"]}}},
    ]
    res_fail = adapter.execute_batch(
        project_dir,
        run_full_fail,
        {
            "run_id": "run_fail",
            "profile": {"options": {"fail_unit_ids": ["shot_01_kf"]}},
            "items": items_with_per_item,
        },
        dry_run=False,
    )
    assert res_fail["status"] == "failed"
    assert res_fail["items"]["shot_01_kf"]["item_status"] == "failed"
    assert res_fail["items"]["shot_02_kf"]["item_status"] == "failed"
    assert not (run_full_fail / "raw" / "shot_01_kf").exists()
    assert not (run_full_fail / "raw" / "shot_02_kf").exists()


def test_build_standard_meta_allows_null_model_seed_and_prompt() -> None:
    """build_standard_meta 应严格符合 §5.3 多产物与可空字段契约。"""
    from adapters.base import build_standard_meta

    requested = {"aspect_ratio": "16:9"}
    resolved = {"width": 1280, "height": 720}
    inputs = {"image": "refs/watch.png"}
    artifacts = [
        {
            "id": "mesh",
            "role": "primary",
            "path": "outputs/prop_01/v001/mesh.glb",
            "media_type": "model/gltf-binary",
            "sha256": "sha256:1111",
        },
        {
            "id": "preview",
            "role": "preview",
            "path": "outputs/prop_01/v001/preview.png",
            "media_type": "image/png",
            "sha256": "sha256:2222",
        },
    ]

    meta = build_standard_meta(
        unit_id="prop_01",
        run_id="run_0007",
        revision=1,
        adapter="direct_model",
        provider="host",
        model=None,
        seed=None,
        prompt=None,
        full_prompt=None,
        requested=requested,
        resolved=resolved,
        inputs=inputs,
        artifacts=artifacts,
        generated_at=None,
        synced_at="2026-12-29T12:00:00+00:00",
    )

    assert set(meta.keys()) == {
        "id",
        "run_id",
        "revision",
        "adapter",
        "provider",
        "model",
        "seed",
        "prompt",
        "full_prompt",
        "requested",
        "resolved",
        "inputs",
        "artifacts",
        "generated_at",
        "synced_at",
    }
    assert meta["id"] == "prop_01"
    assert meta["run_id"] == "run_0007"
    assert meta["revision"] == 1
    assert meta["adapter"] == "direct_model"
    assert meta["provider"] == "host"
    assert meta["model"] is None
    assert meta["seed"] is None
    assert meta["prompt"] is None
    assert meta["full_prompt"] is None
    assert meta["generated_at"] is None
    assert meta["synced_at"] == "2026-12-29T12:00:00+00:00"
    assert len(meta["artifacts"]) == 2
    assert meta["artifacts"][0]["id"] == "mesh"
    assert meta["artifacts"][1]["role"] == "preview"

    # 确保传入字典/列表与返回元数据之间彼此隔离
    requested["aspect_ratio"] = "1:1"
    artifacts[0]["sha256"] = "mutated"
    assert meta["requested"]["aspect_ratio"] == "16:9"
    assert meta["artifacts"][0]["sha256"] == "sha256:1111"


def test_mock_media_rejects_path_traversal_in_unit_or_filename(tmp_path: Path) -> None:
    """mock_media 应拒绝 unit_id 或 artifact filename 中的路径穿越尝试。"""
    from adapters.base import AdapterError
    from adapters.mock_media import MockMediaAdapter

    adapter = MockMediaAdapter()
    project_dir = tmp_path / "proj"
    run_dir = project_dir / "work" / "runs" / "run_sec"
    run_dir.mkdir(parents=True)

    with pytest.raises(AdapterError):
        adapter.execute_batch(
            project_dir,
            run_dir,
            {
                "run_id": "run_sec",
                "items": [{"unit_id": "../evil", "spec_pro": {"params": {}}}],
            },
            dry_run=False,
        )

    with pytest.raises(AdapterError):
        adapter.execute_batch(
            project_dir,
            run_dir,
            {
                "run_id": "run_sec",
                "items": [
                    {
                        "unit_id": "shot_01",
                        "spec_pro": {"params": {}},
                        "expected_artifacts": [
                            {
                                "id": "primary",
                                "filename": "../../escape.png",
                                "media_type": "image/png",
                            }
                        ],
                    }
                ],
            },
            dry_run=False,
        )

