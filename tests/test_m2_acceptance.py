"""Milestone 2 端到端验收测试（T12、T16 跨后端热切换、多后端与商业广告领域闭环）。

覆盖范围：
1. T16 跨后端无损热切换：``direct_model``（真实本地 loopback HTTP 端点）锁定 ``shot_01_kf``
   -> 自举冻结引擎并热切换 ``engine_profiles`` 至 ``colab_media`` -> ``mark_stale`` 返回 ``[]``
   且 ``shot_01_kf`` 保留 ``direct_model`` 血缘与 ``v001`` -> ``shot_02_kf`` 在 ``colab_media``
   上执行并同步，验证双镜异构血缘共存。
2. M2 商业广告完整闭环：
   - 3 位领域专家 Skill（``film-commercial-director`` / ``film-art-director`` / ``film-cinematographer``）解析；
   - 受信任 ``domains/film-commercial/validator.py`` 插件自动拦截违禁提示词与非法 overlay 并放行合规项目；
   - ``direct_model`` ``http_api``（真实本地 loopback Gemini 端点 + 请求头凭证）；
   - ``direct_model`` ``host_native`` 委托闭环（``awaiting_host`` -> ``register_output`` -> 可空元数据同步）；
   - T12 ``colab_media`` 混合能力单批次拆分为 2 个串行子批（绝对 CLI 路径、无 ``--high-mem``、唯一 session）。
"""

from __future__ import annotations

import base64
import copy
import json
import re
import struct
import subprocess
import sys
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"
SCRIPTS_DIR = SKILLS_DIR / "studio-orchestrator" / "scripts"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from adapter_loader import (  # noqa: E402
    authorize_run,
    compile_run,
    execute_run,
    register_output,
    sync_run,
)
from adapters.colab_media import ColabMediaAdapter, bootstrap_colab_engines  # noqa: E402
from contract import (  # noqa: E402
    active_stages,
    commit_proposal,
    compute_dependency_hash,
    compute_file_sha256,
    compute_input_hash,
    init_project,
    load_domain,
    mark_stale,
    validate_project,
)
from state_machine import apply_critic_result, apply_review  # noqa: E402
from studio_paths import read_json  # noqa: E402

EXPECTED_SPECIALIST_SKILLS: frozenset[str] = frozenset(
    {
        "film-commercial-director",
        "film-art-director",
        "film-cinematographer",
    }
)


def _make_valid_png(rgb: tuple[int, int, int] = (32, 128, 220)) -> bytes:
    """构造最小合法 4x4 RGB PNG 字节流，用于离线端到端验收。"""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + ctype + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    raw = (b"\x00" + bytes(rgb) * 4) * 4
    idat = zlib.compress(raw)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


class _LocalLoopbackServer:
    """在后台线程启动 ``127.0.0.1:0`` 本地 HTTP 服务并记录收到的请求。"""

    def __init__(
        self,
        handler_fn: Callable[[BaseHTTPRequestHandler, bytes], None],
    ) -> None:
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                with outer._lock:
                    outer.requests.append(
                        {
                            "method": "POST",
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": body,
                        }
                    )
                handler_fn(self, body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _LocalLoopbackServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)


def _send_json(handler: BaseHTTPRequestHandler, code: int, payload: dict[str, Any]) -> None:
    """向本地 HTTP 客户端返回 UTF-8 JSON 响应。"""
    raw = json.dumps(payload).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def _get_unit(project: dict[str, Any], unit_id: str) -> dict[str, Any]:
    """从项目契约中按 ID 获取单元字典。"""
    return next(u for u in project["units"] if u["id"] == unit_id)


def _get_stage(project: dict[str, Any], stage_id: str) -> dict[str, Any]:
    """从项目契约中按 ID 获取阶段字典。"""
    return next(s for s in project["stages"] if s["id"] == stage_id)


def _parse_flag_value(cmd: list[str], flag: str) -> str:
    """从 CLI 参数列表中读取指定标志位的值。"""
    idx = cmd.index(flag)
    return cmd[idx + 1]


def _parse_frontmatter(skill_md: Path) -> dict[str, str]:
    """使用纯标准库解析 ``SKILL.md`` 顶部的 YAML Frontmatter 键值对。"""
    text = skill_md.read_text(encoding="utf-8")
    match = re.match(r"\A---\r?\n(.*?)\r?\n---\r?\n", text, flags=re.DOTALL)
    assert match is not None, f"SKILL.md 缺少合法 YAML Frontmatter: {skill_md}"
    fields: dict[str, str] = {}
    for raw_line in match.group(1).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert ":" in line, f"Frontmatter 行格式非法 ({skill_md}): {raw_line!r}"
        key, val = line.split(":", 1)
        fields[key.strip()] = val.strip().strip('"').strip("'")
    return fields


def _make_commercial_unit(
    unit_id: str,
    *,
    capability: str,
    prompt: str,
    inputs: dict[str, Any] | None = None,
    seed: int | None = 101,
    references: list[str] | None = None,
    overlay: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造无冗余 ``locked`` 布尔字段的商业广告镜头单元。"""
    params: dict[str, Any] = {}
    if seed is not None:
        params["seed"] = seed
    spec_pro: dict[str, Any] = {
        "capability": capability,
        "prompt": prompt,
        "params": params,
    }
    if inputs is not None:
        spec_pro["inputs"] = inputs
    unit: dict[str, Any] = {
        "id": unit_id,
        "stage_id": "keyframe_production",
        "group_id": "scene_01",
        "status": "plan_draft",
        "current_revision": 0,
        "summary_plain": f"{unit_id} 商业广告首帧镜头",
        "dependencies": {
            "global_sections": ["global_style"],
            "subjects": ["hero_watch"],
            "references": list(references or ["ref_watch"]),
        },
        "spec_pro": spec_pro,
        "depends_on": [],
        "artifacts": [],
        "lineage": {},
    }
    if overlay is not None:
        unit["ext"] = {"commercial": {"overlay": overlay}}
    return unit


def _setup_commercial_project_with_refs(
    proj_dir: Path,
    *,
    project_name: str,
    units: list[dict[str, Any]],
) -> dict[str, Any]:
    """初始化 ``film-commercial`` 项目，写入参考图、圣经与待审规划，并返回最新 ``project``。"""
    project, _ = init_project(
        proj_dir,
        project_name=project_name,
        domain_id="film-commercial",
        user_brief_plain="冷调钛金属智能手表 15 秒商业广告首帧",
        studio_root=REPO_ROOT,
    )
    watch_path = proj_dir / "refs" / "watch.png"
    logo_path = proj_dir / "refs" / "brand_logo.png"
    watch_path.write_bytes(_make_valid_png((15, 30, 45)))
    logo_path.write_bytes(_make_valid_png((240, 240, 245)))

    project = commit_proposal(
        proj_dir,
        {
            "scope": "bible",
            "target_id": "root",
            "base_project_revision": project["project_revision"],
            "changes": {
                "global_sections": {
                    "global_style": "minimalist dark studio lighting, crisp metallic reflections, no text"
                },
                "reference_assets": [
                    {
                        "id": "ref_watch",
                        "path": "refs/watch.png",
                        "media_type": "image/png",
                        "role": "hero_subject",
                        "sha256": compute_file_sha256(watch_path),
                    },
                    {
                        "id": "ref_brand_logo",
                        "path": "refs/brand_logo.png",
                        "media_type": "image/png",
                        "role": "brand_overlay",
                        "sha256": compute_file_sha256(logo_path),
                    },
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

    stages = copy.deepcopy(project["stages"])
    for st in stages:
        if st["id"] == "intake":
            st["status"] = "completed"
        elif st["id"] == "plan":
            st["status"] = "awaiting_review"

    return commit_proposal(
        proj_dir,
        {
            "scope": "project",
            "base_project_revision": project["project_revision"],
            "changes": {
                "current_stage_id": "plan",
                "stages": stages,
                "groups": [
                    {
                        "id": "scene_01",
                        "title_plain": "主视觉场次",
                        "spec_pro": {"lighting_rig": "cool soft top key with crisp rim"},
                    }
                ],
                "units": units,
            },
        },
    )


def test_t16_backend_hotswitch_direct_model_to_colab_preserves_locked_lineage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T16：``direct_model`` 锁定镜 1 后热切换至 ``colab_media``，镜 1 血缘保持不变且不标脏，镜 2 走 Colab 同步。"""
    proj_dir = tmp_path / "m2_t16_hotswitch"
    secret = "sk-m2-t16-loopback-secret-42"
    monkeypatch.setenv("TEST_M2_T16_KEY", secret)
    direct_png = _make_valid_png((24, 110, 220))
    colab_png = _make_valid_png((215, 160, 36))

    # 1. 初始化带双镜（文生图 + 单图编辑）的 film-commercial 项目并完成 Gate 1 审批
    project = _setup_commercial_project_with_refs(
        proj_dir,
        project_name="M2 T16 热切换验收",
        units=[
            _make_commercial_unit(
                "shot_01_kf",
                capability="image_generation",
                prompt="macro titanium watch face on obsidian plinth, clean negative space, no text",
                seed=1001,
            ),
            _make_commercial_unit(
                "shot_02_kf",
                capability="single_image_edit",
                prompt="preserve watch silhouette and refine cool rim light, without logo",
                inputs={"image": "refs/watch.png"},
                seed=2002,
            ),
        ],
    )
    apply_review(
        proj_dir,
        {
            "review_id": "rev_0001",
            "gate_id": "gate_1_plan",
            "base_project_revision": project["project_revision"],
            "gate_decision": "approved",
            "global_comment_plain": "方案通过，先出第一镜",
            "unit_decisions": {
                "shot_01_kf": {"action": "approve_plan"},
                "shot_02_kf": {"action": "approve_plan"},
            },
        },
        studio_root=REPO_ROOT,
    )

    def _openai_handler(req: BaseHTTPRequestHandler, body: bytes) -> None:
        del body
        if req.path == "/v1/images/generations":
            _send_json(
                req,
                200,
                {"data": [{"b64_json": base64.b64encode(direct_png).decode("ascii")}]},
            )
        else:
            _send_json(req, 404, {"error": "unexpected_path"})

    # 2. 使用真实本地 loopback direct_model（OpenAI-compatible）执行 shot_01_kf -> 质检 -> 锁版
    with _LocalLoopbackServer(_openai_handler) as srv:
        project = read_json(proj_dir / "project.json")
        direct_profiles = copy.deepcopy(project["engine_profiles"])
        for cap in ("image_generation", "single_image_edit"):
            direct_profiles[cap] = {
                "adapter": "direct_model",
                "execution_mode": "http_api",
                "provider": "openai_compatible",
                "model": "gpt-image-t16",
                "base_url": srv.base_url,
                "api_key_env": "TEST_M2_T16_KEY",
                "alternatives": ["colab_media", "mock_media"],
                "options": {"aspect_ratio": "16:9", "resolution": "1280x720"},
            }
        commit_proposal(
            proj_dir,
            {
                "scope": "project",
                "base_project_revision": project["project_revision"],
                "changes": {"engine_profiles": direct_profiles},
            },
        )

        m1 = compile_run(
            proj_dir,
            stage_id="keyframe_production",
            unit_ids=["shot_01_kf"],
            studio_root=REPO_ROOT,
        )
        run1_id = m1["run_id"]
        assert m1["adapter"] == "direct_model"
        assert [i["unit_id"] for i in m1["items"]] == ["shot_01_kf"]

        authorize_run(proj_dir, run1_id, max_dispatches=1, note="T16 第一镜直连生成授权")
        exec1 = execute_run(proj_dir, run1_id, studio_root=REPO_ROOT)
        assert exec1["status"] == "succeeded"
        assert len(srv.requests) == 1
        assert srv.requests[0]["headers"]["authorization"] == f"Bearer {secret}"

        sync1 = sync_run(proj_dir, run1_id, studio_root=REPO_ROOT)
        assert sync1["published"] == ["shot_01_kf"]

        # 落盘文件不得泄露 API Key
        run1_dir = proj_dir / "work" / "runs" / run1_id
        for sensitive_check in (
            run1_dir / "manifest.json",
            run1_dir / "direct_jobs.json",
            proj_dir / "outputs" / "shot_01_kf" / "v001" / "raw.meta.json",
        ):
            assert secret not in sensitive_check.read_text(encoding="utf-8")

    apply_critic_result(
        proj_dir,
        "shot_01_kf",
        {"passed": True, "score": 0.96, "summary": "表壳质感锐利，留白合规"},
    )
    project = read_json(proj_dir / "project.json")
    apply_review(
        proj_dir,
        {
            "review_id": "rev_0002",
            "gate_id": "gate_2_keyframes",
            "base_project_revision": project["project_revision"],
            "gate_decision": "rework_requested",
            "global_comment_plain": "镜 1 锁定定稿，镜 2 切到 Colab 继续制作",
            "unit_decisions": {
                "shot_01_kf": {"action": "lock", "artifact_revision": 1},
            },
        },
        studio_root=REPO_ROOT,
    )

    project = read_json(proj_dir / "project.json")
    bible = read_json(proj_dir / "assets_bible.json")
    shot1_before = _get_unit(project, "shot_01_kf")
    shot1_lineage_before = copy.deepcopy(shot1_before["lineage"])
    shot1_png_before = (proj_dir / "outputs" / "shot_01_kf" / "v001" / "primary.png").read_bytes()
    assert shot1_before["status"] == "locked"
    assert shot1_before["current_revision"] == 1
    assert shot1_lineage_before["resolved_adapter"] == "direct_model"
    assert shot1_lineage_before["resolved_provider"] == "openai_compatible"
    assert shot1_lineage_before["resolved_model"] == "gpt-image-t16"
    assert shot1_lineage_before["resolved_seed"] is None
    assert shot1_lineage_before["dependency_hash_used"]
    assert shot1_lineage_before["input_hash_used"]
    assert shot1_png_before == direct_png
    assert _get_unit(project, "shot_02_kf")["status"] == "pending"
    assert _get_stage(project, "keyframe_production")["status"] != "approved"

    # 3. 自举冻结 Colab 引擎并将 engine_profiles 热切换至 colab_media
    boot_summary = bootstrap_colab_engines(
        proj_dir,
        capabilities=["image_generation", "single_image_edit"],
        model_overrides={
            "image_generation": "black-forest-labs/FLUX.1-dev",
            "single_image_edit": "black-forest-labs/FLUX.1-Kontext-dev",
        },
        gpu="l4",
        studio_root=REPO_ROOT,
    )
    assert boot_summary["needs_model_config"] is False

    project_after_switch = read_json(proj_dir / "project.json")
    assert project_after_switch["engine_profiles"]["image_generation"]["adapter"] == "colab_media"
    assert project_after_switch["engine_profiles"]["single_image_edit"]["adapter"] == "colab_media"

    # 4. 热切换后依赖指纹不变（仅 input_hash 改变），mark_stale 必须返回空列表且不惊动镜 1
    shot1_switched = _get_unit(project_after_switch, "shot_01_kf")
    assert compute_dependency_hash(proj_dir, project_after_switch, bible, shot1_switched) == (
        shot1_lineage_before["dependency_hash_used"]
    )
    assert compute_input_hash(proj_dir, project_after_switch, bible, shot1_switched) != (
        shot1_lineage_before["input_hash_used"]
    )
    assert mark_stale(proj_dir) == []

    project_after_stale = read_json(proj_dir / "project.json")
    shot1_after_stale = _get_unit(project_after_stale, "shot_01_kf")
    assert shot1_after_stale["status"] == "locked"
    assert shot1_after_stale["lineage"] == shot1_lineage_before

    # 5. 编译并执行剩余待产单元 shot_02_kf（自动跳过已锁定的 shot_01_kf），走 colab_media 同步
    m2 = compile_run(
        proj_dir,
        stage_id="keyframe_production",
        studio_root=REPO_ROOT,
    )
    run2_id = m2["run_id"]
    assert m2["adapter"] == "colab_media"
    assert [i["unit_id"] for i in m2["items"]] == ["shot_02_kf"]

    authorize_run(proj_dir, run2_id, max_dispatches=1, note="T16 第二镜 Colab 渲染授权")

    def _fake_colab_runner(
        self: ColabMediaAdapter,
        cmd: list[str],
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        del self, kwargs
        assert Path(_parse_flag_value(cmd, "--script")).name == "render_image_edit.py"
        out_dir = Path(_parse_flag_value(cmd, "--output-dir"))
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "shot_02_kf.png").write_bytes(colab_png)
        (out_dir / "shot_02_kf.meta.json").write_text(
            json.dumps(
                {
                    "id": "shot_02_kf",
                    "model_id": "black-forest-labs/FLUX.1-Kontext-dev",
                    "gpu_profile": "L4",
                    "seed": 2026,
                    "prompt": "preserve watch silhouette and refine cool rim light, without logo",
                    "full_prompt": "preserve watch silhouette and refine cool rim light, cinematic dark studio",
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

    monkeypatch.setattr(ColabMediaAdapter, "_run_subprocess", _fake_colab_runner)
    exec2 = execute_run(proj_dir, run2_id, studio_root=REPO_ROOT)
    assert exec2["status"] == "succeeded"
    sync2 = sync_run(proj_dir, run2_id, studio_root=REPO_ROOT)
    assert sync2["published"] == ["shot_02_kf"]

    # 6. 校验双镜异构血缘并存且镜 1 资产与元数据完好无损
    final_proj = read_json(proj_dir / "project.json")
    shot1_final = _get_unit(final_proj, "shot_01_kf")
    shot2_final = _get_unit(final_proj, "shot_02_kf")

    assert shot1_final["status"] == "locked"
    assert shot1_final["current_revision"] == 1
    assert shot1_final["lineage"] == shot1_lineage_before
    assert (proj_dir / "outputs" / "shot_01_kf" / "v001" / "primary.png").read_bytes() == shot1_png_before

    assert shot2_final["status"] == "generated"
    assert shot2_final["current_revision"] == 1
    assert shot2_final["lineage"]["resolved_adapter"] == "colab_media"
    assert shot2_final["lineage"]["resolved_provider"] == "colab_l4"
    assert shot2_final["lineage"]["resolved_model"] == "black-forest-labs/FLUX.1-Kontext-dev"
    assert shot2_final["lineage"]["resolved_seed"] == 2026

    shot2_meta = read_json(proj_dir / "outputs" / "shot_02_kf" / "v001" / "meta.json")
    assert shot2_meta["adapter"] == "colab_media"
    assert shot2_meta["provider"] == "colab_l4"
    assert shot2_meta["model"] == "black-forest-labs/FLUX.1-Kontext-dev"
    assert shot2_meta["seed"] == 2026
    assert (
        shot2_meta["full_prompt"]
        == "preserve watch silhouette and refine cool rim light, cinematic dark studio"
    )
    assert (proj_dir / "outputs" / "shot_02_kf" / "v001" / "raw.meta.json").is_file()
    assert (proj_dir / "outputs" / "shot_02_kf" / "v001" / "primary.png").read_bytes() == colab_png

    assert all("locked" not in u for u in final_proj["units"])
    assert validate_project(proj_dir, studio_root=REPO_ROOT) == []


def test_m2_full_commercial_workflow_validator_direct_http_host_native_and_t12(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 M2 完整商业广告工作流：3 位专家 Skill、领域校验插件、direct_model 双模式与 T12 串行分批。"""
    # 1. 验证 domains/film-commercial/domain.json 声明的全部活跃阶段专家 Skill 均可解析且 Frontmatter 合规
    domain = load_domain("film-commercial", studio_root=REPO_ROOT)
    active_declared_skills = {
        skill
        for stage in active_stages(domain)
        for skill in (stage.get("skills") or [])
    }
    assert EXPECTED_SPECIALIST_SKILLS.issubset(active_declared_skills)
    for skill_name in sorted(active_declared_skills):
        skill_md = SKILLS_DIR / skill_name / "SKILL.md"
        assert skill_md.is_file(), f"缺少专家 Skill 文件: {skill_md}"
        frontmatter = _parse_frontmatter(skill_md)
        assert frontmatter.get("name") == skill_name
        assert frontmatter.get("description")

    # 2. 初始化商业广告项目并验证受信任 validator.py 自动拦截违禁 prompt 与非法 overlay
    proj_dir = tmp_path / "m2_full_commercial"
    project = _setup_commercial_project_with_refs(
        proj_dir,
        project_name="M2 商业广告全闭环验收",
        units=[
            _make_commercial_unit(
                "shot_http",
                capability="image_generation",
                prompt="hero watch shot, render brand logo and add price tag",
                seed=11,
                overlay={
                    "logo_ref_id": "unregistered_logo_ref",
                    "in_sec": 4.0,
                    "out_sec": 2.0,
                },
            ),
            _make_commercial_unit(
                "shot_host",
                capability="image_generation",
                prompt="minimalist titanium watch on slate, no text, without logo",
                seed=None,
            ),
            _make_commercial_unit(
                "shot_colab_t2i",
                capability="image_generation",
                prompt="macro titanium bezel lighting study, clean studio backdrop",
                seed=33,
            ),
            _make_commercial_unit(
                "shot_colab_edit",
                capability="single_image_edit",
                prompt="keep product silhouette unchanged with soft rim light, avoid adding watermark",
                inputs={"image": "refs/watch.png"},
                seed=44,
            ),
        ],
    )

    bad_errors = validate_project(proj_dir, studio_root=REPO_ROOT)
    joined_bad = "\n".join(bad_errors)
    assert "shot_http" in joined_bad
    assert "商业广告红线" in joined_bad
    assert "unregistered_logo_ref" in joined_bad
    assert "时间区间非法" in joined_bad

    # 修正 shot_http 的 prompt 与 overlay 后校验必须归零
    project = commit_proposal(
        proj_dir,
        {
            "scope": "unit",
            "target_id": "shot_http",
            "base_project_revision": project["project_revision"],
            "changes": {
                "spec_pro": {
                    "capability": "image_generation",
                    "prompt": "hero watch packshot with lower-third negative space, do not render the logo",
                    "params": {"seed": 11},
                },
                "ext": {
                    "commercial": {
                        "overlay": {
                            "logo_ref_id": "ref_brand_logo",
                            "in_sec": 1.0,
                            "out_sec": 3.5,
                        }
                    }
                },
            },
        },
    )
    assert validate_project(proj_dir, studio_root=REPO_ROOT) == []

    # 审批 Gate 1 使 4 镜进入 pending
    apply_review(
        proj_dir,
        {
            "review_id": "rev_0001",
            "gate_id": "gate_1_plan",
            "base_project_revision": project["project_revision"],
            "gate_decision": "approved",
            "global_comment_plain": "合规方案通过，依次验证三种执行路径",
            "unit_decisions": {
                "shot_http": {"action": "approve_plan"},
                "shot_host": {"action": "approve_plan"},
                "shot_colab_t2i": {"action": "approve_plan"},
                "shot_colab_edit": {"action": "approve_plan"},
            },
        },
        studio_root=REPO_ROOT,
    )

    # 3. 验证 direct_model http_api 模式（真实本地 loopback Gemini 端点 + 请求头 API Key）
    gemini_secret = "AIzaSy-m2-acceptance-secret-999"
    monkeypatch.setenv("TEST_M2_GEMINI_KEY", gemini_secret)
    gemini_png = _make_valid_png((200, 120, 40))

    def _gemini_handler(req: BaseHTTPRequestHandler, body: bytes) -> None:
        del body
        _send_json(
            req,
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "inlineData": {
                                        "mimeType": "image/png",
                                        "data": base64.b64encode(gemini_png).decode("ascii"),
                                    }
                                }
                            ]
                        }
                    }
                ]
            },
        )

    with _LocalLoopbackServer(_gemini_handler) as srv:
        project = read_json(proj_dir / "project.json")
        http_profiles = copy.deepcopy(project["engine_profiles"])
        http_profiles["image_generation"] = {
            "adapter": "direct_model",
            "execution_mode": "http_api",
            "provider": "gemini_image",
            "model": "gemini-2.5-flash-image",
            "base_url": srv.base_url,
            "api_key_env": "TEST_M2_GEMINI_KEY",
            "alternatives": ["colab_media", "mock_media"],
        }
        commit_proposal(
            proj_dir,
            {
                "scope": "project",
                "base_project_revision": project["project_revision"],
                "changes": {"engine_profiles": http_profiles},
            },
        )
        m_http = compile_run(
            proj_dir,
            stage_id="keyframe_production",
            unit_ids=["shot_http"],
            studio_root=REPO_ROOT,
        )
        authorize_run(proj_dir, m_http["run_id"], max_dispatches=1, note="M2 Gemini HTTP 验收")
        exec_http = execute_run(proj_dir, m_http["run_id"], studio_root=REPO_ROOT)
        assert exec_http["status"] == "succeeded"
        assert len(srv.requests) == 1
        assert srv.requests[0]["path"] == "/v1beta/models/gemini-2.5-flash-image:generateContent"
        assert "?" not in srv.requests[0]["path"]
        assert srv.requests[0]["headers"]["x-goog-api-key"] == gemini_secret
        assert sync_run(proj_dir, m_http["run_id"], studio_root=REPO_ROOT)["published"] == ["shot_http"]

        http_meta_text = (proj_dir / "outputs" / "shot_http" / "v001" / "raw.meta.json").read_text(
            encoding="utf-8"
        )
        assert gemini_secret not in http_meta_text

    proj_after_http = read_json(proj_dir / "project.json")
    http_unit = _get_unit(proj_after_http, "shot_http")
    assert http_unit["lineage"]["resolved_adapter"] == "direct_model"
    assert http_unit["lineage"]["resolved_provider"] == "gemini_image"
    assert http_unit["lineage"]["resolved_model"] == "gemini-2.5-flash-image"
    assert http_unit["lineage"]["resolved_seed"] is None

    # 4. 验证 direct_model host_native 委托模式（awaiting_host -> register_output -> 可空 seed/model 同步）
    host_profiles = copy.deepcopy(proj_after_http["engine_profiles"])
    host_profiles["image_generation"] = {
        "adapter": "direct_model",
        "execution_mode": "host_native",
        "alternatives": ["colab_media", "mock_media"],
        "options": {"aspect_ratio": "16:9"},
    }
    commit_proposal(
        proj_dir,
        {
            "scope": "project",
            "base_project_revision": proj_after_http["project_revision"],
            "changes": {"engine_profiles": host_profiles},
        },
    )
    m_host = compile_run(
        proj_dir,
        stage_id="keyframe_production",
        unit_ids=["shot_host"],
        studio_root=REPO_ROOT,
    )
    run_host_id = m_host["run_id"]
    delegation_path = proj_dir / "work" / "runs" / run_host_id / "host_delegation.json"
    assert delegation_path.is_file()
    delegation = read_json(delegation_path)
    assert delegation["execution_mode"] == "host_native"
    assert "studio_cli.py register-output" in "\n".join(delegation["jobs"][0]["register_commands"])

    authorize_run(proj_dir, run_host_id, max_dispatches=1, note="M2 host_native 委托验收")
    exec_host = execute_run(proj_dir, run_host_id, studio_root=REPO_ROOT)
    assert exec_host["status"] == "awaiting_host"

    host_png_bytes = _make_valid_png((170, 175, 185))
    host_png_src = tmp_path / "host_native_output.png"
    host_png_src.write_bytes(host_png_bytes)
    register_output(
        proj_dir,
        run_host_id,
        "shot_host",
        "primary",
        host_png_src,
        seed=None,
        model=None,
        provider="host",
    )
    assert sync_run(proj_dir, run_host_id, studio_root=REPO_ROOT)["published"] == ["shot_host"]

    host_meta = read_json(proj_dir / "outputs" / "shot_host" / "v001" / "meta.json")
    assert host_meta["adapter"] == "direct_model"
    assert host_meta["provider"] == "host"
    assert host_meta["model"] is None
    assert host_meta["seed"] is None
    assert (proj_dir / "outputs" / "shot_host" / "v001" / "primary.png").read_bytes() == host_png_bytes

    proj_after_host = read_json(proj_dir / "project.json")
    host_lineage = _get_unit(proj_after_host, "shot_host")["lineage"]
    assert host_lineage["resolved_adapter"] == "direct_model"
    assert host_lineage["resolved_provider"] == "host"
    assert host_lineage["resolved_model"] is None
    assert host_lineage["resolved_seed"] is None

    # 5. 验证 T12 colab_media 混合能力单批次拆分为 2 个串行子批且 CLI 路径全绝对
    bootstrap_colab_engines(
        proj_dir,
        capabilities=["image_generation", "single_image_edit"],
        model_overrides={
            "image_generation": "black-forest-labs/FLUX.1-dev",
            "single_image_edit": "black-forest-labs/FLUX.1-Kontext-dev",
        },
        gpu="l4",
        studio_root=REPO_ROOT,
    )
    # 切换后端不应将已生成的 direct_model 镜头标脏
    assert mark_stale(proj_dir) == []

    m_t12 = compile_run(
        proj_dir,
        stage_id="keyframe_production",
        studio_root=REPO_ROOT,
    )
    run_t12_id = m_t12["run_id"]
    run_t12_dir = proj_dir / "work" / "runs" / run_t12_id
    assert m_t12["adapter"] == "colab_media"
    assert [i["unit_id"] for i in m_t12["items"]] == ["shot_colab_t2i", "shot_colab_edit"]

    batches_doc = read_json(run_t12_dir / "colab_batches.json")
    assert [b["script_id"] for b in batches_doc["batches"]] == [
        "render_images",
        "render_image_edit",
    ]
    tasks_t2i = read_json(run_t12_dir / "tasks.render_images.json")
    tasks_edit = read_json(run_t12_dir / "tasks.render_image_edit.json")
    assert tasks_t2i["images"][0]["overwrite"] is True
    assert tasks_edit["images"][0]["overwrite"] is True
    assert tasks_edit["images"][0]["image"] == "refs/watch.png"
    assert "ref_image" not in tasks_edit["images"][0]
    assert "ref_images" not in tasks_edit["images"][0]

    authorize_run(proj_dir, run_t12_id, max_dispatches=2, note="M2 T12 混合能力串行分批验收")

    # dry_run 核验所有路径绝对、禁用 --high-mem、唯一 session 且不拉起子进程
    spawned: list[list[str]] = []
    monkeypatch.setattr(
        ColabMediaAdapter,
        "_run_subprocess",
        lambda self, cmd, **kwargs: spawned.append(cmd),
    )
    dry_res = execute_run(proj_dir, run_t12_id, dry_run=True, studio_root=REPO_ROOT)
    assert dry_res["status"] == "dry_run"
    assert spawned == []
    assert len(dry_res["commands"]) == 2
    sessions: list[str] = []
    for cmd in dry_res["commands"]:
        assert "--high-mem" not in cmd
        assert _parse_flag_value(cmd, "--gpu") == "l4"
        for flag in ("--project-dir", "--script", "--tasks", "--requirements", "--output-dir"):
            assert Path(_parse_flag_value(cmd, flag)).is_absolute(), f"{flag} 必须为绝对路径: {cmd}"
        sessions.append(_parse_flag_value(cmd, "--session"))
    assert len(set(sessions)) == 2

    # 模拟严格串行执行并验证元数据归一化与 raw.meta.json 保留
    events: list[str] = []
    t12_t2i_png = _make_valid_png((10, 180, 150))
    t12_edit_png = _make_valid_png((140, 60, 210))

    def _fake_t12_runner(
        self: ColabMediaAdapter,
        cmd: list[str],
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        del self, kwargs
        script_name = Path(_parse_flag_value(cmd, "--script")).name
        out_dir = Path(_parse_flag_value(cmd, "--output-dir"))
        out_dir.mkdir(parents=True, exist_ok=True)
        events.append(f"start:{script_name}")
        if script_name == "render_images.py":
            (out_dir / "shot_colab_t2i.png").write_bytes(t12_t2i_png)
            (out_dir / "shot_colab_t2i.meta.json").write_text(
                json.dumps(
                    {
                        "id": "shot_colab_t2i",
                        "model_id": "black-forest-labs/FLUX.1-dev",
                        "gpu_profile": "L4",
                        "seed": 3301,
                        "prompt": "macro titanium bezel lighting study, clean studio backdrop",
                        "full_prompt": "macro titanium bezel lighting study, clean studio backdrop, editorial",
                    }
                ),
                encoding="utf-8",
            )
        elif script_name == "render_image_edit.py":
            (out_dir / "shot_colab_edit.png").write_bytes(t12_edit_png)
            (out_dir / "shot_colab_edit.meta.json").write_text(
                json.dumps(
                    {
                        "id": "shot_colab_edit",
                        "model_id": "black-forest-labs/FLUX.1-Kontext-dev",
                        "gpu_profile": "L4",
                        "seed": 4401,
                        "prompt": "keep product silhouette unchanged with soft rim light, avoid adding watermark",
                        "full_prompt": "keep product silhouette unchanged with soft rim light, photorealistic",
                    }
                ),
                encoding="utf-8",
            )
        events.append(f"end:{script_name}")
        return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

    monkeypatch.setattr(ColabMediaAdapter, "_run_subprocess", _fake_t12_runner)
    exec_t12 = execute_run(proj_dir, run_t12_id, studio_root=REPO_ROOT)
    assert exec_t12["status"] == "succeeded"
    assert events == [
        "start:render_images.py",
        "end:render_images.py",
        "start:render_image_edit.py",
        "end:render_image_edit.py",
    ]

    sync_t12 = sync_run(proj_dir, run_t12_id, studio_root=REPO_ROOT)
    assert sync_t12["published"] == ["shot_colab_t2i", "shot_colab_edit"]

    meta_t2i = read_json(proj_dir / "outputs" / "shot_colab_t2i" / "v001" / "meta.json")
    assert meta_t2i["model"] == "black-forest-labs/FLUX.1-dev"
    assert meta_t2i["provider"] == "colab_l4"
    assert meta_t2i["seed"] == 3301
    assert meta_t2i["full_prompt"].endswith("editorial")
    assert (proj_dir / "outputs" / "shot_colab_t2i" / "v001" / "raw.meta.json").is_file()

    meta_edit = read_json(proj_dir / "outputs" / "shot_colab_edit" / "v001" / "meta.json")
    assert meta_edit["model"] == "black-forest-labs/FLUX.1-Kontext-dev"
    assert meta_edit["provider"] == "colab_l4"
    assert meta_edit["seed"] == 4401
    assert meta_edit["full_prompt"].endswith("photorealistic")
    assert (proj_dir / "outputs" / "shot_colab_edit" / "v001" / "raw.meta.json").is_file()

    # 6. 最终全项目校验零错误且零标脏
    assert mark_stale(proj_dir) == []
    assert validate_project(proj_dir, studio_root=REPO_ROOT) == []
