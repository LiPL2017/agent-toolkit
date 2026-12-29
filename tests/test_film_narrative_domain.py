"""M3 Task 4 单元测试：film-narrative 剧情短片领域包、校验器与剧情导演专家 Skill。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"
SCRIPTS_DIR = SKILLS_DIR / "studio-orchestrator" / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

_JSON_BLOCK_RE = re.compile(
    r"^[ \t]*```json\s*\n(.*?)\n[ \t]*```", re.DOTALL | re.MULTILINE
)


def _parse_frontmatter(skill_md: Path) -> dict[str, str]:
    """使用纯标准库解析 SKILL.md 顶部的 YAML frontmatter。"""
    text = skill_md.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{skill_md} 缺少起始 YAML frontmatter 分隔符 '---'"
    end_idx = text.find("\n---\n", 4)
    assert end_idx != -1, f"{skill_md} 缺少结束 YAML frontmatter 分隔符 '---'"

    fields: dict[str, str] = {}
    for raw_line in text[4:end_idx].splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert ":" in line, f"{skill_md} frontmatter 行格式非法: {raw_line!r}"
        key, val = line.split(":", 1)
        fields[key.strip()] = val.strip().strip('"').strip("'")
    return fields


def _extract_json_blocks(markdown_text: str) -> list[dict[str, Any]]:
    """提取 Markdown 中所有 fenced json 代码块并解析为 JSON 对象。"""
    blocks: list[dict[str, Any]] = []
    for match in _JSON_BLOCK_RE.finditer(markdown_text):
        parsed = json.loads(match.group(1))
        assert isinstance(parsed, dict), "每个 ```json 示例块都应解析为 JSON 对象"
        blocks.append(parsed)
    return blocks


def _assert_no_forbidden_keys(obj: Any, *, skill_name: str, path: str = "$") -> None:
    """递归校验 JSON 对象树中绝不包含冗余 'locked' 键或废弃 'deps' 键。"""
    if isinstance(obj, dict):
        for forbidden in ("locked", "deps"):
            assert forbidden not in obj, (
                f"{skill_name} 的 JSON 示例在 {path} 处包含禁止字段 {forbidden!r}"
            )
        for key, val in obj.items():
            _assert_no_forbidden_keys(val, skill_name=skill_name, path=f"{path}.{key}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_forbidden_keys(item, skill_name=skill_name, path=f"{path}[{idx}]")


def _make_narrative_unit(
    unit_id: str,
    *,
    stage_id: str = "keyframe_production",
    group_id: str = "sc_01",
    order: int = 1,
    capability: str = "image_generation",
    inputs: dict[str, Any] | list[Any] | None = None,
    narrative: Any = None,
    include_narrative_key: bool = True,
) -> dict[str, Any]:
    """构造无冗余 locked / 废弃 deps 字段的剧情短片测试单元。"""
    spec_pro: dict[str, Any] = {
        "capability": capability,
        "prompt": f"cinematic narrative shot {unit_id}, natural window light",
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
        "summary_plain": f"{unit_id} 剧情测试镜头",
        "dependencies": {"global_sections": [], "subjects": [], "references": []},
        "depends_on": [],
        "spec_pro": spec_pro,
        "artifacts": [],
        "lineage": {},
        "ext": {},
    }
    if include_narrative_key and narrative is not None:
        unit["ext"]["narrative"] = narrative
    elif include_narrative_key and narrative is None:
        unit["ext"] = {}
    return unit


def _init_narrative_project(tmp_path: Path, name: str = "narrative_proj") -> tuple[Path, dict[str, Any]]:
    """初始化 film-narrative 测试项目并返回项目目录与 project 字典。"""
    import contract

    project_dir = tmp_path / name
    project, _bible = contract.init_project(
        project_dir,
        project_name="剧情短片测试",
        domain_id="film-narrative",
        user_brief_plain="雨夜咖啡馆重逢对话短片",
        studio_root=REPO_ROOT,
        default_adapter="mock_media",
    )
    return project_dir, project


def test_narrative_domain_loads_with_five_active_stages_and_profiles() -> None:
    """contract.load_domain('film-narrative') 必须成功加载并包含 5 个活跃阶段与完整引擎配置。"""
    import contract

    domain = contract.load_domain("film-narrative", studio_root=REPO_ROOT)
    assert domain["schema_version"] == "1.0"
    assert domain["domain_id"] == "film-narrative"
    assert domain["display_name"] == "剧情短片"
    assert domain["unit_label"] == "镜头"
    assert domain["group_label"] == "场次"
    assert "180°" in domain["description"]

    for cap in ("image_generation", "single_image_edit"):
        profile = domain["default_engine_profiles"][cap]
        assert profile["adapter"] == "direct_model"
        assert profile["execution_mode"] == "http_api"
        assert profile["alternatives"] == ["colab_media", "mock_media"]
        assert profile["options"] == {"aspect_ratio": "16:9", "resolution": "1280x720"}

    video_profile = domain["default_engine_profiles"]["video_generation"]
    assert video_profile["adapter"] == "colab_media"
    assert video_profile["execution_mode"] == "subprocess"
    assert video_profile["alternatives"] == ["mock_media"]
    assert video_profile["options"] == {"script_id": "render_videos", "gpu": "l4"}

    compose_profile = domain["default_engine_profiles"]["media_compose"]
    assert compose_profile["adapter"] == "local_ffmpeg"
    assert compose_profile["execution_mode"] == "subprocess"
    assert compose_profile["alternatives"] == ["mock_media"]
    assert compose_profile["options"] == {"target_lufs": -14.0}

    active = contract.active_stages(domain)
    assert len(active) == 5
    stages = {stage["id"]: stage for stage in domain["stages"]}
    assert list(stages.keys()) == [
        "intake",
        "plan",
        "keyframe_production",
        "video_production",
        "post_delivery",
    ]
    for stage in stages.values():
        assert stage.get("status_hint") != "planned"

    assert stages["intake"]["skills"] == ["film-narrative-director", "film-art-director"]
    assert stages["intake"]["gate"] is None
    assert stages["plan"]["skills"] == ["film-narrative-director", "film-art-director"]
    assert stages["plan"]["gate"]["id"] == "gate_1_plan"
    assert stages["plan"]["gate"]["gate_kind"] == "plan_approval"
    assert stages["keyframe_production"]["skills"] == ["film-cinematographer"]
    assert stages["keyframe_production"]["critic"]["enabled"] is True
    assert stages["keyframe_production"]["critic"]["max_auto_retries"] == 2
    assert stages["keyframe_production"]["critic"]["rules"] == [
        "universal_artifact_free",
        "narrative_axis_continuity",
        "narrative_eyeline_match",
        "narrative_state_carryover",
    ]
    assert stages["video_production"]["skills"] == ["film-motion-director"]
    assert stages["post_delivery"]["skills"] == ["film-sound-designer", "film-post-editor"]


def test_all_bound_skills_exist_and_narrative_director_contract_is_complete() -> None:
    """领域包绑定的全部 6 个 Skill 均存在且 frontmatter 合法；导演 Skill 覆盖三大连贯性规范与合法提案。"""
    import contract

    domain = contract.load_domain("film-narrative", studio_root=REPO_ROOT)
    bound_skills: set[str] = set()
    for stage in domain["stages"]:
        bound_skills.update(stage.get("skills", []))
    assert bound_skills == {
        "film-narrative-director",
        "film-art-director",
        "film-cinematographer",
        "film-motion-director",
        "film-sound-designer",
        "film-post-editor",
    }

    for skill_name in sorted(bound_skills):
        skill_md = SKILLS_DIR / skill_name / "SKILL.md"
        assert skill_md.is_file(), f"缺少绑定 Skill 文件: {skill_md}"
        meta = _parse_frontmatter(skill_md)
        assert meta.get("name") == skill_name
        assert len(meta.get("description", "")) >= 20

    director_text = (SKILLS_DIR / "film-narrative-director" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    required_terms = (
        "film-narrative",
        "intake",
        "plan",
        "180°",
        "screen_axis_side",
        "axis_crossing_motivated",
        "eyeline_direction",
        "offscreen_left",
        "offscreen_right",
        "state_carryover",
        "prev_shot_id",
        "unit.ext.narrative",
        "group.ext.narrative",
        "summary_plain",
        "spec_pro",
        "Structured Change Proposal",
        "studio_cli.py commit",
        "严禁直接修改",
        "unit.status",
        "base_project_revision",
        "dependencies",
    )
    for term in required_terms:
        assert term in director_text, f"film-narrative-director 缺少关键规范或术语: {term!r}"

    blocks = _extract_json_blocks(director_text)
    assert blocks, "film-narrative-director/SKILL.md 至少应包含一个 ```json 提案示例"
    for block in blocks:
        _assert_no_forbidden_keys(block, skill_name="film-narrative-director")
        if "scope" in block:
            assert block["scope"] in contract.VALID_PROPOSAL_SCOPES
            assert isinstance(block.get("base_project_revision"), int)
            assert isinstance(block.get("changes"), dict)
            assert isinstance(block.get("summary_plain"), str) and block["summary_plain"]


def test_init_commit_and_validate_valid_dialogue_shot_reverse_shot(tmp_path: Path) -> None:
    """init_project + commit_proposal + validate_project：合法正反打、视线匹配与状态继承应通过校验。"""
    import contract

    project_dir, project = _init_narrative_project(tmp_path, "valid_dialogue")
    groups = [
        {
            "id": "sc_01",
            "order": 1,
            "summary_plain": "场景 1：雨夜咖啡馆靠窗双人对谈",
            "spec_pro": {"location": "rainy night cafe window booth"},
            "ext": {
                "narrative": {
                    "scene_intent": "久别重逢的克制试探",
                    "axis_anchor": "lin_and_zhou_table_line",
                }
            },
        }
    ]
    units = [
        _make_narrative_unit(
            "shot_01_kf",
            order=1,
            narrative={
                "screen_axis_side": "A",
                "eyeline_direction": "right",
                "state_carryover": {
                    "costume": "林澈湿透的深灰风衣",
                    "props": ["半杯美式咖啡", "旧信封"],
                    "weather": "窗外持续小雨",
                },
            },
        ),
        _make_narrative_unit(
            "shot_02_kf",
            order=2,
            narrative={
                "screen_axis_side": "A",
                "eyeline_direction": "left",
                "prev_shot_id": "shot_01_kf",
                "state_carryover": {
                    "costume": "林澈湿透的深灰风衣",
                    "props": ["旧信封"],
                    "empty_list_allowed": [],
                },
            },
        ),
        _make_narrative_unit(
            "shot_03_kf",
            order=3,
            narrative={
                "screen_axis_side": "neutral",
                "eyeline_direction": "center",
                "prev_shot_id": "shot_02_kf",
            },
        ),
        _make_narrative_unit(
            "shot_04_kf",
            order=4,
            narrative={
                "screen_axis_side": "B",
                "eyeline_direction": "offscreen_left",
                "prev_shot_id": "shot_03_kf",
            },
        ),
    ]

    contract.commit_proposal(
        project_dir,
        {
            "scope": "project",
            "base_project_revision": project["project_revision"],
            "changes": {"groups": groups, "units": units},
            "summary_plain": "提交合法的正反打与中立镜缓冲分镜方案",
        },
    )

    assert contract.validate_project(project_dir, studio_root=REPO_ROOT) == []


def test_validator_blocks_unmotivated_axis_crossing_and_allows_motivated(tmp_path: Path) -> None:
    """同场同阶段无动机 A->B / B->A 跨轴必须拦截；标注 axis_crossing_motivated=true 时放行。"""
    import contract

    # 无动机 A -> B（即使原始数组乱序，也必须按 (order, idx) 排序检测）
    bad_dir, bad_proj = _init_narrative_project(tmp_path, "axis_unmotivated_ab")
    contract.commit_proposal(
        bad_dir,
        {
            "scope": "project",
            "base_project_revision": bad_proj["project_revision"],
            "changes": {
                "units": [
                    _make_narrative_unit(
                        "shot_02_b",
                        order=2,
                        narrative={"screen_axis_side": "B"},
                    ),
                    _make_narrative_unit(
                        "shot_01_a",
                        order=1,
                        narrative={"screen_axis_side": "A"},
                    ),
                ]
            },
            "summary_plain": "写入无动机跨轴镜头",
        },
    )
    errors = contract.validate_project(bad_dir, studio_root=REPO_ROOT)
    joined = "\n".join(errors)
    assert "shot_01_a" in joined and "shot_02_b" in joined
    assert "轴线" in joined

    # 无动机 B -> A
    bad_ba_dir, bad_ba_proj = _init_narrative_project(tmp_path, "axis_unmotivated_ba")
    contract.commit_proposal(
        bad_ba_dir,
        {
            "scope": "project",
            "base_project_revision": bad_ba_proj["project_revision"],
            "changes": {
                "units": [
                    _make_narrative_unit("s1_b", order=1, narrative={"screen_axis_side": "B"}),
                    _make_narrative_unit("s2_a", order=2, narrative={"screen_axis_side": "A"}),
                ]
            },
            "summary_plain": "写入无动机 B->A 跨轴镜头",
        },
    )
    errors_ba = contract.validate_project(bad_ba_dir, studio_root=REPO_ROOT)
    joined_ba = "\n".join(errors_ba)
    assert "s1_b" in joined_ba and "s2_a" in joined_ba

    # 有动机 A -> B 放行
    ok_dir, ok_proj = _init_narrative_project(tmp_path, "axis_motivated")
    contract.commit_proposal(
        ok_dir,
        {
            "scope": "project",
            "base_project_revision": ok_proj["project_revision"],
            "changes": {
                "units": [
                    _make_narrative_unit("m1_a", order=1, narrative={"screen_axis_side": "A"}),
                    _make_narrative_unit(
                        "m2_b",
                        order=2,
                        narrative={
                            "screen_axis_side": "B",
                            "axis_crossing_motivated": True,
                        },
                    ),
                ]
            },
            "summary_plain": "写入带明确戏剧动机的跨轴镜头",
        },
    )
    assert contract.validate_project(ok_dir, studio_root=REPO_ROOT) == []


def test_validator_does_not_flag_axis_crossing_across_stages_for_same_group(
    tmp_path: Path,
) -> None:
    """同一 group_id 下跨阶段（keyframe_production 与 video_production）不得误报跨轴。"""
    import contract

    project_dir, project = _init_narrative_project(tmp_path, "cross_stage_same_group")
    contract.commit_proposal(
        project_dir,
        {
            "scope": "project",
            "base_project_revision": project["project_revision"],
            "changes": {
                "units": [
                    _make_narrative_unit(
                        "shot_01_kf",
                        stage_id="keyframe_production",
                        group_id="sc_01",
                        order=1,
                        narrative={"screen_axis_side": "A"},
                    ),
                    _make_narrative_unit(
                        "shot_01_vid",
                        stage_id="video_production",
                        group_id="sc_01",
                        order=2,
                        capability="video_generation",
                        narrative={"screen_axis_side": "B"},
                    ),
                ]
            },
            "summary_plain": "同场次不同阶段单元验证不误报跨轴",
        },
    )
    assert contract.validate_project(project_dir, studio_root=REPO_ROOT) == []


def test_validator_rejects_invalid_narrative_fields_and_prev_shot_id(tmp_path: Path) -> None:
    """校验器必须拦截非法 ext.narrative 类型、枚举、bool、state_carryover 及无效/自引用 prev_shot_id。"""
    import contract

    project_dir, project = _init_narrative_project(tmp_path, "invalid_narrative_fields")
    contract.commit_proposal(
        project_dir,
        {
            "scope": "project",
            "base_project_revision": project["project_revision"],
            "changes": {
                "units": [
                    _make_narrative_unit(
                        "u_not_dict",
                        order=1,
                        narrative="invalid",
                    ),
                    _make_narrative_unit(
                        "u_bad_eyeline",
                        order=2,
                        narrative={"eyeline_direction": "upwards"},
                    ),
                    _make_narrative_unit(
                        "u_bad_axis",
                        order=3,
                        narrative={"screen_axis_side": "C"},
                    ),
                    _make_narrative_unit(
                        "u_bad_bool_int",
                        order=4,
                        narrative={"axis_crossing_motivated": 1},
                    ),
                    _make_narrative_unit(
                        "u_bad_bool_str",
                        order=5,
                        narrative={"axis_crossing_motivated": "true"},
                    ),
                    _make_narrative_unit(
                        "u_bad_carry_type",
                        order=6,
                        narrative={"state_carryover": ["not_a_dict"]},
                    ),
                    _make_narrative_unit(
                        "u_bad_carry_key",
                        order=7,
                        narrative={"state_carryover": {"   ": "湿外套"}},
                    ),
                    _make_narrative_unit(
                        "u_bad_carry_val",
                        order=8,
                        narrative={"state_carryover": {"costume": 123}},
                    ),
                    _make_narrative_unit(
                        "u_bad_carry_list_item",
                        order=9,
                        narrative={"state_carryover": {"props": ["信封", "   "]}},
                    ),
                    _make_narrative_unit(
                        "u_missing_prev",
                        order=10,
                        narrative={"prev_shot_id": "nonexistent_shot"},
                    ),
                    _make_narrative_unit(
                        "u_self_prev",
                        order=11,
                        narrative={"prev_shot_id": "u_self_prev"},
                    ),
                ]
            },
            "summary_plain": "写入多项非法剧情连续性字段用于负向验证",
        },
    )

    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    joined = "\n".join(errors)
    expected_units = (
        "u_not_dict",
        "u_bad_eyeline",
        "u_bad_axis",
        "u_bad_bool_int",
        "u_bad_bool_str",
        "u_bad_carry_type",
        "u_bad_carry_key",
        "u_bad_carry_val",
        "u_bad_carry_list_item",
        "u_missing_prev",
        "u_self_prev",
    )
    for uid in expected_units:
        assert uid in joined, f"预期单元 {uid} 被拦截，实际错误: {errors!r}"


def test_validator_checks_single_image_edit_inputs(tmp_path: Path) -> None:
    """single_image_edit 必须提供非空字符串 inputs.image，且禁止携带非空 ref_image / ref_images。"""
    import contract

    project_dir, project = _init_narrative_project(tmp_path, "single_edit_inputs")
    (project_dir / "refs" / "actor.png").write_bytes(b"actor-ref")
    (project_dir / "refs" / "other.png").write_bytes(b"other-ref")

    contract.commit_proposal(
        project_dir,
        {
            "scope": "project",
            "base_project_revision": project["project_revision"],
            "changes": {
                "units": [
                    _make_narrative_unit(
                        "u_edit_ok",
                        order=1,
                        capability="single_image_edit",
                        inputs={"image": "refs/actor.png"},
                    ),
                    _make_narrative_unit(
                        "u_edit_missing_inputs",
                        order=2,
                        capability="single_image_edit",
                        inputs=None,
                    ),
                    _make_narrative_unit(
                        "u_edit_list_inputs",
                        order=3,
                        capability="single_image_edit",
                        inputs=["refs/actor.png"],
                    ),
                    _make_narrative_unit(
                        "u_edit_empty_image",
                        order=4,
                        capability="single_image_edit",
                        inputs={"image": "   "},
                    ),
                    _make_narrative_unit(
                        "u_edit_ref_image",
                        order=5,
                        capability="single_image_edit",
                        inputs={"image": "refs/actor.png", "ref_image": "refs/other.png"},
                    ),
                    _make_narrative_unit(
                        "u_edit_ref_images",
                        order=6,
                        capability="single_image_edit",
                        inputs={"image": "refs/actor.png", "ref_images": ["refs/other.png"]},
                    ),
                ]
            },
            "summary_plain": "写入 single_image_edit 正负向用例",
        },
    )

    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    joined = "\n".join(errors)
    assert "u_edit_ok" not in joined
    assert "u_edit_missing_inputs" in joined
    assert "u_edit_list_inputs" in joined
    assert "u_edit_empty_image" in joined
    assert "u_edit_ref_image" in joined
    assert "u_edit_ref_images" in joined


def test_validator_rejects_unhashable_eyeline_and_axis_side_without_type_error(
    tmp_path: Path,
) -> None:
    """eyeline_direction 与 screen_axis_side 传入 list/dict 时应返回错误消息而非抛出 TypeError。"""
    import contract

    project_dir, project = _init_narrative_project(tmp_path, "unhashable_narrative")
    contract.commit_proposal(
        project_dir,
        {
            "scope": "project",
            "base_project_revision": project["project_revision"],
            "changes": {
                "units": [
                    _make_narrative_unit(
                        "u_eye_list",
                        order=1,
                        narrative={"eyeline_direction": ["left"]},
                    ),
                    _make_narrative_unit(
                        "u_eye_dict",
                        order=2,
                        narrative={"eyeline_direction": {"dir": "right"}},
                    ),
                    _make_narrative_unit(
                        "u_axis_list",
                        order=3,
                        narrative={"screen_axis_side": ["A"]},
                    ),
                    _make_narrative_unit(
                        "u_axis_dict",
                        order=4,
                        narrative={"screen_axis_side": {"side": "B"}},
                    ),
                ]
            },
            "summary_plain": "写入不可哈希类型的视线与轴线字段用于健壮性测试",
        },
    )

    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    joined = "\n".join(errors)
    for uid in ("u_eye_list", "u_eye_dict", "u_axis_list", "u_axis_dict"):
        assert uid in joined, f"不可哈希字段单元 {uid} 应返回校验错误: {errors!r}"
