"""M2 Task 4 单元测试：colab_media 适配器、冻结引擎指纹校验、T12 串行分批与 run_colab 兼容加固。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"
CLI_PATH = SCRIPTS_DIR / "studio_cli.py"
RUN_COLAB_PATH = REPO_ROOT / "skills" / "colab-media-pipeline" / "scripts" / "run_colab.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _make_valid_png(rgb: tuple[int, int, int] = (20, 140, 210)) -> bytes:
    """构造最小合法 4x4 RGB PNG 字节流。"""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + ctype + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    raw = (b"\x00" + bytes(rgb) * 4) * 4
    idat = zlib.compress(raw)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _sha256_file(path: Path) -> str:
    """计算带 ``sha256:`` 前缀的真实文件 SHA-256 指纹。"""
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _parse_flag_value(cmd: list[str], flag: str) -> str:
    """从命令行列表中提取指定参数的值。"""
    idx = cmd.index(flag)
    return cmd[idx + 1]


def _seed_commercial_project(
    proj_dir: Path,
    *,
    units: list[dict[str, Any]],
) -> Path:
    """初始化包含 ``refs/base.png`` 与指定 ``keyframe_production`` 单元的测试项目。"""
    import contract

    project, _ = contract.init_project(
        proj_dir,
        project_name="Colab 测试项目",
        domain_id="film-commercial",
        user_brief_plain="用于测试 colab_media 适配器的商业短片项目",
        studio_root=REPO_ROOT,
    )
    refs_dir = proj_dir / "refs"
    refs_dir.mkdir(parents=True, exist_ok=True)
    (refs_dir / "base.png").write_bytes(_make_valid_png((200, 80, 40)))

    stages = project["stages"]
    for st in stages:
        if st["id"] in ("intake", "plan"):
            st["status"] = "completed"
        elif st["id"] == "keyframe_production":
            st["status"] = "in_progress"

    contract.commit_proposal(
        proj_dir,
        {
            "scope": "project",
            "base_project_revision": project["project_revision"],
            "changes": {
                "current_stage_id": "keyframe_production",
                "stages": stages,
                "groups": [{"id": "scene_01", "title_plain": "主场景", "spec_pro": {}}],
                "units": units,
            },
        },
    )
    return proj_dir


def _make_unit(
    unit_id: str,
    *,
    capability: str,
    prompt: str,
    inputs: Any = None,
) -> dict[str, Any]:
    """构造 ``keyframe_production`` 阶段的待执行单元。"""
    spec_pro: dict[str, Any] = {
        "capability": capability,
        "prompt": prompt,
        "params": {"seed": 42},
    }
    if inputs is not None:
        spec_pro["inputs"] = inputs
    return {
        "id": unit_id,
        "stage_id": "keyframe_production",
        "group_id": "scene_01",
        "title_plain": unit_id,
        "summary_plain": f"{unit_id} 摘要",
        "status": "pending",
        "current_revision": 0,
        "spec_pro": spec_pro,
        "dependencies": {
            "global_sections": [],
            "subjects": [],
            "references": [],
        },
        "depends_on": [],
        "expected_artifacts": [
            {
                "id": "primary",
                "role": "primary",
                "filename": "primary.png",
                "media_type": "image/png",
            }
        ],
        "artifacts": [],
        "lineage": {},
    }


def _load_run_colab_module() -> Any:
    """动态加载受测 ``skills/colab-media-pipeline/scripts/run_colab.py`` 模块。"""
    spec = importlib.util.spec_from_file_location("_test_run_colab", RUN_COLAB_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_t12_mixed_capabilities_split_into_serial_batches_with_absolute_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T12：同一 colab_media 批次混合文生图与单图编辑时拆为两个串行任务批，路径全绝对且同步保留 full_prompt 与 raw.meta.json。"""
    import adapter_loader
    from adapters.colab_media import ColabMediaAdapter, bootstrap_colab_engines
    from studio_paths import read_json

    proj_dir = _seed_commercial_project(
        tmp_path / "proj_t12",
        units=[
            _make_unit(
                "shot_01",
                capability="image_generation",
                prompt="A sleek coffee bottle on dark basalt stone",
            ),
            _make_unit(
                "shot_02",
                capability="single_image_edit",
                prompt="Change the bottle cap to matte gold",
                inputs={"image": "refs/base.png"},
            ),
        ],
    )
    summary = bootstrap_colab_engines(
        proj_dir,
        capabilities=["image_generation", "single_image_edit"],
        model_overrides={"image_generation": "black-forest-labs/FLUX.1-dev"},
        gpu="l4",
        studio_root=REPO_ROOT,
    )
    assert summary["needs_model_config"] is False

    manifest = adapter_loader.compile_run(proj_dir, studio_root=REPO_ROOT)
    assert manifest["adapter"] == "colab_media"
    assert manifest["is_paid"] is True
    assert manifest["execution_mode"] == "subprocess"
    assert len(manifest["items"]) == 2

    run_id = manifest["run_id"]
    run_dir = proj_dir / "work" / "runs" / run_id
    tasks_t2i = read_json(run_dir / "tasks.render_images.json")
    tasks_edit = read_json(run_dir / "tasks.render_image_edit.json")
    batches_doc = read_json(run_dir / "colab_batches.json")

    assert list(tasks_t2i.keys()) == ["images"]
    assert len(tasks_t2i["images"]) == 1
    assert tasks_t2i["images"][0]["id"] == "shot_01"
    assert tasks_t2i["images"][0]["overwrite"] is True

    assert list(tasks_edit.keys()) == ["images"]
    assert len(tasks_edit["images"]) == 1
    assert tasks_edit["images"][0]["id"] == "shot_02"
    assert tasks_edit["images"][0]["image"] == "refs/base.png"
    assert tasks_edit["images"][0]["overwrite"] is True
    assert "ref_image" not in tasks_edit["images"][0]
    assert "ref_images" not in tasks_edit["images"][0]

    assert [b["script_id"] for b in batches_doc["batches"]] == [
        "render_images",
        "render_image_edit",
    ]

    adapter_loader.authorize_run(proj_dir, run_id, max_dispatches=2, note="T12 串行批次测试")

    # dry_run 验证命令行路径全绝对、无 --high-mem、唯一 session 且不启动子进程
    spawned: list[list[str]] = []
    monkeypatch.setattr(
        ColabMediaAdapter,
        "_run_subprocess",
        lambda self, cmd, **kwargs: spawned.append(cmd),
    )
    dry_res = adapter_loader.execute_run(proj_dir, run_id, dry_run=True, studio_root=REPO_ROOT)
    assert dry_res["status"] == "dry_run"
    assert spawned == []
    assert len(dry_res["commands"]) == 2
    sessions: list[str] = []
    for cmd in dry_res["commands"]:
        assert "--high-mem" not in cmd
        assert _parse_flag_value(cmd, "--gpu") == "l4"
        for flag in ("--project-dir", "--script", "--tasks", "--requirements", "--output-dir"):
            assert Path(_parse_flag_value(cmd, flag)).is_absolute(), f"{flag} 必须是绝对路径: {cmd}"
        sessions.append(_parse_flag_value(cmd, "--session"))
    assert len(set(sessions)) == 2

    # 模拟串行子进程执行，写出原始 png 与 .meta.json
    events: list[str] = []

    def _fake_runner(self: ColabMediaAdapter, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        script_name = Path(_parse_flag_value(cmd, "--script")).name
        out_dir = Path(_parse_flag_value(cmd, "--output-dir"))
        out_dir.mkdir(parents=True, exist_ok=True)
        events.append(f"start:{script_name}")
        if script_name == "render_images.py":
            (out_dir / "shot_01.png").write_bytes(_make_valid_png((10, 20, 30)))
            (out_dir / "shot_01.meta.json").write_text(
                json.dumps(
                    {
                        "id": "shot_01",
                        "model_id": "black-forest-labs/FLUX.1-dev",
                        "gpu_profile": "L4",
                        "seed": 101,
                        "prompt": "A sleek coffee bottle on dark basalt stone",
                        "full_prompt": "A sleek coffee bottle on dark basalt stone, cinematic film still",
                    }
                ),
                encoding="utf-8",
            )
        elif script_name == "render_image_edit.py":
            (out_dir / "shot_02.png").write_bytes(_make_valid_png((40, 50, 60)))
            (out_dir / "shot_02.meta.json").write_text(
                json.dumps(
                    {
                        "id": "shot_02",
                        "model_id": "black-forest-labs/FLUX.1-Kontext-dev",
                        "gpu_profile": "L4",
                        "seed": 202,
                        "prompt": "Change the bottle cap to matte gold",
                        "full_prompt": "Change the bottle cap to matte gold, seamless photorealistic integration",
                    }
                ),
                encoding="utf-8",
            )
        events.append(f"end:{script_name}")
        return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

    monkeypatch.setattr(ColabMediaAdapter, "_run_subprocess", _fake_runner)

    exec_manifest = adapter_loader.execute_run(proj_dir, run_id, studio_root=REPO_ROOT)
    assert exec_manifest["status"] == "succeeded"
    assert events == [
        "start:render_images.py",
        "end:render_images.py",
        "start:render_image_edit.py",
        "end:render_image_edit.py",
    ]

    sync_res = adapter_loader.sync_run(proj_dir, run_id, studio_root=REPO_ROOT)
    assert set(sync_res["published"]) == {"shot_01", "shot_02"}

    meta_01 = read_json(proj_dir / "outputs" / "shot_01" / "v001" / "meta.json")
    assert meta_01["model"] == "black-forest-labs/FLUX.1-dev"
    assert meta_01["provider"] == "colab_l4"
    assert meta_01["seed"] == 101
    assert meta_01["full_prompt"] == "A sleek coffee bottle on dark basalt stone, cinematic film still"
    assert (proj_dir / "outputs" / "shot_01" / "v001" / "raw.meta.json").is_file()

    meta_02 = read_json(proj_dir / "outputs" / "shot_02" / "v001" / "meta.json")
    assert meta_02["model"] == "black-forest-labs/FLUX.1-Kontext-dev"
    assert meta_02["provider"] == "colab_l4"
    assert meta_02["seed"] == 202
    assert meta_02["full_prompt"] == "Change the bottle cap to matte gold, seamless photorealistic integration"
    assert (proj_dir / "outputs" / "shot_02" / "v001" / "raw.meta.json").is_file()


def test_bootstrap_and_fingerprint_tamper_detection_fail_closed(tmp_path: Path) -> None:
    """bootstrap 冻结脚本与双 SHA-256 指纹；占位模型、脚本/依赖篡改、未注册 script_id、t4、high-mem 与双参考单图编辑全部失败关闭。"""
    import adapter_loader
    from adapters.base import AdapterError
    from adapters.colab_media import ColabMediaAdapter, bootstrap_colab_engines
    from studio_paths import read_json

    proj_dir = _seed_commercial_project(
        tmp_path / "proj_fp",
        units=[
            _make_unit("shot_01", capability="image_generation", prompt="Studio shot"),
        ],
    )
    summary = bootstrap_colab_engines(proj_dir, studio_root=REPO_ROOT)
    assert summary["needs_model_config"] is True

    script_path = proj_dir / "work" / "engines" / "render_images.py"
    req_path = proj_dir / "work" / "engines" / "requirements.txt"
    project = read_json(proj_dir / "project.json")
    profile = project["engine_profiles"]["image_generation"]
    assert profile["options"]["engine_fingerprint"] == _sha256_file(script_path)
    assert profile["options"]["requirements_fingerprint"] == _sha256_file(req_path)

    adapter = ColabMediaAdapter()
    # 仍含 REPLACE_WITH_YOUR_ 占位符时拒绝执行
    manifest = adapter_loader.compile_run(proj_dir, studio_root=REPO_ROOT)
    run_dir = proj_dir / "work" / "runs" / manifest["run_id"]
    with pytest.raises(AdapterError, match="REPLACE_WITH_YOUR_"):
        adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=False)

    # 重新 bootstrap 注入模型 ID，占位符清除
    summary2 = bootstrap_colab_engines(
        proj_dir,
        model_overrides={"image_generation": "black-forest-labs/FLUX.1-dev"},
        studio_root=REPO_ROOT,
    )
    assert summary2["needs_model_config"] is False
    project2 = read_json(proj_dir / "project.json")
    profile2 = project2["engine_profiles"]["image_generation"]
    orig_script_bytes = script_path.read_bytes()
    orig_req_bytes = req_path.read_bytes()

    # 校验通过
    adapter_loader.cancel_run(proj_dir, manifest["run_id"])
    manifest_ok = adapter_loader.compile_run(proj_dir, studio_root=REPO_ROOT)
    run_dir_ok = proj_dir / "work" / "runs" / manifest_ok["run_id"]
    assert adapter.execute_batch(proj_dir, run_dir_ok, manifest_ok, dry_run=True)["status"] == "dry_run"

    # 篡改 render_images.py -> 失败关闭
    script_path.write_bytes(orig_script_bytes + b"\n# tampered\n")
    with pytest.raises(AdapterError, match="fingerprint|指纹"):
        adapter.execute_batch(proj_dir, run_dir_ok, manifest_ok, dry_run=False)
    script_path.write_bytes(orig_script_bytes)

    # 篡改 requirements.txt -> 失败关闭
    req_path.write_bytes(orig_req_bytes + b"\nevil-pkg==0.0.1\n")
    with pytest.raises(AdapterError, match="fingerprint|指纹"):
        adapter.execute_batch(proj_dir, run_dir_ok, manifest_ok, dry_run=False)
    req_path.write_bytes(orig_req_bytes)

    # 未注册 script_id 与任意 options.script 路径均拒绝
    with pytest.raises(AdapterError):
        adapter.verify_frozen_engine(proj_dir, "../../evil.py", profile2)
    with pytest.raises(AdapterError):
        adapter.prepare_batch(
            proj_dir,
            tmp_path / "bad_script_opt",
            manifest_ok["items"],
            {"adapter": "colab_media", "options": {"script": str(script_path), "gpu": "l4"}},
        )

    # t4 与 high_mem 均拒绝
    bad_t4 = {
        "adapter": "colab_media",
        "options": {
            "script_id": "render_images",
            "gpu": "t4",
            "engine_fingerprint": profile2["options"]["engine_fingerprint"],
            "requirements_fingerprint": profile2["options"]["requirements_fingerprint"],
        },
    }
    with pytest.raises(AdapterError):
        adapter.verify_frozen_engine(proj_dir, "render_images", bad_t4)

    bad_high_mem = {
        "adapter": "colab_media",
        "options": {
            "script_id": "render_images",
            "gpu": "a100",
            "high_mem": True,
            "engine_fingerprint": profile2["options"]["engine_fingerprint"],
            "requirements_fingerprint": profile2["options"]["requirements_fingerprint"],
        },
    }
    with pytest.raises(AdapterError):
        adapter.verify_frozen_engine(proj_dir, "render_images", bad_high_mem)

    # single_image_edit 拒绝双参考 ref_image / ref_images
    (proj_dir / "refs" / "actor.png").write_bytes(_make_valid_png((100, 100, 100)))
    dual_item = {
        "unit_id": "shot_dual",
        "capability": "single_image_edit",
        "spec_pro": {
            "capability": "single_image_edit",
            "prompt": "swap",
            "inputs": {"image": "refs/base.png", "ref_image": "refs/actor.png"},
        },
        "profile": project2["engine_profiles"]["single_image_edit"],
    }
    with pytest.raises(AdapterError, match="ref_image"):
        adapter.prepare_batch(
            proj_dir,
            tmp_path / "bad_dual",
            [dual_item],
            project2["engine_profiles"]["single_image_edit"],
        )


def test_colab_subprocess_nonzero_or_timeout_marks_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """子进程非零退出或超时必须将对应批次子项标为 unknown（防止盲目重跑重复计费）。"""
    import adapter_loader
    from adapters.colab_media import ColabMediaAdapter, bootstrap_colab_engines

    proj_dir = _seed_commercial_project(
        tmp_path / "proj_err",
        units=[_make_unit("shot_01", capability="image_generation", prompt="test")],
    )
    bootstrap_colab_engines(
        proj_dir,
        model_overrides={"image_generation": "black-forest-labs/FLUX.1-dev"},
        studio_root=REPO_ROOT,
    )
    manifest = adapter_loader.compile_run(proj_dir, studio_root=REPO_ROOT)
    run_id = manifest["run_id"]
    run_dir = proj_dir / "work" / "runs" / run_id
    adapter = ColabMediaAdapter()

    monkeypatch.setattr(
        ColabMediaAdapter,
        "_run_subprocess",
        lambda self, cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom"),
    )
    res_fail = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=False)
    assert res_fail["items"]["shot_01"]["item_status"] == "unknown"

    def _timeout_runner(self: ColabMediaAdapter, cmd: list[str], **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, timeout=10)

    monkeypatch.setattr(ColabMediaAdapter, "_run_subprocess", _timeout_runner)
    res_timeout = adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=False)
    assert res_timeout["items"]["shot_01"]["item_status"] == "unknown"


def test_run_colab_hardening_proxy_redaction_and_no_launch_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """run_colab.py 打印代理 URL 时必须脱敏凭证，且后台启动 launch_code 必须设置 net_retries=1。"""
    rc_mod = _load_run_colab_module()

    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(json.dumps({"images": []}), encoding="utf-8")
    script_file = tmp_path / "render_images.py"
    script_file.write_text("# dummy\n", encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_colab.py",
            "--project-dir",
            str(tmp_path),
            "--script",
            str(script_file),
            "--tasks",
            str(tasks_file),
            "--proxy",
            "http://user:secret@127.0.0.1:7890",
            "--dry-run",
        ],
    )
    exit_code = rc_mod.main()
    assert exit_code == 0
    captured = capsys.readouterr().out
    assert "secret" not in captured
    assert "user" not in captured
    assert "127.0.0.1:7890" in captured

    # 校验 run_remote_engine_background 的 launch_code 调用使用 net_retries=1
    calls: list[dict[str, Any]] = []

    def _fake_run_cmd(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": cmd, "kwargs": kwargs})
        if len(calls) == 1:
            return subprocess.CompletedProcess(cmd, 0, stdout="BG_LAUNCHED_PID=123\n", stderr="")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="POLL_STATUS=DONE:0\nPOLL_OUT_COUNT=1\nPOLL_TAIL=ok\n",
            stderr="",
        )

    monkeypatch.setattr(rc_mod, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(rc_mod.time, "sleep", lambda _s: None)
    rc_mod.run_remote_engine_background(
        "colab",
        "test-sess",
        "/content/render_images.py",
        "/content/outputs_images",
        {"PIPELINE_TASKS": "/content/tasks.json"},
        env={},
        poll_interval=5,
        dry_run=False,
    )
    assert len(calls) >= 1
    launch_call = calls[0]
    assert "Popen" in (launch_call["kwargs"].get("input_text") or "")
    assert launch_call["kwargs"].get("net_retries") == 1


def test_cli_init_engine_subcommand(tmp_path: Path) -> None:
    """studio_cli.py init-engine 应冻结 work/engines/ 并将双 SHA-256 指纹写入 project.json。"""
    proj_dir = tmp_path / "cli_proj"
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    init_proc = subprocess.run(
        [
            sys.executable,
            str(CLI_PATH),
            "init",
            "--name",
            "CLI 引擎初始化测试",
            "--domain",
            "film-commercial",
            "--project-dir",
            str(proj_dir),
            "--studio-root",
            str(REPO_ROOT),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert init_proc.returncode == 0, init_proc.stderr

    boot_proc = subprocess.run(
        [
            sys.executable,
            str(CLI_PATH),
            "init-engine",
            "--project-dir",
            str(proj_dir),
            "--gpu",
            "a100",
            "--model-override",
            "image_generation=black-forest-labs/FLUX.1-dev",
            "--studio-root",
            str(REPO_ROOT),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert boot_proc.returncode == 0, boot_proc.stderr
    payload = json.loads(boot_proc.stdout)
    assert payload["gpu"] == "a100"
    assert payload["needs_model_config"] is False

    project = json.loads((proj_dir / "project.json").read_text(encoding="utf-8"))
    img_prof = project["engine_profiles"]["image_generation"]
    edit_prof = project["engine_profiles"]["single_image_edit"]
    assert img_prof["adapter"] == "colab_media"
    assert img_prof["options"]["gpu"] == "a100"
    assert img_prof["options"]["engine_fingerprint"] == _sha256_file(
        proj_dir / "work" / "engines" / "render_images.py"
    )
    assert img_prof["options"]["requirements_fingerprint"] == _sha256_file(
        proj_dir / "work" / "engines" / "requirements.txt"
    )
    assert edit_prof["options"]["script_id"] == "render_image_edit"
    assert edit_prof["options"]["engine_fingerprint"] == _sha256_file(
        proj_dir / "work" / "engines" / "render_image_edit.py"
    )


def test_bootstrap_rejects_unknown_and_conflicting_model_overrides(tmp_path: Path) -> None:
    """bootstrap_colab_engines 必须在落盘前拒绝未知/未请求的 model_overrides 键及能力与 script_id 冲突覆盖。"""
    from adapters.base import AdapterError
    from adapters.colab_media import bootstrap_colab_engines

    proj_dir = _seed_commercial_project(
        tmp_path / "proj_bad_override",
        units=[_make_unit("shot_01", capability="image_generation", prompt="test")],
    )

    # 未知键 -> 拒绝且不创建 work/engines/
    with pytest.raises(AdapterError, match="unknown_cap"):
        bootstrap_colab_engines(
            proj_dir,
            capabilities=["image_generation"],
            model_overrides={"unknown_cap": "org/model"},
            studio_root=REPO_ROOT,
        )
    assert not (proj_dir / "work" / "engines").exists()

    # 未请求能力的键（即使属于受信任能力） -> 拒绝且不创建 work/engines/
    with pytest.raises(AdapterError, match="render_videos|video_generation"):
        bootstrap_colab_engines(
            proj_dir,
            capabilities=["image_generation"],
            model_overrides={"video_generation": "org/i2v"},
            studio_root=REPO_ROOT,
        )
    assert not (proj_dir / "work" / "engines").exists()

    # 同一能力与其映射 script_id 冲突 -> 拒绝且不创建 work/engines/
    with pytest.raises(AdapterError, match="冲突"):
        bootstrap_colab_engines(
            proj_dir,
            capabilities=["image_generation"],
            model_overrides={
                "image_generation": "org/model-a",
                "render_images": "org/model-b",
            },
            studio_root=REPO_ROOT,
        )
    assert not (proj_dir / "work" / "engines").exists()


def test_execute_batch_preflight_blocks_gpu_mismatch_sibling_drift_and_bad_artifact_filename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """execute_batch 必须在启动任何子进程前拦截 batch GPU 篡改、同批兄弟单元配置漂移与越界 expected_filename。"""
    import copy
    import adapter_loader
    from adapters.base import AdapterError
    from adapters.colab_media import ColabMediaAdapter, bootstrap_colab_engines

    proj_dir = _seed_commercial_project(
        tmp_path / "proj_preflight",
        units=[
            _make_unit("shot_01", capability="image_generation", prompt="one"),
            _make_unit("shot_02", capability="image_generation", prompt="two"),
        ],
    )
    bootstrap_colab_engines(
        proj_dir,
        capabilities=["image_generation"],
        model_overrides={"image_generation": "black-forest-labs/FLUX.1-dev"},
        gpu="l4",
        studio_root=REPO_ROOT,
    )
    manifest = adapter_loader.compile_run(proj_dir, studio_root=REPO_ROOT)
    run_dir = proj_dir / "work" / "runs" / manifest["run_id"]
    batches_path = run_dir / "colab_batches.json"
    orig_batches_text = batches_path.read_text(encoding="utf-8")

    spawned: list[list[str]] = []
    monkeypatch.setattr(
        ColabMediaAdapter,
        "_run_subprocess",
        lambda self, cmd, **kwargs: spawned.append(cmd),
    )
    adapter = ColabMediaAdapter()

    # 1. colab_batches.json 中 batch.gpu 与单元 profile.gpu 不一致 -> 拒绝且零启动
    tampered_batches = json.loads(orig_batches_text)
    tampered_batches["batches"][0]["gpu"] = "a100"
    batches_path.write_text(json.dumps(tampered_batches), encoding="utf-8")
    with pytest.raises(AdapterError, match="GPU"):
        adapter.execute_batch(proj_dir, run_dir, manifest, dry_run=False)
    assert spawned == []
    batches_path.write_text(orig_batches_text, encoding="utf-8")

    # 2. 同批兄弟单元包含 options.script -> 拒绝且零启动
    bad_sibling_script = copy.deepcopy(manifest)
    bad_sibling_script["items"][1]["profile"]["options"]["script"] = "/tmp/evil.py"
    with pytest.raises(AdapterError, match="options.script"):
        adapter.execute_batch(proj_dir, run_dir, bad_sibling_script, dry_run=False)
    assert spawned == []

    # 3. 同批兄弟单元包含 high_mem=True -> 拒绝且零启动
    bad_sibling_hm = copy.deepcopy(manifest)
    bad_sibling_hm["items"][1]["profile"]["options"]["high_mem"] = True
    with pytest.raises(AdapterError, match="high_mem"):
        adapter.execute_batch(proj_dir, run_dir, bad_sibling_hm, dry_run=False)
    assert spawned == []

    # 4. 同批兄弟单元 GPU 与首单元不一致 -> 拒绝且零启动
    bad_sibling_gpu = copy.deepcopy(manifest)
    bad_sibling_gpu["items"][1]["profile"]["options"]["gpu"] = "a100"
    with pytest.raises(AdapterError, match="GPU"):
        adapter.execute_batch(proj_dir, run_dir, bad_sibling_gpu, dry_run=False)
    assert spawned == []

    # 5. 同批兄弟单元 script_id 不一致 -> 拒绝且零启动
    bad_sibling_sid = copy.deepcopy(manifest)
    bad_sibling_sid["items"][1]["profile"]["options"]["script_id"] = "render_image_edit"
    with pytest.raises(AdapterError, match="script_id"):
        adapter.execute_batch(proj_dir, run_dir, bad_sibling_sid, dry_run=False)
    assert spawned == []

    # 6. expected_artifacts[0].filename 路径越界 -> 预检拒绝且零启动
    bad_artifact = copy.deepcopy(manifest)
    bad_artifact["items"][1]["expected_artifacts"][0]["filename"] = "../../escape.png"
    with pytest.raises(AdapterError, match="越界"):
        adapter.execute_batch(proj_dir, run_dir, bad_artifact, dry_run=False)
    assert spawned == []

