"""Task 5 单元测试：Run 生命周期引擎、预算授权继承、互斥锁、host_native 与在途标脏同步。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from helpers import critic_snapshot
from helpers import write_text_domain_fixture

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _seed_project(
    tmp_path: Path,
    *,
    units: list[dict],
    domain_id: str = "film-commercial",
    extra_domains_dir: Path | None = None,
    engine_profiles_override: dict | None = None,
    current_stage_id: str = "keyframe_production",
    stage_status_map: dict[str, str] | None = None,
) -> tuple[Path, dict, dict]:
    """初始化带参考素材与默认契约哈希的测试项目。"""
    import contract
    from studio_paths import atomic_write_json

    project_dir = tmp_path / "proj"
    project, bible = contract.init_project(
        project_dir,
        project_name="Run 生命周期测试项目",
        domain_id=domain_id,
        user_brief_plain="冷调钛金属腕表广告测试",
        studio_root=REPO_ROOT,
        extra_domains_dir=extra_domains_dir,
        default_adapter="mock_media",
    )

    (project_dir / "refs" / "watch.png").write_bytes(b"watch-ref-v1")
    (project_dir / "refs" / "bg.png").write_bytes(b"bg-ref-v1")

    bible["global_sections"] = {"visual_style": "dark studio"}
    bible["reference_assets"] = [
        {"id": "ref_watch", "path": "refs/watch.png", "kind": "product"},
        {"id": "ref_bg", "path": "refs/bg.png", "kind": "background"},
    ]
    bible["subjects"] = {
        "hero_watch": {"material": "titanium", "dial_color": "obsidian"},
    }
    bible["audit_hash"] = contract.compute_audit_hash(bible)

    default_stage_statuses = {
        "intake": "completed",
        "plan": "approved",
        current_stage_id: "in_progress",
    }
    if stage_status_map:
        default_stage_statuses.update(stage_status_map)
    for stage in project["stages"]:
        if stage["id"] in default_stage_statuses:
            stage["status"] = default_stage_statuses[stage["id"]]
    project["current_stage_id"] = current_stage_id

    if engine_profiles_override:
        for cap, profile in engine_profiles_override.items():
            project["engine_profiles"][cap] = profile

    project["groups"] = [
        {
            "id": "scene_01",
            "title_plain": "开场",
            "spec_pro": {"lighting": "cool rim light"},
        }
    ]
    project["units"] = units

    for unit in units:
        if unit.get("current_revision", 0) > 0:
            lineage = unit.setdefault("lineage", {})
            lineage["dependency_hash_used"] = contract.compute_dependency_hash(
                project_dir, project, bible, unit
            )
            lineage["input_hash_used"] = contract.compute_input_hash(
                project_dir, project, bible, unit
            )

    project["synced_bible_hash"] = bible["audit_hash"]
    atomic_write_json(project_dir / "assets_bible.json", bible)
    atomic_write_json(project_dir / "project.json", project)
    return project_dir, project, bible


def _make_unit(
    unit_id: str,
    *,
    stage_id: str = "keyframe_production",
    status: str = "pending",
    capability: str = "image_generation",
    current_revision: int = 0,
    inputs: list[str] | dict | None = None,
    expected_artifacts: list[dict] | None = None,
    artifacts: list[dict] | None = None,
    lineage: dict | None = None,
    seed: int = 1001,
) -> dict:
    """构造无冗余 locked 布尔字段的标准测试单元。"""
    unit: dict = {
        "id": unit_id,
        "stage_id": stage_id,
        "group_id": "scene_01",
        "status": status,
        "current_revision": current_revision,
        "summary_plain": f"{unit_id} 白话描述",
        "dependencies": {
            "global_sections": ["visual_style"],
            "subjects": ["hero_watch"],
            "references": ["ref_watch"],
        },
        "spec_pro": {
            "capability": capability,
            "prompt": f"Studio macro prompt for {unit_id}",
            "inputs": ["refs/watch.png"] if inputs is None else inputs,
            "params": {"seed": seed},
        },
        "depends_on": [],
        "artifacts": artifacts if artifacts is not None else [],
        "lineage": lineage if lineage is not None else {},
    }
    if expected_artifacts is not None:
        unit["expected_artifacts"] = expected_artifacts
    return unit


def test_load_adapter_trusted_registry_and_rejects_untrusted() -> None:
    """验证受信任适配器注册表加载成功，并拒绝未知、大写或路径穿越标识。"""
    import adapter_loader
    from studio_paths import SecurityError

    adapter = adapter_loader.load_adapter("mock_media", studio_root=REPO_ROOT)
    assert adapter.adapter_id == "mock_media"
    assert adapter.execution_mode == "in_process"

    for bad_id in ("../evil", "unknown_adapter", "MockMedia", "", "adapters.mock_media"):
        with pytest.raises((SecurityError, adapter_loader.RunLifecycleError)):
            adapter_loader.load_adapter(bad_id, studio_root=REPO_ROOT)


def test_t24_pending_intake_blocks_compile_and_run(tmp_path: Path) -> None:
    """T24：存在未移交的 work/intake.json 时同时阻止 compile 与 execute（非 dry_run）。"""
    import adapter_loader
    import contract
    from studio_paths import read_json

    project_dir, _, _ = _seed_project(tmp_path, units=[_make_unit("shot_01_kf")])
    contract.append_intake_item(project_dir, {"kind": "note", "text": "先换黑色表带"})

    with pytest.raises(adapter_loader.PendingIntakeError):
        adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)

    # 先移交 Intake，成功编译 run_0001，再追加新 Intake 确认 execute 也会被拦截
    contract.handoff_intake(project_dir)
    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    run_id = manifest["run_id"]
    assert run_id == "run_0001"

    contract.append_intake_item(project_dir, {"kind": "note", "text": "执行前补充新需求"})
    with pytest.raises(adapter_loader.PendingIntakeError):
        adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)

    # 确认 run 状态未被破坏
    after = read_json(project_dir / "work" / "runs" / run_id / "manifest.json")
    assert after["status"] == "prepared"
    project_after = read_json(project_dir / "project.json")
    assert project_after["units"][0]["lineage"].get("dispatch_count", 0) == 0


def test_t19_t10_exclusivity_until_sync_and_idempotent_sync(tmp_path: Path) -> None:
    """T19/T10：活跃与未同步成功批次阻塞重编译；sync 幂等且后续版本演进后不误报冲突。"""
    import adapter_loader
    from studio_paths import atomic_write_json, read_json

    project_dir, _, _ = _seed_project(tmp_path, units=[_make_unit("shot_01_kf")])
    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    run_id = manifest["run_id"]

    # prepared 活跃期间禁止重复 compile
    with pytest.raises(adapter_loader.RunLifecycleError):
        adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)

    # dry_run 不变更状态
    preview = adapter_loader.execute_run(project_dir, run_id, dry_run=True, studio_root=REPO_ROOT)
    assert preview["status"] == "dry_run"
    assert read_json(project_dir / "work" / "runs" / run_id / "manifest.json")["status"] == "prepared"

    exec_manifest = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
    assert exec_manifest["status"] == "succeeded"

    # succeeded 但未 sync 时依然禁止再次 compile
    with pytest.raises(adapter_loader.RunLifecycleError):
        adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)

    # 首次 sync 正常发布 v001 并写入 meta.json
    sync_1 = adapter_loader.sync_run(project_dir, run_id, studio_root=REPO_ROOT)
    assert sync_1["published"] == ["shot_01_kf"]
    assert sync_1["already_synced"] == []
    assert sync_1["archived_outdated"] == []
    assert sync_1["staled_inflight"] == []

    proj_1 = read_json(project_dir / "project.json")
    unit_1 = proj_1["units"][0]
    assert unit_1["status"] == "generated"
    assert unit_1["current_revision"] == 1
    assert unit_1["lineage"]["published_count"] == 1
    assert unit_1["lineage"]["last_run_id"] == run_id
    assert (project_dir / "outputs" / "shot_01_kf" / "v001" / "primary.png").is_file()
    meta = read_json(project_dir / "outputs" / "shot_01_kf" / "v001" / "meta.json")
    assert meta["run_id"] == run_id
    assert meta["revision"] == 1
    assert meta["adapter"] == "mock_media"
    assert meta["provider"] == "mock_local"

    # 二次 sync 必须幂等（不递增 revision、published_count 或 project_revision）
    rev_before = proj_1["project_revision"]
    sync_2 = adapter_loader.sync_run(project_dir, run_id, studio_root=REPO_ROOT)
    assert sync_2["already_synced"] == ["shot_01_kf"]
    assert sync_2["published"] == []
    assert sync_2["archived_outdated"] == []
    proj_2 = read_json(project_dir / "project.json")
    assert proj_2["project_revision"] == rev_before
    assert proj_2["units"][0]["current_revision"] == 1
    assert proj_2["units"][0]["lineage"]["published_count"] == 1

    # 即使后续版本前进到 v002，再次 replay 旧 run_0001 的 sync 仍走幂等分支，不误报 archived_outdated
    proj_2["units"][0]["current_revision"] = 2
    atomic_write_json(project_dir / "project.json", proj_2)
    sync_3 = adapter_loader.sync_run(project_dir, run_id, studio_root=REPO_ROOT)
    assert sync_3["already_synced"] == ["shot_01_kf"]
    assert sync_3["archived_outdated"] == []


def test_t07_t21_inflight_drift_marks_stale_and_accept_stale_restores_generated(tmp_path: Path) -> None:
    """T07/T21：执行在途期间上游契约变更，sync 后立刻 generated->stale，accept_stale 恢复为 generated。"""
    import adapter_loader
    import contract
    import state_machine
    from studio_paths import read_json

    project_dir, _, _ = _seed_project(tmp_path, units=[_make_unit("shot_01_kf")])
    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    run_id = manifest["run_id"]
    orig_dep_hash = manifest["items"][0]["dependency_hash"]
    adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)

    # 在 sync 前修改依赖的 subject 参数，制造在途漂移（使用 execute_run 后的最新 project_revision）
    proj_before_drift = read_json(project_dir / "project.json")
    contract.commit_proposal(
        project_dir,
        {
            "scope": "bible",
            "target_id": "subjects.hero_watch",
            "base_project_revision": proj_before_drift["project_revision"],
            "changes": {"material": "ceramic"},
        },
    )

    sync_res = adapter_loader.sync_run(project_dir, run_id, studio_root=REPO_ROOT)
    assert sync_res["published"] == ["shot_01_kf"]
    assert sync_res["staled_inflight"] == ["shot_01_kf"]

    proj_after_sync = read_json(project_dir / "project.json")
    unit = proj_after_sync["units"][0]
    assert unit["status"] == "stale"
    assert unit["current_revision"] == 1
    assert unit["lineage"]["pre_stale_status"] == "generated"
    assert unit["lineage"]["dependency_hash_used"] == orig_dep_hash

    # 执行 accept_stale，恢复到 pre_stale_status="generated"，同时保留真实历史 dependency_hash_used
    state_machine.apply_review(
        project_dir,
        {
            "review_id": "rev_accept_stale_01",
            "base_project_revision": proj_after_sync["project_revision"],
            "gate_id": "gate_2_keyframes",
            "gate_decision": "partial",
            "unit_decisions": {
                "shot_01_kf": {"action": "accept_stale", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )
    proj_after_accept = read_json(project_dir / "project.json")
    unit_after = proj_after_accept["units"][0]
    assert unit_after["status"] == "generated"
    assert unit_after["lineage"]["pre_stale_status"] is None
    assert unit_after["lineage"]["dependency_hash_used"] == orig_dep_hash
    assert unit_after["lineage"]["exempted_dependency_hash"] != orig_dep_hash


def test_t09_failed_run_does_not_adopt_old_v001(tmp_path: Path) -> None:
    """T09：返工失败批次不覆盖也不采纳旧 v001，且不阻塞后续重编译。"""
    import adapter_loader
    import contract
    from studio_paths import read_json

    project_dir, _, _ = _seed_project(tmp_path, units=[_make_unit("shot_01_kf", status="rework", current_revision=1)])
    v001_path = project_dir / "outputs" / "shot_01_kf" / "v001" / "primary.png"
    v001_path.parent.mkdir(parents=True, exist_ok=True)
    v001_bytes = b"old-v001-bytes"
    v001_path.write_bytes(v001_bytes)
    old_sha = contract.compute_file_sha256(v001_path)

    proj = read_json(project_dir / "project.json")
    proj["units"][0]["artifacts"] = [
        {"id": "primary", "role": "primary", "path": "outputs/shot_01_kf/v001/primary.png", "sha256": old_sha}
    ]
    proj["engine_profiles"]["image_generation"]["options"]["fail_unit_ids"] = ["shot_01_kf"]
    from studio_paths import atomic_write_json

    atomic_write_json(project_dir / "project.json", proj)

    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    exec_res = adapter_loader.execute_run(project_dir, manifest["run_id"], studio_root=REPO_ROOT)
    assert exec_res["status"] == "failed"
    assert exec_res["items"][0]["item_status"] == "failed"

    sync_res = adapter_loader.sync_run(project_dir, manifest["run_id"], studio_root=REPO_ROOT)
    assert sync_res["skipped"] == ["shot_01_kf"]
    assert sync_res["published"] == []

    proj_after = read_json(project_dir / "project.json")
    unit_after = proj_after["units"][0]
    assert unit_after["current_revision"] == 1
    assert unit_after["status"] == "rework"
    assert v001_path.read_bytes() == v001_bytes
    assert unit_after["artifacts"][0]["sha256"] == old_sha

    # 失败项不持有互斥锁，解除故障注入后可直接重编译新批次
    proj_after["engine_profiles"]["image_generation"]["options"]["fail_unit_ids"] = []
    atomic_write_json(project_dir / "project.json", proj_after)
    run2 = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    assert run2["run_id"] == "run_0002"


def test_t20_late_stale_run_archives_without_overwriting_newer_version(tmp_path: Path) -> None:
    """T20：过期迟到批次 sync 时归档至 archived_<run_id>/，绝不覆盖更新的 v002。"""
    import adapter_loader
    from studio_paths import atomic_write_json, read_json

    project_dir, _, _ = _seed_project(
        tmp_path,
        units=[_make_unit("shot_01_kf", status="rework", current_revision=1)],
    )
    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    run_id = manifest["run_id"]
    assert manifest["items"][0]["base_revision"] == 1
    adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)

    # 模拟并发/新批次已率先发布 v002
    v002_path = project_dir / "outputs" / "shot_01_kf" / "v002" / "primary.png"
    v002_path.parent.mkdir(parents=True, exist_ok=True)
    v002_bytes = b"newer-v002-content"
    v002_path.write_bytes(v002_bytes)

    proj = read_json(project_dir / "project.json")
    proj["units"][0]["current_revision"] = 2
    proj["units"][0]["status"] = "locked"
    proj["units"][0]["artifacts"] = [
        {"id": "primary", "role": "primary", "path": "outputs/shot_01_kf/v002/primary.png", "sha256": "sha256:v002"}
    ]
    atomic_write_json(project_dir / "project.json", proj)

    sync_res = adapter_loader.sync_run(project_dir, run_id, studio_root=REPO_ROOT)
    assert sync_res["archived_outdated"] == ["shot_01_kf"]
    assert sync_res["published"] == []

    archived_file = project_dir / "outputs" / "shot_01_kf" / f"archived_{run_id}" / "primary.png"
    assert archived_file.is_file()
    assert archived_file.stat().st_size > 0
    assert v002_path.read_bytes() == v002_bytes

    proj_after = read_json(project_dir / "project.json")
    assert proj_after["units"][0]["current_revision"] == 2
    assert proj_after["units"][0]["status"] == "locked"
    assert proj_after["units"][0]["artifacts"][0]["path"] == "outputs/shot_01_kf/v002/primary.png"

    manifest_after = read_json(project_dir / "work" / "runs" / run_id / "manifest.json")
    assert manifest_after["items"][0]["synced"] is True


def test_t03_single_unit_rework_compiles_only_one_of_five(tmp_path: Path) -> None:
    """T03：5 个镜头中仅 1 个 rework（其余 4 个 locked/plan_draft/stale），compile 只编译该 1 个镜头。"""
    import adapter_loader

    units = [
        _make_unit("shot_01_kf", status="locked", current_revision=1),
        _make_unit("shot_02_kf", status="locked", current_revision=1),
        _make_unit("shot_03_kf", status="rework", current_revision=1),
        _make_unit("shot_04_kf", status="plan_draft", current_revision=0),
        _make_unit("shot_05_kf", status="stale", current_revision=1),
    ]
    project_dir, _, _ = _seed_project(tmp_path, units=units)

    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    assert [item["unit_id"] for item in manifest["items"]] == ["shot_03_kf"]
    assert manifest["items"][0]["base_revision"] == 1
    assert manifest["items"][0]["target_revision"] == 2


def test_t11_host_native_unknown_forbids_blind_rerun(tmp_path: Path) -> None:
    """T11：host_native 进入 awaiting_host，中断标记 unknown 后不退配额且禁止盲目重跑/重编译。"""
    import adapter_loader
    from studio_paths import read_json

    host_profile = {
        "adapter": "mock_media",
        "execution_mode": "host_native",
        "is_paid": True,
        "options": {"resolution": "1280x720"},
    }
    project_dir, _, _ = _seed_project(
        tmp_path,
        units=[_make_unit("shot_01_kf")],
        engine_profiles_override={"image_generation": host_profile},
    )

    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    run_id = manifest["run_id"]
    auth = adapter_loader.authorize_run(project_dir, run_id, max_dispatches=2, note="host 测试")
    assert auth["authorization_id"] == "auth_0001"

    awaiting = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
    assert awaiting["status"] == "awaiting_host"
    assert awaiting["items"][0]["item_status"] == "awaiting_host"

    # 禁止重复执行 awaiting_host
    with pytest.raises(adapter_loader.RunLifecycleError):
        adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)

    unknown_res = adapter_loader.mark_run_unknown(
        project_dir, run_id, error="host connection dropped"
    )
    assert unknown_res["status"] == "unknown"
    assert unknown_res["items"][0]["item_status"] == "unknown"

    # unknown 不退还已扣配额
    auths = read_json(project_dir / "work" / "authorizations.json")
    assert auths["authorizations"][0]["used_dispatches"] == 1

    # unknown 禁止盲目重跑与重编译
    with pytest.raises(adapter_loader.RunLifecycleError):
        adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
    with pytest.raises(adapter_loader.RunLifecycleError):
        adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)


def test_host_native_register_output_happy_path_idempotent_and_conflict(tmp_path: Path) -> None:
    """host_native register_output 正常登记（保留可空 model/seed）、幂等重复与冲突拒绝。"""
    import adapter_loader
    from studio_paths import read_json

    host_profile = {
        "adapter": "mock_media",
        "execution_mode": "host_native",
        "is_paid": False,
        "options": {},
    }
    units = [
        _make_unit(
            "shot_01_kf",
            expected_artifacts=[
                {"id": "primary", "role": "primary", "filename": "primary.png", "media_type": "image/png"},
                {"id": "mask", "role": "aux", "filename": "mask.png", "media_type": "image/png"},
            ],
        )
    ]
    project_dir, _, _ = _seed_project(
        tmp_path,
        units=units,
        engine_profiles_override={"image_generation": host_profile},
    )

    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    run_id = manifest["run_id"]
    adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)

    src_primary = tmp_path / "ext_primary.png"
    src_primary.write_bytes(b"\x89PNG\r\n\x1a\nprimary-v1")
    src_conflict = tmp_path / "ext_primary_alt.png"
    src_conflict.write_bytes(b"\x89PNG\r\n\x1a\nprimary-conflict")
    src_mask = tmp_path / "ext_mask.png"
    src_mask.write_bytes(b"\x89PNG\r\n\x1a\nmask-v1")

    m1 = adapter_loader.register_output(
        project_dir, run_id, "shot_01_kf", "primary", src_primary, seed=None, model=None, provider="host"
    )
    assert m1["status"] == "awaiting_host"
    assert m1["items"][0]["item_status"] == "awaiting_host"

    # 相同 sha256 重复登记 -> 幂等
    m2 = adapter_loader.register_output(
        project_dir, run_id, "shot_01_kf", "primary", src_primary, seed=None, model=None, provider="host"
    )
    assert m2["status"] == "awaiting_host"

    # 不同 sha256 覆盖同一 artifact_id -> 冲突拒绝
    with pytest.raises(adapter_loader.RunLifecycleError):
        adapter_loader.register_output(
            project_dir, run_id, "shot_01_kf", "primary", src_conflict, seed=None, model=None, provider="host"
        )

    # 登记最后一个产物后自动变为 succeeded
    m3 = adapter_loader.register_output(
        project_dir, run_id, "shot_01_kf", "mask", src_mask, seed=None, model=None, provider="host"
    )
    assert m3["items"][0]["item_status"] == "succeeded"
    assert m3["status"] == "succeeded"

    sync_res = adapter_loader.sync_run(project_dir, run_id, studio_root=REPO_ROOT)
    assert sync_res["published"] == ["shot_01_kf"]
    meta = read_json(project_dir / "outputs" / "shot_01_kf" / "v001" / "meta.json")
    assert meta["model"] is None
    assert meta["seed"] is None
    assert meta["provider"] == "host"


def test_authorization_id_inheritance_across_critic_retry_and_quota_exhaustion(tmp_path: Path) -> None:
    """付费执行必须授权；轮次级 authorization_id 可在 critic_retry 继承并在配额耗尽后拒绝。"""
    import adapter_loader
    import state_machine
    from studio_paths import read_json

    paid_profile = {
        "adapter": "mock_media",
        "is_paid": True,
        "api_key": "sk-secret-must-not-leak",
        "options": {"resolution": "1280x720"},
    }
    project_dir, _, _ = _seed_project(
        tmp_path,
        units=[_make_unit("shot_01_kf")],
        engine_profiles_override={"image_generation": paid_profile},
    )

    # 未授权编译后 profile 已脱敏，且 execute 拒绝未授权付费批次
    run1 = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    assert run1["budget_auth"] is None
    assert "api_key" not in json.dumps(run1["profile"])
    assert "sk-secret-must-not-leak" not in json.dumps(run1)

    with pytest.raises(adapter_loader.AuthorizationError):
        adapter_loader.execute_run(project_dir, run1["run_id"], studio_root=REPO_ROOT)

    auth = adapter_loader.authorize_run(project_dir, run1["run_id"], max_dispatches=2, note="首轮+1次自动重试")
    assert auth["authorization_id"] == "auth_0001"
    assert auth["used_dispatches"] == 0

    adapter_loader.execute_run(project_dir, run1["run_id"], studio_root=REPO_ROOT)
    assert read_json(project_dir / "work" / "authorizations.json")["authorizations"][0]["used_dispatches"] == 1
    assert read_json(project_dir / "project.json")["units"][0]["lineage"]["dispatch_count"] == 1

    adapter_loader.sync_run(project_dir, run1["run_id"], studio_root=REPO_ROOT)
    state_machine.apply_critic_result(
        project_dir, "shot_01_kf", {**critic_snapshot(project_dir, "shot_01_kf"), "passed": False, "retryable": True}, critic_enabled=True
    )
    assert read_json(project_dir / "project.json")["units"][0]["status"] == "critic_retry"

    # 继承 authorization_id 编译并执行第 2 次（耗尽配额 2/2）
    run2 = adapter_loader.compile_run(
        project_dir,
        inherit_authorization_id="auth_0001",
        studio_root=REPO_ROOT,
    )
    assert run2["budget_auth"]["authorization_id"] == "auth_0001"
    adapter_loader.execute_run(project_dir, run2["run_id"], studio_root=REPO_ROOT)
    assert read_json(project_dir / "work" / "authorizations.json")["authorizations"][0]["used_dispatches"] == 2
    assert read_json(project_dir / "project.json")["units"][0]["lineage"]["dispatch_count"] == 2

    adapter_loader.sync_run(project_dir, run2["run_id"], studio_root=REPO_ROOT)
    state_machine.apply_critic_result(
        project_dir, "shot_01_kf", {**critic_snapshot(project_dir, "shot_01_kf"), "passed": False, "retryable": True}, critic_enabled=True
    )
    assert read_json(project_dir / "project.json")["units"][0]["status"] == "critic_retry"

    # 配额耗尽（2+1 > 2），继承必须被拒绝
    with pytest.raises(adapter_loader.AuthorizationError):
        adapter_loader.compile_run(
            project_dir,
            inherit_authorization_id="auth_0001",
            studio_root=REPO_ROOT,
        )


def test_non_critic_stage_auto_advances_to_awaiting_human_and_cancel_releases_exclusivity(tmp_path: Path) -> None:
    """无 Critic 阶段 sync 后自动推进为 awaiting_human（text_generation 默认 primary.md）；cancel 释放互斥锁。"""
    import adapter_loader
    from studio_paths import read_json

    extra_domains_dir = write_text_domain_fixture(tmp_path / "extra_domains")
    project_dir, _, _ = _seed_project(
        tmp_path,
        domain_id="text-brief",
        extra_domains_dir=extra_domains_dir,
        current_stage_id="draft_production",
        units=[_make_unit("sec_01", stage_id="draft_production", capability="text_generation")],
    )

    run1 = adapter_loader.compile_run(
        project_dir,
        studio_root=REPO_ROOT,
        extra_domains_dir=extra_domains_dir,
    )
    assert run1["items"][0]["expected_artifacts"][0]["filename"] == "primary.md"
    cancelled = adapter_loader.cancel_run(project_dir, run1["run_id"])
    assert cancelled["status"] == "cancelled"
    assert cancelled["items"][0]["item_status"] == "cancelled"

    # cancel 后释放互斥锁，可重新 compile
    run2 = adapter_loader.compile_run(
        project_dir,
        studio_root=REPO_ROOT,
        extra_domains_dir=extra_domains_dir,
    )
    assert run2["run_id"] == "run_0002"
    adapter_loader.execute_run(project_dir, run2["run_id"], studio_root=REPO_ROOT)
    sync_res = adapter_loader.sync_run(
        project_dir,
        run2["run_id"],
        studio_root=REPO_ROOT,
        extra_domains_dir=extra_domains_dir,
    )
    assert sync_res["published"] == ["sec_01"]
    assert (project_dir / "outputs" / "sec_01" / "v001" / "primary.md").is_file()

    unit = read_json(project_dir / "project.json")["units"][0]
    assert unit["status"] == "awaiting_human"


def test_compile_rejects_path_traversal_and_mixed_adapters(tmp_path: Path) -> None:
    """compile 拦截 inputs 路径穿越、不存在的输入文件与混合适配器批次。"""
    import adapter_loader
    from studio_paths import SecurityError

    bad_dir, _, _ = _seed_project(
        tmp_path / "traversal",
        units=[_make_unit("shot_01_kf", inputs=["../outside.png"])],
    )
    with pytest.raises(SecurityError):
        adapter_loader.compile_run(bad_dir, studio_root=REPO_ROOT)

    missing_dir, _, _ = _seed_project(
        tmp_path / "missing",
        units=[_make_unit("shot_01_kf", inputs=["refs/does_not_exist.png"])],
    )
    with pytest.raises(adapter_loader.RunLifecycleError):
        adapter_loader.compile_run(missing_dir, studio_root=REPO_ROOT)

    mixed_dir, _, _ = _seed_project(
        tmp_path / "mixed",
        units=[
            _make_unit("shot_01_kf", capability="image_generation"),
            _make_unit("shot_02_kf", capability="single_image_edit"),
        ],
        engine_profiles_override={
            "single_image_edit": {
                "adapter": "mock_media",
                "execution_mode": "host_native",
                "options": {},
            }
        },
    )
    with pytest.raises(adapter_loader.RunLifecycleError):
        adapter_loader.compile_run(mixed_dir, studio_root=REPO_ROOT)


def test_register_output_rejects_empty_file(tmp_path: Path) -> None:
    """register_output 必须在拷贝与登记前拒绝 0 字节空文件，防止单元卡死在 succeeded。"""
    import adapter_loader
    from studio_paths import read_json

    host_profile = {
        "adapter": "mock_media",
        "execution_mode": "host_native",
        "is_paid": False,
        "options": {},
    }
    project_dir, _, _ = _seed_project(
        tmp_path,
        units=[_make_unit("shot_01_kf")],
        engine_profiles_override={"image_generation": host_profile},
    )
    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    run_id = manifest["run_id"]
    adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)

    empty_file = tmp_path / "empty.png"
    empty_file.write_bytes(b"")

    with pytest.raises(adapter_loader.RunLifecycleError):
        adapter_loader.register_output(
            project_dir, run_id, "shot_01_kf", "primary", empty_file, provider="host"
        )

    after = read_json(project_dir / "work" / "runs" / run_id / "manifest.json")
    assert after["status"] == "awaiting_host"
    assert after["items"][0]["item_status"] == "awaiting_host"
    assert after["items"][0]["registered_outputs"] == {}
    assert not (
        project_dir / "work" / "runs" / run_id / "raw" / "shot_01_kf" / "primary.png"
    ).exists()


def test_derive_manifest_status_handles_unknown_and_non_terminal() -> None:
    """_derive_manifest_status 不得将 unknown 或非终态子项误判为 partial_succeeded。"""
    import adapter_loader

    derive = adapter_loader._derive_manifest_status
    assert derive([{"item_status": "succeeded"}, {"item_status": "unknown"}]) == "unknown"
    assert derive([{"item_status": "unknown"}, {"item_status": "failed"}]) == "unknown"
    assert derive([{"item_status": "succeeded"}, {"item_status": "running"}]) == "running"
    assert derive([{"item_status": "succeeded"}, {"item_status": "awaiting_host"}]) == "awaiting_host"
    assert derive([{"item_status": "succeeded"}, {"item_status": "prepared"}]) == "prepared"
    assert derive([{"item_status": "succeeded"}, {"item_status": "failed"}]) == "partial_succeeded"
    assert derive([{"item_status": "succeeded"}, {"item_status": "cancelled"}]) == "partial_succeeded"


def test_multi_capability_preserves_per_item_sanitized_profile(tmp_path: Path) -> None:
    """同适配器多能力合批时，每个子项保留独立脱敏 profile 并被 MockMediaAdapter 正确消费。"""
    import adapter_loader
    from studio_paths import read_json

    project_dir, _, _ = _seed_project(
        tmp_path,
        units=[
            _make_unit("shot_01_kf", capability="image_generation"),
            _make_unit("shot_02_edit", capability="single_image_edit"),
        ],
        engine_profiles_override={
            "image_generation": {
                "adapter": "mock_media",
                "options": {"aspect_ratio": "16:9", "resolution": "1280x720"},
            },
            "single_image_edit": {
                "adapter": "mock_media",
                "api_key": "sk-edit-secret",
                "options": {
                    "aspect_ratio": "4:3",
                    "resolution": "1024x768",
                    "fail_unit_ids": ["shot_02_edit"],
                },
            },
        },
    )

    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    assert manifest["items"][0]["profile"]["options"]["aspect_ratio"] == "16:9"
    assert manifest["items"][1]["profile"]["options"]["aspect_ratio"] == "4:3"
    assert "api_key" not in json.dumps(manifest["items"][1]["profile"])
    assert "sk-edit-secret" not in json.dumps(manifest)

    exec_res = adapter_loader.execute_run(project_dir, manifest["run_id"], studio_root=REPO_ROOT)
    assert exec_res["status"] == "partial_succeeded"
    assert exec_res["items"][0]["item_status"] == "succeeded"
    assert exec_res["items"][1]["item_status"] == "failed"

    sync_res = adapter_loader.sync_run(project_dir, manifest["run_id"], studio_root=REPO_ROOT)
    assert sync_res["published"] == ["shot_01_kf"]
    assert sync_res["skipped"] == ["shot_02_edit"]
    meta = read_json(project_dir / "outputs" / "shot_01_kf" / "v001" / "meta.json")
    assert meta["resolved"]["aspect_ratio"] == "16:9"


def test_authorization_rejects_model_mismatch_on_inherit_and_execute(tmp_path: Path) -> None:
    """授权记录绑定 model 后，继承或执行时切换模型必须抛出 AuthorizationError。"""
    import adapter_loader
    import state_machine
    from studio_paths import atomic_write_json, read_json

    project_dir, _, _ = _seed_project(
        tmp_path,
        units=[_make_unit("shot_01_kf")],
        engine_profiles_override={
            "image_generation": {
                "adapter": "mock_media",
                "is_paid": True,
                "model": "model-v1",
                "options": {"resolution": "1280x720"},
            }
        },
    )

    run1 = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    auth = adapter_loader.authorize_run(project_dir, run1["run_id"], max_dispatches=3, note="绑定 model-v1")
    assert auth["model"] == "model-v1"

    adapter_loader.execute_run(project_dir, run1["run_id"], studio_root=REPO_ROOT)
    adapter_loader.sync_run(project_dir, run1["run_id"], studio_root=REPO_ROOT)
    state_machine.apply_critic_result(
        project_dir, "shot_01_kf", {**critic_snapshot(project_dir, "shot_01_kf"), "passed": False, "retryable": True}, critic_enabled=True
    )

    # 切换模型后尝试继承原授权 -> 必须拒绝
    proj = read_json(project_dir / "project.json")
    proj["engine_profiles"]["image_generation"]["model"] = "model-v2"
    atomic_write_json(project_dir / "project.json", proj)

    with pytest.raises(adapter_loader.AuthorizationError):
        adapter_loader.compile_run(
            project_dir,
            inherit_authorization_id=auth["authorization_id"],
            studio_root=REPO_ROOT,
        )

    # 篡改待执行 manifest 内子项模型后执行 -> 同样必须拒绝
    proj["engine_profiles"]["image_generation"]["model"] = "model-v1"
    atomic_write_json(project_dir / "project.json", proj)
    run2 = adapter_loader.compile_run(
        project_dir,
        inherit_authorization_id=auth["authorization_id"],
        studio_root=REPO_ROOT,
    )
    run2_path = project_dir / "work" / "runs" / run2["run_id"] / "manifest.json"
    run2_data = read_json(run2_path)
    run2_data["items"][0]["profile"]["model"] = "model-v2"
    atomic_write_json(run2_path, run2_data)

    with pytest.raises(adapter_loader.AuthorizationError):
        adapter_loader.execute_run(project_dir, run2["run_id"], studio_root=REPO_ROOT)


def test_compile_forbids_downgrading_paid_adapter_via_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """profile.is_paid=False 严禁将受信任付费适配器降级为免费执行。"""
    import adapter_loader

    orig_load = adapter_loader.load_adapter

    def _paid_adapter(adapter_id: str, studio_root: Path | None = None):
        adapter = orig_load(adapter_id, studio_root=studio_root)
        adapter.is_paid = True
        return adapter

    monkeypatch.setattr(adapter_loader, "load_adapter", _paid_adapter)

    project_dir, _, _ = _seed_project(
        tmp_path,
        units=[_make_unit("shot_01_kf")],
        engine_profiles_override={
            "image_generation": {
                "adapter": "mock_media",
                "is_paid": False,
                "options": {"resolution": "1280x720"},
            }
        },
    )

    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    assert manifest["is_paid"] is True
    assert manifest["budget_auth"] is None
    with pytest.raises(adapter_loader.AuthorizationError):
        adapter_loader.execute_run(project_dir, manifest["run_id"], studio_root=REPO_ROOT)


def test_allowed_models_multi_model_authorization_enforcement(tmp_path: Path) -> None:
    """多模型合批授权应记录 allowed_models 列表，并拒绝继承列表外模型或空模型。"""
    import adapter_loader
    import state_machine
    from studio_paths import atomic_write_json, read_json

    project_dir, _, _ = _seed_project(
        tmp_path,
        units=[
            _make_unit("shot_01_kf", capability="image_generation"),
            _make_unit("shot_02_edit", capability="single_image_edit"),
        ],
        engine_profiles_override={
            "image_generation": {
                "adapter": "mock_media",
                "is_paid": True,
                "model": "model-b",
                "options": {"resolution": "1280x720"},
            },
            "single_image_edit": {
                "adapter": "mock_media",
                "is_paid": True,
                "model": "model-a",
                "options": {"resolution": "1024x768"},
            },
        },
    )

    run1 = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    auth = adapter_loader.authorize_run(
        project_dir, run1["run_id"], max_dispatches=6, note="多模型授权"
    )
    assert auth["model"] is None
    assert auth["allowed_models"] == ["model-a", "model-b"]
    manifest_after = read_json(
        project_dir / "work" / "runs" / run1["run_id"] / "manifest.json"
    )
    assert manifest_after["budget_auth"]["allowed_models"] == ["model-a", "model-b"]

    adapter_loader.execute_run(project_dir, run1["run_id"], studio_root=REPO_ROOT)
    adapter_loader.sync_run(project_dir, run1["run_id"], studio_root=REPO_ROOT)
    state_machine.apply_critic_result(
        project_dir, "shot_01_kf", {**critic_snapshot(project_dir, "shot_01_kf"), "passed": False, "retryable": True}, critic_enabled=True
    )

    # 切为已授权集合内的 model-a -> 允许继承
    proj = read_json(project_dir / "project.json")
    proj["engine_profiles"]["image_generation"]["model"] = "model-a"
    atomic_write_json(project_dir / "project.json", proj)
    run_ok = adapter_loader.compile_run(
        project_dir,
        unit_ids=["shot_01_kf"],
        inherit_authorization_id=auth["authorization_id"],
        studio_root=REPO_ROOT,
    )
    adapter_loader.cancel_run(project_dir, run_ok["run_id"])

    # 切为列表外 model-c -> 拒绝继承
    proj["engine_profiles"]["image_generation"]["model"] = "model-c"
    atomic_write_json(project_dir / "project.json", proj)
    with pytest.raises(adapter_loader.AuthorizationError):
        adapter_loader.compile_run(
            project_dir,
            unit_ids=["shot_01_kf"],
            inherit_authorization_id=auth["authorization_id"],
            studio_root=REPO_ROOT,
        )

    # 省略 model（None）-> 同样拒绝继承
    proj["engine_profiles"]["image_generation"].pop("model", None)
    atomic_write_json(project_dir / "project.json", proj)
    with pytest.raises(adapter_loader.AuthorizationError):
        adapter_loader.compile_run(
            project_dir,
            unit_ids=["shot_01_kf"],
            inherit_authorization_id=auth["authorization_id"],
            studio_root=REPO_ROOT,
        )


def test_double_authorize_run_rejected(tmp_path: Path) -> None:
    """已冻结非豁免 budget_auth 的 prepared 批次禁止重复调用 authorize_run。"""
    import adapter_loader
    import state_machine
    from studio_paths import read_json

    project_dir, _, _ = _seed_project(
        tmp_path,
        units=[_make_unit("shot_01_kf")],
        engine_profiles_override={
            "image_generation": {
                "adapter": "mock_media",
                "is_paid": True,
                "model": "model-v1",
                "options": {"resolution": "1280x720"},
            }
        },
    )
    run1 = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    auth = adapter_loader.authorize_run(project_dir, run1["run_id"], max_dispatches=3, note="首次")

    # 同一批次重复授权 -> 拒绝且账本不新增记录
    with pytest.raises(adapter_loader.AuthorizationError):
        adapter_loader.authorize_run(project_dir, run1["run_id"], max_dispatches=10, note="二次")
    assert len(read_json(project_dir / "work" / "authorizations.json")["authorizations"]) == 1

    # 继承授权编译后的 prepared 批次也禁止再次 authorize_run
    adapter_loader.execute_run(project_dir, run1["run_id"], studio_root=REPO_ROOT)
    adapter_loader.sync_run(project_dir, run1["run_id"], studio_root=REPO_ROOT)
    state_machine.apply_critic_result(
        project_dir, "shot_01_kf", {**critic_snapshot(project_dir, "shot_01_kf"), "passed": False, "retryable": True}, critic_enabled=True
    )
    run2 = adapter_loader.compile_run(
        project_dir,
        inherit_authorization_id=auth["authorization_id"],
        studio_root=REPO_ROOT,
    )
    with pytest.raises(adapter_loader.AuthorizationError):
        adapter_loader.authorize_run(project_dir, run2["run_id"], max_dispatches=5, note="覆盖")
    assert len(read_json(project_dir / "work" / "authorizations.json")["authorizations"]) == 1


def test_sync_run_populates_lineage_resolved_fields(tmp_path: Path) -> None:
    """sync_run 应把 resolved_adapter/provider/model/seed 同步写入 unit['lineage']。"""
    import adapter_loader
    from studio_paths import read_json

    project_dir, _, _ = _seed_project(
        tmp_path / "mock_case",
        units=[_make_unit("shot_01_kf", seed=2026)],
    )
    run1 = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    adapter_loader.execute_run(project_dir, run1["run_id"], studio_root=REPO_ROOT)
    adapter_loader.sync_run(project_dir, run1["run_id"], studio_root=REPO_ROOT)

    meta = read_json(project_dir / "outputs" / "shot_01_kf" / "v001" / "meta.json")
    lineage = read_json(project_dir / "project.json")["units"][0]["lineage"]
    assert lineage["resolved_adapter"] == meta["adapter"] == "mock_media"
    assert lineage["resolved_provider"] == meta["provider"] == "mock_local"
    assert lineage["resolved_model"] == meta["model"]
    assert lineage["resolved_seed"] == meta["seed"]

    # host_native 保留真实可空 model/seed
    host_dir, _, _ = _seed_project(
        tmp_path / "host_case",
        units=[_make_unit("shot_01_kf")],
        engine_profiles_override={
            "image_generation": {
                "adapter": "mock_media",
                "execution_mode": "host_native",
                "is_paid": False,
                "options": {},
            }
        },
    )
    run_h = adapter_loader.compile_run(host_dir, studio_root=REPO_ROOT)
    adapter_loader.execute_run(host_dir, run_h["run_id"], studio_root=REPO_ROOT)
    src_file = tmp_path / "host_img.png"
    src_file.write_bytes(b"\x89PNG\r\n\x1a\nhost-bytes")
    adapter_loader.register_output(
        host_dir, run_h["run_id"], "shot_01_kf", "primary", src_file, seed=None, model=None, provider="host"
    )
    adapter_loader.sync_run(host_dir, run_h["run_id"], studio_root=REPO_ROOT)
    host_lineage = read_json(host_dir / "project.json")["units"][0]["lineage"]
    assert host_lineage["resolved_adapter"] == "mock_media"
    assert host_lineage["resolved_provider"] == "host"
    assert host_lineage["resolved_model"] is None
    assert host_lineage["resolved_seed"] is None
