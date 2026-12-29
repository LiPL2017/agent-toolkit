"""M3 Task 5 单元测试：colab_blender 3D 预演适配器与 film-previs-layout Skill 校验。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"
SCRIPTS_DIR = SKILLS_DIR / "studio-orchestrator" / "scripts"
RUN_BLENDER_COLAB_PATH = (
    SKILLS_DIR / "colab-blender-previs" / "scripts" / "run_blender_colab.py"
)

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

_JSON_BLOCK_RE = re.compile(
    r"^[ \t]*```json\s*\n(.*?)\n[ \t]*```", re.DOTALL | re.MULTILINE
)


def _parse_flag_value(cmd: list[str], flag: str) -> str:
    """从命令行参数列表中提取指定标志位的值。"""
    idx = cmd.index(flag)
    return cmd[idx + 1]


def _seed_previs_project(tmp_path: Path) -> Path:
    """创建包含合法 scene.py、assets/ 与 previs.json 的测试项目目录。"""
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "scene.py").write_text(
        "def build_scene():\n    pass\n", encoding="utf-8"
    )
    assets_dir = proj_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    (assets_dir / "hero.glb").write_bytes(b"glTF\x02\x00\x00\x00dummy")
    (proj_dir / "previs.json").write_text(
        json.dumps(
            {
                "resolution": "1280x720",
                "fps": 24,
                "frames": 120,
                "samples": 16,
                "gpu": "l4",
                "grid_layout": "1x3",
                "export_depth": True,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return proj_dir


def _make_previs_item(
    unit_id: str = "shot_01_previs",
    *,
    scene: str = "scene.py",
    assets_dir: str | None = "assets",
    config: str | None = "previs.json",
    params: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
    expected_artifacts: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """构造测试用 3d_previs 执行单元条目。"""
    inputs: dict[str, Any] = {"scene": scene}
    if assets_dir is not None:
        inputs["assets_dir"] = assets_dir
    if config is not None:
        inputs["config"] = config

    item: dict[str, Any] = {
        "unit_id": unit_id,
        "capability": "3d_previs",
        "spec_pro": {
            "capability": "3d_previs",
            "inputs": inputs,
            "params": params if params is not None else {},
        },
    }
    if profile is not None:
        item["profile"] = profile
    if expected_artifacts is not None:
        item["expected_artifacts"] = expected_artifacts
    return item


def _populate_blender_outputs(
    proj_dir: Path,
    shot: str,
    *,
    include_depth: bool = False,
    meta: dict[str, Any] | None = None,
    empty_file: str | None = None,
    omit_file: str | None = None,
) -> Path:
    """在 ``<project_dir>/outputs/<shot>/`` 下写入模拟 Blender 渲染交付物。"""
    out_dir = proj_dir / "outputs" / shot
    out_dir.mkdir(parents=True, exist_ok=True)
    files: dict[str, bytes] = {
        "animatic.mp4": b"\x00\x00\x00\x18ftypmp42animatic",
        "preview_grid.png": b"\x89PNG\r\n\x1a\npreview",
        "first_frame.png": b"\x89PNG\r\n\x1a\nfirst",
        "last_frame.png": b"\x89PNG\r\n\x1a\nlast",
    }
    if include_depth:
        files["depth.mp4"] = b"\x00\x00\x00\x18ftypmp42depth"
        files["depth_first_frame.png"] = b"\x89PNG\r\n\x1a\ndepthfirst"

    for name, payload in files.items():
        if name == omit_file:
            continue
        target = out_dir / name
        target.write_bytes(b"" if name == empty_file else payload)

    if meta is not None:
        (out_dir / "render.meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return out_dir


def test_load_adapter_registers_paid_colab_blender() -> None:
    """验证 adapter_loader 可正常加载 colab_blender 且 is_paid 为 True。"""
    import adapter_loader

    adapter = adapter_loader.load_adapter("colab_blender", studio_root=REPO_ROOT)
    assert adapter.adapter_id == "colab_blender"
    assert adapter.execution_mode == "subprocess"
    assert adapter.is_paid is True


@pytest.mark.parametrize(
    "bad_profile",
    [
        {"gpu": "t4"},
        {"options": {"gpu": "T4"}},
        {"high_mem": True},
        {"options": {"high_mem": True}},
        {"options": {"high-mem": True}},
        {"gpu": "a100-high-mem"},
        {"options": {"gpu": "l4_high_mem"}},
    ],
)
def test_rejects_t4_and_high_mem_gpu_profiles(
    tmp_path: Path, bad_profile: dict[str, Any]
) -> None:
    """严禁 t4、high_mem=True 或任何包含 high-mem/high_mem 的 GPU 配置。"""
    from adapters.base import AdapterError
    from adapters.colab_blender import ColabBlenderAdapter

    proj_dir = _seed_previs_project(tmp_path)
    run_dir = proj_dir / "work" / "runs" / "run_0001"
    adapter = ColabBlenderAdapter(studio_root=REPO_ROOT)
    item = _make_previs_item(profile=bad_profile)

    with pytest.raises(AdapterError):
        adapter.prepare_batch(proj_dir, run_dir, [item], {})

    manifest = {
        "run_id": "run_0001",
        "profile": {},
        "items": [item],
    }
    with pytest.raises(AdapterError):
        adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=True)


def test_rejects_missing_or_escaping_inputs_and_invalid_shot(tmp_path: Path) -> None:
    """拒绝缺失或越界的 scene / assets_dir / config 以及非法 shot 名称。"""
    from adapters.base import AdapterError
    from adapters.colab_blender import ColabBlenderAdapter

    proj_dir = _seed_previs_project(tmp_path)
    outside_scene = tmp_path / "evil.py"
    outside_scene.write_text("print('evil')", encoding="utf-8")
    outside_assets = tmp_path / "evil_assets"
    outside_assets.mkdir()
    outside_cfg = tmp_path / "evil.json"
    outside_cfg.write_text("{}", encoding="utf-8")

    run_dir = proj_dir / "work" / "runs" / "run_0001"
    adapter = ColabBlenderAdapter(studio_root=REPO_ROOT)

    bad_items = [
        _make_previs_item(scene="missing.py"),
        _make_previs_item(scene="../evil.py"),
        _make_previs_item(scene=str(outside_scene)),
        _make_previs_item(assets_dir="missing_assets"),
        _make_previs_item(assets_dir="../evil_assets"),
        _make_previs_item(assets_dir=str(outside_assets)),
        _make_previs_item(config="missing.json"),
        _make_previs_item(config="../evil.json"),
        _make_previs_item(config=str(outside_cfg)),
        _make_previs_item(params={"shot": "../escape"}),
        _make_previs_item(params={"shot": "a/b"}),
        _make_previs_item(params={"shot": "a\\b"}),
        _make_previs_item(params={"shot": "bad..shot"}),
        _make_previs_item(params={"shot": "bad\x00shot"}),
    ]
    for bad_item in bad_items:
        with pytest.raises(AdapterError):
            adapter.prepare_batch(proj_dir, run_dir, [bad_item], {})


def test_prepare_batch_and_dry_run_use_absolute_paths_and_no_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prepare_batch 写出 blender_batches.json；dry_run 输出全绝对路径且包含 --no-fallback。"""
    from adapters.colab_blender import ColabBlenderAdapter

    proj_dir = _seed_previs_project(tmp_path)
    run_dir = proj_dir / "work" / "runs" / "run_0007"
    adapter = ColabBlenderAdapter(studio_root=REPO_ROOT)

    called = False

    def _fail_if_called(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        raise AssertionError("dry_run 不得调用 _run_subprocess")

    monkeypatch.setattr(adapter, "_run_subprocess", _fail_if_called)

    item = _make_previs_item(
        unit_id="Shot_01_Previs",
        params={
            "shot": "shot_01",
            "resolution": "1920x1080",
            "fps": 24,
            "frames": 96,
            "samples": 32,
            "grid_layout": "2x2",
            "export_depth": False,
        },
        profile={"options": {"gpu": "a100"}},
    )
    summary = adapter.prepare_batch(proj_dir, run_dir, [item], {"gpu": "l4"})
    assert summary["native_files"] == ["blender_batches.json"]
    assert summary["estimated_dispatches"] == 1
    batches_doc = json.loads((run_dir / "blender_batches.json").read_text(encoding="utf-8"))
    assert batches_doc["adapter"] == "colab_blender"
    assert len(batches_doc["units"]) == 1
    assert batches_doc["units"][0]["gpu"] == "a100"

    manifest = {"run_id": "run_0007", "profile": {"gpu": "l4"}, "items": [item]}
    result = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=True)
    assert called is False
    assert result["status"] == "dry_run"
    assert len(result["commands"]) == 1

    cmd = result["commands"][0]
    assert cmd[0] == sys.executable
    assert Path(cmd[1]).is_absolute()
    assert Path(cmd[1]).resolve() == RUN_BLENDER_COLAB_PATH.resolve()
    assert "--no-fallback" in cmd
    assert "--no-depth" in cmd
    assert _parse_flag_value(cmd, "--gpu") == "a100"
    assert _parse_flag_value(cmd, "--shot") == "shot_01"
    assert _parse_flag_value(cmd, "--resolution") == "1920x1080"
    assert _parse_flag_value(cmd, "--fps") == "24"
    assert _parse_flag_value(cmd, "--frames") == "96"
    assert _parse_flag_value(cmd, "--samples") == "32"
    assert _parse_flag_value(cmd, "--grid-layout") == "2x2"
    session = _parse_flag_value(cmd, "--session")
    assert re.fullmatch(r"[a-z0-9-]+", session)
    assert session.startswith("studio-run-0007-shot-01-previs")

    for path_flag in ("--project-dir", "--scene", "--assets-dir", "--config"):
        assert Path(_parse_flag_value(cmd, path_flag)).is_absolute()


def test_execute_batch_copies_default_and_depth_artifacts_and_preserves_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """成功执行时拷贝 4 个默认多产物及可选 depth 产物，raw.meta.json 保留真实字段且 seed/model 为 None。"""
    from adapters.colab_blender import ColabBlenderAdapter

    proj_dir = _seed_previs_project(tmp_path)
    run_dir = proj_dir / "work" / "runs" / "run_0002"
    adapter = ColabBlenderAdapter(studio_root=REPO_ROOT)

    recorded_cmds: list[list[str]] = []

    def _fake_run(
        cmd: list[str], *, cwd: Path | None = None, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(cmd)
        shot = _parse_flag_value(cmd, "--shot")
        _populate_blender_outputs(
            proj_dir,
            shot,
            include_depth=(shot == "shot_02"),
            meta={
                "shot": shot,
                "gpu": "l4",
                "blender_version": "4.2.3",
                "resolution": [1280, 720],
                "fps": 24,
                "frame_start": 1,
                "frame_end": 120,
                "samples": 16,
                "grid_layout": "1x3",
            },
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

    monkeypatch.setattr(adapter, "_run_subprocess", _fake_run)

    item_default = _make_previs_item(
        unit_id="shot_01_previs",
        params={"shot": "shot_01", "export_depth": True},
    )
    item_with_depth = _make_previs_item(
        unit_id="shot_02_previs",
        params={"shot": "shot_02", "export_depth": True},
        expected_artifacts=[
            {"id": "animatic", "role": "primary", "filename": "animatic.mp4", "media_type": "video/mp4"},
            {"id": "preview_grid", "role": "preview", "filename": "preview_grid.png", "media_type": "image/png"},
            {"id": "first_frame", "role": "first_frame", "filename": "first_frame.png", "media_type": "image/png"},
            {"id": "last_frame", "role": "last_frame", "filename": "last_frame.png", "media_type": "image/png"},
            {"id": "depth", "role": "depth", "filename": "depth.mp4", "media_type": "video/mp4"},
            {"id": "depth_first_frame", "role": "depth_first_frame", "filename": "depth_first_frame.png", "media_type": "image/png"},
        ],
    )
    manifest = {"run_id": "run_0002", "profile": {}, "items": [item_default, item_with_depth]}
    result = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=False)

    assert len(recorded_cmds) == 2
    assert "--depth" in recorded_cmds[0]
    assert result["status"] == "succeeded"

    res1 = result["items"]["shot_01_previs"]
    assert res1["item_status"] == "succeeded"
    assert res1["provider"] == "colab_l4_blender"
    assert res1["model"] is None
    assert res1["seed"] is None
    assert set(res1["raw_outputs"].keys()) == {
        "animatic",
        "preview_grid",
        "first_frame",
        "last_frame",
    }
    for rel in res1["raw_outputs"].values():
        assert (run_dir / rel).is_file() and (run_dir / rel).stat().st_size > 0

    meta1 = json.loads((run_dir / res1["raw_meta_path"]).read_text(encoding="utf-8"))
    assert meta1["gpu"] == "l4"
    assert meta1["blender_version"] == "4.2.3"
    assert meta1["resolution"] == [1280, 720]
    assert meta1["fps"] == 24
    assert meta1["provider"] == "colab_l4_blender"
    assert meta1["seed"] is None
    assert meta1["model"] is None

    res2 = result["items"]["shot_02_previs"]
    assert res2["item_status"] == "succeeded"
    assert set(res2["raw_outputs"].keys()) == {
        "animatic",
        "preview_grid",
        "first_frame",
        "last_frame",
        "depth",
        "depth_first_frame",
    }
    for rel in res2["raw_outputs"].values():
        assert (run_dir / rel).is_file() and (run_dir / rel).stat().st_size > 0


@pytest.mark.parametrize(
    ("omit_file", "empty_file", "expected_name"),
    [
        ("last_frame.png", None, "last_frame.png"),
        (None, "animatic.mp4", "animatic.mp4"),
    ],
)
def test_missing_or_empty_required_output_marks_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    omit_file: str | None,
    empty_file: str | None,
    expected_name: str,
) -> None:
    """任意预期必选产物缺失或为 0 字节时标记 item_status='failed'。"""
    from adapters.colab_blender import ColabBlenderAdapter

    proj_dir = _seed_previs_project(tmp_path)
    run_dir = proj_dir / "work" / "runs" / "run_0003"
    adapter = ColabBlenderAdapter(studio_root=REPO_ROOT)

    def _fake_run(
        cmd: list[str], *, cwd: Path | None = None, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        _populate_blender_outputs(
            proj_dir, "shot_01", omit_file=omit_file, empty_file=empty_file
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

    monkeypatch.setattr(adapter, "_run_subprocess", _fake_run)

    manifest = {
        "run_id": "run_0003",
        "profile": {},
        "items": [_make_previs_item(unit_id="shot_01_previs", params={"shot": "shot_01"})],
    }
    result = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=False)
    assert result["status"] == "failed"
    item_res = result["items"]["shot_01_previs"]
    assert item_res["item_status"] == "failed"
    assert item_res["error"] == f"missing_or_empty_output:{expected_name}"


@pytest.mark.parametrize("failure_kind", ["nonzero", "timeout", "oserror"])
def test_subprocess_failure_marks_unknown_and_aborts_following_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_kind: str
) -> None:
    """非零退出码 / 超时 / OSError 标记 unknown 并中止后续未执行单元。"""
    from adapters.colab_blender import ColabBlenderAdapter

    proj_dir = _seed_previs_project(tmp_path)
    run_dir = proj_dir / "work" / "runs" / "run_0004"
    adapter = ColabBlenderAdapter(studio_root=REPO_ROOT)
    calls = 0

    def _failing_run(
        cmd: list[str], *, cwd: Path | None = None, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        if failure_kind == "nonzero":
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="CUDA boom")
        if failure_kind == "timeout":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)
        raise OSError("colab binary missing")

    monkeypatch.setattr(adapter, "_run_subprocess", _failing_run)

    manifest = {
        "run_id": "run_0004",
        "profile": {},
        "items": [
            _make_previs_item(unit_id="shot_01_previs", params={"shot": "shot_01"}),
            _make_previs_item(unit_id="shot_02_previs", params={"shot": "shot_02"}),
        ],
    }
    result = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=False)

    assert calls == 1
    assert result["status"] == "unknown"
    assert result["items"]["shot_01_previs"]["item_status"] == "unknown"
    second = result["items"]["shot_02_previs"]
    assert second["item_status"] == "failed"
    assert second["error"] == "previous_unit_failed"


def test_film_previs_layout_skill_frontmatter_and_json_contract() -> None:
    """校验 skills/film-previs-layout/SKILL.md 的 frontmatter、关键规范与合法 Change Proposal JSON。"""
    import contract

    skill_md = SKILLS_DIR / "film-previs-layout" / "SKILL.md"
    assert skill_md.is_file()
    text = skill_md.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    end_idx = text.find("\n---\n", 4)
    assert end_idx != -1
    fm: dict[str, str] = {}
    for line in text[4:end_idx].splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip()
    assert fm.get("name") == "film-previs-layout"
    assert fm.get("description") and len(fm["description"]) >= 20

    for token in (
        "3d_previs",
        "colab_blender",
        "Structured Change Proposal",
        "studio_cli.py commit",
        "严禁直接修改",
        "unit.status",
        "previs.json",
        ".glb",
        ".fbx",
        "PNG",
        "animatic.mp4",
        "preview_grid.png",
        "first_frame.png",
        "last_frame.png",
        "depth.mp4",
        "depth_first_frame.png",
        "depends_on",
        "l4",
        "a100",
        "t4",
        "--high-mem",
    ):
        assert token in text, f"film-previs-layout/SKILL.md 缺少关键规范词: {token!r}"

    blocks = _JSON_BLOCK_RE.findall(text)
    assert blocks, "film-previs-layout/SKILL.md 应包含至少一个 Change Proposal JSON 示例"
    for raw in blocks:
        obj = json.loads(raw)
        stack = [obj]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                assert "locked" not in cur
                assert "deps" not in cur
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
        if "scope" in obj:
            assert obj["scope"] in contract.VALID_PROPOSAL_SCOPES
            assert isinstance(obj.get("base_project_revision"), int)
            assert isinstance(obj.get("changes"), dict)
            assert isinstance(obj.get("summary_plain"), str) and obj["summary_plain"]


@pytest.mark.parametrize("bad_resolution", ["--keep", "32x32", "invalid", "1280x32", "63x63"])
def test_rejects_invalid_resolution_format(tmp_path: Path, bad_resolution: str) -> None:
    """拒绝非法 resolution 格式、过小分辨率及前导 '-' 注入参数。"""
    from adapters.base import AdapterError
    from adapters.colab_blender import ColabBlenderAdapter

    proj_dir = _seed_previs_project(tmp_path)
    run_dir = proj_dir / "work" / "runs" / "run_0008"
    adapter = ColabBlenderAdapter(studio_root=REPO_ROOT)
    item = _make_previs_item(params={"resolution": bad_resolution})
    with pytest.raises(AdapterError):
        adapter.prepare_batch(proj_dir, run_dir, [item], {})


@pytest.mark.parametrize("reserved_name", ["raw.meta.json", "RAW.META.JSON", "./raw.meta.json"])
def test_rejects_reserved_raw_meta_filename(tmp_path: Path, reserved_name: str) -> None:
    """预期产物文件名不得使用保留元数据文件名 raw.meta.json（大小写不敏感）。"""
    from adapters.base import AdapterError
    from adapters.colab_blender import ColabBlenderAdapter

    proj_dir = _seed_previs_project(tmp_path)
    run_dir = proj_dir / "work" / "runs" / "run_0009"
    adapter = ColabBlenderAdapter(studio_root=REPO_ROOT)
    item = _make_previs_item(
        expected_artifacts=[
            {
                "id": "animatic",
                "role": "primary",
                "filename": reserved_name,
                "media_type": "video/mp4",
            }
        ]
    )
    with pytest.raises(AdapterError):
        adapter.prepare_batch(proj_dir, run_dir, [item], {})
