"""SSOT 单元状态机、Critic 自动重试、阶段重开与幂等审批引擎。

本模块仅依赖 Python 3.11+ 标准库，依托 ``studio_paths`` 与 ``contract`` 模块，
以 ``unit.status`` 作为唯一状态真源（绝不写入冗余 ``locked`` 布尔字段）。
"""

from __future__ import annotations

if __package__:
    from . import quality_checks
else:
    import quality_checks

import copy
from pathlib import Path
from typing import Any

try:
    from .contract import (
        STALE_ELIGIBLE_STATUSES,
        VALID_UNIT_STATUSES,
        active_stages,
        compute_dependency_hash,
        load_contracts_with_recovery,
        load_domain,
        reopen_stages_for_units,
    )
    from .studio_paths import (
        ProjectLock,
        StudioError,
        atomic_write_json,
        read_json,
        validate_identifier,
    )
except ImportError:
    from contract import (
        STALE_ELIGIBLE_STATUSES,
        VALID_UNIT_STATUSES,
        active_stages,
        compute_dependency_hash,
        load_contracts_with_recovery,
        load_domain,
        reopen_stages_for_units,
    )
    from studio_paths import (
        ProjectLock,
        StudioError,
        atomic_write_json,
        read_json,
        validate_identifier,
    )

DEFAULT_MAX_AUTO_RETRIES = 2

# 严格遵循设计规范 §7.1 的 SSOT 合法状态转移表
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "plan_draft": frozenset({"pending"}),
    "pending": frozenset({"generated"}),
    "rework": frozenset({"generated"}),
    "critic_retry": frozenset({"generated", "stale"}),
    "generated": frozenset(
        {"awaiting_human", "critic_passed", "critic_retry", "needs_human", "stale"}
    ),
    "awaiting_human": frozenset({"locked", "rework", "stale"}),
    "critic_passed": frozenset({"locked", "rework", "stale"}),
    "needs_human": frozenset({"locked", "rework", "stale"}),
    "locked": frozenset({"rework", "stale"}),
    "stale": frozenset(
        {
            "rework",
            "generated",
            "awaiting_human",
            "critic_passed",
            "needs_human",
            "locked",
            "critic_retry",
        }
    ),
}

# 处于 stale / rework 时会触发下游 depends_on 标脏与已批准阶段重开的脏状态集合
_DIRTY_UNIT_STATUSES: frozenset[str] = frozenset({"rework", "stale"})

# 视为已完成、可推进 current_stage_id 的阶段状态集合
_DONE_STAGE_STATUSES: frozenset[str] = frozenset({"completed", "approved"})


class StateTransitionError(StudioError):
    """非法的单元状态转移、前置状态不满足或缺失必要状态上下文异常。"""


class ReviewConflictError(StudioError):
    """审批版本冲突、产物版本不匹配、非法门禁或非法审批动作异常。"""


def transition_unit(unit: dict[str, Any], target_status: str, *, reason: str = "") -> None:
    """严格按 SSOT 状态转移表推进 ``unit['status']``，非法转移一律抛出 ``StateTransitionError``。

    约束：
    - 绝不写入冗余 ``locked`` 布尔字段。
    - 进入 ``stale`` 时（来自非 ``stale`` 状态）自动记录 ``lineage.pre_stale_status``。
    - 从 ``stale`` 恢复为非 ``rework`` 状态时，仅允许通过 ``reason == "accept_stale"``
      且目标等于 ``lineage.pre_stale_status``。
    """
    if not isinstance(unit, dict):
        raise StateTransitionError(f"单元必须是字典对象，实际为 {type(unit).__name__}")

    unit_id = unit.get("id", "<unknown>")
    current = unit.get("status")
    if current not in VALID_UNIT_STATUSES:
        raise StateTransitionError(f"单元 {unit_id!r} 的当前状态非法: {current!r}")
    if target_status not in VALID_UNIT_STATUSES:
        raise StateTransitionError(f"单元 {unit_id!r} 的目标状态非法: {target_status!r}")

    allowed = ALLOWED_TRANSITIONS.get(current, frozenset())
    if target_status not in allowed:
        raise StateTransitionError(
            f"单元 {unit_id!r} 禁止状态转移: {current!r} -> {target_status!r}"
        )

    if current == "stale" and target_status != "rework":
        pre_stale = (unit.get("lineage") or {}).get("pre_stale_status")
        if reason != "accept_stale" or pre_stale != target_status:
            raise StateTransitionError(
                f"单元 {unit_id!r} 处于 stale 状态，仅允许转为 rework 或通过 "
                f"accept_stale 恢复 pre_stale_status={pre_stale!r}，拒绝转为 {target_status!r}"
            )

    if target_status == "stale":
        lineage = unit.setdefault("lineage", {})
        lineage["pre_stale_status"] = current

    unit["status"] = target_status


def _resolve_max_auto_retries(project: dict[str, Any], stage_id: Any) -> int:
    """从项目对应阶段的 critic 配置读取最大自动重试次数，缺省时回退为 2。"""
    for stage in project.get("stages") or []:
        if not isinstance(stage, dict) or stage.get("id") != stage_id:
            continue
        critic_cfg = stage.get("critic")
        if isinstance(critic_cfg, dict) and "max_auto_retries" in critic_cfg:
            raw_max = critic_cfg["max_auto_retries"]
            if type(raw_max) is int and raw_max >= 0:
                return raw_max
        break
    return DEFAULT_MAX_AUTO_RETRIES


def apply_critic_result(
    project_dir: Path,
    unit_id: str,
    critic_report: dict[str, Any],
    *,
    critic_enabled: bool = True,
) -> dict[str, Any]:
    """加锁记录 Critic 质检报告并推进 ``generated`` 单元状态。"""
    if not isinstance(critic_report, dict):
        raise StateTransitionError("critic_report 必须是字典对象")

    proj_dir = Path(project_dir)
    project_path = proj_dir / "project.json"

    with ProjectLock(proj_dir):
        project = read_json(project_path)
        unit = next(
            (
                u
                for u in (project.get("units") or [])
                if isinstance(u, dict) and u.get("id") == unit_id
            ),
            None,
        )
        if unit is None:
            raise StateTransitionError(f"未找到目标单元: {unit_id!r}")
        if unit.get("status") != "generated":
            raise StateTransitionError(
                f"单元 {unit_id!r} 仅可在 generated 状态应用 Critic 结果，"
                f"当前状态为 {unit.get('status')!r}"
            )

        # 在同一把项目锁内核对送审时的快照，包括转人工的请求。
        revision = critic_report.get("artifact_revision")
        run_id = critic_report.get("run_id")
        if (critic_report.get("unit_id") != unit_id
                or type(revision) is not int or revision < 1
                or type(unit.get("current_revision")) is not int
                or revision != unit["current_revision"]
                or not isinstance(run_id, str) or not run_id.strip()
                or run_id != (unit.get("lineage") or {}).get("last_run_id")):
            raise StateTransitionError("质检报告的 unit_id、run_id 或 artifact_revision 与当前产物不符，请重新审核")

        if critic_enabled:
            config = next((stage.get("critic") for stage in project.get("stages", [])
                           if stage["id"] == unit.get("stage_id")), None)
            try:
                quality_checks.validate_report(
                    unit, critic_report, config or {},
                    lambda: read_json(proj_dir / "assets_bible.json"),
                )
            except ValueError as exc:
                raise StateTransitionError(str(exc)) from exc

        lineage = unit.setdefault("lineage", {})
        lineage["critic_report"] = copy.deepcopy(critic_report)

        max_auto_retries = _resolve_max_auto_retries(project, unit.get("stage_id"))
        auto_retry_count = int(lineage.get("auto_retry_count", 0))

        if not critic_enabled:
            transition_unit(unit, "awaiting_human", reason="critic_disabled")
        elif critic_report.get("passed") is True:
            transition_unit(unit, "critic_passed", reason="critic_passed")
        elif (
            critic_report.get("retryable") is True
            and auto_retry_count < max_auto_retries
        ):
            lineage["auto_retry_count"] = auto_retry_count + 1
            transition_unit(unit, "critic_retry", reason="critic_retry")
        else:
            transition_unit(unit, "needs_human", reason="critic_needs_human")

        project["project_revision"] = int(project.get("project_revision", 0)) + 1
        atomic_write_json(project_path, project)
        return unit


def reconcile_stages(
    project: dict[str, Any],
    domain: dict[str, Any],
    *,
    project_dir: Path | None = None,
    bible: dict[str, Any] | None = None,
) -> None:
    """对账单元脏状态传播、已批准阶段重开、锁版阶段自动批准与 ``current_stage_id``。

    当调用方同时提供 ``project_dir`` 与 ``bible`` 时，下游级联标脏会检查
    ``exempted_dependency_hash``，确保已被用户 ``accept_stale`` 豁免的当前依赖不会被重复标脏。
    """
    units = [u for u in (project.get("units") or []) if isinstance(u, dict)]
    units_by_id = {u["id"]: u for u in units if "id" in u}

    # 第一步：沿 depends_on 不动点传播 stale，覆盖跨阶段级联影响
    changed = True
    while changed:
        changed = False
        for unit in units:
            if unit.get("status") not in STALE_ELIGIBLE_STATUSES:
                continue
            upstream_dirty = any(
                isinstance(dep, dict)
                and (up := units_by_id.get(dep.get("unit_id"))) is not None
                and up.get("status") in _DIRTY_UNIT_STATUSES
                for dep in (unit.get("depends_on") or [])
            )
            if not upstream_dirty:
                continue
            if project_dir is not None and bible is not None:
                cur_dep = compute_dependency_hash(project_dir, project, bible, unit)
                if cur_dep == (unit.get("lineage") or {}).get("exempted_dependency_hash"):
                    continue
            transition_unit(unit, "stale", reason="upstream_dirty")
            changed = True

    # 第二步：任何处于 rework / stale 的单元（含刚级联标脏者）均触发所属已批准阶段重开
    dirty_unit_ids = {
        u["id"] for u in units if "id" in u and u.get("status") in _DIRTY_UNIT_STATUSES
    }
    reopen_stages_for_units(project, dirty_unit_ids)

    # 第三步：对活跃的 artifact_lock / delivery_accept 阶段，若至少含 1 个单元且全部为 locked（无 stale），自动批准
    active_defs = active_stages(domain)
    active_by_id = {s["id"]: s for s in active_defs}
    for stage in project.get("stages") or []:
        if not isinstance(stage, dict):
            continue
        stage_id = stage.get("id")
        stage_def = active_by_id.get(stage_id)
        if stage_def is None:
            continue
        gate = stage_def.get("gate")
        if not isinstance(gate, dict) or gate.get("gate_kind") not in (
            "artifact_lock",
            "delivery_accept",
        ):
            continue
        stage_units = [u for u in units if u.get("stage_id") == stage_id]
        if stage_units and all(u.get("status") == "locked" for u in stage_units):
            stage["status"] = "approved"

    # 第四步：将 current_stage_id 指向最早未完成的活跃阶段；全部完成时保持最后一个活跃阶段
    stages_by_id = {
        s["id"]: s
        for s in (project.get("stages") or [])
        if isinstance(s, dict) and "id" in s
    }
    ordered_active = [
        stages_by_id[stage_def["id"]]
        for stage_def in active_defs
        if stage_def["id"] in stages_by_id
    ]
    if ordered_active:
        next_stage = next(
            (s for s in ordered_active if s.get("status") not in _DONE_STAGE_STATUSES),
            ordered_active[-1],
        )
        project["current_stage_id"] = next_stage["id"]


def _assert_artifact_revision_match(
    unit_id: str,
    unit: dict[str, Any],
    decision: dict[str, Any],
    action: str,
) -> None:
    """严格校验审批决策携带的整数 ``artifact_revision`` 与单元当前发布版本一致。"""
    expected = unit.get("current_revision")
    actual = decision.get("artifact_revision")
    if type(expected) is not int or type(actual) is not int or actual != expected:
        raise ReviewConflictError(
            f"单元 {unit_id!r} 的 {action} 产物版本不匹配: "
            f"期望 artifact_revision={expected!r}，实际 {actual!r}"
        )


def _idempotent_replay_response(review_id: str, project: dict[str, Any]) -> dict[str, Any]:
    """构造幂等重放返回值。"""
    return {
        "review_id": review_id,
        "idempotent_replay": True,
        "project_revision": project["project_revision"],
    }


def apply_review(
    project_dir: Path,
    review_payload: dict[str, Any],
    *,
    studio_root: Path | None = None,
    extra_domains_dir: Path | None = None,
) -> dict[str, Any]:
    """按“先幂等查重、后版本绑定”的严格顺序应用人类审批并归档不可变审批快照。"""
    if not isinstance(review_payload, dict):
        raise ReviewConflictError("review_payload 必须是字典对象")

    review_id = validate_identifier(review_payload.get("review_id"), label="review_id")
    proj_dir = Path(project_dir)
    project_path = proj_dir / "project.json"
    bible_path = proj_dir / "assets_bible.json"

    # 第一重检查：幂等优先于一切版本检查与带外恢复（T01），命中直接返回且不改动磁盘
    with ProjectLock(proj_dir):
        project_snapshot = read_json(project_path)
        if review_id in (project_snapshot.get("applied_review_ids") or []):
            return _idempotent_replay_response(review_id, project_snapshot)

    # 非幂等重放时先确保双契约同步，避免基于未标脏的旧快照通过审批
    load_contracts_with_recovery(proj_dir)

    with ProjectLock(proj_dir):
        project = read_json(project_path)
        bible = read_json(bible_path)

        # 锁内二次查重，杜绝并发窗口内相同 review_id 被重复应用
        applied_ids = project.setdefault("applied_review_ids", [])
        if review_id in applied_ids:
            return _idempotent_replay_response(review_id, project)

        base_rev = review_payload.get("base_project_revision")
        cur_rev = project.get("project_revision")
        if type(base_rev) is not int or base_rev != cur_rev:
            raise ReviewConflictError(
                f"审批版本冲突: base_project_revision={base_rev!r}，"
                f"当前 project_revision={cur_rev!r}，请刷新后重新审阅"
            )

        domain = load_domain(
            project["domain_id"],
            studio_root=studio_root,
            extra_domains_dir=extra_domains_dir,
        )
        gate_id = review_payload.get("gate_id")
        matched_stage_def = next(
            (
                stage_def
                for stage_def in active_stages(domain)
                if isinstance(stage_def.get("gate"), dict)
                and stage_def["gate"].get("id") == gate_id
            ),
            None,
        )
        if matched_stage_def is None:
            raise ReviewConflictError(f"未在当前活跃阶段中找到 Gate: {gate_id!r}")
        gate_kind = matched_stage_def["gate"].get("gate_kind")

        raw_decisions = review_payload.get("unit_decisions")
        if raw_decisions is None:
            unit_decisions: dict[str, Any] = {}
        elif isinstance(raw_decisions, dict):
            unit_decisions = raw_decisions
        else:
            raise ReviewConflictError("review_payload.unit_decisions 必须是字典对象")

        units_by_id = {
            u["id"]: u
            for u in (project.get("units") or [])
            if isinstance(u, dict) and "id" in u
        }

        # 第一遍：先执行全部校验与状态转换，收集待写入豁免哈希的单元，避免字典键顺序影响依赖快照
        accept_stale_units: list[dict[str, Any]] = []
        plan_rework_requested = False
        for unit_id, decision in unit_decisions.items():
            unit = units_by_id.get(unit_id)
            if unit is None:
                raise ReviewConflictError(f"审批引用了不存在的单元: {unit_id!r}")
            if not isinstance(decision, dict):
                raise ReviewConflictError(f"单元 {unit_id!r} 的审批决策必须是字典对象")

            action = decision.get("action")
            lineage = unit.setdefault("lineage", {})

            if action == "approve_plan":
                if gate_kind != "plan_approval":
                    raise ReviewConflictError(
                        f"approve_plan 仅允许在 plan_approval 门禁执行，当前 gate_kind={gate_kind!r}"
                    )
                transition_unit(unit, "pending", reason="approve_plan")

            elif action == "lock":
                if gate_kind == "plan_approval":
                    raise ReviewConflictError(
                        f"lock 不允许在 plan_approval 门禁执行，当前 gate_kind={gate_kind!r}"
                    )
                _assert_artifact_revision_match(unit_id, unit, decision, "lock")
                transition_unit(unit, "locked", reason="lock")

            elif action in ("rework", "revise_plan"):
                if action == "revise_plan" and gate_kind != "plan_approval":
                    raise ReviewConflictError(
                        f"revise_plan 仅允许在 plan_approval 门禁执行，当前 gate_kind={gate_kind!r}"
                    )
                if gate_kind == "plan_approval" and unit.get("status") == "plan_draft":
                    # Gate 1 规划调整保持 plan_draft 状态，记录反馈供编排器修订后再提审
                    lineage["last_rework_review_id"] = review_id
                    comment = decision.get("comment_plain")
                    if isinstance(comment, str):
                        lineage["last_rework_comment_plain"] = comment
                    plan_rework_requested = True
                elif action == "revise_plan":
                    raise StateTransitionError(
                        f"单元 {unit_id!r} 当前状态为 {unit.get('status')!r}，仅 plan_draft 可执行 revise_plan"
                    )
                else:
                    cur_unit_rev = unit.get("current_revision", 0)
                    if type(cur_unit_rev) is int and cur_unit_rev > 0:
                        _assert_artifact_revision_match(unit_id, unit, decision, "rework")
                    transition_unit(unit, "rework", reason="rework")
                    lineage["auto_retry_count"] = 0
                    lineage["last_rework_review_id"] = review_id

            elif action == "accept_stale":
                if gate_kind == "plan_approval":
                    raise ReviewConflictError(
                        f"accept_stale 不允许在 plan_approval 门禁执行，当前 gate_kind={gate_kind!r}"
                    )
                if unit.get("status") != "stale":
                    raise StateTransitionError(
                        f"单元 {unit_id!r} 当前状态为 {unit.get('status')!r}，仅 stale 状态可执行 accept_stale"
                    )
                _assert_artifact_revision_match(unit_id, unit, decision, "accept_stale")
                pre_stale_status = lineage.get("pre_stale_status")
                if not pre_stale_status:
                    raise StateTransitionError(
                        f"单元 {unit_id!r} 缺少 pre_stale_status，无法执行 accept_stale"
                    )
                transition_unit(unit, pre_stale_status, reason="accept_stale")
                lineage["pre_stale_status"] = None
                accept_stale_units.append(unit)

            else:
                raise ReviewConflictError(f"不支持的审批动作: {action!r}")

        # 第二遍：按本轮全部状态转换完成后的图状态记录豁免哈希，同时保留历史真实指纹
        for unit in accept_stale_units:
            unit.setdefault("lineage", {})["exempted_dependency_hash"] = (
                compute_dependency_hash(proj_dir, project, bible, unit)
            )

        if (
            gate_kind == "plan_approval"
            and review_payload.get("gate_decision") == "approved"
            and not plan_rework_requested
        ):
            target_stage_id = matched_stage_def["id"]
            for stage in project.get("stages") or []:
                if isinstance(stage, dict) and stage.get("id") == target_stage_id:
                    stage["status"] = "approved"
                    stage["approved_review_id"] = review_id
                    break

        reconcile_stages(project, domain, project_dir=proj_dir, bible=bible)

        # 先落盘不可变归档与当前快照，再更新 project.json 中的 applied_review_ids 与版本号
        archive_path = proj_dir / "reviews" / f"{review_id}.json"
        if not archive_path.exists():
            atomic_write_json(archive_path, review_payload)
        atomic_write_json(proj_dir / "review.json", review_payload)

        applied_ids.append(review_id)
        project["project_revision"] = cur_rev + 1
        atomic_write_json(project_path, project)

        return {
            "review_id": review_id,
            "idempotent_replay": False,
            "project_revision": project["project_revision"],
            "current_stage_id": project["current_stage_id"],
        }
