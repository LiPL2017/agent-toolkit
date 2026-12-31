"""Milestone 1 端到端离线验收测试与通用总控 Skill 校验。

验收矩阵追踪（对应设计文档 §9.2 T01–T24）：
- M1 离线全链路闭环（本文件）：`init` -> Web 上传 -> 原子 `handoff_intake` -> `commit` 圣经与双镜规划
  -> Gate 1 `approve_plan` -> `compile`/`run`/`sync` -> Critic 通过 -> Gate 2 锁版镜 1 并返工镜 2
  -> 单镜返工 `compile`/`run`/`sync`（仅镜 2）-> 锁版镜 2 -> Gate 2 自动批准
  -> 上游主体变更触发 `stale` 与阶段自动重开 -> `accept_stale` 恢复 `locked` 并重新批准
  -> `validate_project` 返回空错误列表。
- 单项用例覆盖索引：
  - T01/T02/T08/T17/T18/T22：`tests/test_state_machine.py`
  - T03/T07/T09/T10/T11/T19/T20/T21/T24：`tests/test_run_lifecycle.py`
  - T04/T05/T06/T23：`tests/test_contract.py`
  - T13/T14：`tests/test_web_server.py`
  - T15：`tests/test_studio_cli.py`
  - T12/T16：Milestone 2 真实多后端与领域校验阶段验收。
"""

from __future__ import annotations

import base64
import http.client
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"
SKILL_MD_PATH = REPO_ROOT / "skills" / "studio-orchestrator" / "SKILL.md"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from adapter_loader import compile_run, execute_run, sync_run  # noqa: E402
from contract import (  # noqa: E402
    commit_proposal,
    handoff_intake,
    init_project,
    mark_stale,
    validate_project,
)
from helpers import critic_snapshot
from state_machine import apply_critic_result, apply_review  # noqa: E402
from studio_paths import read_json  # noqa: E402
import web_server  # noqa: E402


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, bytes]:
    """向本地被动 Web 预览服务发送受控 HTTP 请求并返回 ``(status, body)``。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        req_headers: dict[str, str] = {"Host": f"127.0.0.1:{port}"}
        if headers:
            req_headers.update(headers)
        conn.putrequest(method, path, skip_host=True)
        for key, value in req_headers.items():
            conn.putheader(key, value)
        if body is not None and "Content-Length" not in req_headers:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        if body is not None:
            conn.send(body)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _auth_json_headers(port: int, token: str) -> dict[str, str]:
    """构造通过 Host/Origin/X-Studio-Token 安全校验的 JSON 写请求头。"""
    return {
        "Content-Type": "application/json",
        "Origin": f"http://127.0.0.1:{port}",
        "X-Studio-Token": token,
    }


def _web_submit_review(
    port: int,
    token: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """模拟用户在被动 Web 面板提交审批并返回响应 JSON。"""
    status, raw = _http_request(
        port,
        "POST",
        "/api/review",
        headers=_auth_json_headers(port, token),
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    )
    assert status == 200, f"Web 审批提交失败 (status={status}): {raw.decode('utf-8', 'replace')}"
    return json.loads(raw.decode("utf-8"))


def _get_unit(project: dict[str, Any], unit_id: str) -> dict[str, Any]:
    """从项目契约中按 ID 检索单元字典。"""
    return next(u for u in project["units"] if u["id"] == unit_id)


def _get_stage(project: dict[str, Any], stage_id: str) -> dict[str, Any]:
    """从项目契约中按 ID 检索阶段字典。"""
    return next(s for s in project["stages"] if s["id"] == stage_id)


def test_m1_full_offline_film_commercial_closed_loop(tmp_path: Path) -> None:
    """Milestone 1 全链路离线闭环验收（film-commercial 领域 + 被动 Web 面板 + mock_media）。"""
    proj_dir = tmp_path / "watch_commercial_m1"

    # 1. init 初始化项目骨架与双契约
    project, bible = init_project(
        proj_dir,
        project_name="watch_commercial_m1",
        domain_id="film-commercial",
        user_brief_plain="给钛金属智能手表制作 15 秒商业广告首帧方案",
        studio_root=REPO_ROOT,
        default_adapter="mock_media",
    )
    assert project["domain_id"] == "film-commercial"
    assert project["project_revision"] == 1
    assert bible["audit_hash"].startswith("sha256:")

    handle = web_server.start_background_server(proj_dir, studio_root=REPO_ROOT)
    try:
        # 2. 通过本地被动 Web 面板上传产品参考图，写入 refs/ 与 work/intake.json
        png_bytes = b"\x89PNG\r\n\x1a\nm1-acceptance-hero-watch"
        upload_status, upload_raw = _http_request(
            handle.port,
            "POST",
            "/api/upload",
            headers=_auth_json_headers(handle.port, handle.token),
            body=json.dumps(
                {
                    "filename": "hero_watch_front.png",
                    "media_type": "image/png",
                    "role": "hero_subject",
                    "user_note": "钛金属表壳正面实拍",
                    "content_base64": base64.b64encode(png_bytes).decode("ascii"),
                },
                ensure_ascii=False,
            ).encode("utf-8"),
        )
        assert upload_status == 200
        uploaded = json.loads(upload_raw.decode("utf-8"))
        asset_id = uploaded["id"]
        asset_rel_path = uploaded["path"]
        assert (proj_dir / asset_rel_path).read_bytes() == png_bytes
        assert (proj_dir / "work" / "intake.json").is_file()

        # 确认 Web 状态接口不泄露实例令牌，并能反映待处理素材
        state_status, state_raw = _http_request(handle.port, "GET", "/api/state")
        assert state_status == 200
        assert handle.token.encode("utf-8") not in state_raw
        state_data = json.loads(state_raw.decode("utf-8"))
        assert len(state_data["pending_intake_items"]) == 1
        assert state_data["pending_intake_items"][0]["id"] == asset_id

        # 3. 原子移交待处理 Intake 到快照目录，清空当前队列
        snapshot_path = handoff_intake(proj_dir)
        assert snapshot_path is not None and snapshot_path.is_file()
        assert snapshot_path.parent == proj_dir / "work" / "intake_snapshots"
        assert not (proj_dir / "work" / "intake.json").exists()
        snapshot_data = read_json(snapshot_path)
        assert len(snapshot_data["items"]) == 1
        assert snapshot_data["items"][0]["id"] == asset_id

        # 4. commit 提交资产圣经与双镜规划（同时覆盖 image_generation 与 single_image_edit）
        project = commit_proposal(
            proj_dir,
            {
                "scope": "bible",
                "target_id": "root",
                "base_project_revision": 1,
                "changes": {
                    "global_sections": {
                        "style": "cinematic dark studio lighting, crisp metallic reflections"
                    },
                    "reference_assets": [
                        {
                            "id": asset_id,
                            "path": asset_rel_path,
                            "media_type": "image/png",
                            "role": "hero_subject",
                        }
                    ],
                    "subjects": {
                        "hero_watch": {
                            "name": "钛金属智能手表",
                            "material": "brushed titanium",
                            "color": "silver",
                        }
                    },
                },
            },
        )
        assert project["project_revision"] == 2

        stages_plan = json.loads(json.dumps(project["stages"]))
        for st in stages_plan:
            if st["id"] == "intake":
                st["status"] = "completed"
            elif st["id"] == "plan":
                st["status"] = "awaiting_review"

        project = commit_proposal(
            proj_dir,
            {
                "scope": "project",
                "base_project_revision": 2,
                "changes": {
                    "current_stage_id": "plan",
                    "stages": stages_plan,
                    "groups": [
                        {
                            "id": "scene_01",
                            "title_plain": "开场主视觉",
                            "spec_pro": {"lighting": "soft top key"},
                        }
                    ],
                    "units": [
                        {
                            "id": "shot_01",
                            "stage_id": "keyframe_production",
                            "group_id": "scene_01",
                            "status": "plan_draft",
                            "current_revision": 0,
                            "summary_plain": "手表表盘微距开场",
                            "dependencies": {
                                "global_sections": ["style"],
                                "subjects": ["hero_watch"],
                                "references": [asset_id],
                            },
                            "spec_pro": {
                                "capability": "image_generation",
                                "prompt": "macro hero watch face on obsidian plinth",
                                "params": {"seed": 101},
                            },
                            "depends_on": [],
                            "artifacts": [],
                            "lineage": {},
                        },
                        {
                            "id": "shot_02",
                            "stage_id": "keyframe_production",
                            "group_id": "scene_01",
                            "status": "plan_draft",
                            "current_revision": 0,
                            "summary_plain": "基于实拍参考图的侧面光影定版",
                            "dependencies": {
                                "global_sections": ["style"],
                                "subjects": ["hero_watch"],
                                "references": [asset_id],
                            },
                            "spec_pro": {
                                "capability": "single_image_edit",
                                "prompt": "preserve watch silhouette with soft rim light",
                                "inputs": {"image": asset_rel_path},
                                "params": {"seed": 202},
                            },
                            "depends_on": [],
                            "artifacts": [],
                            "lineage": {},
                        },
                    ],
                },
            },
        )
        assert project["project_revision"] == 3

        # 5. Gate 1 方案审批（经 Web 提交 -> 读取归档 -> apply_review 推进至 pending）
        g1_web = _web_submit_review(
            handle.port,
            handle.token,
            {
                "gate_id": "gate_1_plan",
                "base_project_revision": 3,
                "gate_decision": "approved",
                "global_comment_plain": "两镜方案清晰，开始生成首帧",
                "unit_decisions": {
                    "shot_01": {"action": "approve_plan"},
                    "shot_02": {"action": "approve_plan"},
                },
            },
        )
        assert g1_web["review_id"] == "rev_0001"
        assert "请读取审批记录 rev_0001" in g1_web["copy_instruction"]

        g1_record = read_json(proj_dir / "reviews" / "rev_0001.json")
        g1_applied = apply_review(proj_dir, g1_record, studio_root=REPO_ROOT)
        assert g1_applied["idempotent_replay"] is False
        assert g1_applied["current_stage_id"] == "keyframe_production"

        # 验证相同 review_id 幂等重放不重复升版（T01）
        g1_replay = apply_review(proj_dir, g1_record, studio_root=REPO_ROOT)
        assert g1_replay["idempotent_replay"] is True
        assert g1_replay["project_revision"] == g1_applied["project_revision"]

        project = read_json(proj_dir / "project.json")
        assert _get_unit(project, "shot_01")["status"] == "pending"
        assert _get_unit(project, "shot_02")["status"] == "pending"

        # 6. 首轮批次编译 -> dry-run -> 执行 -> 幂等同步
        m1 = compile_run(
            proj_dir,
            stage_id="keyframe_production",
            studio_root=REPO_ROOT,
        )
        assert m1["run_id"] == "run_0001"
        assert [i["unit_id"] for i in m1["items"]] == ["shot_01", "shot_02"]
        assert m1["budget_auth"]["free_exempt"] is True

        dry_res = execute_run(proj_dir, "run_0001", dry_run=True, studio_root=REPO_ROOT)
        assert dry_res["status"] == "dry_run"
        assert not (proj_dir / "outputs" / "shot_01" / "v001").exists()

        exec1 = execute_run(proj_dir, "run_0001", studio_root=REPO_ROOT)
        assert exec1["status"] == "succeeded"

        sync1 = sync_run(proj_dir, "run_0001", studio_root=REPO_ROOT)
        assert sync1["published"] == ["shot_01", "shot_02"]
        for uid in ("shot_01", "shot_02"):
            png_path = proj_dir / "outputs" / uid / "v001" / "primary.png"
            meta_path = proj_dir / "outputs" / uid / "v001" / "meta.json"
            assert png_path.is_file() and png_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
            assert meta_path.is_file()

        # 重复 sync 保持幂等（T10）
        sync1_again = sync_run(proj_dir, "run_0001", studio_root=REPO_ROOT)
        assert sync1_again["published"] == []
        assert sync1_again["already_synced"] == ["shot_01", "shot_02"]

        # 7. 两镜均通过 Critic 质检
        c1 = apply_critic_result(
            proj_dir,
            "shot_01",
            {**critic_snapshot(proj_dir, "shot_01"), "passed": True, "score": 0.96, "summary": "表盘清晰无伪影"},
        )
        c2 = apply_critic_result(
            proj_dir,
            "shot_02",
            {**critic_snapshot(proj_dir, "shot_02"), "passed": True, "score": 0.92, "summary": "主体一致但高光偏硬"},
        )
        assert c1["status"] == "critic_passed"
        assert c2["status"] == "critic_passed"

        # 8. Gate 2 第一轮：锁版镜 1，打回重做镜 2
        project = read_json(proj_dir / "project.json")
        g2_r1_web = _web_submit_review(
            handle.port,
            handle.token,
            {
                "gate_id": "gate_2_keyframes",
                "base_project_revision": project["project_revision"],
                "gate_decision": "rework_requested",
                "global_comment_plain": "第 1 镜通过，第 2 镜柔和侧光后重出",
                "unit_decisions": {
                    "shot_01": {"action": "lock", "artifact_revision": 1},
                    "shot_02": {
                        "action": "rework",
                        "artifact_revision": 1,
                        "tags": ["lighting"],
                        "comment_plain": "高光过硬，请柔化边缘光",
                    },
                },
            },
        )
        assert g2_r1_web["review_id"] == "rev_0002"
        apply_review(
            proj_dir,
            read_json(proj_dir / "reviews" / "rev_0002.json"),
            studio_root=REPO_ROOT,
        )

        project = read_json(proj_dir / "project.json")
        assert _get_unit(project, "shot_01")["status"] == "locked"
        assert _get_unit(project, "shot_02")["status"] == "rework"
        assert _get_stage(project, "keyframe_production")["status"] != "approved"

        # 9. 单镜精准返工批次：compile 仅包含 shot_02
        m2 = compile_run(
            proj_dir,
            stage_id="keyframe_production",
            studio_root=REPO_ROOT,
        )
        assert m2["run_id"] == "run_0002"
        assert [i["unit_id"] for i in m2["items"]] == ["shot_02"]

        exec2 = execute_run(proj_dir, "run_0002", studio_root=REPO_ROOT)
        assert exec2["status"] == "succeeded"
        sync2 = sync_run(proj_dir, "run_0002", studio_root=REPO_ROOT)
        assert sync2["published"] == ["shot_02"]
        assert (proj_dir / "outputs" / "shot_02" / "v002" / "primary.png").is_file()

        project = read_json(proj_dir / "project.json")
        assert _get_unit(project, "shot_01")["status"] == "locked"
        assert _get_unit(project, "shot_01")["current_revision"] == 1
        assert _get_unit(project, "shot_02")["status"] == "generated"
        assert _get_unit(project, "shot_02")["current_revision"] == 2

        # 镜 2 再次通过 Critic 并在 Gate 2 第二轮锁版，阶段自动 approved
        apply_critic_result(
            proj_dir,
            "shot_02",
            {**critic_snapshot(proj_dir, "shot_02"), "passed": True, "score": 0.97, "summary": "柔光过渡自然"},
        )
        project = read_json(proj_dir / "project.json")
        g2_r2_web = _web_submit_review(
            handle.port,
            handle.token,
            {
                "gate_id": "gate_2_keyframes",
                "base_project_revision": project["project_revision"],
                "gate_decision": "approved",
                "global_comment_plain": "两镜全部锁定通过",
                "unit_decisions": {
                    "shot_02": {"action": "lock", "artifact_revision": 2},
                },
            },
        )
        assert g2_r2_web["review_id"] == "rev_0003"
        apply_review(
            proj_dir,
            read_json(proj_dir / "reviews" / "rev_0003.json"),
            studio_root=REPO_ROOT,
        )

        project = read_json(proj_dir / "project.json")
        assert _get_unit(project, "shot_01")["status"] == "locked"
        assert _get_unit(project, "shot_02")["status"] == "locked"
        assert _get_stage(project, "keyframe_production")["status"] == "approved"

        # 10. 上游主体变更触发双镜 stale 并自动重开已批准阶段
        hist_dep_s1 = _get_unit(project, "shot_01")["lineage"]["dependency_hash_used"]
        hist_dep_s2 = _get_unit(project, "shot_02")["lineage"]["dependency_hash_used"]
        project = commit_proposal(
            proj_dir,
            {
                "scope": "bible",
                "target_id": "subjects.hero_watch",
                "base_project_revision": project["project_revision"],
                "changes": {"color": "matte black"},
            },
        )
        for uid in ("shot_01", "shot_02"):
            unit = _get_unit(project, uid)
            assert unit["status"] == "stale"
            assert unit["lineage"]["pre_stale_status"] == "locked"
        kf_stage = _get_stage(project, "keyframe_production")
        assert kf_stage["status"] == "awaiting_review"
        assert "approved_review_id" not in kf_stage
        assert project["current_stage_id"] == "keyframe_production"

        # 11. 显式 accept_stale 恢复 locked、豁免当前依赖指纹且不篡改历史谱系，并重新批准阶段
        g2_r3_web = _web_submit_review(
            handle.port,
            handle.token,
            {
                "gate_id": "gate_2_keyframes",
                "base_project_revision": project["project_revision"],
                "gate_decision": "approved",
                "global_comment_plain": "当前旧版配色仍符合预期，保留两镜旧版",
                "unit_decisions": {
                    "shot_01": {"action": "accept_stale", "artifact_revision": 1},
                    "shot_02": {"action": "accept_stale", "artifact_revision": 2},
                },
            },
        )
        assert g2_r3_web["review_id"] == "rev_0004"
        apply_review(
            proj_dir,
            read_json(proj_dir / "reviews" / "rev_0004.json"),
            studio_root=REPO_ROOT,
        )

        project = read_json(proj_dir / "project.json")
        s1_final = _get_unit(project, "shot_01")
        s2_final = _get_unit(project, "shot_02")
        assert s1_final["status"] == "locked"
        assert s2_final["status"] == "locked"
        assert s1_final["lineage"]["pre_stale_status"] is None
        assert s2_final["lineage"]["pre_stale_status"] is None
        assert s1_final["lineage"]["dependency_hash_used"] == hist_dep_s1
        assert s2_final["lineage"]["dependency_hash_used"] == hist_dep_s2
        assert s1_final["lineage"]["exempted_dependency_hash"] != hist_dep_s1
        assert s2_final["lineage"]["exempted_dependency_hash"] != hist_dep_s2
        assert _get_stage(project, "keyframe_production")["status"] == "approved"
        assert all("locked" not in u for u in project["units"])

        # 豁免后再次执行 mark_stale 不应重复标脏（T17）
        assert mark_stale(proj_dir) == []
    finally:
        handle.stop()

    assert not (proj_dir / "work" / "server.json").exists()

    # 12. 最终契约与安全边界完整校验必须零错误
    assert validate_project(proj_dir, studio_root=REPO_ROOT) == []


def test_m1_studio_orchestrator_skill_exists_and_has_valid_frontmatter() -> None:
    """校验通用总控 Skill 文档存在、YAML Frontmatter 合法且覆盖关键操作协议。"""
    assert SKILL_MD_PATH.is_file(), f"缺少总控 Skill 文件: {SKILL_MD_PATH}"
    text = SKILL_MD_PATH.read_text(encoding="utf-8")

    match = re.match(r"\A---\r?\n(.*?)\r?\n---\r?\n", text, flags=re.DOTALL)
    assert match is not None, "SKILL.md 缺少合法的 YAML Frontmatter"
    frontmatter = match.group(1)

    assert re.search(r"^name:\s*studio-orchestrator\s*$", frontmatter, flags=re.MULTILINE)
    desc_match = re.search(r"^description:\s*(.+)$", frontmatter, flags=re.MULTILINE)
    assert desc_match is not None and desc_match.group(1).strip()

    required_tokens = (
        "studio_cli.py",
        "handoff-intake",
        "authorize",
        "apply-review",
        "serve",
        "compile",
        "register-output",
        "cancel-run",
        "critic",
        "mark-stale",
        "validate",
        "accept_stale",
        "max_auto_retries",
        "unknown",
        "请读取审批记录",
    )
    missing = [token for token in required_tokens if token not in text]
    assert not missing, f"SKILL.md 缺少以下关键操作说明或命令: {missing!r}"
