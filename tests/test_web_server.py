"""Task 7 单元测试：零依赖本地被动 Web 预览面板与安全边界（T13、T14）。"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"
VIEWER_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "viewer"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from contract import init_project  # noqa: E402
from studio_paths import atomic_write_json, read_json  # noqa: E402
import web_server  # noqa: E402


def _make_sample_project(project_dir: Path, name: str = "demo_proj") -> dict[str, Any]:
    """初始化标准测试项目并写入少量演示分组、单元与产物。"""
    project, _bible = init_project(
        project_dir,
        project_name=name,
        domain_id="film-commercial",
        user_brief_plain="给钛金属智能手表制作 15 秒广告片",
        studio_root=REPO_ROOT,
    )
    return project


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    host_override: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """使用标准库 http.client 发送原始路径请求，避免客户端自动折叠 '..'。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        req_headers: dict[str, str] = {}
        if host_override is not None:
            req_headers["Host"] = host_override
        else:
            req_headers["Host"] = f"127.0.0.1:{port}"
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
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def _auth_headers(port: int, token: str, *, origin: str | None = None) -> dict[str, str]:
    """构造带合法 Origin 与 X-Studio-Token 的 JSON 写请求头。"""
    return {
        "Content-Type": "application/json",
        "Origin": origin if origin is not None else f"http://127.0.0.1:{port}",
        "X-Studio-Token": token,
    }


def _json_bytes(payload: dict[str, Any]) -> bytes:
    """将字典序列化为 UTF-8 JSON 字节流。"""
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def test_t13_two_projects_isolated_ports_tokens_and_uploads(tmp_path: Path) -> None:
    """T13：双项目各自独立端口与令牌，上传严格隔离且跨项目令牌写入被 403 拒绝。"""
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    _make_sample_project(proj_a, name="proj_a")
    _make_sample_project(proj_b, name="proj_b")

    handle_a = web_server.start_background_server(proj_a, studio_root=REPO_ROOT)
    handle_b = web_server.start_background_server(proj_b, studio_root=REPO_ROOT)
    try:
        assert handle_a.port != handle_b.port
        assert handle_a.token != handle_b.token
        assert handle_a.url == f"http://127.0.0.1:{handle_a.port}/"
        assert handle_b.url == f"http://127.0.0.1:{handle_b.port}/"

        # 确认 work/server.json 已写入对应元数据
        meta_a = read_json(proj_a / "work" / "server.json")
        meta_b = read_json(proj_b / "work" / "server.json")
        assert meta_a["port"] == handle_a.port
        assert meta_a["token"] == handle_a.token
        assert meta_b["port"] == handle_b.port
        assert meta_b["token"] == handle_b.token

        png_bytes = b"\x89PNG\r\n\x1a\nfake-watch-front-image"
        expected_sha = "sha256:" + hashlib.sha256(png_bytes).hexdigest()
        upload_payload = {
            "filename": "../../evil_name.png",
            "media_type": "image/png",
            "role": "hero_subject",
            "user_note": "产品正面实拍",
            "content_base64": base64.b64encode(png_bytes).decode("ascii"),
        }

        # 向项目 A 上传成功
        status, _hdrs, body = _http_request(
            handle_a.port,
            "POST",
            "/api/upload",
            headers=_auth_headers(handle_a.port, handle_a.token),
            body=_json_bytes(upload_payload),
        )
        assert status == 200
        created = json.loads(body.decode("utf-8"))
        assert created["id"].startswith("asset_")
        assert created["path"].startswith("refs/asset_") and created["path"].endswith(".png")
        assert "evil_name" not in created["path"]
        assert created["media_type"] == "image/png"
        assert created["sha256"] == expected_sha
        assert created["role"] == "hero_subject"
        assert created["user_note"] == "产品正面实拍"

        # 项目 A refs/ 与 work/intake.json 已落盘，项目 B 完全未受影响
        assert (proj_a / created["path"]).read_bytes() == png_bytes
        intake_a = read_json(proj_a / "work" / "intake.json")
        assert len(intake_a["items"]) == 1
        assert intake_a["items"][0]["id"] == created["id"]
        assert not (proj_b / "work" / "intake.json").exists()
        assert list((proj_b / "refs").iterdir()) == []

        # 使用项目 A 的 token 向项目 B 写入必须被拒绝（403）
        cross_status, _hdrs, _body = _http_request(
            handle_b.port,
            "POST",
            "/api/upload",
            headers=_auth_headers(handle_b.port, handle_a.token),
            body=_json_bytes(upload_payload),
        )
        assert cross_status == 403
        assert not (proj_b / "work" / "intake.json").exists()
        assert list((proj_b / "refs").iterdir()) == []
    finally:
        handle_a.stop()
        handle_b.stop()

    assert not (proj_a / "work" / "server.json").exists()
    assert not (proj_b / "work" / "server.json").exists()


def test_t14_security_boundary_blocks_traversal_and_unauthorized_writes(tmp_path: Path) -> None:
    """T14：拦截目录穿越、敏感文件直读、缺令牌/恶意 Origin 写入，并校验合法审批归档。"""
    outside_secret = tmp_path / "outside.txt"
    outside_secret.write_text("TOP-SECRET-OUTSIDE", encoding="utf-8")

    proj_dir = tmp_path / "sec_proj"
    _make_sample_project(proj_dir, name="sec_proj")
    unreg_deliv = proj_dir / "deliverables" / "secret_draft.txt"
    unreg_deliv.write_text("not registered", encoding="utf-8")

    handle = web_server.start_background_server(proj_dir, studio_root=REPO_ROOT)
    try:
        # 路径穿越与敏感路径全部拒绝
        forbidden_paths = [
            "/files/refs/../../outside.txt",
            "/files/refs/%2e%2e/%2e%2e/outside.txt",
            "/files/refs/..%2f..%2foutside.txt",
            "/files/outputs/%2e%2e/project.json",
            "/project.json",
            "/assets_bible.json",
            "/work/server.json",
            "/files/deliverables/secret_draft.txt",
        ]
        for path in forbidden_paths:
            status, _hdrs, data = _http_request(handle.port, "GET", path)
            assert status in (400, 403, 404), f"路径 {path!r} 返回了意外状态码 {status}"
            assert b"TOP-SECRET-OUTSIDE" not in data
            assert handle.token.encode("utf-8") not in data

        # Host 校验拒绝 DNS rebinding
        bad_host_status, _hdrs, _data = _http_request(
            handle.port, "GET", "/", host_override="evil.example:80"
        )
        assert bad_host_status == 403

        review_body = _json_bytes(
            {
                "gate_id": "gate_1_plan",
                "base_project_revision": 1,
                "gate_decision": "approved",
                "global_comment_plain": "方案看起来不错",
                "unit_decisions": {},
            }
        )

        # 无 X-Studio-Token 写请求 -> 403
        no_token_status, _hdrs, _data = _http_request(
            handle.port,
            "POST",
            "/api/review",
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{handle.port}",
            },
            body=review_body,
        )
        assert no_token_status == 403

        # 恶意 Origin 写请求 -> 403
        evil_origin_status, _hdrs, _data = _http_request(
            handle.port,
            "POST",
            "/api/review",
            headers=_auth_headers(
                handle.port, handle.token, origin="https://evil.example"
            ),
            body=review_body,
        )
        assert evil_origin_status == 403

        # 合法审批提交 -> 写入不可变归档与 review.json 副本并返回标准唤醒指令
        ok_status, _hdrs, ok_data = _http_request(
            handle.port,
            "POST",
            "/api/review",
            headers=_auth_headers(handle.port, handle.token),
            body=review_body,
        )
        assert ok_status == 200
        res = json.loads(ok_data.decode("utf-8"))
        assert res["review_id"] == "rev_0001"
        assert res["gate_id"] == "gate_1_plan"
        assert (
            res["copy_instruction"]
            == "已提交 gate_1_plan 审核，请读取审批记录 rev_0001 并继续处理"
        )

        archive_path = proj_dir / "reviews" / "rev_0001.json"
        latest_path = proj_dir / "review.json"
        assert archive_path.is_file()
        assert latest_path.is_file()
        assert read_json(archive_path) == read_json(latest_path)
        assert read_json(archive_path)["base_project_revision"] == 1

        # 再次提交自动递增为 rev_0002 且不覆盖 rev_0001
        ok_status_2, _hdrs, ok_data_2 = _http_request(
            handle.port,
            "POST",
            "/api/review",
            headers=_auth_headers(handle.port, handle.token),
            body=review_body,
        )
        assert ok_status_2 == 200
        res2 = json.loads(ok_data_2.decode("utf-8"))
        assert res2["review_id"] == "rev_0002"
        assert archive_path.is_file()
        assert (proj_dir / "reviews" / "rev_0002.json").is_file()
    finally:
        handle.stop()


def test_web_api_state_and_registered_deliverable_download(tmp_path: Path) -> None:
    """GET /api/state 不泄露密钥；仅已登记 deliverables 可下载，未登记文件返回 403。"""
    proj_dir = tmp_path / "state_proj"
    project = _make_sample_project(proj_dir, name="state_proj")

    reg_file = proj_dir / "deliverables" / "state_proj_final_v001.txt"
    reg_file.write_text("official deliverable", encoding="utf-8")
    unreg_file = proj_dir / "deliverables" / "unregistered_v001.txt"
    unreg_file.write_text("should be blocked", encoding="utf-8")

    # 故意在 spec_pro / engine_profiles / lineage 注入敏感字段验证脱敏
    project["engine_profiles"]["image_generation"]["api_key"] = "sk-should-not-leak"
    project["units"] = [
        {
            "id": "shot_01",
            "group_id": "sc_01",
            "stage_id": "keyframe_production",
            "status": "critic_passed",
            "current_revision": 1,
            "summary_plain": "首帧特写镜头",
            "artifacts": [],
            "spec_pro": {
                "capability": "image_generation",
                "prompt": "macro watch",
                "api_key": "sk-unit-secret",
                "nested": {"auth_token": "tok-unit-secret", "seed": 42},
            },
            "lineage": {
                "pre_stale_status": None,
                "critic_report": {"passed": True, "summary_plain": "质量优秀"},
                "access_key": "ak-leak-test",
            },
        }
    ]
    project["deliverables"] = [
        {
            "id": "final",
            "title_plain": "最终交付包",
            "path": "deliverables/state_proj_final_v001.txt",
            "media_type": "text/plain",
        }
    ]
    atomic_write_json(proj_dir / "project.json", project)

    handle = web_server.start_background_server(proj_dir, studio_root=REPO_ROOT)
    try:
        status, hdrs, raw = _http_request(handle.port, "GET", "/api/state")
        assert status == 200
        assert hdrs.get("x-content-type-options") == "nosniff"
        raw_text = raw.decode("utf-8")
        assert "sk-should-not-leak" not in raw_text
        assert "sk-unit-secret" not in raw_text
        assert "tok-unit-secret" not in raw_text
        assert "ak-leak-test" not in raw_text
        assert handle.token not in raw_text

        state = json.loads(raw_text)
        assert state["project_name"] == "state_proj"
        assert state["project_revision"] == 1
        assert state["domain"]["display_name"] == "产品广告短片"
        assert state["domain"]["unit_label"] == "镜头"
        assert state["domain"]["group_label"] == "场次"
        assert len(state["units"]) == 1
        assert state["units"][0]["spec_pro"]["nested"] == {"seed": 42}
        assert state["units"][0]["lineage"]["critic_report"]["passed"] is True

        # 已登记交付物 -> 200
        ok_dl_status, ok_dl_hdrs, ok_dl_body = _http_request(
            handle.port, "GET", "/files/deliverables/state_proj_final_v001.txt"
        )
        assert ok_dl_status == 200
        assert ok_dl_body == b"official deliverable"
        assert ok_dl_hdrs.get("x-content-type-options") == "nosniff"

        # 未登记交付物 -> 403
        blocked_dl_status, _hdrs, _body = _http_request(
            handle.port, "GET", "/files/deliverables/unregistered_v001.txt"
        )
        assert blocked_dl_status == 403
    finally:
        handle.stop()


def test_web_viewer_static_assets_served_and_no_unsafe_innerhtml(tmp_path: Path) -> None:
    """GET /、styles.css、app.js 返回 200，注入令牌 meta 且 app.js 不含 .innerHTML。"""
    proj_dir = tmp_path / "static_proj"
    _make_sample_project(proj_dir, name="static_proj")

    handle = web_server.start_background_server(proj_dir, studio_root=REPO_ROOT)
    try:
        idx_status, idx_hdrs, idx_body = _http_request(handle.port, "GET", "/")
        assert idx_status == 200
        assert "text/html" in idx_hdrs.get("content-type", "")
        html = idx_body.decode("utf-8")
        assert f'<meta name="studio-token" content="{handle.token}">' in html

        css_status, css_hdrs, css_body = _http_request(
            handle.port, "GET", "/static/styles.css"
        )
        assert css_status == 200
        assert "text/css" in css_hdrs.get("content-type", "")
        assert len(css_body) > 0

        js_status, js_hdrs, js_body = _http_request(
            handle.port, "GET", "/static/app.js"
        )
        assert js_status == 200
        assert "javascript" in js_hdrs.get("content-type", "")
        js_text = js_body.decode("utf-8")
        assert ".innerHTML" not in js_text
        assert "outerHTML" not in js_text
        assert "insertAdjacentHTML" not in js_text
        assert "document.write" not in js_text
    finally:
        handle.stop()

    assert not (VIEWER_DIR / "index.html").read_text(encoding="utf-8").find("studio-token") == -1


def test_web_review_stale_revision_returns_409(tmp_path: Path) -> None:
    """提交过期或非整数 base_project_revision 的审批必须返回 409 Conflict。"""
    proj_dir = tmp_path / "conflict_proj"
    _make_sample_project(proj_dir, name="conflict_proj")

    handle = web_server.start_background_server(proj_dir, studio_root=REPO_ROOT)
    try:
        for bad_rev in (0, 999, "1", True):
            status, _hdrs, data = _http_request(
                handle.port,
                "POST",
                "/api/review",
                headers=_auth_headers(handle.port, handle.token),
                body=_json_bytes(
                    {
                        "gate_id": "gate_1_plan",
                        "base_project_revision": bad_rev,
                        "gate_decision": "approved",
                        "global_comment_plain": "过期提交",
                        "unit_decisions": {},
                    }
                ),
            )
            assert status == 409, f"base_project_revision={bad_rev!r} 应返回 409，实际 {status}"
            assert "error" in json.loads(data.decode("utf-8"))
        assert not (proj_dir / "review.json").exists()
    finally:
        handle.stop()


def test_web_upload_rejects_disallowed_mime_and_oversize(tmp_path: Path) -> None:
    """上传接口应拒绝非白名单 MIME 类型及超过 20MB 限制的请求。"""
    proj_dir = tmp_path / "upload_guard_proj"
    _make_sample_project(proj_dir, name="upload_guard_proj")

    handle = web_server.start_background_server(proj_dir, studio_root=REPO_ROOT)
    try:
        bad_mime_status, _hdrs, _body = _http_request(
            handle.port,
            "POST",
            "/api/upload",
            headers=_auth_headers(handle.port, handle.token),
            body=_json_bytes(
                {
                    "filename": "payload.html",
                    "media_type": "text/html",
                    "role": "reference",
                    "user_note": "不允许的类型",
                    "content_base64": base64.b64encode(b"<script>alert(1)</script>").decode(
                        "ascii"
                    ),
                }
            ),
        )
        assert bad_mime_status in (400, 415)

        oversize_headers = _auth_headers(handle.port, handle.token)
        oversize_headers["Content-Length"] = str(21 * 1024 * 1024)
        oversize_status, _hdrs, _body = _http_request(
            handle.port,
            "POST",
            "/api/upload",
            headers=oversize_headers,
            body=b"",
        )
        assert oversize_status == 413
    finally:
        handle.stop()


def test_web_server_status_reuse_stop_and_idle_timeout(tmp_path: Path) -> None:
    """校验 get_server_status、run_server_blocking 复用、stop_running_server 与空闲超时退出。"""
    proj_dir = tmp_path / "lifecycle_proj"
    _make_sample_project(proj_dir, name="lifecycle_proj")

    assert web_server.get_server_status(proj_dir)["running"] is False

    handle = web_server.start_background_server(
        proj_dir, idle_timeout_sec=60.0, studio_root=REPO_ROOT
    )
    try:
        st = web_server.get_server_status(proj_dir)
        assert st["running"] is True
        assert st["port"] == handle.port
        assert st["url"] == handle.url
        assert "token" not in st

        # 复用存活实例应立即返回且不启动新端口
        reused = web_server.run_server_blocking(proj_dir, studio_root=REPO_ROOT)
        assert reused["running"] is True
        assert reused["port"] == handle.port
        assert reused.get("reused") is True

        # stop_running_server 通过鉴权 /api/shutdown 平滑关闭
        stop_res = web_server.stop_running_server(proj_dir)
        assert stop_res["stopped"] is True
        assert web_server.get_server_status(proj_dir)["running"] is False
    finally:
        handle.stop()

    # 空闲超时自动关闭验证
    idle_proj = tmp_path / "idle_proj"
    _make_sample_project(idle_proj, name="idle_proj")
    result_holder: dict[str, Any] = {}

    def _run_idle() -> None:
        result_holder["res"] = web_server.run_server_blocking(
            idle_proj, idle_timeout_sec=0.35, studio_root=REPO_ROOT
        )

    th = threading.Thread(target=_run_idle, daemon=True)
    th.start()
    th.join(timeout=5.0)
    assert not th.is_alive()
    assert result_holder["res"]["running"] is False
    assert result_holder["res"]["reason"] == "idle_timeout"
    assert not (idle_proj / "work" / "server.json").exists()


def test_sigterm_handler_defers_stop_without_calling_stop_in_signal_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIGTERM 处理器只能置位退出标志，严禁在信号上下文直接调用 handle.stop()。"""
    import signal

    proj_dir = tmp_path / "sigterm_proj"
    _make_sample_project(proj_dir, name="sigterm_proj")

    captured: dict[str, Any] = {}
    real_signal = signal.signal
    orig_stop = web_server.StudioServerHandle.stop
    in_handler = {"flag": False}
    stop_called_in_handler = {"flag": False}

    def _fake_signal(sig: int, handler: Any) -> Any:
        if sig == signal.SIGTERM and callable(handler):
            captured["handler"] = handler
            return signal.SIG_DFL
        return real_signal(sig, handler)

    def _spy_stop(self: web_server.StudioServerHandle, *, reason: str = "stopped") -> None:
        if in_handler["flag"]:
            stop_called_in_handler["flag"] = True
        orig_stop(self, reason=reason)

    monkeypatch.setattr(signal, "signal", _fake_signal)
    monkeypatch.setattr(web_server.StudioServerHandle, "stop", _spy_stop)

    # 在后台线程异步触发被捕获的信号处理器，验证主等待循环能安全接管停机
    def _trigger_later() -> None:
        deadline = time.monotonic() + 3.0
        while "handler" not in captured and time.monotonic() < deadline:
            time.sleep(0.02)
        assert "handler" in captured
        in_handler["flag"] = True
        try:
            captured["handler"](signal.SIGTERM, None)
        finally:
            in_handler["flag"] = False

    trigger = threading.Thread(target=_trigger_later, daemon=True)
    trigger.start()
    result = web_server.run_server_blocking(
        proj_dir, idle_timeout_sec=30.0, studio_root=REPO_ROOT
    )
    trigger.join(timeout=2.0)

    assert stop_called_in_handler["flag"] is False
    assert result["running"] is False
    assert result["reason"] == "signal_term"
    assert not (proj_dir / "work" / "server.json").exists()


def test_viewer_app_js_regression_guards() -> None:
    """前端回归校验：fileInput 独立于 dropzone、切换阶段重置复制栏且交互不触发整页重绘。"""
    js_text = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")
    assert "dropzone.appendChild(fileInput)" not in js_text
    assert "formCol.appendChild(fileInput)" in js_text
    assert "e.target !== fileInput" in js_text
    assert "e.stopPropagation()" in js_text
    assert "updateDecisionChipClasses(" in js_text
    assert "resetCopyPanel()" in js_text
    assert "btn-rework-active" in js_text
    assert "已标记定向返工" in js_text
    assert "取消对该项定向返工" in js_text
    assert "reconcileDraftDecisions(" in js_text
    assert "unit_status" in js_text
    assert 'entry.action !== "keep"' in js_text
    assert 'dec.action === "keep"' in js_text
    assert ".innerHTML" not in js_text


def test_web_review_enforces_cross_gate_action_boundaries(tmp_path: Path) -> None:
    """Web 审批接口应拦截跨门禁非法动作，并允许 Gate 1 提交 revise_plan/rework。"""
    proj_dir = tmp_path / "gate_guard_proj"
    _make_sample_project(proj_dir, name="gate_guard_proj")

    handle = web_server.start_background_server(proj_dir, studio_root=REPO_ROOT)
    try:
        for forbidden_action in ("lock", "accept_stale"):
            status, _hdrs, _data = _http_request(
                handle.port,
                "POST",
                "/api/review",
                headers=_auth_headers(handle.port, handle.token),
                body=_json_bytes(
                    {
                        "gate_id": "gate_1_plan",
                        "base_project_revision": 1,
                        "gate_decision": "changes_requested",
                        "unit_decisions": {
                            "shot_01": {"action": forbidden_action, "artifact_revision": 0}
                        },
                    }
                ),
            )
            assert status == 400, f"Gate 1 应拒绝 {forbidden_action!r}，实际 {status}"

        for forbidden_g2_action in ("approve_plan", "revise_plan"):
            status, _hdrs, _data = _http_request(
                handle.port,
                "POST",
                "/api/review",
                headers=_auth_headers(handle.port, handle.token),
                body=_json_bytes(
                    {
                        "gate_id": "gate_2_keyframes",
                        "base_project_revision": 1,
                        "gate_decision": "changes_requested",
                        "unit_decisions": {
                            "shot_01": {"action": forbidden_g2_action}
                        },
                    }
                ),
            )
            assert status == 400, f"Gate 2 应拒绝 {forbidden_g2_action!r}，实际 {status}"

        ok_status, _hdrs, ok_data = _http_request(
            handle.port,
            "POST",
            "/api/review",
            headers=_auth_headers(handle.port, handle.token),
            body=_json_bytes(
                {
                    "gate_id": "gate_1_plan",
                    "base_project_revision": 1,
                    "gate_decision": "rework_requested",
                    "unit_decisions": {
                        "shot_01": {"action": "revise_plan", "comment_plain": "调整构图"},
                        "shot_02": {"action": "rework", "comment_plain": "调整灯光"},
                    },
                }
            ),
        )
        assert ok_status == 200
        res = json.loads(ok_data.decode("utf-8"))
        saved = read_json(proj_dir / "reviews" / f"{res['review_id']}.json")
        assert saved["unit_decisions"]["shot_01"]["action"] == "revise_plan"
        assert saved["unit_decisions"]["shot_02"]["action"] == "rework"
    finally:
        handle.stop()


def test_viewer_app_js_draft_reconciliation_and_locked_non_emission() -> None:
    """使用 Node 最小 DOM 桩运行真实 app.js，验证已锁定默认不提交与刷新对账清理过期草稿。"""
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("当前环境未安装 node")

    app_js_path = (VIEWER_DIR / "app.js").resolve()
    node_script = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

function makeNode(tag) {
  return {
    tagName: String(tag || "div").toUpperCase(),
    className: "",
    textContent: "",
    value: "",
    type: "",
    name: "",
    checked: false,
    disabled: false,
    placeholder: "",
    rows: 0,
    href: "",
    src: "",
    alt: "",
    rel: "",
    target: "",
    children: [],
    listeners: {},
    attributes: {},
    classList: {
      _set() { return new Set((this.owner.className || "").split(/\s+/).filter(Boolean)); },
      add(c) { const s = this._set(); s.add(c); this.owner.className = Array.from(s).join(" "); },
      remove(c) { const s = this._set(); s.delete(c); this.owner.className = Array.from(s).join(" "); },
      toggle(c, force) {
        const s = this._set();
        const on = force === undefined ? !s.has(c) : Boolean(force);
        if (on) s.add(c); else s.delete(c);
        this.owner.className = Array.from(s).join(" ");
      },
      owner: null,
    },
    appendChild(child) { this.children.push(child); return child; },
    replaceChildren(...nodes) { this.children = nodes.slice(); },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] || null; },
    focus() {},
    select() {},
  };
}
function finalize(n) { n.classList.owner = n; return n; }

const els = {};
[
  "domain-badge", "rev-badge", "project-title", "project-brief",
  "intake-banner", "intake-banner-text", "error-banner", "error-banner-text",
  "stage-bar", "main-content", "review-footer", "gate-decision-select",
  "global-comment", "submit-review-btn", "copy-panel",
  "copy-instruction-input", "copy-status", "refresh-btn", "copy-instruction-btn"
].forEach((id) => { els[id] = finalize(makeNode("div")); });

const domListeners = {};
const tokenMeta = finalize(makeNode("meta"));
tokenMeta.setAttribute("content", "tok-test");

const document = {
  createElement(tag) { return finalize(makeNode(tag)); },
  getElementById(id) {
    if (!els[id]) els[id] = finalize(makeNode("div"));
    return els[id];
  },
  querySelector(sel) { return sel.includes("studio-token") ? tokenMeta : null; },
  addEventListener(ev, fn) { (domListeners[ev] = domListeners[ev] || []).push(fn); },
  execCommand() { return true; },
};

function findInputs(node, pred, out = []) {
  if (!node) return out;
  if (pred(node)) out.push(node);
  for (const ch of node.children || []) findInputs(ch, pred, out);
  return out;
}

let stateResponse = null;
const postedReviews = [];

const context = {
  document,
  navigator: {},
  Blob: class { constructor(parts) { this.size = parts.join("").length; } },
  console,
  setTimeout,
  fetch: async (url, opts) => {
    if (url === "/api/state") {
      return { ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(stateResponse)) };
    }
    if (url === "/api/review") {
      postedReviews.push(JSON.parse(opts.body));
      return { ok: true, status: 200, json: async () => ({ review_id: "rev_0001", copy_instruction: "ok" }) };
    }
    throw new Error("unexpected fetch " + url);
  },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);

const flush = () => new Promise((r) => setTimeout(r, 20));

(async () => {
  stateResponse = {
    project_name: "demo",
    project_revision: 5,
    current_stage_id: "keyframe_production",
    domain: { display_name: "广告", unit_label: "镜头", group_label: "场次" },
    stages: [
      { id: "plan", title_plain: "方案", ui_widget: "plan_cards", gate: { id: "gate_1_plan", gate_kind: "plan_approval" }, status: "approved" },
      { id: "keyframe_production", title_plain: "关键帧", ui_widget: "gallery_review", gate: { id: "gate_2_keyframes", gate_kind: "artifact_lock" }, status: "awaiting_review" },
    ],
    groups: [],
    reference_assets: [],
    pending_intake_items: [],
    deliverables: [],
    units: [
      { id: "u_locked", stage_id: "keyframe_production", status: "locked", current_revision: 2, artifacts: [], lineage: {}, spec_pro: {} },
      { id: "u_pending", stage_id: "keyframe_production", status: "pending", current_revision: 0, artifacts: [], lineage: {}, spec_pro: {} },
      { id: "u_gen", stage_id: "keyframe_production", status: "generated", current_revision: 1, artifacts: [], lineage: {}, spec_pro: {} },
      { id: "u_retry", stage_id: "keyframe_production", status: "critic_retry", current_revision: 1, artifacts: [], lineage: {}, spec_pro: {} },
      { id: "u_rework", stage_id: "keyframe_production", status: "rework", current_revision: 1, artifacts: [], lineage: {}, spec_pro: {} },
      { id: "u_review", stage_id: "keyframe_production", status: "awaiting_human", current_revision: 1, artifacts: [], lineage: {}, spec_pro: {} },
      { id: "u_stale", stage_id: "keyframe_production", status: "stale", current_revision: 1, artifacts: [], lineage: {}, spec_pro: {} },
    ],
  };

  for (const fn of domListeners.DOMContentLoaded || []) fn();
  await flush();

  // 1. 默认提交仅包含 awaiting_human(lock) 与 stale(accept_stale)，其余已锁定/不可审阅单元均省略
  for (const fn of els["submit-review-btn"].listeners.click || []) await fn();
  assert.deepStrictEqual(Object.keys(postedReviews[0].unit_decisions).sort(), ["u_review", "u_stale"]);
  assert.strictEqual(postedReviews[0].unit_decisions.u_review.action, "lock");
  assert.strictEqual(postedReviews[0].unit_decisions.u_stale.action, "accept_stale");

  // 2. 显式将已锁定单元切换为 rework 后提交，应包含该单元
  const lockedReworkRadio = findInputs(
    els["main-content"],
    (n) => n.tagName === "INPUT" && n.name === "gal_u_locked" && n.value === "rework"
  )[0];
  assert.ok(lockedReworkRadio, "locked unit should offer explicit rework radio");
  lockedReworkRadio.checked = true;
  for (const fn of lockedReworkRadio.listeners.change || []) fn();

  for (const fn of els["submit-review-btn"].listeners.click || []) await fn();
  assert.strictEqual(postedReviews[1].unit_decisions.u_locked.action, "rework");
  assert.strictEqual(postedReviews[1].unit_decisions.u_locked.artifact_revision, 2);

  // 3. 刷新时 u_review 版本升至 2 且 u_locked 变为 awaiting_human，旧缓存草稿必须被清理重置
  stateResponse.project_revision = 6;
  stateResponse.units[0].status = "awaiting_human";
  stateResponse.units[0].current_revision = 3;
  stateResponse.units[5].current_revision = 2;
  for (const fn of els["refresh-btn"].listeners.click || []) await fn();
  await flush();

  for (const fn of els["submit-review-btn"].listeners.click || []) await fn();
  assert.strictEqual(postedReviews[2].unit_decisions.u_locked.action, "lock");
  assert.strictEqual(postedReviews[2].unit_decisions.u_locked.artifact_revision, 3);
  assert.strictEqual(postedReviews[2].unit_decisions.u_review.action, "lock");
  assert.strictEqual(postedReviews[2].unit_decisions.u_review.artifact_revision, 2);

  // 4. 切换回 Gate 1 plan_approval：仅 plan_draft 提交且不附带 artifact_revision，已 pending 单元省略
  stateResponse.units = [
    { id: "p_draft", stage_id: "keyframe_production", status: "plan_draft", current_revision: 0, artifacts: [], lineage: {}, spec_pro: {} },
    { id: "p_done", stage_id: "keyframe_production", status: "pending", current_revision: 0, artifacts: [], lineage: {}, spec_pro: {} },
  ];
  for (const fn of els["refresh-btn"].listeners.click || []) await fn();
  await flush();
  const planBtn = els["stage-bar"].children[0];
  for (const fn of planBtn.listeners.click || []) fn();
  for (const fn of els["submit-review-btn"].listeners.click || []) await fn();
  assert.deepStrictEqual(Object.keys(postedReviews[3].unit_decisions), ["p_draft"]);
  assert.strictEqual(postedReviews[3].unit_decisions.p_draft.action, "approve_plan");
  assert.strictEqual("artifact_revision" in postedReviews[3].unit_decisions.p_draft, false);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", node_script, str(app_js_path)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node 回归失败:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"

