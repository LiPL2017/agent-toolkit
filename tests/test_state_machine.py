"""Task 3 单元测试：SSOT 单元状态机、Critic 自动重试、阶段重开与幂等审批。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from helpers import critic_snapshot

# 将 skills/studio-orchestrator/scripts 加入模块搜索路径
REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _seed_project(
    tmp_path: Path,
    *,
    units: list[dict],
    intake_status: str = "completed",
    plan_status: str = "awaiting_review",
    kf_status: str = "pending",
    current_stage_id: str = "plan",
    depends_on_setup: bool = False,
) -> tuple[Path, dict, dict]:
    """初始化包含标准腕表广告素材与自定义单元列表的测试项目。"""
    import contract
    from studio_paths import atomic_write_json

    project_dir = tmp_path / "watch_proj"
    project, bible = contract.init_project(
        project_dir,
        project_name="腕表广告测试",
        domain_id="film-commercial",
        user_brief_plain="冷调极简钛金属腕表广告",
        studio_root=REPO_ROOT,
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

    stage_status_map = {
        "intake": intake_status,
        "plan": plan_status,
        "keyframe_production": kf_status,
    }
    for stage in project["stages"]:
        if stage["id"] in stage_status_map:
            stage["status"] = stage_status_map[stage["id"]]
    project["current_stage_id"] = current_stage_id

    project["groups"] = [
        {
            "id": "scene_01",
            "title_plain": "开场",
            "spec_pro": {"lighting": "cool rim light"},
        }
    ]
    project["units"] = units

    if depends_on_setup or any(u.get("current_revision", 0) > 0 for u in units):
        for unit in units:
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
    status: str = "plan_draft",
    stage_id: str = "keyframe_production",
    current_revision: int = 0,
    dependencies: dict | None = None,
    depends_on: list[dict] | None = None,
    artifacts: list[dict] | None = None,
    lineage: dict | None = None,
) -> dict:
    """构造测试用单元字典（绝不包含冗余 locked 布尔字段）。"""
    return {
        "id": unit_id,
        "stage_id": stage_id,
        "group_id": "scene_01",
        "status": status,
        "current_revision": current_revision,
        "dependencies": dependencies
        if dependencies is not None
        else {
            "global_sections": ["visual_style"],
            "subjects": ["hero_watch"],
            "references": ["ref_watch"],
        },
        "spec_pro": {
            "capability": "image_generation",
            "prompt": f"prompt for {unit_id}",
            "inputs": ["refs/watch.png"],
        },
        "depends_on": depends_on or [],
        "artifacts": artifacts
        if artifacts is not None
        else (
            [
                {
                    "id": "kf_main",
                    "path": f"outputs/{unit_id}_v{current_revision}.png",
                    "sha256": f"sha256:{unit_id}-v{current_revision}",
                }
            ]
            if current_revision > 0
            else []
        ),
        "lineage": lineage if lineage is not None else {},
    }


def test_t18_gate1_approve_plan_moves_draft_to_pending(tmp_path: Path) -> None:
    """验证 T18：Gate 1 approve_plan（无 artifact_revision）将 plan_draft 转为 pending 并推进阶段。"""
    import state_machine
    from studio_paths import read_json

    project_dir, project, _ = _seed_project(
        tmp_path,
        units=[
            _make_unit("shot_01_kf", status="plan_draft"),
            _make_unit("shot_02_kf", status="plan_draft"),
        ],
        intake_status="completed",
        plan_status="awaiting_review",
        kf_status="pending",
        current_stage_id="plan",
    )

    result = state_machine.apply_review(
        project_dir,
        {
            "review_id": "rev_gate1_001",
            "gate_id": "gate_1_plan",
            "base_project_revision": project["project_revision"],
            "gate_decision": "approved",
            "unit_decisions": {
                "shot_01_kf": {"action": "approve_plan"},
                "shot_02_kf": {"action": "approve_plan"},
            },
        },
        studio_root=REPO_ROOT,
    )

    assert result["review_id"] == "rev_gate1_001"
    assert result["idempotent_replay"] is False
    assert result["project_revision"] == project["project_revision"] + 1
    assert result["current_stage_id"] == "keyframe_production"

    updated = read_json(project_dir / "project.json")
    assert updated["current_stage_id"] == "keyframe_production"
    assert "rev_gate1_001" in updated["applied_review_ids"]
    for unit in updated["units"]:
        assert unit["status"] == "pending"
        assert "locked" not in unit

    plan_stage = next(s for s in updated["stages"] if s["id"] == "plan")
    assert plan_stage["status"] == "approved"
    assert plan_stage["approved_review_id"] == "rev_gate1_001"
    assert (project_dir / "reviews" / "rev_gate1_001.json").is_file()
    assert (project_dir / "review.json").is_file()


def test_t01_t02_idempotent_review_and_stale_revision_rejection(tmp_path: Path) -> None:
    """验证 T01 幂等重放优先于版本检查，以及 T02 过期项目版本/产物版本冲突拒绝。"""
    import state_machine
    from studio_paths import SecurityError, read_json

    project_dir, project, _ = _seed_project(
        tmp_path,
        units=[
            _make_unit("shot_01_kf", status="critic_passed", current_revision=2),
            _make_unit("shot_02_kf", status="awaiting_human", current_revision=1),
        ],
        intake_status="completed",
        plan_status="approved",
        kf_status="awaiting_review",
        current_stage_id="keyframe_production",
    )
    start_rev = project["project_revision"]

    first_payload = {
        "review_id": "rev_lock_001",
        "gate_id": "gate_2_keyframes",
        "base_project_revision": start_rev,
        "gate_decision": "changes_requested",
        "unit_decisions": {
            "shot_01_kf": {"action": "lock", "artifact_revision": 2},
        },
    }
    first_res = state_machine.apply_review(
        project_dir, first_payload, studio_root=REPO_ROOT
    )
    assert first_res["idempotent_replay"] is False
    assert first_res["project_revision"] == start_rev + 1

    # T01：重复提交相同 review_id（即使 base_project_revision 已落后）必须直接幂等返回
    replay_res = state_machine.apply_review(
        project_dir, first_payload, studio_root=REPO_ROOT
    )
    assert replay_res == {
        "review_id": "rev_lock_001",
        "idempotent_replay": True,
        "project_revision": start_rev + 1,
    }
    assert read_json(project_dir / "project.json")["project_revision"] == start_rev + 1

    # 校验不可变归档未被后续修改破坏，且非法 review_id 被 SecurityError 拒绝
    with pytest.raises(SecurityError):
        state_machine.apply_review(
            project_dir,
            {
                "review_id": "../escape",
                "gate_id": "gate_2_keyframes",
                "base_project_revision": start_rev + 1,
                "unit_decisions": {},
            },
            studio_root=REPO_ROOT,
        )

    # T02：新 review_id 携带过期 base_project_revision -> ReviewConflictError
    with pytest.raises(state_machine.ReviewConflictError):
        state_machine.apply_review(
            project_dir,
            {
                "review_id": "rev_stale_base",
                "gate_id": "gate_2_keyframes",
                "base_project_revision": start_rev,
                "unit_decisions": {
                    "shot_02_kf": {"action": "lock", "artifact_revision": 1},
                },
            },
            studio_root=REPO_ROOT,
        )

    # T02：新 review_id 的 artifact_revision 与当前版本不匹配 -> ReviewConflictError
    with pytest.raises(state_machine.ReviewConflictError):
        state_machine.apply_review(
            project_dir,
            {
                "review_id": "rev_bad_artifact_rev",
                "gate_id": "gate_2_keyframes",
                "base_project_revision": start_rev + 1,
                "unit_decisions": {
                    "shot_02_kf": {"action": "lock", "artifact_revision": 99},
                },
            },
            studio_root=REPO_ROOT,
        )

    # T02：布尔值 True 不得冒充整数版本 1
    with pytest.raises(state_machine.ReviewConflictError):
        state_machine.apply_review(
            project_dir,
            {
                "review_id": "rev_bool_artifact_rev",
                "gate_id": "gate_2_keyframes",
                "base_project_revision": start_rev + 1,
                "unit_decisions": {
                    "shot_02_kf": {"action": "lock", "artifact_revision": True},
                },
            },
            studio_root=REPO_ROOT,
        )

    # T02：在 artifact_lock 门禁上使用 approve_plan 应被拒绝
    with pytest.raises(state_machine.ReviewConflictError):
        state_machine.apply_review(
            project_dir,
            {
                "review_id": "rev_wrong_action_gate",
                "gate_id": "gate_2_keyframes",
                "base_project_revision": start_rev + 1,
                "unit_decisions": {
                    "shot_02_kf": {"action": "approve_plan"},
                },
            },
            studio_root=REPO_ROOT,
        )

    # T02：对已有发布版本的单元执行 rework 时版本不匹配应被拒绝
    with pytest.raises(state_machine.ReviewConflictError):
        state_machine.apply_review(
            project_dir,
            {
                "review_id": "rev_bad_rework_rev",
                "gate_id": "gate_2_keyframes",
                "base_project_revision": start_rev + 1,
                "unit_decisions": {
                    "shot_02_kf": {"action": "rework", "artifact_revision": 0},
                },
            },
            studio_root=REPO_ROOT,
        )


def test_t08_critic_max_two_auto_retries_then_needs_human(tmp_path: Path) -> None:
    """验证 T08：Critic 最多自动重试 2 次，第 3 次失败/不可重试转 needs_human，关闭时转 awaiting_human。"""
    import state_machine
    from studio_paths import atomic_write_json, read_json

    project_dir, project, _ = _seed_project(
        tmp_path,
        units=[
            _make_unit("shot_retry", status="generated", current_revision=1, lineage={"last_run_id": "run_test"}),
            _make_unit("shot_non_retry", status="generated", current_revision=1, lineage={"last_run_id": "run_test"}),
            _make_unit("shot_disabled", status="generated", current_revision=1, lineage={"last_run_id": "run_test"}),
            _make_unit("shot_pass", status="generated", current_revision=1, lineage={"last_run_id": "run_test"}),
            _make_unit("shot_not_gen", status="pending", current_revision=0),
        ],
        intake_status="completed",
        plan_status="approved",
        kf_status="in_progress",
        current_stage_id="keyframe_production",
    )

    # 非 generated 状态拒绝 Critic 写入
    with pytest.raises(state_machine.StateTransitionError):
        state_machine.apply_critic_result(
            project_dir, "shot_not_gen", {"passed": True}
        )

    # 第 1 次可重试失败 -> critic_retry (auto_retry_count=1)
    u1 = state_machine.apply_critic_result(
        project_dir,
        "shot_retry",
        {**critic_snapshot(project_dir, "shot_retry"), "passed": False, "retryable": True, "issues": ["tiny_text"]},
    )
    assert u1["status"] == "critic_retry"
    assert u1["lineage"]["auto_retry_count"] == 1
    assert u1["lineage"]["critic_report"]["issues"] == ["tiny_text"]

    # 模拟重跑发布后再次进入 generated
    p = read_json(project_dir / "project.json")
    target = next(u for u in p["units"] if u["id"] == "shot_retry")
    state_machine.transition_unit(target, "generated")
    atomic_write_json(project_dir / "project.json", p)

    # 第 2 次可重试失败 -> critic_retry (auto_retry_count=2)
    u2 = state_machine.apply_critic_result(
        project_dir,
        "shot_retry",
        {**critic_snapshot(project_dir, "shot_retry"), "passed": False, "retryable": True, "issues": ["blur"]},
    )
    assert u2["status"] == "critic_retry"
    assert u2["lineage"]["auto_retry_count"] == 2

    # 模拟第 3 次生成后进入 generated
    p = read_json(project_dir / "project.json")
    target = next(u for u in p["units"] if u["id"] == "shot_retry")
    state_machine.transition_unit(target, "generated")
    atomic_write_json(project_dir / "project.json", p)

    # 第 3 次可重试失败 -> 预算耗尽，转 needs_human 且不递增 auto_retry_count
    u3 = state_machine.apply_critic_result(
        project_dir,
        "shot_retry",
        {**critic_snapshot(project_dir, "shot_retry"), "passed": False, "retryable": True, "issues": ["still_blur"]},
    )
    assert u3["status"] == "needs_human"
    assert u3["lineage"]["auto_retry_count"] == 2

    # 不可重试失败 -> 立即 needs_human
    u_nr = state_machine.apply_critic_result(
        project_dir,
        "shot_non_retry",
        {**critic_snapshot(project_dir, "shot_non_retry"), "passed": False, "retryable": False, "issues": ["product_shape_broken"]},
    )
    assert u_nr["status"] == "needs_human"
    assert u_nr["lineage"].get("auto_retry_count", 0) == 0

    # critic_enabled=False -> generated -> awaiting_human
    u_dis = state_machine.apply_critic_result(
        project_dir,
        "shot_disabled",
        {**critic_snapshot(project_dir, "shot_disabled"), "passed": False, "retryable": True},
        critic_enabled=False,
    )
    assert u_dis["status"] == "awaiting_human"

    # 通过 -> critic_passed
    u_pass = state_machine.apply_critic_result(
        project_dir,
        "shot_pass",
        {**critic_snapshot(project_dir, "shot_pass"), "passed": True, "issues": []},
    )
    assert u_pass["status"] == "critic_passed"


def test_t17_accept_stale_exempts_current_hash(tmp_path: Path) -> None:
    """验证 T17/T21：accept_stale 恢复原状态并豁免当前依赖指纹，同时保留真实历史谱系。"""
    import contract
    import state_machine
    from studio_paths import read_json

    project_dir, project, _ = _seed_project(
        tmp_path,
        units=[
            _make_unit("shot_01_kf", status="locked", current_revision=1),
            _make_unit(
                "shot_02_kf",
                status="locked",
                current_revision=1,
                dependencies={"global_sections": ["visual_style"], "subjects": [], "references": ["ref_bg"]},
                depends_on=[{"unit_id": "shot_01_kf", "artifact_id": "kf_main"}],
            ),
            _make_unit("shot_03_gen", status="generated", current_revision=1, lineage={"last_run_id": "run_test"}),
        ],
        intake_status="completed",
        plan_status="approved",
        kf_status="approved",
        current_stage_id="keyframe_production",
    )
    orig_by_id = {u["id"]: u for u in project["units"]}
    orig_dep_hash_1 = orig_by_id["shot_01_kf"]["lineage"]["dependency_hash_used"]
    orig_inp_hash_1 = orig_by_id["shot_01_kf"]["lineage"]["input_hash_used"]
    orig_dep_hash_2 = orig_by_id["shot_02_kf"]["lineage"]["dependency_hash_used"]
    orig_dep_hash_3 = orig_by_id["shot_03_gen"]["lineage"]["dependency_hash_used"]

    # 修改上游 hero_watch -> shot_01_kf 与 shot_03_gen 直接标脏，shot_02_kf 因 depends_on 级联标脏
    updated = contract.commit_proposal(
        project_dir,
        {
            "scope": "bible",
            "target_id": "subjects.hero_watch",
            "base_project_revision": project["project_revision"],
            "changes": {"dial_color": "deep_blue"},
        },
    )
    by_id = {u["id"]: u for u in updated["units"]}
    assert by_id["shot_01_kf"]["status"] == "stale"
    assert by_id["shot_02_kf"]["status"] == "stale"
    assert by_id["shot_03_gen"]["status"] == "stale"
    assert by_id["shot_03_gen"]["lineage"]["pre_stale_status"] == "generated"

    # 先仅对下游 shot_02_kf 与在途 shot_03_gen 执行 accept_stale（上游 shot_01_kf 仍保持 stale）
    state_machine.apply_review(
        project_dir,
        {
            "review_id": "rev_accept_partial",
            "gate_id": "gate_2_keyframes",
            "base_project_revision": updated["project_revision"],
            "unit_decisions": {
                "shot_02_kf": {"action": "accept_stale", "artifact_revision": 1},
                "shot_03_gen": {"action": "accept_stale", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )
    after_partial = read_json(project_dir / "project.json")
    p_by_id = {u["id"]: u for u in after_partial["units"]}
    assert p_by_id["shot_02_kf"]["status"] == "locked"
    assert p_by_id["shot_02_kf"]["lineage"]["pre_stale_status"] is None
    assert p_by_id["shot_02_kf"]["lineage"]["dependency_hash_used"] == orig_dep_hash_2
    assert p_by_id["shot_02_kf"]["lineage"]["exempted_dependency_hash"] != orig_dep_hash_2
    assert p_by_id["shot_03_gen"]["status"] == "generated"
    assert p_by_id["shot_03_gen"]["lineage"]["pre_stale_status"] is None
    assert p_by_id["shot_03_gen"]["lineage"]["dependency_hash_used"] == orig_dep_hash_3
    assert contract.mark_stale(project_dir) == []

    # 再对上游 shot_01_kf 执行 accept_stale，并验证历史指纹保留、不再标脏
    state_machine.apply_review(
        project_dir,
        {
            "review_id": "rev_accept_upstream",
            "gate_id": "gate_2_keyframes",
            "base_project_revision": after_partial["project_revision"],
            "unit_decisions": {
                "shot_01_kf": {"action": "accept_stale", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )
    final_proj = read_json(project_dir / "project.json")
    final_bible = read_json(project_dir / "assets_bible.json")
    f_by_id = {u["id"]: u for u in final_proj["units"]}
    expected_dep_1 = contract.compute_dependency_hash(
        project_dir, final_proj, final_bible, f_by_id["shot_01_kf"]
    )
    assert f_by_id["shot_01_kf"]["status"] == "locked"
    assert f_by_id["shot_01_kf"]["lineage"]["pre_stale_status"] is None
    assert f_by_id["shot_01_kf"]["lineage"]["exempted_dependency_hash"] == expected_dep_1
    assert f_by_id["shot_01_kf"]["lineage"]["dependency_hash_used"] == orig_dep_hash_1
    assert f_by_id["shot_01_kf"]["lineage"]["input_hash_used"] == orig_inp_hash_1
    assert contract.mark_stale(project_dir) == []


def test_accept_stale_rejects_missing_pre_stale_status_and_order_independence(
    tmp_path: Path,
) -> None:
    """验证 accept_stale 缺少 pre_stale_status 报错，以及同批次上下游豁免与键顺序无关。"""
    import contract
    import state_machine
    from studio_paths import atomic_write_json, read_json

    project_dir, project, _ = _seed_project(
        tmp_path,
        units=[
            _make_unit("shot_01_kf", status="locked", current_revision=1),
            _make_unit(
                "shot_02_kf",
                status="locked",
                current_revision=1,
                dependencies={"global_sections": ["visual_style"], "subjects": [], "references": ["ref_bg"]},
                depends_on=[{"unit_id": "shot_01_kf", "artifact_id": "kf_main"}],
            ),
            _make_unit(
                "shot_broken",
                status="stale",
                current_revision=1,
                lineage={"pre_stale_status": None},
            ),
        ],
        intake_status="completed",
        plan_status="approved",
        kf_status="awaiting_review",
        current_stage_id="keyframe_production",
    )

    # 缺少 pre_stale_status 必须抛 StateTransitionError
    with pytest.raises(state_machine.StateTransitionError):
        state_machine.apply_review(
            project_dir,
            {
                "review_id": "rev_broken_stale",
                "gate_id": "gate_2_keyframes",
                "base_project_revision": project["project_revision"],
                "unit_decisions": {
                    "shot_broken": {"action": "accept_stale", "artifact_revision": 1},
                },
            },
            studio_root=REPO_ROOT,
        )

    # 非 stale 单元执行 accept_stale 必须抛 StateTransitionError
    with pytest.raises(state_machine.StateTransitionError):
        state_machine.apply_review(
            project_dir,
            {
                "review_id": "rev_non_stale",
                "gate_id": "gate_2_keyframes",
                "base_project_revision": project["project_revision"],
                "unit_decisions": {
                    "shot_01_kf": {"action": "accept_stale", "artifact_revision": 1},
                },
            },
            studio_root=REPO_ROOT,
        )

    # 移除坏单元，测试同批次“下游在前、上游在后”accept_stale 后豁免哈希与最终状态一致
    p = read_json(project_dir / "project.json")
    p["units"] = [u for u in p["units"] if u["id"] != "shot_broken"]
    atomic_write_json(project_dir / "project.json", p)

    updated = contract.commit_proposal(
        project_dir,
        {
            "scope": "bible",
            "target_id": "subjects.hero_watch",
            "base_project_revision": p["project_revision"],
            "changes": {"dial_color": "slate_grey"},
        },
    )
    state_machine.apply_review(
        project_dir,
        {
            "review_id": "rev_batch_accept",
            "gate_id": "gate_2_keyframes",
            "base_project_revision": updated["project_revision"],
            "unit_decisions": {
                "shot_02_kf": {"action": "accept_stale", "artifact_revision": 1},
                "shot_01_kf": {"action": "accept_stale", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )
    final_proj = read_json(project_dir / "project.json")
    final_bible = read_json(project_dir / "assets_bible.json")
    by_id = {u["id"]: u for u in final_proj["units"]}
    assert by_id["shot_01_kf"]["status"] == "locked"
    assert by_id["shot_02_kf"]["status"] == "locked"
    assert by_id["shot_02_kf"]["lineage"]["exempted_dependency_hash"] == contract.compute_dependency_hash(
        project_dir, final_proj, final_bible, by_id["shot_02_kf"]
    )
    assert contract.mark_stale(project_dir) == []


def test_t22_reopen_approved_stage_on_post_approval_rework(tmp_path: Path) -> None:
    """验证 T22：锁版全部单元自动批准阶段；批准后单镜返工重开阶段并级联标脏下游。"""
    import state_machine
    from studio_paths import read_json

    project_dir, project, _ = _seed_project(
        tmp_path,
        units=[
            _make_unit("shot_01_kf", status="critic_passed", current_revision=1),
            _make_unit(
                "shot_02_kf",
                status="awaiting_human",
                current_revision=1,
                lineage={"auto_retry_count": 2},
            ),
            _make_unit(
                "shot_03_kf",
                status="needs_human",
                current_revision=1,
                dependencies={"global_sections": ["visual_style"], "subjects": [], "references": ["ref_bg"]},
                depends_on=[{"unit_id": "shot_02_kf", "artifact_id": "kf_main"}],
            ),
        ],
        intake_status="completed",
        plan_status="approved",
        kf_status="awaiting_review",
        current_stage_id="keyframe_production",
    )

    # 锁定全部单元 -> keyframe_production 自动变为 approved，并推进至下一个活跃阶段 video_production
    lock_res = state_machine.apply_review(
        project_dir,
        {
            "review_id": "rev_lock_all",
            "gate_id": "gate_2_keyframes",
            "base_project_revision": project["project_revision"],
            "unit_decisions": {
                "shot_01_kf": {"action": "lock", "artifact_revision": 1},
                "shot_02_kf": {"action": "lock", "artifact_revision": 1},
                "shot_03_kf": {"action": "lock", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )
    after_lock = read_json(project_dir / "project.json")
    kf_stage = next(s for s in after_lock["stages"] if s["id"] == "keyframe_production")
    assert kf_stage["status"] == "approved"
    assert lock_res["current_stage_id"] == "video_production"

    # 对 shot_02_kf 发起返工 -> 阶段重新打开，shot_01_kf 保持 locked，shot_02_kf 变 rework 且重置重试计数，shot_03_kf 变 stale
    rework_res = state_machine.apply_review(
        project_dir,
        {
            "review_id": "rev_rework_02",
            "gate_id": "gate_2_keyframes",
            "base_project_revision": after_lock["project_revision"],
            "unit_decisions": {
                "shot_02_kf": {"action": "rework", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )
    after_rework = read_json(project_dir / "project.json")
    by_id = {u["id"]: u for u in after_rework["units"]}
    kf_stage_after = next(
        s for s in after_rework["stages"] if s["id"] == "keyframe_production"
    )
    assert kf_stage_after["status"] == "awaiting_review"
    assert rework_res["current_stage_id"] == "keyframe_production"
    assert after_rework["current_stage_id"] == "keyframe_production"
    assert by_id["shot_01_kf"]["status"] == "locked"
    assert by_id["shot_02_kf"]["status"] == "rework"
    assert by_id["shot_02_kf"]["lineage"]["auto_retry_count"] == 0
    assert by_id["shot_02_kf"]["lineage"]["last_rework_review_id"] == "rev_rework_02"
    assert by_id["shot_03_kf"]["status"] == "stale"
    assert by_id["shot_03_kf"]["lineage"]["pre_stale_status"] == "locked"


def test_illegal_transition_rejected() -> None:
    """验证非法状态转换一律被 StateTransitionError 拒绝且绝不写入 locked 布尔字段。"""
    import state_machine

    illegal_cases = [
        {"id": "u1", "status": "plan_draft"},
        {"id": "u2", "status": "pending"},
    ]
    for unit in illegal_cases:
        with pytest.raises(state_machine.StateTransitionError):
            state_machine.transition_unit(unit, "locked")
        assert "locked" not in unit

    # stale 状态未经 accept_stale 或目标不等于 pre_stale_status 时禁止恢复为非 rework 状态
    stale_unit = {
        "id": "u_stale",
        "status": "stale",
        "lineage": {"pre_stale_status": "awaiting_human"},
    }
    with pytest.raises(state_machine.StateTransitionError):
        state_machine.transition_unit(stale_unit, "locked", reason="accept_stale")
    with pytest.raises(state_machine.StateTransitionError):
        state_machine.transition_unit(stale_unit, "awaiting_human")
    # 合法恢复路径
    state_machine.transition_unit(stale_unit, "awaiting_human", reason="accept_stale")
    assert stale_unit["status"] == "awaiting_human"
    assert "locked" not in stale_unit

    # 合法进入 stale 时自动记录 pre_stale_status，且 stale -> rework 无需 accept_stale
    locked_unit = {"id": "u_locked", "status": "locked", "lineage": {}}
    state_machine.transition_unit(locked_unit, "stale")
    assert locked_unit["status"] == "stale"
    assert locked_unit["lineage"]["pre_stale_status"] == "locked"
    state_machine.transition_unit(locked_unit, "rework")
    assert locked_unit["status"] == "rework"

    # 未知状态枚举
    with pytest.raises(state_machine.StateTransitionError):
        state_machine.transition_unit({"id": "u_bad", "status": "running"}, "generated")


def test_apply_review_recovers_bible_drift_for_new_review_but_not_replay(
    tmp_path: Path,
) -> None:
    """带外修改 assets_bible.json 时，新审批先恢复并触发冲突；幂等重放不递增版本号。"""
    import state_machine
    from studio_paths import atomic_write_json, read_json

    project_dir, project, bible = _seed_project(
        tmp_path,
        units=[_make_unit("shot_01_kf", status="critic_passed", current_revision=1)],
        intake_status="completed",
        plan_status="approved",
        kf_status="awaiting_review",
        current_stage_id="keyframe_production",
    )
    start_rev = project["project_revision"]
    lock_payload = {
        "review_id": "rev_first",
        "gate_id": "gate_2_keyframes",
        "base_project_revision": start_rev,
        "unit_decisions": {
            "shot_01_kf": {"action": "lock", "artifact_revision": 1},
        },
    }
    res = state_machine.apply_review(project_dir, lock_payload, studio_root=REPO_ROOT)
    rev_after_lock = res["project_revision"]

    # 模拟带外篡改 assets_bible.json
    bible["subjects"]["hero_watch"]["material"] = "ceramic"
    atomic_write_json(project_dir / "assets_bible.json", bible)

    # 幂等重放不得触发恢复、不得递增 project_revision
    replay = state_machine.apply_review(project_dir, lock_payload, studio_root=REPO_ROOT)
    assert replay["idempotent_replay"] is True
    assert replay["project_revision"] == rev_after_lock
    assert read_json(project_dir / "project.json")["project_revision"] == rev_after_lock

    # 新 review_id 应触发恢复（project_revision +1、shot_01_kf 标脏）并因版本过期拒绝
    with pytest.raises(state_machine.ReviewConflictError):
        state_machine.apply_review(
            project_dir,
            {
                "review_id": "rev_after_drift",
                "gate_id": "gate_2_keyframes",
                "base_project_revision": rev_after_lock,
                "unit_decisions": {
                    "shot_01_kf": {"action": "rework", "artifact_revision": 1},
                },
            },
            studio_root=REPO_ROOT,
        )
    recovered_proj = read_json(project_dir / "project.json")
    assert recovered_proj["project_revision"] == rev_after_lock + 1
    assert recovered_proj["units"][0]["status"] == "stale"


def test_gate1_plan_approval_boundaries_and_plan_adjustment_feedback(
    tmp_path: Path,
) -> None:
    """Gate 1 拒绝 lock/accept_stale；plan_draft 收到 rework/revise_plan 保持草稿并记录反馈。"""
    import state_machine
    from studio_paths import read_json

    project_dir, project, _ = _seed_project(
        tmp_path,
        units=[
            _make_unit("shot_01_kf", status="plan_draft", current_revision=0),
            _make_unit("shot_02_kf", status="plan_draft", current_revision=0),
            _make_unit("shot_03_pending", status="pending", current_revision=0),
        ],
        intake_status="completed",
        plan_status="awaiting_review",
        kf_status="pending",
        current_stage_id="plan",
    )
    start_rev = project["project_revision"]

    # Gate 1 禁止 lock / accept_stale
    for forbidden_action in ("lock", "accept_stale"):
        with pytest.raises(state_machine.ReviewConflictError):
            state_machine.apply_review(
                project_dir,
                {
                    "review_id": f"rev_g1_forbid_{forbidden_action}",
                    "gate_id": "gate_1_plan",
                    "base_project_revision": start_rev,
                    "gate_decision": "changes_requested",
                    "unit_decisions": {
                        "shot_01_kf": {"action": forbidden_action, "artifact_revision": 0},
                    },
                },
                studio_root=REPO_ROOT,
            )

    # 非 plan_draft 单元禁止 revise_plan
    with pytest.raises(state_machine.StateTransitionError):
        state_machine.apply_review(
            project_dir,
            {
                "review_id": "rev_g1_revise_non_draft",
                "gate_id": "gate_1_plan",
                "base_project_revision": start_rev,
                "gate_decision": "rework_requested",
                "unit_decisions": {
                    "shot_03_pending": {"action": "revise_plan", "comment_plain": "非法"},
                },
            },
            studio_root=REPO_ROOT,
        )

    # 非 plan_approval 门禁禁止 revise_plan
    with pytest.raises(state_machine.ReviewConflictError):
        state_machine.apply_review(
            project_dir,
            {
                "review_id": "rev_g2_revise_forbidden",
                "gate_id": "gate_2_keyframes",
                "base_project_revision": start_rev,
                "gate_decision": "rework_requested",
                "unit_decisions": {
                    "shot_01_kf": {"action": "revise_plan"},
                },
            },
            studio_root=REPO_ROOT,
        )

    # Gate 1 同时提交 rework 与 revise_plan 反馈：保持 plan_draft、记录反馈且不误批准阶段
    res = state_machine.apply_review(
        project_dir,
        {
            "review_id": "rev_g1_feedback",
            "gate_id": "gate_1_plan",
            "base_project_revision": start_rev,
            "gate_decision": "approved",
            "unit_decisions": {
                "shot_01_kf": {
                    "action": "rework",
                    "comment_plain": "开场镜头改成俯拍特写",
                },
                "shot_02_kf": {
                    "action": "revise_plan",
                    "comment_plain": "补充冷光轮廓描述",
                },
            },
        },
        studio_root=REPO_ROOT,
    )
    assert res["idempotent_replay"] is False
    updated = read_json(project_dir / "project.json")
    by_id = {u["id"]: u for u in updated["units"]}
    assert by_id["shot_01_kf"]["status"] == "plan_draft"
    assert by_id["shot_01_kf"]["lineage"]["last_rework_review_id"] == "rev_g1_feedback"
    assert by_id["shot_01_kf"]["lineage"]["last_rework_comment_plain"] == "开场镜头改成俯拍特写"
    assert by_id["shot_02_kf"]["status"] == "plan_draft"
    assert by_id["shot_02_kf"]["lineage"]["last_rework_review_id"] == "rev_g1_feedback"
    assert by_id["shot_02_kf"]["lineage"]["last_rework_comment_plain"] == "补充冷光轮廓描述"
    plan_stage = next(s for s in updated["stages"] if s["id"] == "plan")
    assert plan_stage["status"] == "awaiting_review"
