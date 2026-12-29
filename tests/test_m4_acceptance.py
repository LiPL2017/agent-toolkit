"""Milestone 4 跨领域端到端验收测试。

覆盖范围：
1. ``game-asset-3d`` 异构游戏美术与 3D 资产领域包完整 6 阶段、5 门禁闭环（需求收集 -> 规划
   -> 概念原画 + Critic -> 正交三视图 + Critic -> 3D 网格与 PBR 多产物包 + Critic
   -> 打包终审交付），并零改动验证被动 Web 面板（``/api/state`` 与 ``/files/``）及跨阶段级联标脏。
2. 零底座改动证明：校验 ``git diff --name-only main...HEAD`` 绝不包含任何底座引擎、适配器、
   前端或既有影视领域包文件。
"""

from __future__ import annotations

import http.client
import json
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from adapter_loader import compile_run, execute_run, sync_run  # noqa: E402
from contract import (  # noqa: E402
    commit_proposal,
    compute_file_sha256,
    init_project,
    validate_project,
)
from state_machine import apply_critic_result, apply_review  # noqa: E402
from studio_paths import read_json  # noqa: E402
import web_server  # noqa: E402

# 严禁在 M4 横向扩展分支中改动的底座与既有领域目录前缀
_FORBIDDEN_DIFF_PREFIXES: tuple[str, ...] = (
    "skills/studio-orchestrator/",
    "adapters/",
    "domains/film-commercial/",
    "domains/film-narrative/",
)


def _make_valid_png(rgb: tuple[int, int, int] = (32, 128, 192)) -> bytes:
    """构造最小合法 4x4 RGB PNG 字节流，仅依赖 Python 标准库。"""

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + chunk_type + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    raw = (b"\x00" + bytes(rgb) * 4) * 4
    idat = zlib.compress(raw)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _get_unit(project: dict[str, Any], unit_id: str) -> dict[str, Any]:
    """从项目契约字典中按 ``id`` 查找并返回单元对象。"""
    return next(u for u in project["units"] if u["id"] == unit_id)


def _get_stage(project: dict[str, Any], stage_id: str) -> dict[str, Any]:
    """从项目契约字典中按 ``id`` 查找并返回阶段对象。"""
    return next(s for s in project["stages"] if s["id"] == stage_id)


def _http_get(port: int, path: str) -> tuple[int, str, bytes]:
    """向本地被动 Web 预览服务发送只读 GET 请求并返回 ``(status, content_type, body)``。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest("GET", path, skip_host=True)
        conn.putheader("Host", f"127.0.0.1:{port}")
        conn.endheaders()
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type", ""), resp.read()
    finally:
        conn.close()


def _pack_3d_artifacts() -> list[dict[str, str]]:
    """返回符合 game-asset-3d 校验与画廊首位预览要求的 5 项 3D 多产物契约。"""
    return [
        {
            "id": "preview",
            "role": "preview",
            "filename": "preview.png",
            "media_type": "image/png",
        },
        {
            "id": "primary",
            "role": "primary",
            "filename": "mesh.glb",
            "media_type": "model/gltf-binary",
        },
        {
            "id": "albedo",
            "role": "texture",
            "filename": "albedo.png",
            "media_type": "image/png",
        },
        {
            "id": "normal",
            "role": "texture",
            "filename": "normal.png",
            "media_type": "image/png",
        },
        {
            "id": "roughness",
            "role": "texture",
            "filename": "roughness.png",
            "media_type": "image/png",
        },
    ]


def _bundle_artifacts() -> list[dict[str, str]]:
    """返回交付阶段最终 GLB 打包产物契约。"""
    return [
        {
            "id": "primary",
            "role": "primary",
            "filename": "primary.glb",
            "media_type": "model/gltf-binary",
        }
    ]


def _make_game_unit(
    unit_id: str,
    *,
    stage_id: str,
    group_id: str,
    order: int,
    capability: str,
    prompt: str,
    summary_plain: str,
    dependencies: dict[str, list[str]] | None = None,
    depends_on: list[dict[str, str]] | None = None,
    inputs: dict[str, Any] | None = None,
    expected_artifacts: list[dict[str, str]] | None = None,
    deliverable_id: str | None = None,
    game_asset: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造不含冗余 ``locked`` 字段的标准游戏 3D 资产测试单元。"""
    spec_pro: dict[str, Any] = {
        "capability": capability,
        "prompt": prompt,
    }
    if inputs is not None:
        spec_pro["inputs"] = inputs

    unit: dict[str, Any] = {
        "id": unit_id,
        "stage_id": stage_id,
        "group_id": group_id,
        "order": order,
        "status": "plan_draft",
        "current_revision": 0,
        "summary_plain": summary_plain,
        "dependencies": dependencies
        or {"global_sections": [], "subjects": [], "references": []},
        "depends_on": list(depends_on or []),
        "spec_pro": spec_pro,
        "artifacts": [],
        "lineage": {},
        "ext": {"game_asset": game_asset} if game_asset is not None else {},
    }
    if expected_artifacts is not None:
        unit["expected_artifacts"] = expected_artifacts
    if deliverable_id is not None:
        unit["deliverable_id"] = deliverable_id
    return unit


def _run_stage_with_critic_and_lock(
    proj_dir: Path,
    *,
    stage_id: str,
    gate_id: str,
    review_id: str,
    unit_ids: list[str],
    expected_next_stage: str,
) -> dict[str, Any]:
    """编译、执行、同步指定生产阶段，应用 Critic 通过结果并提交锁版审批。"""
    manifest = compile_run(proj_dir, stage_id=stage_id, studio_root=REPO_ROOT)
    exec_res = execute_run(proj_dir, manifest["run_id"], studio_root=REPO_ROOT)
    assert exec_res["status"] == "succeeded"

    sync_res = sync_run(proj_dir, manifest["run_id"], studio_root=REPO_ROOT)
    assert set(sync_res["published"]) == set(unit_ids)

    for uid in unit_ids:
        apply_critic_result(
            proj_dir,
            uid,
            {"passed": True, "retryable": False, "issues": []},
            critic_enabled=True,
        )

    project = read_json(proj_dir / "project.json")
    rev_res = apply_review(
        proj_dir,
        {
            "review_id": review_id,
            "base_project_revision": project["project_revision"],
            "gate_id": gate_id,
            "gate_decision": "approved",
            "unit_decisions": {
                uid: {"action": "lock", "artifact_revision": 1} for uid in unit_ids
            },
        },
        studio_root=REPO_ROOT,
    )
    updated = read_json(proj_dir / "project.json")
    assert rev_res["current_stage_id"] == expected_next_stage
    assert updated["current_stage_id"] == expected_next_stage
    assert _get_stage(updated, stage_id)["status"] == "approved"
    return updated


def test_m4_game_asset_3d_full_6_stage_pipeline_and_web_preview(
    tmp_path: Path,
) -> None:
    """端到端跑通 game-asset-3d 全 6 阶段 5 门禁、被动 Web 预览与跨阶段级联标脏。"""
    proj_dir = tmp_path / "ironclad_game_m4"
    project_name = "ironclad_m4_demo"
    project, _bible = init_project(
        proj_dir,
        project_name=project_name,
        domain_id="game-asset-3d",
        user_brief_plain="铁卫前哨赛博无人机与补给箱 3D 资产端到端验收",
        studio_root=REPO_ROOT,
        default_adapter="mock_media",
    )

    # 1. 准备真实最小 PNG 参考图并提交资产圣经
    drone_ref = proj_dir / "refs" / "drone_mood.png"
    crate_ref = proj_dir / "refs" / "crate_mood.png"
    drone_ref.parent.mkdir(parents=True, exist_ok=True)
    drone_ref.write_bytes(_make_valid_png((20, 140, 210)))
    crate_ref.write_bytes(_make_valid_png((170, 120, 60)))

    project = commit_proposal(
        proj_dir,
        {
            "scope": "bible",
            "base_project_revision": project["project_revision"],
            "changes": {
                "global_sections": {
                    "art_direction": {
                        "style": "hard-surface tactical sci-fi PBR",
                        "palette": "gunmetal grey, weathered amber, cyan accents",
                    }
                },
                "subjects": {
                    "cyber_drone": {"name": "Scout Drone MK-IV", "faction": "cyber"},
                    "crate_prop": {"name": "Supply Crate A2", "faction": "logistics"},
                },
                "reference_assets": [
                    {
                        "id": "ref_drone_mood",
                        "path": "refs/drone_mood.png",
                        "media_type": "image/png",
                        "sha256": compute_file_sha256(drone_ref),
                        "role": "hero_subject",
                        "user_note": "赛博无人机剪影与配色参考",
                    },
                    {
                        "id": "ref_crate_mood",
                        "path": "refs/crate_mood.png",
                        "media_type": "image/png",
                        "sha256": compute_file_sha256(crate_ref),
                        "role": "style_ref",
                        "user_note": "补给箱硬表面旧化质感参考",
                    },
                ],
            },
        },
    )

    # 2. 构造两条完全独立的资产分支（cyber_drone 与 crate_prop）共 8 个单元
    stages_plan = json.loads(json.dumps(project["stages"]))
    for stage in stages_plan:
        if stage["id"] == "intake":
            stage["status"] = "completed"
        elif stage["id"] == "plan":
            stage["status"] = "awaiting_review"

    drone_spec = {
        "asset_class": "vehicle",
        "target_engine": "ue5",
        "tri_budget": 24000,
        "texture_res": 2048,
        "lod_levels": 3,
        "rig_type": "prop_rig",
        "pbr_maps": ["albedo", "normal", "roughness", "metallic", "ao"],
        "turnaround_views": ["front", "back", "left", "right", "top"],
    }
    crate_spec = {
        "asset_class": "prop",
        "target_engine": "godot",
        "tri_budget": 3200,
        "texture_res": 1024,
        "lod_levels": 1,
        "rig_type": "static",
        "pbr_maps": ["albedo", "normal", "roughness"],
        "turnaround_views": ["front", "back", "left", "right"],
    }

    units = [
        # 分支 A：cyber_drone
        _make_game_unit(
            "drone_concept",
            stage_id="concept_art",
            group_id="faction_cyber",
            order=1,
            capability="image_generation",
            prompt="hard-surface cyber scout drone concept art, clean silhouette, neutral backdrop",
            summary_plain="赛博无人机概念原画",
            dependencies={
                "global_sections": ["art_direction"],
                "subjects": ["cyber_drone"],
                "references": ["ref_drone_mood"],
            },
            game_asset={"asset_class": "vehicle", "target_engine": "ue5"},
        ),
        _make_game_unit(
            "drone_turnaround",
            stage_id="turnaround_sheet",
            group_id="faction_cyber",
            order=1,
            capability="single_image_edit",
            prompt="orthographic turnaround sheet of cyber scout drone, flat unlit lighting",
            summary_plain="赛博无人机正交三视图",
            inputs={"image": "outputs/drone_concept/v001/primary.png"},
            depends_on=[{"unit_id": "drone_concept", "artifact_id": "primary"}],
            game_asset={
                "asset_class": "vehicle",
                "turnaround_views": ["front", "back", "left", "right", "top"],
            },
        ),
        _make_game_unit(
            "drone_3d",
            stage_id="asset_3d_pack",
            group_id="faction_cyber",
            order=1,
            capability="3d_asset_pack",
            prompt="generate PBR 3D mesh and texture pack for cyber scout drone",
            summary_plain="赛博无人机 3D 网格与 PBR 贴图包",
            depends_on=[{"unit_id": "drone_turnaround", "artifact_id": "primary"}],
            expected_artifacts=_pack_3d_artifacts(),
            game_asset=drone_spec,
        ),
        _make_game_unit(
            "drone_bundle",
            stage_id="delivery",
            group_id="faction_cyber",
            order=1,
            capability="asset_bundle",
            prompt="package cyber scout drone into final GLB deliverable",
            summary_plain="赛博无人机终版 GLB 交付包",
            depends_on=[{"unit_id": "drone_3d", "artifact_id": "primary"}],
            expected_artifacts=_bundle_artifacts(),
            deliverable_id="cyber_drone_pack",
            game_asset={"asset_class": "vehicle", "target_engine": "ue5"},
        ),
        # 分支 B：crate_prop（不依赖分支 A）
        _make_game_unit(
            "crate_concept",
            stage_id="concept_art",
            group_id="faction_supply",
            order=2,
            capability="image_generation",
            prompt="industrial sci-fi supply crate prop concept art, weathered steel, neutral backdrop",
            summary_plain="补给箱概念原画",
            dependencies={
                "global_sections": ["art_direction"],
                "subjects": ["crate_prop"],
                "references": ["ref_crate_mood"],
            },
            game_asset={"asset_class": "prop", "target_engine": "godot"},
        ),
        _make_game_unit(
            "crate_turnaround",
            stage_id="turnaround_sheet",
            group_id="faction_supply",
            order=2,
            capability="single_image_edit",
            prompt="orthographic turnaround sheet of industrial supply crate, flat unlit lighting",
            summary_plain="补给箱正交三视图",
            inputs={"image": "outputs/crate_concept/v001/primary.png"},
            depends_on=[{"unit_id": "crate_concept", "artifact_id": "primary"}],
            game_asset={
                "asset_class": "prop",
                "turnaround_views": ["front", "back", "left", "right"],
            },
        ),
        _make_game_unit(
            "crate_3d",
            stage_id="asset_3d_pack",
            group_id="faction_supply",
            order=2,
            capability="3d_asset_pack",
            prompt="generate PBR 3D mesh and texture pack for industrial supply crate",
            summary_plain="补给箱 3D 网格与 PBR 贴图包",
            depends_on=[{"unit_id": "crate_turnaround", "artifact_id": "primary"}],
            expected_artifacts=_pack_3d_artifacts(),
            game_asset=crate_spec,
        ),
        _make_game_unit(
            "crate_bundle",
            stage_id="delivery",
            group_id="faction_supply",
            order=2,
            capability="asset_bundle",
            prompt="package industrial supply crate into final GLB deliverable",
            summary_plain="补给箱终版 GLB 交付包",
            depends_on=[{"unit_id": "crate_3d", "artifact_id": "primary"}],
            expected_artifacts=_bundle_artifacts(),
            deliverable_id="crate_prop_pack",
            game_asset={"asset_class": "prop", "target_engine": "godot"},
        ),
    ]

    project = commit_proposal(
        proj_dir,
        {
            "scope": "project",
            "base_project_revision": project["project_revision"],
            "changes": {
                "current_stage_id": "plan",
                "stages": stages_plan,
                "groups": [
                    {
                        "id": "faction_cyber",
                        "order": 1,
                        "title_plain": "铁卫先锋阵营",
                        "spec_pro": {"faction": "cyber"},
                    },
                    {
                        "id": "faction_supply",
                        "order": 2,
                        "title_plain": "前哨补给关卡",
                        "spec_pro": {"faction": "logistics"},
                    },
                ],
                "units": units,
            },
        },
    )
    assert validate_project(proj_dir, studio_root=REPO_ROOT) == []

    # 3. Gate 1 方案审批 -> 进入 concept_art
    g1_res = apply_review(
        proj_dir,
        {
            "review_id": "rev_0001",
            "base_project_revision": project["project_revision"],
            "gate_id": "gate_1_plan",
            "gate_decision": "approved",
            "unit_decisions": {u["id"]: {"action": "approve_plan"} for u in units},
        },
        studio_root=REPO_ROOT,
    )
    project = read_json(proj_dir / "project.json")
    assert g1_res["current_stage_id"] == "concept_art"
    assert project["current_stage_id"] == "concept_art"
    assert _get_stage(project, "plan")["status"] == "approved"
    assert all(u["status"] == "pending" for u in project["units"])

    # 4. 依次跑通 concept_art / turnaround_sheet / asset_3d_pack 三个生产阶段及对应门禁
    _run_stage_with_critic_and_lock(
        proj_dir,
        stage_id="concept_art",
        gate_id="gate_2_concepts",
        review_id="rev_0002",
        unit_ids=["drone_concept", "crate_concept"],
        expected_next_stage="turnaround_sheet",
    )
    _run_stage_with_critic_and_lock(
        proj_dir,
        stage_id="turnaround_sheet",
        gate_id="gate_3_turnarounds",
        review_id="rev_0003",
        unit_ids=["drone_turnaround", "crate_turnaround"],
        expected_next_stage="asset_3d_pack",
    )
    _run_stage_with_critic_and_lock(
        proj_dir,
        stage_id="asset_3d_pack",
        gate_id="gate_4_3d_assets",
        review_id="rev_0004",
        unit_ids=["drone_3d", "crate_3d"],
        expected_next_stage="delivery",
    )

    # 断言 outputs/drone_3d/v001/ 下 5 个预期产物全部落盘且非空
    expected_3d_filenames = (
        "mesh.glb",
        "preview.png",
        "albedo.png",
        "normal.png",
        "roughness.png",
    )
    drone_3d_dir = proj_dir / "outputs" / "drone_3d" / "v001"
    for filename in expected_3d_filenames:
        art_file = drone_3d_dir / filename
        assert art_file.is_file() and art_file.stat().st_size > 0, (
            f"缺少预期 3D 产物文件或文件为空: {art_file}"
        )

    # 5. 运行 delivery 阶段 -> 断言 2 个 GLB 正式交付物落盘并登记 -> Gate 5 终审锁版
    deliv_manifest = compile_run(proj_dir, stage_id="delivery", studio_root=REPO_ROOT)
    deliv_exec = execute_run(proj_dir, deliv_manifest["run_id"], studio_root=REPO_ROOT)
    assert deliv_exec["status"] == "succeeded"
    deliv_sync = sync_run(proj_dir, deliv_manifest["run_id"], studio_root=REPO_ROOT)
    assert set(deliv_sync["published"]) == {"drone_bundle", "crate_bundle"}

    drone_deliv = proj_dir / "deliverables" / f"{project_name}_cyber_drone_pack_v001.glb"
    crate_deliv = proj_dir / "deliverables" / f"{project_name}_crate_prop_pack_v001.glb"
    assert drone_deliv.is_file() and drone_deliv.stat().st_size > 0
    assert crate_deliv.is_file() and crate_deliv.stat().st_size > 0
    assert (
        drone_deliv.read_bytes()
        == (proj_dir / "outputs" / "drone_bundle" / "v001" / "primary.glb").read_bytes()
    )
    assert (
        crate_deliv.read_bytes()
        == (proj_dir / "outputs" / "crate_bundle" / "v001" / "primary.glb").read_bytes()
    )

    project = read_json(proj_dir / "project.json")
    assert len(project["deliverables"]) == 2
    assert {d["id"] for d in project["deliverables"]} == {
        "cyber_drone_pack",
        "crate_prop_pack",
    }

    apply_review(
        proj_dir,
        {
            "review_id": "rev_0005",
            "base_project_revision": project["project_revision"],
            "gate_id": "gate_5_final",
            "gate_decision": "approved",
            "unit_decisions": {
                "drone_bundle": {"action": "lock", "artifact_revision": 1},
                "crate_bundle": {"action": "lock", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )
    project = read_json(proj_dir / "project.json")
    assert len(project["stages"]) == 6
    assert all(
        stage["status"] in ("completed", "approved") for stage in project["stages"]
    )
    assert all("locked" not in unit for unit in project["units"])
    assert validate_project(proj_dir, studio_root=REPO_ROOT) == []

    # 6. 零改动验证被动 Web 面板（真实临时本地 HTTP 服务）
    handle = web_server.start_background_server(proj_dir, studio_root=REPO_ROOT)
    try:
        st_code, st_ct, st_body = _http_get(handle.port, "/api/state")
        assert st_code == 200 and "application/json" in st_ct
        http_state = json.loads(st_body.decode("utf-8"))

        assert http_state["domain"]["unit_label"] == "资产"
        assert http_state["domain"]["group_label"] == "阵营/关卡"

        http_drone_3d = next(u for u in http_state["units"] if u["id"] == "drone_3d")
        assert http_drone_3d["artifacts"][0]["role"] == "preview"
        assert http_drone_3d["artifacts"][0]["media_type"] == "image/png"
        drone_arts_by_id = {a["id"]: a for a in http_drone_3d["artifacts"]}
        assert drone_arts_by_id["preview"]["media_type"] == "image/png"
        assert (
            drone_arts_by_id["preview"]["url"]
            == "/files/outputs/drone_3d/v001/preview.png"
        )
        assert drone_arts_by_id["primary"]["media_type"] == "model/gltf-binary"
        assert (
            drone_arts_by_id["primary"]["url"]
            == "/files/outputs/drone_3d/v001/mesh.glb"
        )

        http_deliverables = http_state["deliverables"]
        assert len(http_deliverables) == 2
        expected_deliv_urls = {
            f"/files/deliverables/{project_name}_cyber_drone_pack_v001.glb",
            f"/files/deliverables/{project_name}_crate_prop_pack_v001.glb",
        }
        assert {d["url"] for d in http_deliverables} == expected_deliv_urls

        # 验证真实静态产物下载
        p_code, p_ct, p_body = _http_get(
            handle.port, "/files/outputs/drone_3d/v001/preview.png"
        )
        assert p_code == 200 and "image/png" in p_ct and len(p_body) > 0

        m_code, _m_ct, m_body = _http_get(
            handle.port, "/files/outputs/drone_3d/v001/mesh.glb"
        )
        assert m_code == 200 and len(m_body) > 0

        for deliv_entry in http_deliverables:
            d_code, _d_ct, d_body = _http_get(handle.port, deliv_entry["url"])
            assert d_code == 200 and len(d_body) > 0
    finally:
        handle.stop()

    # 7. 跨阶段级联标脏验证：对 Gate 2 已锁版 drone_concept 提交 rework
    apply_review(
        proj_dir,
        {
            "review_id": "rev_0006",
            "base_project_revision": project["project_revision"],
            "gate_id": "gate_2_concepts",
            "gate_decision": "rework_requested",
            "unit_decisions": {
                "drone_concept": {
                    "action": "rework",
                    "artifact_revision": 1,
                    "comment_plain": "机翼剪影辨识度不足，需增强轮廓张力",
                }
            },
        },
        studio_root=REPO_ROOT,
    )
    reopened = read_json(proj_dir / "project.json")

    assert _get_unit(reopened, "drone_concept")["status"] == "rework"
    for downstream_id in ("drone_turnaround", "drone_3d", "drone_bundle"):
        downstream_unit = _get_unit(reopened, downstream_id)
        assert downstream_unit["status"] == "stale", (
            f"下游单元 {downstream_id} 未按预期级联标脏"
        )
        assert downstream_unit["lineage"]["pre_stale_status"] == "locked"

    for independent_id in (
        "crate_concept",
        "crate_turnaround",
        "crate_3d",
        "crate_bundle",
    ):
        assert _get_unit(reopened, independent_id)["status"] == "locked", (
            f"独立分支单元 {independent_id} 不应受分支 A 返工影响"
        )

    for stage_id in ("concept_art", "turnaround_sheet", "asset_3d_pack", "delivery"):
        assert _get_stage(reopened, stage_id)["status"] != "approved", (
            f"阶段 {stage_id} 应撤销 approved 状态"
        )
    assert reopened["current_stage_id"] == "concept_art"


def test_m4_zero_core_and_frontend_modifications() -> None:
    """硬性证明 M4 横向扩展零改动底座引擎、适配器、前端与既有影视领域包。"""
    proc = subprocess.run(
        ["git", "diff", "--name-only", "main...HEAD"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    changed_files = [
        line.strip().replace("\\", "/")
        for line in proc.stdout.splitlines()
        if line.strip()
    ]
    violations = [
        path
        for path in changed_files
        if path.startswith(_FORBIDDEN_DIFF_PREFIXES)
    ]
    assert not violations, (
        f"检测到禁止改动的底座/前端/既有领域文件: {violations}"
    )
