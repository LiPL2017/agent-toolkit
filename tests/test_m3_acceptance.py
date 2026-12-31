"""Milestone 3 端到端全流程离线验收测试。

覆盖范围：
1. ``film-commercial`` 全 5 阶段端到端闭环（方案 -> 首帧 + Critic -> 动态镜头 -> 合成交付
   -> ``delivery_accept`` 终审 -> 被动 Web 面板只读视图与下载 URL -> 跨阶段级联标脏与阶段重开）。
2. ``local_ffmpeg`` 真实后期合成适配器通过 ``compile_run`` -> ``execute_run`` -> ``sync_run``
   管线（桩化 ``_which_ffmpeg`` 与 ``_run_subprocess``，验证免付费、命令滤镜链、元数据与交付发布）。
3. ``film-narrative`` 180° 轴线连续性校验与 ``colab_blender`` 3D 预演付费授权、4 产物发布及
   下游显式 ``first_frame`` 依赖指纹追踪。
"""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"

if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from helpers import critic_snapshot
from helpers import make_valid_png as _make_valid_png  # noqa: E402

from adapter_loader import (  # noqa: E402
    AuthorizationError,
    authorize_run,
    compile_run,
    execute_run,
    load_adapter,
    sync_run,
)
from adapters.colab_blender import ColabBlenderAdapter  # noqa: E402
from adapters.local_ffmpeg import LocalFfmpegAdapter  # noqa: E402
from contract import (  # noqa: E402
    commit_proposal,
    compute_dependency_hash,
    compute_file_sha256,
    init_project,
    validate_project,
)
from state_machine import apply_critic_result, apply_review  # noqa: E402
from studio_paths import read_json  # noqa: E402
import web_server  # noqa: E402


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


def _make_base_unit(
    unit_id: str,
    *,
    stage_id: str,
    group_id: str = "scene_01",
    order: int = 1,
    capability: str,
    prompt: str,
    summary_plain: str,
    dependencies: dict[str, list[str]] | None = None,
    depends_on: list[dict[str, str]] | None = None,
    inputs: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    deliverable_id: str | None = None,
    ext: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造无冗余 ``locked`` 布尔字段的标准测试单元字典。"""
    spec_pro: dict[str, Any] = {
        "capability": capability,
        "prompt": prompt,
    }
    if inputs is not None:
        spec_pro["inputs"] = inputs
    if params is not None:
        spec_pro["params"] = params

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
        "depends_on": depends_on or [],
        "spec_pro": spec_pro,
        "artifacts": [],
        "lineage": {},
        "ext": ext or {},
    }
    if deliverable_id is not None:
        unit["deliverable_id"] = deliverable_id
    return unit


def test_m3_film_commercial_full_5_stage_pipeline_and_web_delivery_view(
    tmp_path: Path,
) -> None:
    """端到端跑通 film-commercial 全 5 阶段、被动 Web 交付视图与跨阶段级联标脏重开。"""
    proj_dir = tmp_path / "watch_commercial_m3"
    project, _bible = init_project(
        proj_dir,
        project_name="watch_m3_demo",
        domain_id="film-commercial",
        user_brief_plain="15 秒旗舰机械表商业广告全流程验收",
        studio_root=REPO_ROOT,
        default_adapter="mock_media",
    )

    # 1. 放入最小合法参考图 PNG 并提交完整资产圣经
    watch_ref = proj_dir / "refs" / "watch_front.png"
    logo_ref = proj_dir / "refs" / "brand_logo.png"
    watch_ref.parent.mkdir(parents=True, exist_ok=True)
    watch_ref.write_bytes(_make_valid_png((20, 40, 80)))
    logo_ref.write_bytes(_make_valid_png((220, 200, 120)))

    project = commit_proposal(
        proj_dir,
        {
            "scope": "bible",
            "base_project_revision": project["project_revision"],
            "changes": {
                "global_sections": {
                    "global_style": {
                        "look": "luxury dark studio cinematography",
                        "palette": "obsidian black and brushed gold",
                    }
                },
                "subjects": {
                    "hero_watch": {
                        "name": "Chronos M3 Tourbillon",
                        "material": "brushed titanium",
                        "dial": "matte obsidian",
                    }
                },
                "reference_assets": [
                    {
                        "id": "ref_watch_front",
                        "path": "refs/watch_front.png",
                        "media_type": "image/png",
                        "sha256": compute_file_sha256(watch_ref),
                        "role": "hero_subject",
                        "user_note": "正面表盘产品基准图",
                    },
                    {
                        "id": "ref_brand_logo",
                        "path": "refs/brand_logo.png",
                        "media_type": "image/png",
                        "sha256": compute_file_sha256(logo_ref),
                        "role": "brand_overlay",
                        "user_note": "片尾后期叠加品牌 Logo",
                    },
                ],
            },
        },
    )

    # 2. 提交覆盖全 5 阶段的完整方案提案（含关键帧、动态镜头与成片合成）
    stages_plan = json.loads(json.dumps(project["stages"]))
    for stage in stages_plan:
        if stage["id"] == "intake":
            stage["status"] = "completed"
        elif stage["id"] == "plan":
            stage["status"] = "awaiting_review"

    units = [
        _make_base_unit(
            "shot_01_kf",
            stage_id="keyframe_production",
            order=1,
            capability="image_generation",
            prompt="hero watch on obsidian slate, dramatic rim light, clean negative space, no text",
            summary_plain="镜头 1 首帧：黑曜石台面手表主视觉",
            dependencies={
                "global_sections": ["global_style"],
                "subjects": ["hero_watch"],
                "references": ["ref_watch_front"],
            },
        ),
        _make_base_unit(
            "shot_02_kf",
            stage_id="keyframe_production",
            order=2,
            capability="image_generation",
            prompt="macro side profile of brushed titanium watch crown, soft top light, no logo",
            summary_plain="镜头 2 首帧：钛金属表冠微距特写",
            dependencies={
                "global_sections": ["global_style"],
                "subjects": ["hero_watch"],
                "references": ["ref_watch_front"],
            },
        ),
        _make_base_unit(
            "shot_01_vid",
            stage_id="video_production",
            order=1,
            capability="video_generation",
            prompt="slow smooth dolly-in on hero watch dial, subtle specular light sweep",
            summary_plain="镜头 1 动态：缓慢推进展示表盘光影",
            dependencies={
                "global_sections": ["global_style"],
                "subjects": ["hero_watch"],
                "references": [],
            },
            depends_on=[{"unit_id": "shot_01_kf", "artifact_id": "primary"}],
        ),
        _make_base_unit(
            "shot_02_vid",
            stage_id="video_production",
            order=2,
            capability="video_generation",
            prompt="gentle arc orbit around titanium crown, shallow depth of field",
            summary_plain="镜头 2 动态：表冠微距弧线环绕",
            dependencies={
                "global_sections": ["global_style"],
                "subjects": ["hero_watch"],
                "references": [],
            },
            depends_on=[{"unit_id": "shot_02_kf", "artifact_id": "primary"}],
        ),
        _make_base_unit(
            "final_cut",
            stage_id="post_delivery",
            order=1,
            capability="media_compose",
            prompt="assemble 15s commercial hero cut with end card overlay",
            summary_plain="15 秒商业广告成片终版",
            dependencies={
                "global_sections": ["global_style"],
                "subjects": [],
                "references": ["ref_brand_logo"],
            },
            depends_on=[
                {"unit_id": "shot_01_vid", "artifact_id": "primary"},
                {"unit_id": "shot_02_vid", "artifact_id": "primary"},
            ],
            deliverable_id="hero_ad_15s",
            ext={
                "commercial": {
                    "overlay": {
                        "logo_ref_id": "ref_brand_logo",
                        "headline": "Chronos M3",
                        "in_sec": 12.0,
                        "out_sec": 15.0,
                    }
                }
            },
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
                        "id": "scene_01",
                        "title_plain": "主视觉商业广告场次",
                        "spec_pro": {"lighting": "dark studio key"},
                    }
                ],
                "units": units,
            },
        },
    )
    assert validate_project(proj_dir, studio_root=REPO_ROOT) == []

    # 3. Gate 1 审批方案 -> 全部单元转为 pending，进入 keyframe_production
    g1_res = apply_review(
        proj_dir,
        {
            "review_id": "rev_0001",
            "base_project_revision": project["project_revision"],
            "gate_id": "gate_1_plan",
            "gate_decision": "approved",
            "unit_decisions": {
                u["id"]: {"action": "approve_plan"} for u in units
            },
        },
        studio_root=REPO_ROOT,
    )
    project = read_json(proj_dir / "project.json")
    assert g1_res["current_stage_id"] == "keyframe_production"
    assert project["current_stage_id"] == "keyframe_production"
    assert _get_stage(project, "plan")["status"] == "approved"
    assert all(u["status"] == "pending" for u in project["units"])

    # 4. 运行 keyframe_production -> Critic 通过 -> Gate 2 锁版
    kf_manifest = compile_run(
        proj_dir, stage_id="keyframe_production", studio_root=REPO_ROOT
    )
    execute_run(proj_dir, kf_manifest["run_id"], studio_root=REPO_ROOT)
    kf_sync = sync_run(proj_dir, kf_manifest["run_id"], studio_root=REPO_ROOT)
    assert set(kf_sync["published"]) == {"shot_01_kf", "shot_02_kf"}

    for kf_id in ("shot_01_kf", "shot_02_kf"):
        apply_critic_result(
            proj_dir,
            kf_id,
            {**critic_snapshot(proj_dir, kf_id), "passed": True, "retryable": False, "issues": []},
            critic_enabled=True,
        )

    project = read_json(proj_dir / "project.json")
    g2_res = apply_review(
        proj_dir,
        {
            "review_id": "rev_0002",
            "base_project_revision": project["project_revision"],
            "gate_id": "gate_2_keyframes",
            "gate_decision": "approved",
            "unit_decisions": {
                "shot_01_kf": {"action": "lock", "artifact_revision": 1},
                "shot_02_kf": {"action": "lock", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )
    project = read_json(proj_dir / "project.json")
    assert g2_res["current_stage_id"] == "video_production"
    assert _get_stage(project, "keyframe_production")["status"] == "approved"
    assert project["current_stage_id"] == "video_production"

    # 5. 运行 video_production -> 逐项审核 -> Gate 3 锁版
    vid_manifest = compile_run(
        proj_dir, stage_id="video_production", studio_root=REPO_ROOT
    )
    execute_run(proj_dir, vid_manifest["run_id"], studio_root=REPO_ROOT)
    vid_sync = sync_run(proj_dir, vid_manifest["run_id"], studio_root=REPO_ROOT)
    assert set(vid_sync["published"]) == {"shot_01_vid", "shot_02_vid"}

    project = read_json(proj_dir / "project.json")
    for uid in vid_sync["published"]:
        checks = {rule: {"matched": True, "evidence": "测试镜头 0.5s 通过"}
                  for rule in ("identity", "motion", "temporal_consistency", "continuity")}
        apply_critic_result(proj_dir, uid, {**critic_snapshot(proj_dir, uid),
                                           "passed": True, "checks": checks})
    project = read_json(proj_dir / "project.json")
    g3_res = apply_review(
        proj_dir,
        {
            "review_id": "rev_0003",
            "base_project_revision": project["project_revision"],
            "gate_id": "gate_3_videos",
            "gate_decision": "approved",
            "unit_decisions": {
                "shot_01_vid": {"action": "lock", "artifact_revision": 1},
                "shot_02_vid": {"action": "lock", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )
    project = read_json(proj_dir / "project.json")
    assert g3_res["current_stage_id"] == "post_delivery"
    assert _get_stage(project, "video_production")["status"] == "approved"
    assert project["current_stage_id"] == "post_delivery"

    # 6. 运行 post_delivery -> 验证成片与正式交付物落盘 -> Gate 4 delivery_accept 锁版
    post_manifest = compile_run(
        proj_dir, stage_id="post_delivery", studio_root=REPO_ROOT
    )
    execute_run(proj_dir, post_manifest["run_id"], studio_root=REPO_ROOT)
    post_sync = sync_run(proj_dir, post_manifest["run_id"], studio_root=REPO_ROOT)
    assert post_sync["published"] == ["final_cut"]

    final_out = proj_dir / "outputs" / "final_cut" / "v001" / "primary.mp4"
    deliv_file = proj_dir / "deliverables" / "watch_m3_demo_hero_ad_15s_v001.mp4"
    assert final_out.is_file() and final_out.stat().st_size > 0
    assert deliv_file.is_file()
    assert deliv_file.read_bytes() == final_out.read_bytes()

    project = read_json(proj_dir / "project.json")
    checks = {rule: {"matched": True, "evidence": "测试成片 1s 通过"}
              for rule in ("delivery_format", "audio_sync", "titles", "transitions")}
    apply_critic_result(proj_dir, "final_cut", {**critic_snapshot(proj_dir, "final_cut"),
                                               "passed": True, "checks": checks})
    project = read_json(proj_dir / "project.json")
    assert len(project["deliverables"]) == 1
    assert project["deliverables"][0]["id"] == "hero_ad_15s"
    assert project["deliverables"][0]["revision"] == 1
    assert project["deliverables"][0]["path"] == "deliverables/watch_m3_demo_hero_ad_15s_v001.mp4"

    apply_review(
        proj_dir,
        {
            "review_id": "rev_0004",
            "base_project_revision": project["project_revision"],
            "gate_id": "gate_4_final",
            "gate_decision": "approved",
            "unit_decisions": {
                "final_cut": {"action": "lock", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )
    project = read_json(proj_dir / "project.json")
    assert _get_stage(project, "post_delivery")["status"] == "approved"
    assert all("locked" not in u for u in project["units"])
    assert validate_project(proj_dir, studio_root=REPO_ROOT) == []

    # 7. 零改动验证被动 Web 面板（内部状态构建 + 真实 HTTP /api/state 与 /files/ 下载）
    state_payload = web_server._build_sanitized_state(
        proj_dir, studio_root=REPO_ROOT, extra_domains_dir=None
    )
    vid_unit_state = next(u for u in state_payload["units"] if u["id"] == "shot_01_vid")
    assert vid_unit_state["artifacts"][0]["url"] == "/files/outputs/shot_01_vid/v001/primary.mp4"
    assert vid_unit_state["artifacts"][0]["media_type"] == "video/mp4"
    assert (
        state_payload["deliverables"][0]["url"]
        == "/files/deliverables/watch_m3_demo_hero_ad_15s_v001.mp4"
    )

    handle = web_server.start_background_server(proj_dir, studio_root=REPO_ROOT)
    try:
        st_code, st_ct, st_body = _http_get(handle.port, "/api/state")
        assert st_code == 200 and "application/json" in st_ct
        http_state = json.loads(st_body.decode("utf-8"))
        http_vid = next(u for u in http_state["units"] if u["id"] == "shot_01_vid")
        assert http_vid["artifacts"][0]["url"] == "/files/outputs/shot_01_vid/v001/primary.mp4"
        assert http_vid["artifacts"][0]["media_type"] == "video/mp4"

        v_code, v_ct, v_body = _http_get(handle.port, "/files/outputs/shot_01_vid/v001/primary.mp4")
        assert v_code == 200 and v_ct == "video/mp4" and len(v_body) > 0

        d_url = http_state["deliverables"][0]["url"]
        assert d_url == "/files/deliverables/watch_m3_demo_hero_ad_15s_v001.mp4"
        d_code, d_ct, d_body = _http_get(handle.port, d_url)
        assert d_code == 200 and d_ct == "video/mp4" and d_body == final_out.read_bytes()
    finally:
        handle.stop()

    # 8. 跨阶段级联标脏与阶段重开：返工 shot_01_kf，独立分支保持 locked
    apply_review(
        proj_dir,
        {
            "review_id": "rev_0005",
            "base_project_revision": project["project_revision"],
            "gate_id": "gate_2_keyframes",
            "gate_decision": "rework_requested",
            "unit_decisions": {
                "shot_01_kf": {
                    "action": "rework",
                    "artifact_revision": 1,
                    "comment_plain": "表盘反光偏强，需要压暗左上角高光",
                }
            },
        },
        studio_root=REPO_ROOT,
    )
    reopened = read_json(proj_dir / "project.json")
    assert _get_unit(reopened, "shot_01_kf")["status"] == "rework"
    assert _get_unit(reopened, "shot_01_vid")["status"] == "stale"
    assert _get_unit(reopened, "shot_01_vid")["lineage"]["pre_stale_status"] == "locked"
    assert _get_unit(reopened, "final_cut")["status"] == "stale"
    assert _get_unit(reopened, "final_cut")["lineage"]["pre_stale_status"] == "locked"
    assert _get_unit(reopened, "shot_02_kf")["status"] == "locked"
    assert _get_unit(reopened, "shot_02_vid")["status"] == "locked"
    assert _get_stage(reopened, "keyframe_production")["status"] != "approved"
    assert _get_stage(reopened, "video_production")["status"] != "approved"
    assert _get_stage(reopened, "post_delivery")["status"] != "approved"
    assert reopened["current_stage_id"] == "keyframe_production"


def test_m3_local_ffmpeg_compose_via_stubbed_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 local_ffmpeg 真实适配器在桩化子进程下走通 compile -> execute -> sync 全流程。"""
    proj_dir = tmp_path / "ffmpeg_pipeline_proj"
    project, _bible = init_project(
        proj_dir,
        project_name="ffmpeg_demo",
        domain_id="film-commercial",
        user_brief_plain="本地 FFmpeg 合成验收",
        studio_root=REPO_ROOT,
    )

    # 确认通过受信任注册表正常加载且为零费用免费适配器
    adapter = load_adapter("local_ffmpeg", studio_root=REPO_ROOT)
    assert adapter.adapter_id == "local_ffmpeg"
    assert adapter.is_paid is False

    # 准备模拟输入素材文件
    clip1 = proj_dir / "outputs" / "shot_01_vid" / "v001" / "primary.mp4"
    clip2 = proj_dir / "outputs" / "shot_02_vid" / "v001" / "primary.mp4"
    bgm = proj_dir / "refs" / "bgm.wav"
    lut = proj_dir / "refs" / "luxury.cube"
    logo = proj_dir / "refs" / "logo.png"
    for path, content in (
        (clip1, b"mp4-clip-1"),
        (clip2, b"mp4-clip-2"),
        (bgm, b"wav-bgm-data"),
        (lut, b"TITLE luxury\n"),
        (logo, _make_valid_png((255, 255, 255))),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    compose_unit = _make_base_unit(
        "final_cut",
        stage_id="post_delivery",
        capability="media_compose",
        prompt="compose 2 clips with lut, loudnorm, logo and headline",
        summary_plain="FFmpeg 后期合成终版",
        deliverable_id="master_ad",
        inputs={
            "clips": [
                "outputs/shot_01_vid/v001/primary.mp4",
                "outputs/shot_02_vid/v001/primary.mp4",
            ],
            "audio_track": "refs/bgm.wav",
            "lut_path": "refs/luxury.cube",
        },
        params={
            "target_lufs": -14.0,
            "overlays": [
                {
                    "headline": "Chronos M3",
                    "subline": "Precision Engineered",
                    "logo_path": "refs/logo.png",
                    "position": "bottom_center",
                    "in_sec": 12.0,
                    "out_sec": 15.0,
                }
            ],
        },
    )
    compose_unit["status"] = "pending"

    project = commit_proposal(
        proj_dir,
        {
            "scope": "project",
            "base_project_revision": project["project_revision"],
            "changes": {
                "current_stage_id": "post_delivery",
                "units": [compose_unit],
            },
        },
    )

    captured_commands: list[list[str]] = []
    stub_mp4_bytes = b"\x00\x00\x00\x18ftypmp42stub-composed-output"

    def _fake_which(self: LocalFfmpegAdapter) -> str:
        return "ffmpeg"

    def _fake_run(
        self: LocalFfmpegAdapter,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        del cwd, timeout
        captured_commands.append(list(cmd))
        out_path = Path(cmd[-1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(stub_mp4_bytes)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(LocalFfmpegAdapter, "_which_ffmpeg", _fake_which)
    monkeypatch.setattr(LocalFfmpegAdapter, "_run_subprocess", _fake_run)

    # 无需付费 authorize_run 即可直接编译、执行与同步
    manifest = compile_run(proj_dir, stage_id="post_delivery", studio_root=REPO_ROOT)
    assert manifest["adapter"] == "local_ffmpeg"
    assert manifest["is_paid"] is False
    assert manifest["budget_auth"]["free_exempt"] is True

    exec_res = execute_run(proj_dir, manifest["run_id"], studio_root=REPO_ROOT)
    assert exec_res["status"] == "succeeded"
    assert len(captured_commands) == 1
    cmd_str = " ".join(captured_commands[0])
    assert "concat" in cmd_str
    assert "lut3d" in cmd_str
    assert "loudnorm" in cmd_str
    assert "drawtext" in cmd_str
    assert "overlay" in cmd_str

    sync_res = sync_run(proj_dir, manifest["run_id"], studio_root=REPO_ROOT)
    assert sync_res["published"] == ["final_cut"]

    meta_path = proj_dir / "outputs" / "final_cut" / "v001" / "meta.json"
    out_mp4 = proj_dir / "outputs" / "final_cut" / "v001" / "primary.mp4"
    deliv_mp4 = proj_dir / "deliverables" / "ffmpeg_demo_master_ad_v001.mp4"
    assert meta_path.is_file()
    assert out_mp4.is_file() and out_mp4.read_bytes() == stub_mp4_bytes
    assert deliv_mp4.is_file() and deliv_mp4.read_bytes() == stub_mp4_bytes

    meta = read_json(meta_path)
    assert meta["adapter"] == "local_ffmpeg"
    assert meta["model"] is None
    assert meta["seed"] is None

    updated = read_json(proj_dir / "project.json")
    assert len(updated["deliverables"]) == 1
    assert updated["deliverables"][0]["id"] == "master_ad"
    assert updated["deliverables"][0]["revision"] == 1


def test_m3_film_narrative_continuity_and_colab_blender_previs_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 film-narrative 跨轴校验拦截/放行与 colab_blender 付费预演到下游首帧依赖交接。"""
    proj_dir = tmp_path / "narrative_previs_proj"
    project, _bible = init_project(
        proj_dir,
        project_name="narrative_m3_demo",
        domain_id="film-narrative",
        user_brief_plain="咖啡馆对话跨轴与 3D 灰模预演交接验收",
        studio_root=REPO_ROOT,
        default_adapter="mock_media",
    )

    # 1. 无动机跨轴（同场同阶段 A -> B）应被 validate_project 拦截
    shot_a = _make_base_unit(
        "sc01_s01",
        stage_id="keyframe_production",
        group_id="sc_01",
        order=1,
        capability="image_generation",
        prompt="medium shot of detective seated left side of cafe table",
        summary_plain="场次 1 镜头 1：轴线 A 侧",
        ext={
            "narrative": {
                "screen_axis_side": "A",
                "eyeline_direction": "offscreen_right",
            }
        },
    )
    shot_b = _make_base_unit(
        "sc01_s02",
        stage_id="keyframe_production",
        group_id="sc_01",
        order=2,
        capability="image_generation",
        prompt="reverse shot crossing behind table to B side",
        summary_plain="场次 1 镜头 2：轴线 B 侧",
        ext={
            "narrative": {
                "screen_axis_side": "B",
                "eyeline_direction": "offscreen_left",
                "prev_shot_id": "sc01_s01",
            }
        },
    )

    project = commit_proposal(
        proj_dir,
        {
            "scope": "project",
            "base_project_revision": project["project_revision"],
            "changes": {
                "groups": [
                    {
                        "id": "sc_01",
                        "title_plain": "咖啡馆对话场",
                        "ext": {"narrative": {"axis_defined": True}},
                    }
                ],
                "units": [shot_a, shot_b],
            },
        },
    )
    axis_errors = validate_project(proj_dir, studio_root=REPO_ROOT)
    assert axis_errors, "无动机跨轴 A -> B 必须被拦截"
    assert any("axis_crossing_motivated" in msg for msg in axis_errors)

    # 补充 axis_crossing_motivated: true 后通过校验
    project = commit_proposal(
        proj_dir,
        {
            "scope": "unit",
            "target_id": "sc01_s02",
            "base_project_revision": project["project_revision"],
            "changes": {"ext.narrative.axis_crossing_motivated": True},
        },
    )
    assert validate_project(proj_dir, studio_root=REPO_ROOT) == []

    # 2. 构造 3d_previs 单元（含目录型 assets_dir）并经 colab_blender 付费授权流程发布 4 个预演产物
    (proj_dir / "scene.py").write_text("def build_scene():\n    pass\n", encoding="utf-8")
    assets_dir = proj_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    (assets_dir / "cafe_table.glb").write_bytes(b"glTF\x02\x00\x00\x00dummy")
    (proj_dir / "previs.json").write_text(
        json.dumps({"resolution": "1280x720", "fps": 24, "frames": 72}, indent=2),
        encoding="utf-8",
    )

    previs_unit = _make_base_unit(
        "previs_01",
        stage_id="keyframe_production",
        group_id="sc_01",
        order=3,
        capability="3d_previs",
        prompt="3d blocking previs for cafe tracking shot",
        summary_plain="3D 灰模机位预演",
        inputs={"scene": "scene.py", "assets_dir": "assets", "config": "previs.json"},
        params={"shot": "previs_01", "fps": 24, "frames": 72},
    )
    previs_unit["status"] = "pending"

    vid_unit = _make_base_unit(
        "vid_from_previs",
        stage_id="video_production",
        group_id="sc_01",
        order=1,
        capability="video_generation",
        prompt="final rendered cafe tracking shot guided by previs first frame",
        summary_plain="基于预演首帧的动态镜头",
        depends_on=[{"unit_id": "previs_01", "artifact_id": "first_frame"}],
    )

    new_profiles = json.loads(json.dumps(project["engine_profiles"]))
    new_profiles["3d_previs"] = {
        "adapter": "colab_blender",
        "execution_mode": "subprocess",
        "options": {"gpu": "l4"},
    }
    project = commit_proposal(
        proj_dir,
        {
            "scope": "project",
            "base_project_revision": project["project_revision"],
            "changes": {
                "engine_profiles": new_profiles,
                "units": [*project["units"], previs_unit, vid_unit],
            },
        },
    )

    captured_blender_cmds: list[list[str]] = []

    def _fake_blender_run(
        self: ColabBlenderAdapter,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        del cwd, timeout
        captured_blender_cmds.append(list(cmd))
        out_dir = proj_dir / "outputs" / "previs_01"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "animatic.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42animatic")
        (out_dir / "preview_grid.png").write_bytes(_make_valid_png((100, 100, 100)))
        (out_dir / "first_frame.png").write_bytes(_make_valid_png((20, 180, 90)))
        (out_dir / "last_frame.png").write_bytes(_make_valid_png((180, 60, 40)))
        (out_dir / "render.meta.json").write_text(
            json.dumps({"shot": "previs_01", "gpu": "l4", "samples": 16}, indent=2),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(ColabBlenderAdapter, "_run_subprocess", _fake_blender_run)

    manifest = compile_run(
        proj_dir,
        stage_id="keyframe_production",
        unit_ids=["previs_01"],
        studio_root=REPO_ROOT,
    )
    assert manifest["adapter"] == "colab_blender"
    assert manifest["is_paid"] is True
    assert manifest["budget_auth"] is None

    # 未授权执行付费批次必须被拦截
    with pytest.raises(AuthorizationError):
        execute_run(proj_dir, manifest["run_id"], studio_root=REPO_ROOT)

    auth_rec = authorize_run(
        proj_dir,
        manifest["run_id"],
        max_dispatches=1,
        note="M3 验收授权执行 1 个 3D 预演单元",
    )
    assert auth_rec["max_dispatches"] == 1

    exec_res = execute_run(proj_dir, manifest["run_id"], studio_root=REPO_ROOT)
    assert exec_res["status"] == "succeeded"
    assert len(captured_blender_cmds) == 1
    assert "--assets-dir" in captured_blender_cmds[0]
    assert "--no-fallback" in captured_blender_cmds[0]
    assert "--high-mem" not in captured_blender_cmds[0]

    sync_res = sync_run(proj_dir, manifest["run_id"], studio_root=REPO_ROOT)
    assert sync_res["published"] == ["previs_01"]

    ver_dir = proj_dir / "outputs" / "previs_01" / "v001"
    expected_files = (
        "animatic.mp4",
        "preview_grid.png",
        "first_frame.png",
        "last_frame.png",
    )
    for fname in expected_files:
        fpath = ver_dir / fname
        assert fpath.is_file() and fpath.stat().st_size > 0

    project_after = read_json(proj_dir / "project.json")
    bible_after = read_json(proj_dir / "assets_bible.json")
    previs_after = _get_unit(project_after, "previs_01")
    art_ids = {a["id"] for a in previs_after["artifacts"]}
    assert art_ids == {"animatic", "preview_grid", "first_frame", "last_frame"}

    # 验证下游仅对显式引用的 first_frame 哈希变更敏感
    vid_after = _get_unit(project_after, "vid_from_previs")
    dep_hash_before = compute_dependency_hash(
        proj_dir, project_after, bible_after, vid_after
    )

    project_grid_changed = json.loads(json.dumps(project_after))
    for art in _get_unit(project_grid_changed, "previs_01")["artifacts"]:
        if art["id"] == "preview_grid":
            art["sha256"] = "0" * 64
    dep_hash_grid_changed = compute_dependency_hash(
        proj_dir, project_grid_changed, bible_after, vid_after
    )
    assert dep_hash_grid_changed == dep_hash_before

    project_ff_changed = json.loads(json.dumps(project_after))
    for art in _get_unit(project_ff_changed, "previs_01")["artifacts"]:
        if art["id"] == "first_frame":
            art["sha256"] = "f" * 64
    dep_hash_ff_changed = compute_dependency_hash(
        proj_dir, project_ff_changed, bible_after, vid_after
    )
    assert dep_hash_ff_changed != dep_hash_before


@pytest.mark.parametrize("bad_input_path", ["missing_dir", ".", ""])
def test_m3_validate_unit_inputs_rejects_missing_and_project_root(
    tmp_path: Path, bad_input_path: str
) -> None:
    """_validate_unit_inputs 应拒绝缺失路径、项目根目录 '.' 及空字符串 ''。"""
    from adapter_loader import _validate_unit_inputs
    from studio_paths import StudioError

    proj_dir = tmp_path / "inputs_guard"
    proj_dir.mkdir(parents=True, exist_ok=True)
    unit = _make_base_unit(
        "previs_bad",
        stage_id="keyframe_production",
        capability="3d_previs",
        prompt="invalid input path check",
        summary_plain="输入路径边界校验",
        inputs={"assets_dir": bad_input_path},
    )
    with pytest.raises(StudioError):
        _validate_unit_inputs(proj_dir, unit)
