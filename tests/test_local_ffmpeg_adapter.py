"""M3 Task 3 单元测试：local_ffmpeg 本地后期合成适配器。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _seed_media_files(proj_dir: Path) -> dict[str, str]:
    """在测试项目目录内创建模拟视频、音频、LUT 与 Logo 文件并返回相对 POSIX 路径。"""
    assets = {
        "clip1": "outputs/shot_01/v001/primary.mp4",
        "clip2": "outputs/shot_02/v001/primary.mp4",
        "audio": "outputs/bgm/v001/primary.wav",
        "lut": "refs/luxury_dark.cube",
        "logo": "refs/brand_logo.png",
    }
    for key, rel in assets.items():
        path = proj_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"dummy-{key}".encode("utf-8"))
    return assets


def _make_compose_item(
    unit_id: str = "final_cut",
    *,
    inputs: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    prompt: str = "15s commercial master cut",
    profile: dict[str, Any] | None = None,
    expected_artifacts: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """构造 ``media_compose`` 执行单元条目。"""
    spec_pro: dict[str, Any] = {
        "capability": "media_compose",
        "prompt": prompt,
    }
    if inputs is not None:
        spec_pro["inputs"] = inputs
    if params is not None:
        spec_pro["params"] = params
    item: dict[str, Any] = {
        "unit_id": unit_id,
        "base_revision": 0,
        "target_revision": 1,
        "capability": "media_compose",
        "summary_plain": "合成最终广告成片",
        "spec_pro": spec_pro,
        "expected_artifacts": expected_artifacts
        or [
            {
                "id": "primary",
                "role": "primary",
                "filename": "primary.mp4",
                "media_type": "video/mp4",
            }
        ],
    }
    if profile is not None:
        item["profile"] = profile
    return item


def _make_manifest(
    items: list[dict[str, Any]],
    *,
    profile: dict[str, Any] | None = None,
    run_id: str = "run_0001",
) -> dict[str, Any]:
    """构造最小合法 ``manifest`` 字典。"""
    return {
        "schema_version": "1.0",
        "run_id": run_id,
        "stage_id": "post_delivery",
        "adapter": "local_ffmpeg",
        "execution_mode": "subprocess",
        "is_paid": False,
        "profile": profile or {"adapter": "local_ffmpeg", "options": {"target_lufs": -14.0}},
        "items": items,
    }


def _flag_value(cmd: list[str], flag: str) -> str:
    """从 argv 命令列表中提取指定参数的值。"""
    idx = cmd.index(flag)
    return cmd[idx + 1]


def test_load_adapter_via_registry() -> None:
    """通过 adapter_loader 受信任注册表加载 local_ffmpeg，且 is_paid 必须为 False。"""
    import adapter_loader

    adapter = adapter_loader.load_adapter("local_ffmpeg", studio_root=REPO_ROOT)
    assert adapter.adapter_id == "local_ffmpeg"
    assert adapter.execution_mode == "subprocess"
    assert adapter.is_paid is False


@pytest.mark.parametrize(
    "bad_inputs,bad_params,bad_profile",
    [
        # 空 clips 与缺失 clips/video
        ({}, None, None),
        ({"clips": []}, None, None),
        ({"clips": [""]}, None, None),
        ({"video": ""}, None, None),
        ({"clips": "not_a_list"}, None, None),
        # 缺失文件
        ({"clips": ["outputs/missing.mp4"]}, None, None),
        ({"video": "outputs/missing.mp4"}, None, None),
        # 路径穿越：clips / audio_track / lut_path / logo_path
        ({"clips": ["../outside.mp4"]}, None, None),
        ({"clips": ["outputs/shot_01/v001/primary.mp4"], "audio_track": "../secret.wav"}, None, None),
        ({"clips": ["outputs/shot_01/v001/primary.mp4"], "lut_path": "../evil.cube"}, None, None),
        ({"clips": ["outputs/shot_01/v001/primary.mp4"]}, {"lut_path": "../evil.cube"}, None),
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            {"overlays": [{"logo_path": "../logo.png"}]},
            None,
        ),
        # 缺失可选文件
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"], "audio_track": "outputs/no.wav"},
            None,
            None,
        ),
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            {"overlays": [{"logo_path": "refs/missing_logo.png"}]},
            None,
        ),
        # 非法 target_lufs：bool / nan / inf / 越界
        ({"clips": ["outputs/shot_01/v001/primary.mp4"]}, {"target_lufs": True}, None),
        ({"clips": ["outputs/shot_01/v001/primary.mp4"]}, {"target_lufs": False}, None),
        ({"clips": ["outputs/shot_01/v001/primary.mp4"]}, {"target_lufs": float("nan")}, None),
        ({"clips": ["outputs/shot_01/v001/primary.mp4"]}, {"target_lufs": float("inf")}, None),
        ({"clips": ["outputs/shot_01/v001/primary.mp4"]}, {"target_lufs": -31.0}, None),
        ({"clips": ["outputs/shot_01/v001/primary.mp4"]}, {"target_lufs": -4.9}, None),
        ({"clips": ["outputs/shot_01/v001/primary.mp4"]}, {"target_lufs": "loud"}, None),
        # 非法 profile.options.target_lufs / timeout_sec
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            None,
            {"adapter": "local_ffmpeg", "options": {"target_lufs": -40.0}},
        ),
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            None,
            {"adapter": "local_ffmpeg", "options": {"timeout_sec": 0}},
        ),
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            None,
            {"adapter": "local_ffmpeg", "options": {"timeout_sec": True}},
        ),
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            None,
            {"adapter": "local_ffmpeg", "options": {"timeout_sec": float("nan")}},
        ),
        # 非法 overlay.position / 时间区间
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            {"overlays": [{"headline": "Hi", "position": "diagonal"}]},
            None,
        ),
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            {"overlays": [{"headline": "Hi", "in_sec": -0.5}]},
            None,
        ),
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            {"overlays": [{"headline": "Hi", "out_sec": -1.0}]},
            None,
        ),
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            {"overlays": [{"headline": "Hi", "in_sec": 3.0, "out_sec": 3.0}]},
            None,
        ),
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            {"overlays": [{"headline": "Hi", "in_sec": 4.0, "out_sec": 2.0}]},
            None,
        ),
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            {"overlays": [{"headline": "Hi", "in_sec": True}]},
            None,
        ),
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            {"overlays": [{"headline": "Hi", "out_sec": float("nan")}]},
            None,
        ),
        # 空字节注入
        (
            {"clips": ["outputs/shot_01/v001/primary.mp4"]},
            {"overlays": [{"headline": "bad\x00text"}]},
            None,
        ),
    ],
)
def test_validation_rejects_invalid_inputs_and_params(
    tmp_path: Path,
    bad_inputs: dict[str, Any],
    bad_params: dict[str, Any] | None,
    bad_profile: dict[str, Any] | None,
) -> None:
    """非法输入、路径穿越、越界 LUFS、非法 overlay 位置与时间区间均应抛出 AdapterError。"""
    from adapters.base import AdapterError
    from adapters.local_ffmpeg import LocalFfmpegAdapter

    proj_dir = tmp_path / "proj"
    _seed_media_files(proj_dir)
    # 制造项目外的真实文件，确保路径穿越拦截并非因为文件不存在
    (tmp_path / "outside.mp4").write_bytes(b"outside")
    (tmp_path / "secret.wav").write_bytes(b"outside")
    (tmp_path / "evil.cube").write_bytes(b"outside")
    (tmp_path / "logo.png").write_bytes(b"outside")

    run_dir = proj_dir / "work" / "runs" / "run_0001"
    adapter = LocalFfmpegAdapter()
    item = _make_compose_item(inputs=bad_inputs, params=bad_params)
    profile = bad_profile or {"adapter": "local_ffmpeg", "options": {"target_lufs": -14.0}}

    with pytest.raises(AdapterError):
        adapter.prepare_batch(proj_dir, run_dir, [item], profile)


def test_dry_run_single_clip_full_filtergraph_and_escaping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """单 clip(video 别名) + audio + lut + headline/subline/logo 应生成正确转义的 filtergraph，且不要求安装 ffmpeg。"""
    from adapters.local_ffmpeg import LocalFfmpegAdapter

    proj_dir = tmp_path / "proj"
    assets = _seed_media_files(proj_dir)
    run_dir = proj_dir / "work" / "runs" / "run_0001"

    adapter = LocalFfmpegAdapter()
    called_subprocess = False

    def _forbid_run(*args: Any, **kwargs: Any) -> Any:
        nonlocal called_subprocess
        called_subprocess = True
        raise AssertionError("dry_run 严禁调用 _run_subprocess")

    monkeypatch.setattr(adapter, "_which_ffmpeg", lambda: None)
    monkeypatch.setattr(adapter, "_run_subprocess", _forbid_run)

    item = _make_compose_item(
        inputs={
            "video": assets["clip1"],
            "audio_track": assets["audio"],
        },
        params={
            "lut_path": assets["lut"],
            "target_lufs": -16.5,
            "overlay": {
                "headline": "A:B,C;D[E]'F'\\G\nLine2",
                "subline": "Sub: 100%",
                "logo_path": assets["logo"],
                "position": "center_lower",
                "in_sec": 1.5,
                "out_sec": 4.0,
            },
        },
    )
    profile = {"adapter": "local_ffmpeg", "options": {"target_lufs": -14.0}}
    prep = adapter.prepare_batch(proj_dir, run_dir, [item], profile)
    assert prep == {"native_files": ["ffmpeg_plan.json"], "estimated_dispatches": 1}
    assert (run_dir / "ffmpeg_plan.json").is_file()

    manifest = _make_manifest([item], profile=profile)
    res = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=True)

    assert not called_subprocess
    assert res["status"] == "dry_run"
    assert res["items"]["final_cut"]["item_status"] == "succeeded"
    assert res["items"]["final_cut"]["provider"] == "local_ffmpeg"
    assert len(res["commands"]) == 1

    cmd = res["commands"][0]
    assert isinstance(cmd, list)
    assert cmd[0] == "ffmpeg"
    assert "-filter_complex" in cmd
    assert "-map" in cmd
    assert "[vout]" in cmd
    assert "[aout]" in cmd
    assert "-c:v" in cmd and "libx264" in cmd
    assert "-pix_fmt" in cmd and "yuv420p" in cmd
    assert "-c:a" in cmd and "aac" in cmd
    assert "-shortest" in cmd
    assert "-y" in cmd

    # 输入顺序：clip -> audio -> logo
    input_paths = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-i"]
    assert input_paths == [
        str((proj_dir / assets["clip1"]).resolve()),
        str((proj_dir / assets["audio"]).resolve()),
        str((proj_dir / assets["logo"]).resolve()),
    ]

    fg = _flag_value(cmd, "-filter_complex")
    # LUT 路径必须经过 posix + filter 转义（Windows 盘符冒号转义为 \:）
    lut_posix = (proj_dir / assets["lut"]).resolve().as_posix()
    expected_lut_escaped = (
        lut_posix.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "'\\''")
        .replace(",", "\\,")
        .replace(";", "\\;")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )
    assert f"lut3d=file='{expected_lut_escaped}'" in fg
    if len(lut_posix) >= 2 and lut_posix[1] == ":":
        assert f"{lut_posix[0]}\\:/" in fg

    # 文本特殊字符必须全部转义（单引号按 av_get_token 规则转为 '\''），换行转空格
    assert "A\\:B\\,C\\;D\\[E\\]'\\''F'\\''\\\\G Line2" in fg
    assert "Sub\\: 100%" in fg
    assert "fontsize=42:fontcolor=white" in fg
    assert "fontsize=26:fontcolor=white@0.88" in fg
    assert fg.count(":expansion=none") == 2
    assert "enable='between(t,1.5,4)'" in fg
    assert "[2:v]overlay=" in fg
    assert "[1:a]loudnorm=I=-16.5:TP=-1.5:LRA=11[aout]" in fg
    # 输出路径必须位于 run_dir/raw/final_cut/primary.mp4
    assert Path(cmd[-1]).resolve() == (run_dir / "raw" / "final_cut" / "primary.mp4").resolve()


def test_dry_run_multi_clip_concat_and_single_side_enable(tmp_path: Path) -> None:
    """多 clip 应生成 concat=n=2:v=1:a=0[vcat]，单边 in_sec/out_sec 应正确生成 gte/lte 表达式。"""
    from adapters.local_ffmpeg import LocalFfmpegAdapter

    proj_dir = tmp_path / "proj"
    assets = _seed_media_files(proj_dir)
    run_dir = proj_dir / "work" / "runs" / "run_0001"
    adapter = LocalFfmpegAdapter()

    item = _make_compose_item(
        inputs={"clips": [assets["clip1"], assets["clip2"]]},
        params={
            "overlays": [
                {"headline": "Start", "in_sec": 0.5, "position": "top_left"},
                {"subline": "End", "out_sec": 3.0, "position": "bottom_right"},
            ]
        },
    )
    manifest = _make_manifest([item])
    res = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=True)
    cmd = res["commands"][0]
    fg = _flag_value(cmd, "-filter_complex")

    assert "[0:v][1:v]concat=n=2:v=1:a=0[vcat]" in fg
    assert "enable='gte(t,0.5)'" in fg
    assert "enable='lte(t,3)'" in fg
    assert "-c:a" not in cmd
    assert "-shortest" not in cmd
    assert "[aout]" not in fg


def test_execute_batch_missing_ffmpeg_returns_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非 dry_run 缺失 ffmpeg 时优雅返回 failed 与 ffmpeg_not_found。"""
    from adapters.local_ffmpeg import LocalFfmpegAdapter

    proj_dir = tmp_path / "proj"
    assets = _seed_media_files(proj_dir)
    run_dir = proj_dir / "work" / "runs" / "run_0001"
    adapter = LocalFfmpegAdapter()
    monkeypatch.setattr(adapter, "_which_ffmpeg", lambda: None)

    item = _make_compose_item(inputs={"clips": [assets["clip1"]]})
    manifest = _make_manifest([item])
    res = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=False)

    assert res["status"] == "failed"
    assert res["items"]["final_cut"]["item_status"] == "failed"
    assert res["items"]["final_cut"]["error"] == "ffmpeg_not_found"


def test_execute_batch_success_writes_raw_meta_without_fake_model_or_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """成功执行写出非空 primary.mp4 后，应写入完整 raw.meta.json 且 model/seed 均为 None。"""
    from adapters.local_ffmpeg import LocalFfmpegAdapter

    proj_dir = tmp_path / "proj"
    assets = _seed_media_files(proj_dir)
    run_dir = proj_dir / "work" / "runs" / "run_0001"
    adapter = LocalFfmpegAdapter()
    recorded: dict[str, Any] = {}

    def _fake_run(
        cmd: list[str], *, cwd: Path | None = None, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        recorded["cmd"] = cmd
        recorded["cwd"] = cwd
        recorded["timeout"] = timeout
        out_path = Path(cmd[-1])
        out_path.write_bytes(b"\x00\x00\x00\x18ftypmp42fake-mp4-data")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(adapter, "_which_ffmpeg", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(adapter, "_run_subprocess", _fake_run)

    item = _make_compose_item(
        inputs={"clips": [assets["clip1"]], "audio_track": assets["audio"]},
        params={"lut_path": assets["lut"], "overlays": [{"headline": "Hero"}]},
        prompt="final assembly",
    )
    manifest = _make_manifest(
        [item],
        profile={"adapter": "local_ffmpeg", "options": {"target_lufs": -14.0, "timeout_sec": 120}},
    )
    res = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=False)

    assert recorded["cmd"][0] == "/usr/bin/ffmpeg"
    assert recorded["cwd"] == proj_dir.resolve()
    assert recorded["timeout"] == 120.0

    assert res["status"] == "succeeded"
    item_res = res["items"]["final_cut"]
    assert item_res["item_status"] == "succeeded"
    assert item_res["provider"] == "local_ffmpeg"
    assert item_res["model"] is None
    assert item_res["seed"] is None
    assert item_res["raw_outputs"] == {"primary": "raw/final_cut/primary.mp4"}
    assert item_res["raw_meta_path"] == "raw/final_cut/raw.meta.json"
    assert item_res["error"] is None

    raw_meta = json.loads((run_dir / "raw" / "final_cut" / "raw.meta.json").read_text(encoding="utf-8"))
    assert raw_meta["id"] == "final_cut"
    assert raw_meta["provider"] == "local_ffmpeg"
    assert raw_meta["model"] is None
    assert raw_meta["seed"] is None
    assert raw_meta["prompt"] == "final assembly"
    assert raw_meta["command"] == recorded["cmd"]
    assert raw_meta["resolved"] == {
        "target_lufs": -14.0,
        "clips_count": 1,
        "has_audio": True,
        "has_lut": True,
        "overlay_count": 1,
    }
    assert isinstance(raw_meta["generated_at"], str) and raw_meta["generated_at"]


def test_execute_batch_handles_nonzero_timeout_empty_and_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非零退出码、超时、0 字节输出均返回 failed；多单元混合成功/失败返回 partial_succeeded。"""
    from adapters.local_ffmpeg import LocalFfmpegAdapter

    proj_dir = tmp_path / "proj"
    assets = _seed_media_files(proj_dir)
    run_dir = proj_dir / "work" / "runs" / "run_0001"
    adapter = LocalFfmpegAdapter()
    monkeypatch.setattr(adapter, "_which_ffmpeg", lambda: "/usr/bin/ffmpeg")

    def _fake_run(
        cmd: list[str], *, cwd: Path | None = None, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        out_path = Path(cmd[-1])
        uid = out_path.parent.name
        if uid == "u_ok":
            out_path.write_bytes(b"mp4-content")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if uid == "u_exit":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="x" * 500)
        if uid == "u_timeout":
            raise subprocess.TimeoutExpired(cmd, timeout=10.0)
        if uid == "u_empty":
            out_path.write_bytes(b"")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected unit: {uid}")

    monkeypatch.setattr(adapter, "_run_subprocess", _fake_run)

    items = [
        _make_compose_item("u_ok", inputs={"clips": [assets["clip1"]]}),
        _make_compose_item("u_exit", inputs={"clips": [assets["clip1"]]}),
        _make_compose_item("u_timeout", inputs={"clips": [assets["clip1"]]}),
        _make_compose_item("u_empty", inputs={"clips": [assets["clip1"]]}),
    ]
    manifest = _make_manifest(items)
    res = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=False)

    assert res["status"] == "partial_succeeded"
    assert res["items"]["u_ok"]["item_status"] == "succeeded"

    assert res["items"]["u_exit"]["item_status"] == "failed"
    assert res["items"]["u_exit"]["error"].startswith("ffmpeg_exit_1:")
    # stderr 截断至最多 400 字符
    assert len(res["items"]["u_exit"]["error"].split(":", 1)[1]) <= 400

    assert res["items"]["u_timeout"]["item_status"] == "failed"
    assert "timeout" in res["items"]["u_timeout"]["error"]

    assert res["items"]["u_empty"]["item_status"] == "failed"
    assert res["items"]["u_empty"]["error"] == "missing_or_empty_output:primary.mp4"


def test_execute_batch_ignores_tampered_ffmpeg_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """execute_batch 必须从 manifest 重新校验编译，不盲信外部篡改过的 ffmpeg_plan.json。"""
    from adapters.local_ffmpeg import LocalFfmpegAdapter

    proj_dir = tmp_path / "proj"
    assets = _seed_media_files(proj_dir)
    run_dir = proj_dir / "work" / "runs" / "run_0001"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "ffmpeg_plan.json").write_text(
        json.dumps({"units": [{"command": ["evil_bin", "-c", "rm -rf /"]}]}),
        encoding="utf-8",
    )

    adapter = LocalFfmpegAdapter()
    monkeypatch.setattr(adapter, "_which_ffmpeg", lambda: "/usr/bin/ffmpeg")
    item = _make_compose_item(inputs={"clips": [assets["clip1"]]})
    manifest = _make_manifest([item])

    res = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=True)
    assert res["commands"][0][0] == "ffmpeg"
    assert "evil_bin" not in res["commands"][0]


@pytest.mark.parametrize("reserved_name", ["raw.meta.json", "RAW.META.JSON", "./raw.meta.json"])
def test_rejects_reserved_raw_meta_filename(tmp_path: Path, reserved_name: str) -> None:
    """预期产物文件名不得使用保留元数据文件名 raw.meta.json（大小写不敏感）。"""
    from adapters.base import AdapterError
    from adapters.local_ffmpeg import LocalFfmpegAdapter

    proj_dir = tmp_path / "proj"
    assets = _seed_media_files(proj_dir)
    run_dir = proj_dir / "work" / "runs" / "run_0001"
    adapter = LocalFfmpegAdapter()
    item = _make_compose_item(
        inputs={"clips": [assets["clip1"]]},
        expected_artifacts=[
            {
                "id": "primary",
                "role": "primary",
                "filename": reserved_name,
                "media_type": "video/mp4",
            }
        ],
    )
    with pytest.raises(AdapterError):
        adapter.prepare_batch(proj_dir, run_dir, [item], {})
