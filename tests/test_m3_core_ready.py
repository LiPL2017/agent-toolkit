"""M3 Task 2 单元测试：Core M3 就绪加固、全流程阶段激活、交付物发布与 validator 收紧。"""

from __future__ import annotations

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


def _make_unit(
    unit_id: str,
    *,
    stage_id: str,
    status: str = "plan_draft",
    capability: str = "image_generation",
    prompt: str = "clean product hero shot on dark slate, no text",
    summary_plain: str | None = None,
    deliverable_id: str | None = None,
    overlay: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造无冗余 locked 布尔字段的测试单元。"""
    unit: dict[str, Any] = {
        "id": unit_id,
        "stage_id": stage_id,
        "group_id": "scene_01",
        "status": status,
        "current_revision": 0,
        "summary_plain": summary_plain if summary_plain is not None else f"{unit_id} 测试单元",
        "deps": {"global_sections": [], "subjects": [], "references": []},
        "spec_pro": {"capability": capability, "prompt": prompt},
        "depends_on": [],
        "artifacts": [],
        "lineage": {},
    }
    if deliverable_id is not None:
        unit["deliverable_id"] = deliverable_id
    if overlay is not None:
        unit["ext"] = {"commercial": {"overlay": overlay}}
    return unit


def test_init_project_strips_stale_execution_mode_when_switching_adapter(
    tmp_path: Path,
) -> None:
    """切换为不同适配器时应剥离旧的 execution_mode 与 api_key_env，同适配器则保留。"""
    import contract

    project, _ = contract.init_project(
        tmp_path / "switch_to_colab",
        project_name="switch_colab",
        domain_id="film-commercial",
        user_brief_plain="跨后端初始化测试",
        studio_root=REPO_ROOT,
        default_adapter="colab_media",
    )
    profiles = project["engine_profiles"]

    # image_generation / single_image_edit 原为 direct_model + http_api，切换至 colab_media 后剥离
    for cap in ("image_generation", "single_image_edit"):
        assert profiles[cap]["adapter"] == "colab_media"
        assert "execution_mode" not in profiles[cap]
        assert "api_key_env" not in profiles[cap]

    # video_generation 原为 colab_media + subprocess，保持不变
    assert profiles["video_generation"]["adapter"] == "colab_media"
    assert profiles["video_generation"]["execution_mode"] == "subprocess"

    # media_compose 原为 local_ffmpeg + subprocess，切换至 colab_media 后剥离
    assert profiles["media_compose"]["adapter"] == "colab_media"
    assert "execution_mode" not in profiles["media_compose"]


def test_delivery_accept_gate_auto_approves_and_reopens_on_rework(
    tmp_path: Path,
) -> None:
    """delivery_accept 门禁在全部单元锁版时自动批准阶段，返工时撤销批准。"""
    import contract
    from state_machine import apply_review
    from studio_paths import atomic_write_json, read_json

    proj_dir = tmp_path / "delivery_gate"
    project, bible = contract.init_project(
        proj_dir,
        project_name="delivery_gate_demo",
        domain_id="film-commercial",
        studio_root=REPO_ROOT,
        default_adapter="mock_media",
    )
    unit = _make_unit(
        "final_cut",
        stage_id="post_delivery",
        status="awaiting_human",
        capability="media_compose",
    )
    unit["current_revision"] = 1
    project["units"] = [unit]
    project["current_stage_id"] = "post_delivery"
    for stage in project["stages"]:
        stage["status"] = "approved" if stage["id"] != "post_delivery" else "in_progress"
    atomic_write_json(proj_dir / "project.json", project)
    atomic_write_json(proj_dir / "assets_bible.json", bible)

    # 锁定交付单元 -> post_delivery 阶段自动 approved
    apply_review(
        proj_dir,
        {
            "review_id": "rev_lock_final",
            "base_project_revision": project["project_revision"],
            "gate_id": "gate_4_final",
            "gate_decision": "approved",
            "unit_decisions": {
                "final_cut": {"action": "lock", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )
    after_lock = read_json(proj_dir / "project.json")
    stages_after_lock = {s["id"]: s for s in after_lock["stages"]}
    assert stages_after_lock["post_delivery"]["status"] == "approved"
    assert after_lock["units"][0]["status"] == "locked"

    # 对已锁定交付单元发起返工 -> post_delivery 阶段自动重开
    apply_review(
        proj_dir,
        {
            "review_id": "rev_rework_final",
            "base_project_revision": after_lock["project_revision"],
            "gate_id": "gate_4_final",
            "gate_decision": "rework",
            "unit_decisions": {
                "final_cut": {
                    "action": "rework",
                    "artifact_revision": 1,
                    "comment_plain": "片尾字幕停留时间再延长 0.5 秒",
                },
            },
        },
        studio_root=REPO_ROOT,
    )
    after_rework = read_json(proj_dir / "project.json")
    stages_after_rework = {s["id"]: s for s in after_rework["stages"]}
    assert stages_after_rework["post_delivery"]["status"] != "approved"
    assert after_rework["units"][0]["status"] == "rework"


def test_trusted_adapter_registry_and_default_expected_artifacts() -> None:
    """受信任注册表应登记 local_ffmpeg 与 colab_blender，并支持新增能力的默认产物映射。"""
    import adapter_loader

    registry = adapter_loader.TRUSTED_ADAPTER_REGISTRY
    assert registry["local_ffmpeg"] == "adapters.local_ffmpeg:LocalFfmpegAdapter"
    assert registry["colab_blender"] == "adapters.colab_blender:ColabBlenderAdapter"

    assert adapter_loader._default_expected_artifacts("text_generation") == [
        {
            "id": "primary",
            "role": "primary",
            "filename": "primary.md",
            "media_type": "text/markdown",
        }
    ]
    assert adapter_loader._default_expected_artifacts("video_generation") == [
        {
            "id": "primary",
            "role": "primary",
            "filename": "primary.mp4",
            "media_type": "video/mp4",
        }
    ]
    assert adapter_loader._default_expected_artifacts("media_compose") == [
        {
            "id": "primary",
            "role": "primary",
            "filename": "primary.mp4",
            "media_type": "video/mp4",
        }
    ]
    assert adapter_loader._default_expected_artifacts("audio_generation") == [
        {
            "id": "primary",
            "role": "primary",
            "filename": "primary.wav",
            "media_type": "audio/wav",
        }
    ]
    assert adapter_loader._default_expected_artifacts("3d_previs") == [
        {
            "id": "animatic",
            "role": "primary",
            "filename": "animatic.mp4",
            "media_type": "video/mp4",
        },
        {
            "id": "preview_grid",
            "role": "preview",
            "filename": "preview_grid.png",
            "media_type": "image/png",
        },
        {
            "id": "first_frame",
            "role": "first_frame",
            "filename": "first_frame.png",
            "media_type": "image/png",
        },
        {
            "id": "last_frame",
            "role": "last_frame",
            "filename": "last_frame.png",
            "media_type": "image/png",
        },
    ]
    assert adapter_loader._default_expected_artifacts("image_generation") == [
        {
            "id": "primary",
            "role": "primary",
            "filename": "primary.png",
            "media_type": "image/png",
        }
    ]


def test_sync_run_publishes_assemble_deliverable_and_upserts_on_rework(
    tmp_path: Path,
) -> None:
    """assemble 阶段 sync_run 应原子复制主产物至 deliverables/ 并按 id 幂等更新。"""
    import adapter_loader
    import contract
    from state_machine import apply_review
    from studio_paths import atomic_write_json, read_json

    proj_dir = tmp_path / "assemble_proj"
    project, bible = contract.init_project(
        proj_dir,
        project_name="Watch Launch 2026!",
        domain_id="film-commercial",
        studio_root=REPO_ROOT,
        default_adapter="mock_media",
    )
    unit = _make_unit(
        "master_cut",
        stage_id="post_delivery",
        status="pending",
        capability="media_compose",
        prompt="assemble 15s commercial cut",
        summary_plain="15 秒商业广告成片主版本",
        deliverable_id="hero-film/main",
    )
    project["units"] = [unit]
    project["current_stage_id"] = "post_delivery"
    atomic_write_json(proj_dir / "project.json", project)
    atomic_write_json(proj_dir / "assets_bible.json", bible)

    # 第一轮执行与同步 -> v001
    manifest_1 = adapter_loader.compile_run(
        proj_dir, stage_id="post_delivery", studio_root=REPO_ROOT
    )
    adapter_loader.execute_run(proj_dir, manifest_1["run_id"], studio_root=REPO_ROOT)
    sync_1 = adapter_loader.sync_run(
        proj_dir, manifest_1["run_id"], studio_root=REPO_ROOT
    )
    assert sync_1["published"] == ["master_cut"]

    out_v1 = proj_dir / "outputs" / "master_cut" / "v001" / "primary.mp4"
    deliv_v1 = (
        proj_dir / "deliverables" / "Watch_Launch_2026_hero-film_main_v001.mp4"
    )
    assert out_v1.is_file()
    assert deliv_v1.is_file()
    assert deliv_v1.read_bytes() == out_v1.read_bytes()

    from state_machine import apply_critic_result
    apply_critic_result(proj_dir, "master_cut", dict(unit_id="master_cut",
                        run_id=manifest_1["run_id"], artifact_revision=1), critic_enabled=False)
    proj_v1 = read_json(proj_dir / "project.json")
    assert len(proj_v1["deliverables"]) == 1
    entry_v1 = proj_v1["deliverables"][0]
    assert entry_v1 == {
        "id": "hero-film/main",
        "unit_id": "master_cut",
        "title_plain": "15 秒商业广告成片主版本",
        "path": "deliverables/Watch_Launch_2026_hero-film_main_v001.mp4",
        "media_type": "video/mp4",
        "revision": 1,
        "sha256": contract.compute_file_sha256(out_v1),
    }

    # 返工至第二轮并同步 -> v002 按 id 幂等覆盖，不产生重复条目
    apply_review(
        proj_dir,
        {
            "review_id": "rev_rework_v1",
            "base_project_revision": proj_v1["project_revision"],
            "gate_id": "gate_4_final",
            "gate_decision": "rework",
            "unit_decisions": {
                "master_cut": {"action": "rework", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )
    manifest_2 = adapter_loader.compile_run(
        proj_dir, stage_id="post_delivery", studio_root=REPO_ROOT
    )
    adapter_loader.execute_run(proj_dir, manifest_2["run_id"], studio_root=REPO_ROOT)
    sync_2 = adapter_loader.sync_run(
        proj_dir, manifest_2["run_id"], studio_root=REPO_ROOT
    )
    assert sync_2["published"] == ["master_cut"]

    out_v2 = proj_dir / "outputs" / "master_cut" / "v002" / "primary.mp4"
    deliv_v2 = (
        proj_dir / "deliverables" / "Watch_Launch_2026_hero-film_main_v002.mp4"
    )
    assert out_v2.is_file()
    assert deliv_v2.is_file()
    assert deliv_v2.read_bytes() == out_v2.read_bytes()
    assert deliv_v1.is_file()  # 历史交付文件保留

    proj_v2 = read_json(proj_dir / "project.json")
    assert len(proj_v2["deliverables"]) == 1
    assert proj_v2["deliverables"][0] == {
        "id": "hero-film/main",
        "unit_id": "master_cut",
        "title_plain": "15 秒商业广告成片主版本",
        "path": "deliverables/Watch_Launch_2026_hero-film_main_v002.mp4",
        "media_type": "video/mp4",
        "revision": 2,
        "sha256": contract.compute_file_sha256(out_v2),
    }


def test_validator_rejects_invalid_single_side_overlay_times(tmp_path: Path) -> None:
    """validator.py 应拦截单独非法的 in_sec 与 out_sec，并放行合法单边值。"""
    import contract
    from studio_paths import atomic_write_json

    proj_dir = tmp_path / "overlay_single_side"
    project, bible = contract.init_project(
        proj_dir,
        project_name="overlay_validation",
        domain_id="film-commercial",
        studio_root=REPO_ROOT,
        default_adapter="mock_media",
    )
    project["units"] = [
        _make_unit("u_in_ok_zero", stage_id="keyframe_production", overlay={"in_sec": 0}),
        _make_unit("u_in_ok_pos", stage_id="keyframe_production", overlay={"in_sec": 1.25}),
        _make_unit("u_out_ok_zero", stage_id="keyframe_production", overlay={"out_sec": 0}),
        _make_unit("u_out_ok_pos", stage_id="keyframe_production", overlay={"out_sec": 4.5}),
        _make_unit("u_in_neg", stage_id="keyframe_production", overlay={"in_sec": -0.1}),
        _make_unit("u_in_bool", stage_id="keyframe_production", overlay={"in_sec": True}),
        _make_unit("u_in_nan", stage_id="keyframe_production", overlay={"in_sec": float("nan")}),
        _make_unit("u_out_neg", stage_id="keyframe_production", overlay={"out_sec": -2}),
        _make_unit("u_out_bool", stage_id="keyframe_production", overlay={"out_sec": False}),
        _make_unit("u_out_nan", stage_id="keyframe_production", overlay={"out_sec": float("nan")}),
    ]
    atomic_write_json(proj_dir / "assets_bible.json", bible)
    atomic_write_json(proj_dir / "project.json", project)

    errors = contract.validate_project(proj_dir, studio_root=REPO_ROOT)
    joined = "\n".join(errors)

    for good_id in ("u_in_ok_zero", "u_in_ok_pos", "u_out_ok_zero", "u_out_ok_pos"):
        assert good_id not in joined, f"合法单边值 {good_id} 不应报错: {errors!r}"

    for bad_id in (
        "u_in_neg",
        "u_in_bool",
        "u_in_nan",
        "u_out_neg",
        "u_out_bool",
        "u_out_nan",
    ):
        assert bad_id in joined, f"非法单边值 {bad_id} 应被拦截: {errors!r}"


def test_sync_run_whitespace_deliverable_id_falls_back_to_unit_id(
    tmp_path: Path,
) -> None:
    """纯空白 deliverable_id 应回退至单元 uid，避免产生空标识或异常文件名。"""
    import adapter_loader
    import contract
    from studio_paths import atomic_write_json, read_json

    proj_dir = tmp_path / "ws_deliv_proj"
    project, bible = contract.init_project(
        proj_dir,
        project_name="ws_demo",
        domain_id="film-commercial",
        studio_root=REPO_ROOT,
        default_adapter="mock_media",
    )
    unit = _make_unit(
        "fallback_cut",
        stage_id="post_delivery",
        status="pending",
        capability="media_compose",
        prompt="assemble commercial cut",
        summary_plain="纯空白 deliverable_id 回退测试",
        deliverable_id="   \t  ",
    )
    project["units"] = [unit]
    project["current_stage_id"] = "post_delivery"
    atomic_write_json(proj_dir / "project.json", project)
    atomic_write_json(proj_dir / "assets_bible.json", bible)

    manifest = adapter_loader.compile_run(
        proj_dir, stage_id="post_delivery", studio_root=REPO_ROOT
    )
    adapter_loader.execute_run(proj_dir, manifest["run_id"], studio_root=REPO_ROOT)
    sync_res = adapter_loader.sync_run(
        proj_dir, manifest["run_id"], studio_root=REPO_ROOT
    )
    assert sync_res["published"] == ["fallback_cut"]

    updated = read_json(proj_dir / "project.json")
    assert len(updated["deliverables"]) == 1
    assert updated["deliverables"][0]["id"] == "fallback_cut"
    assert updated["deliverables"][0]["path"] == "deliverables/ws_demo_fallback_cut_v001.mp4"
    assert (proj_dir / updated["deliverables"][0]["path"]).is_file()
