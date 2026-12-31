"""Task 6 单元测试：统一微内核 CLI（studio_cli.py）与非图片领域端到端闭环（T15）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from helpers import write_text_domain_fixture

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts" / "studio_cli.py"
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _run_cli(
    args: list[str],
    *,
    env_override: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """以子进程方式执行 studio_cli.py，强制 UTF-8 捕获标准输出与标准错误。"""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    if env_override:
        env.update(env_override)
    return subprocess.run(
        [sys.executable, str(CLI_PATH), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _run_cli_with_test_mock(
    args: list[str],
    *,
    env_override: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """仅在测试子进程内挂载离线 MockMediaAdapter 后调用 studio_cli.main。"""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    if env_override:
        env.update(env_override)
    bootstrap = (
        "import importlib, sys; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        f"sys.path.insert(0, {str(REPO_ROOT / 'tests')!r}); "
        f"sys.path.insert(0, {str(SCRIPTS_DIR)!r}); "
        "import adapter_loader, studio_cli; "
        "real_import = adapter_loader._import_studio_module; "
        "adapter_loader.TRUSTED_ADAPTER_REGISTRY['mock_media'] = 'mock_media_adapter:MockMediaAdapter'; "
        "adapter_loader._import_studio_module = lambda m, studio_root=None: "
        "importlib.import_module(m) if m == 'mock_media_adapter' else real_import(m, studio_root=studio_root); "
        "raise SystemExit(studio_cli.main(sys.argv[1:]))"
    )
    return subprocess.run(
        [sys.executable, "-c", bootstrap, *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _parse_json_stdout(proc: subprocess.CompletedProcess[str]) -> dict:
    """断言子进程返回码为 0 并解析 stdout JSON。"""
    assert proc.returncode == 0, f"CLI 执行失败 (rc={proc.returncode}): stderr={proc.stderr!r}"
    return json.loads(proc.stdout)


def _write_json(path: Path, payload: dict) -> Path:
    """向临时文件写入 UTF-8 JSON 数据。"""
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_t15_text_brief_non_image_domain_end_to_end(tmp_path: Path) -> None:
    """T15：通过真实 CLI 子进程跑通非图片领域 text-brief 的完整闭环。"""
    extra_domains_dir = write_text_domain_fixture(tmp_path / "extra_domains")
    proj_dir = tmp_path / "text_proj"

    # 1. init 初始化非图片领域项目
    init_res = _parse_json_stdout(
        _run_cli(
            [
                "init",
                "--name",
                "行业简报测试",
                "--domain",
                "text-brief",
                "--project-dir",
                str(proj_dir),
                "--brief",
                "2026 Q4 行业分析简报",
                "--studio-root",
                str(REPO_ROOT),
                "--extra-domains-dir",
                str(extra_domains_dir),
            ]
        )
    )
    assert init_res["project"]["domain_id"] == "text-brief"
    assert init_res["project"]["project_revision"] == 1

    # 2. commit 提交含 text_generation 单元 sec_01 的规划方案
    stages = init_res["project"]["stages"]
    for st in stages:
        if st["id"] == "intake":
            st["status"] = "completed"
        elif st["id"] == "plan":
            st["status"] = "awaiting_review"

    prompt_text = "请撰写行业趋势核心摘要与关键数据对比"
    proposal_path = _write_json(
        tmp_path / "proposal_plan.json",
        {
            "scope": "project",
            "base_project_revision": 1,
            "changes": {
                "current_stage_id": "plan",
                "stages": stages,
                "groups": [
                    {
                        "id": "part_01",
                        "title_plain": "核心洞察",
                        "spec_pro": {"tone": "concise"},
                    }
                ],
                "units": [
                    {
                        "id": "sec_01",
                        "stage_id": "draft_production",
                        "group_id": "part_01",
                        "status": "plan_draft",
                        "current_revision": 0,
                        "summary_plain": "行业趋势摘要",
                        "dependencies": {
                            "global_sections": [],
                            "subjects": [],
                            "references": [],
                        },
                        "spec_pro": {
                            "capability": "text_generation",
                            "prompt": prompt_text,
                            "params": {"seed": 42},
                        },
                        "depends_on": [],
                        "expected_artifacts": [
                            {
                                "id": "primary",
                                "role": "primary",
                                "filename": "primary.md",
                                "media_type": "text/markdown",
                            }
                        ],
                        "artifacts": [],
                        "lineage": {},
                    }
                ],
            },
        },
    )
    commit_res = _parse_json_stdout(
        _run_cli(
            [
                "commit",
                "--project-dir",
                str(proj_dir),
                "--proposal-file",
                str(proposal_path),
            ]
        )
    )
    assert commit_res["project_revision"] == 2

    # 3. apply-review Gate 1 (gate_1_outline) 批准提纲，推进 sec_01 -> pending
    review_gate1_path = _write_json(
        tmp_path / "review_gate1.json",
        {
            "review_id": "rev_0001",
            "gate_id": "gate_1_outline",
            "base_project_revision": 2,
            "gate_decision": "approved",
            "unit_decisions": {
                "sec_01": {"action": "approve_plan"},
            },
        },
    )
    gate1_res = _parse_json_stdout(
        _run_cli(
            [
                "apply-review",
                "--project-dir",
                str(proj_dir),
                "--review-file",
                str(review_gate1_path),
                "--studio-root",
                str(REPO_ROOT),
                "--extra-domains-dir",
                str(extra_domains_dir),
            ]
        )
    )
    assert gate1_res["current_stage_id"] == "draft_production"
    assert gate1_res["project_revision"] == 3

    # 4. compile 编译 draft_production 批次
    compile_res = _parse_json_stdout(
        _run_cli_with_test_mock(
            [
                "compile",
                "--project-dir",
                str(proj_dir),
                "--studio-root",
                str(REPO_ROOT),
                "--extra-domains-dir",
                str(extra_domains_dir),
            ]
        )
    )
    run_id = compile_res["run_id"]
    assert compile_res["status"] == "prepared"
    assert [i["unit_id"] for i in compile_res["items"]] == ["sec_01"]

    # 5. run 执行批次（测试专用 MockMediaAdapter 生成 text/markdown）
    run_res = _parse_json_stdout(
        _run_cli_with_test_mock(
            [
                "run",
                "--project-dir",
                str(proj_dir),
                "--run-id",
                run_id,
                "--studio-root",
                str(REPO_ROOT),
            ]
        )
    )
    assert run_res["status"] == "succeeded"

    # 6. sync 同步产物，无 Critic 阶段自动推进至 awaiting_human
    sync_res = _parse_json_stdout(
        _run_cli(
            [
                "sync",
                "--project-dir",
                str(proj_dir),
                "--run-id",
                run_id,
                "--studio-root",
                str(REPO_ROOT),
                "--extra-domains-dir",
                str(extra_domains_dir),
            ]
        )
    )
    assert sync_res["published"] == ["sec_01"]

    md_path = proj_dir / "outputs" / "sec_01" / "v001" / "primary.md"
    assert md_path.is_file()
    md_content = md_path.read_text(encoding="utf-8")
    assert prompt_text in md_content

    project_after_sync = json.loads((proj_dir / "project.json").read_text(encoding="utf-8"))
    sec_01 = next(u for u in project_after_sync["units"] if u["id"] == "sec_01")
    assert sec_01["status"] == "awaiting_human"
    assert sec_01["current_revision"] == 1
    assert sec_01["artifacts"][0]["media_type"] == "text/markdown"

    # 7. apply-review Gate 2 (gate_2_drafts) 锁版 sec_01
    review_gate2_path = _write_json(
        tmp_path / "review_gate2.json",
        {
            "review_id": "rev_0002",
            "gate_id": "gate_2_drafts",
            "base_project_revision": project_after_sync["project_revision"],
            "gate_decision": "approved",
            "unit_decisions": {
                "sec_01": {"action": "lock", "artifact_revision": 1},
            },
        },
    )
    gate2_res = _parse_json_stdout(
        _run_cli(
            [
                "apply-review",
                "--project-dir",
                str(proj_dir),
                "--review-file",
                str(review_gate2_path),
                "--studio-root",
                str(REPO_ROOT),
                "--extra-domains-dir",
                str(extra_domains_dir),
            ]
        )
    )
    assert gate2_res["current_stage_id"] == "final_delivery"

    project_final = json.loads((proj_dir / "project.json").read_text(encoding="utf-8"))
    sec_01_final = next(u for u in project_final["units"] if u["id"] == "sec_01")
    assert sec_01_final["status"] == "locked"

    # 8. validate 最终契约校验通过且无任何错误
    val_res = _parse_json_stdout(
        _run_cli(
            [
                "validate",
                "--project-dir",
                str(proj_dir),
                "--studio-root",
                str(REPO_ROOT),
                "--extra-domains-dir",
                str(extra_domains_dir),
            ]
        )
    )
    assert val_res == {"valid": True, "errors": []}


def test_cli_init_uses_default_projects_dir_when_project_dir_omitted(
    tmp_path: Path,
) -> None:
    """省略 --project-dir 时，init 必须使用 STUDIO_PROJECTS_DIR/<name> 作为项目目录。"""
    projects_root = tmp_path / "custom_projects"
    proc = _run_cli(
        [
            "init",
            "--name",
            "demo_slug",
            "--domain",
            "film-commercial",
            "--studio-root",
            str(REPO_ROOT),
        ],
        env_override={"STUDIO_PROJECTS_DIR": str(projects_root)},
    )
    res = _parse_json_stdout(proc)
    expected_dir = (projects_root / "demo_slug").resolve()
    assert Path(res["project_dir"]).resolve() == expected_dir
    assert (expected_dir / "project.json").is_file()
    assert (expected_dir / "assets_bible.json").is_file()


def test_cli_returns_nonzero_json_error_on_invalid_operation(tmp_path: Path) -> None:
    """非法领域或过期审批版本必须返回非零退出码并在 stderr 输出结构化 JSON 错误。"""
    # 场景 1：非法领域
    bad_domain_proc = _run_cli(
        [
            "init",
            "--name",
            "bad_proj",
            "--domain",
            "nonexistent-domain",
            "--project-dir",
            str(tmp_path / "bad_proj"),
            "--studio-root",
            str(REPO_ROOT),
        ]
    )
    assert bad_domain_proc.returncode != 0
    bad_err = json.loads(bad_domain_proc.stderr)
    assert "error" in bad_err and bad_err["error"]
    assert bad_err["error_type"] == "ContractError"

    # 场景 2：正常初始化后提交过期 base_project_revision 的审批
    proj_dir = tmp_path / "valid_proj"
    _parse_json_stdout(
        _run_cli(
            [
                "init",
                "--name",
                "valid_proj",
                "--domain",
                "film-commercial",
                "--project-dir",
                str(proj_dir),
                "--studio-root",
                str(REPO_ROOT),
            ]
        )
    )
    stale_review_path = _write_json(
        tmp_path / "stale_review.json",
        {
            "review_id": "rev_0001",
            "gate_id": "gate_1_story_plan",
            "base_project_revision": 999,
            "gate_decision": "approved",
            "unit_decisions": {},
        },
    )
    stale_proc = _run_cli(
        [
            "apply-review",
            "--project-dir",
            str(proj_dir),
            "--review-file",
            str(stale_review_path),
            "--studio-root",
            str(REPO_ROOT),
        ]
    )
    assert stale_proc.returncode != 0
    stale_err = json.loads(stale_proc.stderr)
    assert stale_err["error_type"] == "ReviewConflictError"

    # 场景 3：validate 遇到损坏契约时返回退出码 1 并在 stdout 输出 valid=false
    proj_json_path = proj_dir / "project.json"
    proj_data = json.loads(proj_json_path.read_text(encoding="utf-8"))
    proj_data["units"].append({"id": "bad_unit", "status": "pending", "locked": True})
    proj_json_path.write_text(json.dumps(proj_data, ensure_ascii=False), encoding="utf-8")

    bad_val_proc = _run_cli(
        [
            "validate",
            "--project-dir",
            str(proj_dir),
            "--studio-root",
            str(REPO_ROOT),
        ]
    )
    assert bad_val_proc.returncode == 1
    bad_val_json = json.loads(bad_val_proc.stdout)
    assert bad_val_json["valid"] is False
    assert len(bad_val_json["errors"]) >= 1


def test_cli_remaining_subcommands_coverage(tmp_path: Path) -> None:
    """覆盖 handoff-intake、mark-stale、authorize、cancel-run、run --dry-run、critic、register-output 与 serve。"""
    proj_dir = tmp_path / "full_cli_proj"
    _parse_json_stdout(
        _run_cli(
            [
                "init",
                "--name",
                "full_cli_proj",
                "--domain",
                "film-commercial",
                "--project-dir",
                str(proj_dir),
                "--adapter",
                "mock_media",
                "--studio-root",
                str(REPO_ROOT),
            ]
        )
    )

    # handoff-intake：无待处理项时返回 handed_off=false
    ho_empty = _parse_json_stdout(
        _run_cli(["handoff-intake", "--project-dir", str(proj_dir)])
    )
    assert ho_empty["handed_off"] is False
    assert ho_empty["snapshot_path"] is None

    # 写入待处理 intake 后移交
    _write_json(
        proj_dir / "work" / "intake.json",
        {"schema_version": "1.0", "items": [{"id": "asset_1", "role": "hero"}]},
    )
    ho_done = _parse_json_stdout(
        _run_cli(["handoff-intake", "--project-dir", str(proj_dir)])
    )
    assert ho_done["handed_off"] is True
    assert Path(ho_done["snapshot_path"]).is_file()

    # 提交两个 keyframe_production 单元
    proposal_path = _write_json(
        tmp_path / "proposal_kf.json",
        {
            "scope": "project",
            "base_project_revision": 1,
            "changes": {
                "current_stage_id": "keyframe_production",
                "units": [
                    {
                        "id": "kf_01",
                        "stage_id": "keyframe_production",
                        "group_id": "scene_01",
                        "status": "pending",
                        "current_revision": 0,
                        "summary_plain": "镜头一",
                        "dependencies": {"global_sections": ["style"], "subjects": [], "references": []},
                        "spec_pro": {"capability": "image_generation", "prompt": "watch macro"},
                        "depends_on": [],
                        "artifacts": [],
                        "lineage": {},
                    },
                    {
                        "id": "kf_02",
                        "stage_id": "keyframe_production",
                        "group_id": "scene_01",
                        "status": "pending",
                        "current_revision": 0,
                        "summary_plain": "镜头二",
                        "dependencies": {"global_sections": ["style"], "subjects": [], "references": []},
                        "spec_pro": {"capability": "image_generation", "prompt": "watch side"},
                        "depends_on": [],
                        "artifacts": [],
                        "lineage": {},
                    },
                ],
            },
        },
    )
    _parse_json_stdout(
        _run_cli(
            [
                "commit",
                "--project-dir",
                str(proj_dir),
                "--proposal-file",
                str(proposal_path),
            ]
        )
    )

    # compile --units kf_01 -> authorize -> cancel-run
    comp1 = _parse_json_stdout(
        _run_cli_with_test_mock(
            [
                "compile",
                "--project-dir",
                str(proj_dir),
                "--stage",
                "keyframe_production",
                "--units",
                "kf_01",
                "--studio-root",
                str(REPO_ROOT),
            ]
        )
    )
    auth_res = _parse_json_stdout(
        _run_cli(
            [
                "authorize",
                "--project-dir",
                str(proj_dir),
                "--run-id",
                comp1["run_id"],
                "--max-dispatches",
                "3",
                "--note",
                "cli 测试授权",
            ]
        )
    )
    assert auth_res["authorization_id"] == "auth_0001"
    cancel_res = _parse_json_stdout(
        _run_cli(
            [
                "cancel-run",
                "--project-dir",
                str(proj_dir),
                "--run-id",
                comp1["run_id"],
            ]
        )
    )
    assert cancel_res["status"] == "cancelled"

    # compile --inherit-auth -> run --dry-run -> run -> sync -> critic
    comp2 = _parse_json_stdout(
        _run_cli_with_test_mock(
            [
                "compile",
                "--project-dir",
                str(proj_dir),
                "--stage",
                "keyframe_production",
                "--units",
                "kf_01",
                "--inherit-auth",
                "auth_0001",
                "--studio-root",
                str(REPO_ROOT),
            ]
        )
    )
    dry_res = _parse_json_stdout(
        _run_cli_with_test_mock(
            [
                "run",
                "--project-dir",
                str(proj_dir),
                "--run-id",
                comp2["run_id"],
                "--dry-run",
                "--studio-root",
                str(REPO_ROOT),
            ]
        )
    )
    assert dry_res["status"] == "dry_run"

    _parse_json_stdout(
        _run_cli_with_test_mock(
            [
                "run",
                "--project-dir",
                str(proj_dir),
                "--run-id",
                comp2["run_id"],
                "--studio-root",
                str(REPO_ROOT),
            ]
        )
    )
    _parse_json_stdout(
        _run_cli(
            [
                "sync",
                "--project-dir",
                str(proj_dir),
                "--run-id",
                comp2["run_id"],
                "--studio-root",
                str(REPO_ROOT),
            ]
        )
    )

    report_path = _write_json(
        tmp_path / "critic_pass.json",
        {"unit_id": "kf_01", "run_id": comp2["run_id"], "artifact_revision": 1, "passed": True, "score": 0.95, "summary": "画面达标"},
    )
    critic_res = _parse_json_stdout(
        _run_cli(
            [
                "critic",
                "--project-dir",
                str(proj_dir),
                "--unit-id",
                "kf_01",
                "--report-file",
                str(report_path),
            ]
        )
    )
    assert critic_res["status"] == "critic_passed"

    # 带外修改 assets_bible.json 并调用 mark-stale
    bible_path = proj_dir / "assets_bible.json"
    bible_data = json.loads(bible_path.read_text(encoding="utf-8"))
    bible_data["global_sections"]["style"] = "warm vintage"
    bible_path.write_text(json.dumps(bible_data, ensure_ascii=False), encoding="utf-8")
    stale_res = _parse_json_stdout(
        _run_cli(["mark-stale", "--project-dir", str(proj_dir)])
    )
    assert stale_res["staled_unit_ids"] == ["kf_01"]

    # register-output 覆盖 host_native 流程
    proj_path = proj_dir / "project.json"
    proj_data = json.loads(proj_path.read_text(encoding="utf-8"))
    proj_data["engine_profiles"]["image_generation"] = {
        "adapter": "mock_media",
        "execution_mode": "host_native",
        "is_paid": False,
        "options": {},
    }
    proj_path.write_text(json.dumps(proj_data, ensure_ascii=False), encoding="utf-8")

    comp_host = _parse_json_stdout(
        _run_cli_with_test_mock(
            [
                "compile",
                "--project-dir",
                str(proj_dir),
                "--stage",
                "keyframe_production",
                "--units",
                "kf_02",
                "--studio-root",
                str(REPO_ROOT),
            ]
        )
    )
    _parse_json_stdout(
        _run_cli_with_test_mock(
            [
                "run",
                "--project-dir",
                str(proj_dir),
                "--run-id",
                comp_host["run_id"],
                "--studio-root",
                str(REPO_ROOT),
            ]
        )
    )
    ext_png = tmp_path / "host_out.png"
    ext_png.write_bytes(b"\x89PNG\r\n\x1a\nhost-mock-bytes")
    reg_res = _parse_json_stdout(
        _run_cli(
            [
                "register-output",
                "--project-dir",
                str(proj_dir),
                "--run-id",
                comp_host["run_id"],
                "--unit-id",
                "kf_02",
                "--artifact-id",
                "primary",
                "--file",
                str(ext_png),
                "--seed",
                "77",
                "--model",
                "host-v1",
                "--provider",
                "host",
            ]
        )
    )
    assert reg_res["status"] == "succeeded"

    # serve --status 在 Task 7 落地后应正常返回未运行状态 JSON
    serve_status = _parse_json_stdout(
        _run_cli(["serve", "--project-dir", str(proj_dir), "--status"])
    )
    assert serve_status["running"] is False
    assert serve_status["port"] is None


def test_cli_serve_dispatches_to_lazy_web_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """当 web_server 模块可用时，serve 子命令应准确透传 --status/--stop/阻塞启动参数。"""
    import types
    import studio_cli

    proj_dir = tmp_path / "srv_proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    calls: list[tuple] = []

    fake_ws = types.SimpleNamespace(
        get_server_status=lambda p: (calls.append(("status", p)) or {"running": False, "port": None}),
        stop_running_server=lambda p: (calls.append(("stop", p)) or {"stopped": True}),
        run_server_blocking=lambda p, *, idle_timeout_sec, studio_root, extra_domains_dir: (
            calls.append(("run", p, idle_timeout_sec, studio_root, extra_domains_dir))
            or {"running": False, "reason": "idle_timeout"}
        ),
    )
    monkeypatch.setitem(sys.modules, "web_server", fake_ws)

    assert studio_cli.main(["serve", "--project-dir", str(proj_dir), "--status"]) == 0
    assert json.loads(capsys.readouterr().out)["running"] is False

    assert studio_cli.main(["serve", "--project-dir", str(proj_dir), "--stop"]) == 0
    assert json.loads(capsys.readouterr().out)["stopped"] is True

    extra_domains_dir = tmp_path / "extra_domains"
    assert (
        studio_cli.main(
            [
                "serve",
                "--project-dir",
                str(proj_dir),
                "--idle-timeout",
                "120",
                "--studio-root",
                str(REPO_ROOT),
                "--extra-domains-dir",
                str(extra_domains_dir),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["reason"] == "idle_timeout"
    assert calls == [
        ("status", proj_dir.resolve()),
        ("stop", proj_dir.resolve()),
        ("run", proj_dir.resolve(), 120.0, REPO_ROOT.resolve(), extra_domains_dir.resolve()),
    ]
