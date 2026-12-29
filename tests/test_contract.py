"""Task 2 单元测试：双契约管理、双指纹标脏、作用域提交与 Intake 原子移交。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from helpers import write_text_domain_fixture

# 将 skills/studio-orchestrator/scripts 加入模块搜索路径
REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _seed_watch_project(tmp_path: Path) -> tuple[Path, dict, dict]:
    """构建带 3 个镜头与 2 张参考素材的腕表广告测试项目。"""
    import contract
    from studio_paths import atomic_write_json

    project_dir = tmp_path / "watch_ad"
    project, bible = contract.init_project(
        project_dir,
        project_name="钛金属腕表广告",
        domain_id="film-commercial",
        user_brief_plain="突出钛金属表壳与冷色轮廓光质感",
        studio_root=REPO_ROOT,
    )

    # 写入真实参考图字节
    watch_ref = project_dir / "refs" / "watch.png"
    watch_ref.write_bytes(b"watch-image-v1")
    bg_ref = project_dir / "refs" / "studio_bg.png"
    bg_ref.write_bytes(b"bg-image-v1")

    bible["global_sections"] = {"visual_style": "minimalist dark luxury"}
    bible["reference_assets"] = [
        {"id": "ref_watch", "path": "refs/watch.png", "kind": "product"},
        {"id": "ref_bg", "path": "refs/studio_bg.png", "kind": "background"},
    ]
    bible["subjects"] = {
        "hero_watch": {"material": "titanium", "dial_color": "obsidian"},
        "unused_prop": {"name": "coffee_cup"},
    }
    bible["audit_hash"] = contract.compute_audit_hash(bible)

    group = {
        "id": "scene_01",
        "title_plain": "主视觉开场",
        "spec_pro": {"lighting": "cool rim light"},
    }
    project["groups"] = [group]

    units = [
        {
            "id": "shot_01_kf",
            "stage_id": "keyframe_production",
            "group_id": "scene_01",
            "status": "locked",
            "current_revision": 1,
            "deps": {
                "global_sections": ["visual_style"],
                "subjects": ["hero_watch"],
                "references": ["ref_watch"],
            },
            "spec_pro": {
                "capability": "image_generation",
                "prompt": "close-up hero watch",
                "inputs": ["refs/watch.png"],
            },
            "depends_on": [],
            "artifacts": [
                {"id": "kf_main", "path": "outputs/shot_01_v1.png", "sha256": "sha256:aaa"}
            ],
            "lineage": {},
        },
        {
            "id": "shot_02_kf",
            "stage_id": "keyframe_production",
            "group_id": "scene_01",
            "status": "locked",
            "current_revision": 1,
            "deps": {
                "global_sections": ["visual_style"],
                "subjects": ["hero_watch"],
                "references": ["ref_watch"],
            },
            "spec_pro": {
                "capability": "image_generation",
                "prompt": "hero watch side angle",
                "inputs": ["refs/watch.png"],
            },
            "depends_on": [],
            "artifacts": [
                {"id": "kf_main", "path": "outputs/shot_02_v1.png", "sha256": "sha256:bbb"}
            ],
            "lineage": {},
        },
        {
            "id": "shot_03_kf",
            "stage_id": "keyframe_production",
            "group_id": "scene_01",
            "status": "locked",
            "current_revision": 1,
            "deps": {
                "global_sections": ["visual_style"],
                "subjects": [],
                "references": ["ref_bg"],
            },
            "spec_pro": {
                "capability": "image_generation",
                "prompt": "empty slate studio backdrop",
                "inputs": ["refs/studio_bg.png"],
            },
            "depends_on": [],
            "artifacts": [
                {"id": "kf_main", "path": "outputs/shot_03_v1.png", "sha256": "sha256:ccc"}
            ],
            "lineage": {},
        },
    ]
    project["units"] = units

    for unit in units:
        unit["lineage"]["dependency_hash_used"] = contract.compute_dependency_hash(
            project_dir, project, bible, unit
        )
        unit["lineage"]["input_hash_used"] = contract.compute_input_hash(
            project_dir, project, bible, unit
        )

    project["synced_bible_hash"] = bible["audit_hash"]
    atomic_write_json(project_dir / "assets_bible.json", bible)
    atomic_write_json(project_dir / "project.json", project)
    return project_dir, project, bible


def test_t04_t05_t06_precision_stale_and_engine_hotswitch(tmp_path: Path) -> None:
    """验证 T04/T05/T06 精准标脏与引擎热切换双指纹语义。"""
    import contract
    from studio_paths import read_json

    project_dir, project, bible = _seed_watch_project(tmp_path)

    # T04：修改未被任何镜头引用的 subject -> 0 个镜头标脏
    project = contract.commit_proposal(
        project_dir,
        {
            "scope": "bible",
            "target_id": "subjects.unused_prop",
            "base_project_revision": project["project_revision"],
            "changes": {"name": "ceramic_vase"},
        },
    )
    assert all(u["status"] == "locked" for u in project["units"])
    assert contract.mark_stale(project_dir) == []

    # 引擎热切换（mock_media -> colab_media）：dependency_hash 不变，input_hash 变化，0 个镜头标脏
    shot1_before = project["units"][0]
    dep_before = contract.compute_dependency_hash(
        project_dir, project, read_json(project_dir / "assets_bible.json"), shot1_before
    )
    inp_before = contract.compute_input_hash(
        project_dir, project, read_json(project_dir / "assets_bible.json"), shot1_before
    )
    project = contract.commit_proposal(
        project_dir,
        {
            "scope": "project",
            "target_id": None,
            "base_project_revision": project["project_revision"],
            "changes": {"engine_profiles.image_generation.adapter": "colab_media"},
        },
    )
    bible_now = read_json(project_dir / "assets_bible.json")
    shot1_after = project["units"][0]
    assert (
        contract.compute_dependency_hash(project_dir, project, bible_now, shot1_after)
        == dep_before
    )
    assert (
        contract.compute_input_hash(project_dir, project, bible_now, shot1_after)
        != inp_before
    )
    assert contract.mark_stale(project_dir) == []
    assert all(u["status"] == "locked" for u in project["units"])

    # T05：修改被 shot_01_kf 与 shot_02_kf 引用的 hero_watch -> 仅这两镜变 stale 且记录 pre_stale_status
    project = contract.commit_proposal(
        project_dir,
        {
            "scope": "bible",
            "target_id": "subjects.hero_watch",
            "base_project_revision": project["project_revision"],
            "changes": {"dial_color": "deep_blue"},
        },
    )
    by_id = {u["id"]: u for u in project["units"]}
    assert by_id["shot_01_kf"]["status"] == "stale"
    assert by_id["shot_01_kf"]["lineage"]["pre_stale_status"] == "locked"
    assert by_id["shot_02_kf"]["status"] == "stale"
    assert by_id["shot_02_kf"]["lineage"]["pre_stale_status"] == "locked"
    assert by_id["shot_03_kf"]["status"] == "locked"

    # T06：原地替换 refs/watch.png 字节 -> 依赖它的镜头也应被标脏（重新初始化新项目单独验证）
    project_dir_2, _, _ = _seed_watch_project(tmp_path / "case_t06")
    (project_dir_2 / "refs" / "watch.png").write_bytes(b"watch-image-v2-replaced")
    staled = contract.mark_stale(project_dir_2)
    assert set(staled) == {"shot_01_kf", "shot_02_kf"}
    proj_2 = read_json(project_dir_2 / "project.json")
    by_id_2 = {u["id"]: u for u in proj_2["units"]}
    assert by_id_2["shot_01_kf"]["status"] == "stale"
    assert by_id_2["shot_01_kf"]["lineage"]["pre_stale_status"] == "locked"
    assert by_id_2["shot_02_kf"]["status"] == "stale"
    assert by_id_2["shot_03_kf"]["status"] == "locked"


def test_t23_atomic_intake_handoff_preserves_concurrent_uploads(tmp_path: Path) -> None:
    """验证 T23：原子移交 Intake 后继续上传不会污染已移交快照。"""
    import contract
    from studio_paths import read_json

    project_dir = tmp_path / "intake_proj"
    contract.init_project(
        project_dir,
        project_name="Intake 测试",
        domain_id="film-commercial",
        studio_root=REPO_ROOT,
    )

    assert contract.has_pending_intake(project_dir) is False
    assert contract.handoff_intake(project_dir) is None

    contract.append_intake_item(project_dir, {"id": "item_a", "label": "图 A"})
    contract.append_intake_item(project_dir, {"id": "item_b", "label": "图 B"})
    assert contract.has_pending_intake(project_dir) is True

    snapshot = contract.handoff_intake(project_dir)
    assert snapshot is not None
    assert snapshot.is_file()
    assert snapshot.parent == project_dir / "work" / "intake_snapshots"
    assert contract.has_pending_intake(project_dir) is False
    assert not (project_dir / "work" / "intake.json").exists()

    # 移交后新上传的图 C 应写入全新 intake.json，不影响快照
    contract.append_intake_item(project_dir, {"id": "item_c", "label": "图 C"})
    assert contract.has_pending_intake(project_dir) is True

    snapshot_data = read_json(snapshot)
    fresh_data = read_json(project_dir / "work" / "intake.json")
    assert [i["label"] for i in snapshot_data["items"]] == ["图 A", "图 B"]
    assert [i["label"] for i in fresh_data["items"]] == ["图 C"]


def test_dual_contract_recovery_detects_bible_drift(tmp_path: Path) -> None:
    """双契约恢复应检测带外修改的 assets_bible.json、标脏依赖镜头并同步哈希。"""
    import contract
    from studio_paths import atomic_write_json, read_json

    project_dir, project, bible = _seed_watch_project(tmp_path)

    # 先验证无漂移时不触发恢复
    _, _, recovered_clean = contract.load_contracts_with_recovery(project_dir)
    assert recovered_clean is False

    # 模拟带外修改 assets_bible.json（未同步 project.json 与 audit_hash）
    bible["subjects"]["hero_watch"]["material"] = "ceramic"
    atomic_write_json(project_dir / "assets_bible.json", bible)

    recovered_proj, recovered_bible, recovered = contract.load_contracts_with_recovery(
        project_dir
    )
    assert recovered is True
    assert recovered_bible["audit_hash"] == contract.compute_audit_hash(recovered_bible)
    assert recovered_proj["synced_bible_hash"] == recovered_bible["audit_hash"]
    assert recovered_proj["project_revision"] == project["project_revision"] + 1

    by_id = {u["id"]: u for u in recovered_proj["units"]}
    assert by_id["shot_01_kf"]["status"] == "stale"
    assert by_id["shot_02_kf"]["status"] == "stale"
    assert by_id["shot_03_kf"]["status"] == "locked"

    # 持久化内容也应同步一致
    persisted_proj = read_json(project_dir / "project.json")
    assert persisted_proj["synced_bible_hash"] == recovered_bible["audit_hash"]


def test_validate_project_rejects_redundant_locked_bool_and_path_traversal(
    tmp_path: Path,
) -> None:
    """validate_project 应拦截冗余 locked 布尔字段与参考图路径穿越。"""
    import contract
    from studio_paths import atomic_write_json

    project_dir, project, bible = _seed_watch_project(tmp_path)
    assert contract.validate_project(project_dir, studio_root=REPO_ROOT) == []

    # 注入冗余 locked 字段与越界路径
    project["units"][0]["locked"] = True
    bible["reference_assets"].append(
        {"id": "ref_evil", "path": "../outside.png", "kind": "product"}
    )
    project["units"][1]["spec_pro"]["inputs"].append("../../secret.png")
    atomic_write_json(project_dir / "project.json", project)
    atomic_write_json(project_dir / "assets_bible.json", bible)

    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    assert len(errors) >= 3
    joined = "\n".join(errors)
    assert "locked" in joined
    assert "../outside.png" in joined
    assert "../../secret.png" in joined


def test_commit_proposal_rejects_stale_revision_and_supports_all_scopes(
    tmp_path: Path,
) -> None:
    """commit_proposal 应拒绝过期版本并完整支持 unit/group/bible/project 四个作用域。"""
    import contract
    from studio_paths import read_json

    project_dir, project, _ = _seed_watch_project(tmp_path)
    start_rev = project["project_revision"]

    # 过期 base_project_revision 必须抛 ContractError
    with pytest.raises(contract.ContractError):
        contract.commit_proposal(
            project_dir,
            {
                "scope": "unit",
                "target_id": "shot_01_kf",
                "base_project_revision": start_rev + 99,
                "changes": {"spec_pro.prompt": "bad"},
            },
        )

    # unit 作用域（且应拒绝写入 locked 字段）
    with pytest.raises(contract.ContractError):
        contract.commit_proposal(
            project_dir,
            {
                "scope": "unit",
                "target_id": "shot_01_kf",
                "base_project_revision": start_rev,
                "changes": {"locked": True},
            },
        )

    project = contract.commit_proposal(
        project_dir,
        {
            "scope": "unit",
            "target_id": "shot_01_kf",
            "base_project_revision": start_rev,
            "changes": {"spec_pro.prompt": "macro hero watch with water droplets"},
        },
    )
    assert project["project_revision"] == start_rev + 1
    by_id = {u["id"]: u for u in project["units"]}
    assert by_id["shot_01_kf"]["spec_pro"]["prompt"] == "macro hero watch with water droplets"
    assert by_id["shot_01_kf"]["status"] == "stale"

    # group 作用域
    project = contract.commit_proposal(
        project_dir,
        {
            "scope": "group",
            "target_id": "scene_01",
            "base_project_revision": project["project_revision"],
            "changes": {"spec_pro.lighting": "warm tungsten key"},
        },
    )
    assert project["groups"][0]["spec_pro"]["lighting"] == "warm tungsten key"
    # group spec 变化应波及该组剩余镜头
    by_id = {u["id"]: u for u in project["units"]}
    assert by_id["shot_02_kf"]["status"] == "stale"
    assert by_id["shot_03_kf"]["status"] == "stale"

    # bible 作用域（root 与子路径）
    project = contract.commit_proposal(
        project_dir,
        {
            "scope": "bible",
            "target_id": "root",
            "base_project_revision": project["project_revision"],
            "changes": {"global_sections.tone": "premium"},
        },
    )
    bible_now = read_json(project_dir / "assets_bible.json")
    assert bible_now["global_sections"]["tone"] == "premium"

    # project 作用域（白名单字段允许，非白名单字段拒绝）
    with pytest.raises(contract.ContractError):
        contract.commit_proposal(
            project_dir,
            {
                "scope": "project",
                "target_id": None,
                "base_project_revision": project["project_revision"],
                "changes": {"domain_id": "evil-domain"},
            },
        )
    project = contract.commit_proposal(
        project_dir,
        {
            "scope": "project",
            "target_id": None,
            "base_project_revision": project["project_revision"],
            "changes": {"deliverables": [{"id": "del_01", "path": "deliverables/kf.zip"}]},
        },
    )
    assert project["deliverables"] == [{"id": "del_01", "path": "deliverables/kf.zip"}]


def test_domain_loading_and_depends_on_propagation_and_stage_reopen(
    tmp_path: Path,
) -> None:
    """补充验证 extra_domains_dir 加载、planned 阶段过滤、depends_on 级联标脏与阶段重开。"""
    import contract
    from studio_paths import SecurityError, atomic_write_json

    # 验证非法领域 ID 抛出 SecurityError
    with pytest.raises(SecurityError):
        contract.load_domain("../evil", studio_root=REPO_ROOT)

    # film-commercial 已激活全部 5 个阶段
    film = contract.load_domain("film-commercial", studio_root=REPO_ROOT)
    assert [s["id"] for s in contract.active_stages(film)] == [
        "intake",
        "plan",
        "keyframe_production",
        "video_production",
        "post_delivery",
    ]

    # extra_domains_dir 支持加载临时非图片测试领域包 text-brief
    extra_dir = write_text_domain_fixture(tmp_path / "extra_domains")
    brief_dir = tmp_path / "brief_proj"
    brief_proj, _ = contract.init_project(
        brief_dir,
        project_name="研究简报",
        domain_id="text-brief",
        studio_root=REPO_ROOT,
        extra_domains_dir=extra_dir,
    )
    assert brief_proj["current_stage_id"] == "intake"
    assert [s["status"] for s in brief_proj["stages"]] == [
        "in_progress",
        "pending",
        "pending",
        "pending",
    ]

    # 验证 depends_on 级联标脏与已批准阶段自动重开
    project_dir, project, bible = _seed_watch_project(tmp_path / "cascade")
    for stage in project["stages"]:
        stage["status"] = "approved"
        stage["approved_review_id"] = "rev_001"
    project["current_stage_id"] = "keyframe_production"
    # shot_03_kf 依赖 shot_01_kf 的产出
    project["units"][2]["depends_on"] = [{"unit_id": "shot_01_kf", "artifact_id": "kf_main"}]
    project["units"][2]["lineage"]["dependency_hash_used"] = contract.compute_dependency_hash(
        project_dir, project, bible, project["units"][2]
    )
    atomic_write_json(project_dir / "project.json", project)

    # 修改 hero_watch -> shot_01_kf、shot_02_kf 直接标脏，shot_03_kf 因 depends_on 级联标脏
    updated = contract.commit_proposal(
        project_dir,
        {
            "scope": "bible",
            "target_id": "subjects.hero_watch",
            "base_project_revision": project["project_revision"],
            "changes": {"dial_color": "silver"},
        },
    )
    by_id = {u["id"]: u for u in updated["units"]}
    assert by_id["shot_01_kf"]["status"] == "stale"
    assert by_id["shot_02_kf"]["status"] == "stale"
    assert by_id["shot_03_kf"]["status"] == "stale"
    kf_stage = next(s for s in updated["stages"] if s["id"] == "keyframe_production")
    assert kf_stage["status"] == "awaiting_review"
    assert "approved_review_id" not in kf_stage


def test_validate_project_catches_deeply_nested_input_traversal(tmp_path: Path) -> None:
    """validate_project 应递归拦截任意嵌套 list/dict 形式的 inputs 越界路径。"""
    import contract
    from studio_paths import atomic_write_json

    project_dir, project, _ = _seed_watch_project(tmp_path)
    project["units"][0]["spec_pro"]["inputs"] = {
        "reference_images": ["refs/watch.png", "../outside_nested.png"],
        "frames": [{"path": "../../secret_frame.png"}],
    }
    atomic_write_json(project_dir / "project.json", project)

    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    joined = "\n".join(errors)
    assert "../outside_nested.png" in joined
    assert "../../secret_frame.png" in joined


def test_depends_on_propagation_respects_exempted_dependency_hash(
    tmp_path: Path,
) -> None:
    """上游变 stale 后若下游显式豁免当前依赖指纹，重复标脏不得再次触发；上游再变则豁免失效。"""
    import contract
    from studio_paths import atomic_write_json, read_json

    project_dir, project, bible = _seed_watch_project(tmp_path)
    project["units"][2]["depends_on"] = [{"unit_id": "shot_01_kf", "artifact_id": "kf_main"}]
    dep_clean = contract.compute_dependency_hash(
        project_dir, project, bible, project["units"][2]
    )
    project["units"][2]["lineage"]["dependency_hash_used"] = dep_clean
    atomic_write_json(project_dir / "project.json", project)

    # 上游 shot_01_kf 因 hero_watch 变更而 stale，下游 shot_03_kf 依赖指纹应包含 upstream_dirty 变化
    updated = contract.commit_proposal(
        project_dir,
        {
            "scope": "bible",
            "target_id": "subjects.hero_watch",
            "base_project_revision": project["project_revision"],
            "changes": {"dial_color": "emerald"},
        },
    )
    bible_now = read_json(project_dir / "assets_bible.json")
    by_id = {u["id"]: u for u in updated["units"]}
    assert by_id["shot_01_kf"]["status"] == "stale"
    assert by_id["shot_03_kf"]["status"] == "stale"

    dep_with_dirty_upstream = contract.compute_dependency_hash(
        project_dir, updated, bible_now, by_id["shot_03_kf"]
    )
    assert dep_with_dirty_upstream != dep_clean

    # 模拟用户对 shot_03_kf 执行 accept_stale：恢复 locked 并记录当前含 upstream_dirty 的豁免哈希
    by_id["shot_03_kf"]["status"] = "locked"
    by_id["shot_03_kf"]["lineage"]["pre_stale_status"] = None
    by_id["shot_03_kf"]["lineage"]["exempted_dependency_hash"] = dep_with_dirty_upstream
    atomic_write_json(project_dir / "project.json", updated)

    # 再次 mark_stale 不得重复标脏已豁免的 shot_03_kf
    assert contract.mark_stale(project_dir) == []
    after_exempt = read_json(project_dir / "project.json")
    assert {u["id"]: u for u in after_exempt["units"]}["shot_03_kf"]["status"] == "locked"

    # 若上游产生新的变更（revision / sha256 更新），豁免哈希失效，shot_03_kf 再次被标脏
    for u in after_exempt["units"]:
        if u["id"] == "shot_01_kf":
            u["current_revision"] = 2
            u["artifacts"][0]["sha256"] = "sha256:aaa-v2"
    atomic_write_json(project_dir / "project.json", after_exempt)

    staled_again = contract.mark_stale(project_dir)
    assert "shot_03_kf" in staled_again
    final_proj = read_json(project_dir / "project.json")
    assert {u["id"]: u for u in final_proj["units"]}["shot_03_kf"]["status"] == "stale"


def test_commit_proposal_project_scope_enforces_container_and_unit_invariants(
    tmp_path: Path,
) -> None:
    """commit_proposal 的 project 作用域整表写入必须校验容器为列表且拦截单元 locked/缺 id。"""
    import contract
    from studio_paths import read_json

    project_dir, project, _ = _seed_watch_project(tmp_path)
    original_rev = project["project_revision"]
    original_units_count = len(project["units"])

    bad_changes_list = [
        {"units": {"not": "a list"}},
        {"groups": "not-a-list"},
        {"stages": 123},
        {"deliverables": {"bad": True}},
        {"units": ["not-a-dict"]},
        {"units": [{"status": "pending"}]},
        {"units": [{"id": "", "status": "pending"}]},
        {"units": [{"id": 123, "status": "pending"}]},
        {"units": [{"id": "u_bad", "status": "locked", "locked": True}]},
        {"units": [{"id": "u_bad_false", "status": "pending", "locked": False}]},
    ]
    for bad_changes in bad_changes_list:
        with pytest.raises(contract.ContractError):
            contract.commit_proposal(
                project_dir,
                {
                    "scope": "project",
                    "target_id": None,
                    "base_project_revision": original_rev,
                    "changes": bad_changes,
                },
            )

    # 校验失败不得污染磁盘契约
    persisted = read_json(project_dir / "project.json")
    assert persisted["project_revision"] == original_rev
    assert len(persisted["units"]) == original_units_count

    # 合法整表替换 units 仍正常通过
    valid_updated = contract.commit_proposal(
        project_dir,
        {
            "scope": "project",
            "target_id": None,
            "base_project_revision": original_rev,
            "changes": {"units": [{"id": "shot_new", "status": "plan_draft"}]},
        },
    )
    assert valid_updated["project_revision"] == original_rev + 1
    assert valid_updated["units"] == [{"id": "shot_new", "status": "plan_draft"}]


def test_dependencies_canonical_field_triggers_t05_t06_mark_stale(
    tmp_path: Path,
) -> None:
    """规范字段 unit['dependencies'] 应与旧字段 deps 等效触发 T05/T06 精准标脏，且空对象不回退 deps。"""
    import contract
    from studio_paths import atomic_write_json, read_json

    def _convert_to_dependencies(proj_dir: Path) -> tuple[dict, dict]:
        proj = read_json(proj_dir / "project.json")
        bible = read_json(proj_dir / "assets_bible.json")
        for u in proj["units"]:
            u["dependencies"] = u.pop("deps")
            u["lineage"]["dependency_hash_used"] = contract.compute_dependency_hash(
                proj_dir, proj, bible, u
            )
            u["lineage"]["input_hash_used"] = contract.compute_input_hash(
                proj_dir, proj, bible, u
            )
        atomic_write_json(proj_dir / "project.json", proj)
        return proj, bible

    # T05：使用规范字段 dependencies，修改 hero_watch 仅标脏 shot_01_kf 与 shot_02_kf
    proj_dir_t05, _, _ = _seed_watch_project(tmp_path / "dep_t05")
    proj_t05, _ = _convert_to_dependencies(proj_dir_t05)
    updated = contract.commit_proposal(
        proj_dir_t05,
        {
            "scope": "bible",
            "target_id": "subjects.hero_watch",
            "base_project_revision": proj_t05["project_revision"],
            "changes": {"dial_color": "burgundy"},
        },
    )
    by_id = {u["id"]: u for u in updated["units"]}
    assert by_id["shot_01_kf"]["status"] == "stale"
    assert by_id["shot_02_kf"]["status"] == "stale"
    assert by_id["shot_03_kf"]["status"] == "locked"

    # T06：使用规范字段 dependencies，原地替换 refs/watch.png 仅标脏 shot_01_kf 与 shot_02_kf
    proj_dir_t06, _, _ = _seed_watch_project(tmp_path / "dep_t06")
    _convert_to_dependencies(proj_dir_t06)
    (proj_dir_t06 / "refs" / "watch.png").write_bytes(b"watch-image-v2-canonical")
    staled = contract.mark_stale(proj_dir_t06)
    assert set(staled) == {"shot_01_kf", "shot_02_kf"}

    # 显式传入空 dependencies={} 时不得回退读取旧字段 deps
    proj_dir_override, _, _ = _seed_watch_project(tmp_path / "dep_empty_override")
    proj_ov = read_json(proj_dir_override / "project.json")
    bible_ov = read_json(proj_dir_override / "assets_bible.json")
    proj_ov["units"][0]["dependencies"] = {}
    proj_ov["units"][0]["lineage"]["dependency_hash_used"] = contract.compute_dependency_hash(
        proj_dir_override, proj_ov, bible_ov, proj_ov["units"][0]
    )
    atomic_write_json(proj_dir_override / "project.json", proj_ov)
    after_ov = contract.commit_proposal(
        proj_dir_override,
        {
            "scope": "bible",
            "target_id": "subjects.hero_watch",
            "base_project_revision": proj_ov["project_revision"],
            "changes": {"dial_color": "graphite"},
        },
    )
    ov_by_id = {u["id"]: u for u in after_ov["units"]}
    assert ov_by_id["shot_01_kf"]["status"] == "locked"
    assert ov_by_id["shot_02_kf"]["status"] == "stale"
