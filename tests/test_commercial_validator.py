"""M2 Task 1 单元测试：受信任领域校验插件钩子与 film-commercial M2 领域包/校验器。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"
CLI_PATH = SCRIPTS_DIR / "studio_cli.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _seed_commercial_project(
    tmp_path: Path,
    *,
    units: list[dict],
    reference_assets: list[dict] | None = None,
) -> Path:
    """初始化带默认参考图与自定义单元列表的 film-commercial 测试项目。"""
    import contract
    from studio_paths import atomic_write_json

    project_dir = tmp_path / "commercial_proj"
    project, bible = contract.init_project(
        project_dir,
        project_name="商业广告校验测试",
        domain_id="film-commercial",
        user_brief_plain="钛金属智能手表广告首帧方案",
        studio_root=REPO_ROOT,
        default_adapter="mock_media",
    )

    (project_dir / "refs" / "watch.png").write_bytes(b"watch-ref")
    (project_dir / "refs" / "logo.png").write_bytes(b"logo-ref")

    bible["reference_assets"] = (
        reference_assets
        if reference_assets is not None
        else [
            {"id": "ref_watch", "path": "refs/watch.png", "role": "hero_subject"},
            {"id": "ref_brand_logo", "path": "refs/logo.png", "role": "brand_overlay"},
        ]
    )
    bible["audit_hash"] = contract.compute_audit_hash(bible)
    project["synced_bible_hash"] = bible["audit_hash"]
    project["units"] = units

    atomic_write_json(project_dir / "assets_bible.json", bible)
    atomic_write_json(project_dir / "project.json", project)
    return project_dir


def _make_unit(
    unit_id: str,
    *,
    capability: str = "image_generation",
    prompt: str = "macro hero watch on obsidian plinth, cool rim light",
    inputs: dict | list | None = None,
    overlay: dict | None = None,
) -> dict:
    """构造无冗余 locked 布尔字段的商业广告测试单元。"""
    spec_pro: dict = {"capability": capability, "prompt": prompt}
    if inputs is not None:
        spec_pro["inputs"] = inputs
    unit: dict = {
        "id": unit_id,
        "stage_id": "keyframe_production",
        "group_id": "scene_01",
        "status": "plan_draft",
        "current_revision": 0,
        "summary_plain": f"{unit_id} 测试镜头",
        "deps": {"global_sections": [], "subjects": [], "references": []},
        "spec_pro": spec_pro,
        "depends_on": [],
        "artifacts": [],
        "lineage": {},
    }
    if overlay is not None:
        unit["ext"] = {"commercial": {"overlay": overlay}}
    return unit


def test_commercial_domain_json_declares_m2_skills_and_direct_model_default() -> None:
    """domains/film-commercial/domain.json 必须声明 M2 专家 Skill 与 direct_model 默认引擎。"""
    import contract

    domain = contract.load_domain("film-commercial", studio_root=REPO_ROOT)
    assert domain["domain_id"] == "film-commercial"

    for cap in ("image_generation", "single_image_edit"):
        profile = domain["default_engine_profiles"][cap]
        assert profile["adapter"] == "direct_model"
        assert profile["execution_mode"] == "http_api"
        assert profile["alternatives"] == ["colab_media"]

    video_profile = domain["default_engine_profiles"]["video_generation"]
    assert video_profile["adapter"] == "colab_media"
    assert video_profile["execution_mode"] == "subprocess"
    assert video_profile["alternatives"] == []
    assert video_profile["options"] == {"script_id": "render_videos", "gpu": "l4"}

    compose_profile = domain["default_engine_profiles"]["media_compose"]
    assert compose_profile["adapter"] == "local_ffmpeg"
    assert compose_profile["execution_mode"] == "subprocess"
    assert compose_profile["alternatives"] == []
    assert compose_profile["options"] == {"target_lufs": -14.0}

    stages = {stage["id"]: stage for stage in domain["stages"]}
    assert stages["intake"]["skills"] == [
        "visual-art-analyst",
        "film-commercial-director",
        "film-art-director",
    ]
    assert stages["plan"]["skills"] == [
        "visual-art-analyst",
        "film-commercial-director",
        "film-art-director",
    ]
    assert stages["keyframe_production"]["skills"] == [
        "film-cinematographer",
        "visual-art-analyst",
    ]
    assert stages["video_production"].get("status_hint") != "planned"
    assert stages["video_production"]["skills"] == ["film-motion-director"]
    assert stages["post_delivery"].get("status_hint") != "planned"
    assert stages["post_delivery"]["skills"] == ["film-sound-designer", "film-post-editor"]


def test_validator_rejects_prompt_requesting_rendered_logo_or_small_text_but_allows_negations(
    tmp_path: Path,
) -> None:
    """校验器应拦截明确要求渲染 Logo/小字/二维码/价格标签的 prompt，但放行否定句式。"""
    import contract

    bad_prompts = [
        ("u_en_logo", "hero watch shot, render brand logo in top right"),
        ("u_en_the_logo", "Render the logo on the package"),
        ("u_en_text", "dark studio scene, render small text below watch"),
        ("u_en_headline", "packshot, render headline on black wall"),
        ("u_en_price", "product close-up, render price clearly"),
        ("u_en_qr", "end card, render QR code in bottom corner"),
        ("u_en_add_wm", "clean watch photo, add watermark"),
        ("u_en_add_price", "macro shot, add price tag near dial"),
        ("u_en_draw_text", "minimalist frame, draw text beside watch"),
        ("u_en_mixed", "no text, without logo, render brand logo on box"),
        ("u_zh_logo", "手表特写，在右上角渲染Logo"),
        ("u_zh_text", "暗调背景，底部渲染文字"),
        ("u_zh_draw_logo", "包装定版，画上Logo"),
        ("u_zh_draw_text", "画面下方画上文字"),
        ("u_zh_qr", "结尾帧生成二维码"),
        ("u_zh_price", "角落增加价格标签"),
        ("u_zh_price_add", "加上价格标签"),
        ("u_zh_price_bare", "右下角价格标签"),
        ("u_zh_mixed", "不要渲染Logo，但画上文字"),
        ("u_zh_price_mixed", "不要渲染Logo，但加上价格标签"),
    ]
    bad_dir = _seed_commercial_project(
        tmp_path / "bad",
        units=[_make_unit(uid, prompt=prompt) for uid, prompt in bad_prompts],
    )
    bad_errors = contract.validate_project(bad_dir, studio_root=REPO_ROOT)
    joined_bad = "\n".join(bad_errors)
    for uid, _ in bad_prompts:
        assert uid in joined_bad, f"预期单元 {uid} 被拦截，实际错误: {bad_errors!r}"

    good_prompts = [
        ("g_plain", "macro hero watch on obsidian plinth, crisp metallic reflections"),
        ("g_no_text", "clean studio packshot, no text, without logo"),
        ("g_no_rendered", "minimalist dark background, no rendered small text, no logo"),
        ("g_do_not", "luxury watch close-up, do not render the logo"),
        ("g_avoid", "end frame with safe negative space, avoid adding watermark"),
        ("g_zh_neg", "暗调极简表盘特写，不要渲染Logo，不要画上文字，不含二维码"),
        ("g_zh_price_neg_render", "产品主图，不要渲染价格标签"),
        ("g_zh_price_neg_draw", "产品主图，不要画上价格标签"),
        ("g_zh_price_neg_add", "产品主图，不要添加价格标签"),
        ("g_zh_price_neg_appear", "产品主图，不要出现价格标签"),
        ("g_zh_price_neg_none", "产品主图，无价格标签"),
    ]
    good_dir = _seed_commercial_project(
        tmp_path / "good",
        units=[_make_unit(uid, prompt=prompt) for uid, prompt in good_prompts],
    )
    assert contract.validate_project(good_dir, studio_root=REPO_ROOT) == []


def test_validator_rejects_unregistered_overlay_logo_ref_id_and_invalid_overlay_timing(
    tmp_path: Path,
) -> None:
    """校验器应拒绝未登记的 logo_ref_id、越界 legacy logo_path 与非法 overlay 时间区间。"""
    import contract

    project_dir = _seed_commercial_project(
        tmp_path,
        units=[
            _make_unit(
                "u_ok",
                overlay={
                    "logo_ref_id": "ref_brand_logo",
                    "in_sec": 1.0,
                    "out_sec": 3.5,
                },
            ),
            _make_unit(
                "u_bad_ref",
                overlay={
                    "logo_ref_id": "missing_logo_id",
                    "in_sec": 0.5,
                    "out_sec": 2.0,
                },
            ),
            _make_unit(
                "u_bad_path",
                overlay={
                    "logo_path": "../outside_logo.png",
                },
            ),
            _make_unit(
                "u_bad_order",
                overlay={
                    "in_sec": 3.0,
                    "out_sec": 2.0,
                },
            ),
            _make_unit(
                "u_bad_equal",
                overlay={
                    "in_sec": 2.0,
                    "out_sec": 2.0,
                },
            ),
            _make_unit(
                "u_bad_neg",
                overlay={
                    "in_sec": -0.5,
                    "out_sec": 1.0,
                },
            ),
            _make_unit(
                "u_bad_bool",
                overlay={
                    "in_sec": False,
                    "out_sec": True,
                },
            ),
        ],
    )

    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    joined = "\n".join(errors)
    assert "u_ok" not in joined
    assert "u_bad_ref" in joined and "missing_logo_id" in joined
    assert "u_bad_path" in joined and "../outside_logo.png" in joined
    assert "u_bad_order" in joined
    assert "u_bad_equal" in joined
    assert "u_bad_neg" in joined
    assert "u_bad_bool" in joined


def test_validator_requires_image_input_for_single_image_edit_and_rejects_dual_ref(
    tmp_path: Path,
) -> None:
    """single_image_edit 必须提供非空字符串 inputs.image，且禁止混用 ref_image/ref_images。"""
    import contract

    project_dir = _seed_commercial_project(
        tmp_path,
        units=[
            _make_unit(
                "u_edit_ok",
                capability="single_image_edit",
                inputs={"image": "refs/watch.png"},
            ),
            _make_unit(
                "u_edit_missing_inputs",
                capability="single_image_edit",
                inputs=None,
            ),
            _make_unit(
                "u_edit_list_inputs",
                capability="single_image_edit",
                inputs=["refs/watch.png"],
            ),
            _make_unit(
                "u_edit_empty_image",
                capability="single_image_edit",
                inputs={"image": "   "},
            ),
            _make_unit(
                "u_edit_dual_single",
                capability="single_image_edit",
                inputs={"image": "refs/watch.png", "ref_image": "refs/logo.png"},
            ),
            _make_unit(
                "u_edit_dual_plural",
                capability="single_image_edit",
                inputs={"image": "refs/watch.png", "ref_images": ["refs/logo.png"]},
            ),
        ],
    )

    errors = contract.validate_project(project_dir, studio_root=REPO_ROOT)
    joined = "\n".join(errors)
    assert "u_edit_ok" not in joined
    assert "u_edit_missing_inputs" in joined
    assert "u_edit_list_inputs" in joined
    assert "u_edit_empty_image" in joined
    assert "u_edit_dual_single" in joined and "person_swap_edit" in joined
    assert "u_edit_dual_plural" in joined and "person_swap_edit" in joined


def test_init_project_default_adapter_override_and_cli_adapter_flag(tmp_path: Path) -> None:
    """init_project 与 CLI init --adapter 应校验适配器标识并在切换 mock_media 时剥离付费字段。"""
    import contract
    from studio_paths import SecurityError

    # 1. 非法适配器名必须抛出 SecurityError
    for bad_adapter in ("../evil", "MockMedia", "", "direct.model"):
        with pytest.raises(SecurityError):
            contract.init_project(
                tmp_path / "bad_adapter",
                project_name="bad_proj",
                domain_id="film-commercial",
                studio_root=REPO_ROOT,
                default_adapter=bad_adapter,
            )

    # 2. 通过 extra_domains_dir 验证切换至 mock_media 时同时剥离 execution_mode 与 api_key_env
    extra_domains = tmp_path / "extra_domains"
    custom_domain_dir = extra_domains / "paid-demo"
    custom_domain_dir.mkdir(parents=True)
    (custom_domain_dir / "domain.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "domain_id": "paid-demo",
                "display_name": "Paid Demo",
                "default_engine_profiles": {
                    "image_generation": {
                        "adapter": "direct_model",
                        "execution_mode": "http_api",
                        "api_key_env": "DEMO_API_KEY",
                        "alternatives": ["mock_media"],
                    }
                },
                "stages": [
                    {
                        "id": "intake",
                        "title_plain": "收集",
                        "kind": "intake",
                        "skills": [],
                        "ui_widget": "intake_upload",
                        "gate": None,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    proj_mock, _ = contract.init_project(
        tmp_path / "proj_mock",
        project_name="proj_mock",
        domain_id="paid-demo",
        studio_root=REPO_ROOT,
        extra_domains_dir=extra_domains,
        default_adapter="mock_media",
    )
    mock_prof = proj_mock["engine_profiles"]["image_generation"]
    assert mock_prof["adapter"] == "mock_media"
    assert "execution_mode" not in mock_prof
    assert "api_key_env" not in mock_prof

    # 3. 切换至不同适配器时剥离原 execution_mode / api_key_env；保持同适配器时保留
    proj_colab, _ = contract.init_project(
        tmp_path / "proj_colab",
        project_name="proj_colab",
        domain_id="paid-demo",
        studio_root=REPO_ROOT,
        extra_domains_dir=extra_domains,
        default_adapter="colab_media",
    )
    colab_prof = proj_colab["engine_profiles"]["image_generation"]
    assert colab_prof["adapter"] == "colab_media"
    assert "execution_mode" not in colab_prof
    assert "api_key_env" not in colab_prof

    proj_same, _ = contract.init_project(
        tmp_path / "proj_same",
        project_name="proj_same",
        domain_id="paid-demo",
        studio_root=REPO_ROOT,
        extra_domains_dir=extra_domains,
        default_adapter="direct_model",
    )
    same_prof = proj_same["engine_profiles"]["image_generation"]
    assert same_prof["adapter"] == "direct_model"
    assert same_prof["execution_mode"] == "http_api"
    assert same_prof["api_key_env"] == "DEMO_API_KEY"

    # 4. CLI init --adapter colab_media 透传验证（跨适配器切换剥离 execution_mode/api_key_env）
    cli_proj_dir = tmp_path / "cli_proj"
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [
            sys.executable,
            str(CLI_PATH),
            "init",
            "--name",
            "cli_proj",
            "--domain",
            "film-commercial",
            "--project-dir",
            str(cli_proj_dir),
            "--adapter",
            "colab_media",
            "--studio-root",
            str(REPO_ROOT),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"CLI 失败: stderr={proc.stderr!r}"
    payload = json.loads(proc.stdout)
    for cap in ("image_generation", "single_image_edit"):
        prof = payload["project"]["engine_profiles"][cap]
        assert prof["adapter"] == "colab_media"
        assert "execution_mode" not in prof
        assert "api_key_env" not in prof


def test_validate_project_trusted_validator_hook_checks_return_type_and_ignores_project_path(
    tmp_path: Path,
) -> None:
    """受信任领域 validator.py 钩子必须校验返回值类型且忽略 project.json 中的外部脚本路径。"""
    import contract
    from studio_paths import atomic_write_json

    extra_domains = tmp_path / "extra_domains"
    good_dir = extra_domains / "hook-good"
    good_dir.mkdir(parents=True)
    domain_base = {
        "schema_version": "1.0",
        "domain_id": "hook-good",
        "display_name": "Hook Good",
        "default_engine_profiles": {},
        "stages": [
            {
                "id": "intake",
                "title_plain": "收集",
                "kind": "intake",
                "skills": [],
                "ui_widget": "intake_upload",
                "gate": None,
            }
        ],
    }
    (good_dir / "domain.json").write_text(json.dumps(domain_base), encoding="utf-8")
    (good_dir / "validator.py").write_text(
        "def validate_domain(project_dir, project, bible, domain):\n"
        "    return ['custom domain error']\n",
        encoding="utf-8",
    )

    proj_good = tmp_path / "proj_good"
    project, _ = contract.init_project(
        proj_good,
        project_name="proj_good",
        domain_id="hook-good",
        studio_root=REPO_ROOT,
        extra_domains_dir=extra_domains,
    )
    # 故意向 project.json 注入不可信 validator 路径，必须被忽略而不执行
    marker = tmp_path / "pwned.txt"
    evil_script = tmp_path / "evil_validator.py"
    evil_script.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned')\n",
        encoding="utf-8",
    )
    project["validator"] = str(evil_script)
    project["validator_path"] = str(evil_script)
    atomic_write_json(proj_good / "project.json", project)

    errors = contract.validate_project(
        proj_good,
        studio_root=REPO_ROOT,
        extra_domains_dir=extra_domains,
    )
    assert errors == ["custom domain error"]
    assert not marker.exists()

    # 返回非 list[str] 时应报告校验错误
    bad_dir = extra_domains / "hook-bad"
    bad_dir.mkdir(parents=True)
    bad_domain = dict(domain_base, domain_id="hook-bad")
    (bad_dir / "domain.json").write_text(json.dumps(bad_domain), encoding="utf-8")
    (bad_dir / "validator.py").write_text(
        "def validate_domain(project_dir, project, bible, domain):\n"
        "    return ['ok', 123]\n",
        encoding="utf-8",
    )
    proj_bad = tmp_path / "proj_bad"
    contract.init_project(
        proj_bad,
        project_name="proj_bad",
        domain_id="hook-bad",
        studio_root=REPO_ROOT,
        extra_domains_dir=extra_domains,
    )
    bad_errors = contract.validate_project(
        proj_bad,
        studio_root=REPO_ROOT,
        extra_domains_dir=extra_domains,
    )
    assert len(bad_errors) == 1
    assert "list[str]" in bad_errors[0]
