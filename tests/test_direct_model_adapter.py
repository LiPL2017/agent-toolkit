"""M2 Task 3 单元测试：direct_model 直接生成模型后端与受信任注册表集成。

使用真实本地 ``127.0.0.1:0`` ``ThreadingHTTPServer`` 端点验证 ``urllib.request``
线协议、凭证脱敏、超时 ``unknown`` 刹车（T11）与 ``host_native`` 委托闭环。
"""

from __future__ import annotations

import base64
import json
import struct
import sys
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _make_valid_png(rgb: tuple[int, int, int] = (32, 128, 220)) -> bytes:
    """构造最小合法 4x4 RGB PNG 字节流用于本地协议测试。"""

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


class _LocalMockServer:
    """在后台线程运行 ``127.0.0.1:0`` 本地 HTTP 服务并记录完整请求。"""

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

            def do_GET(self) -> None:  # noqa: N802
                with outer._lock:
                    outer.requests.append(
                        {
                            "method": "GET",
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": b"",
                        }
                    )
                handler_fn(self, b"")

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _LocalMockServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)


def _send_json(handler: BaseHTTPRequestHandler, code: int, payload: dict[str, Any]) -> None:
    """向 HTTP 客户端返回 UTF-8 JSON 响应。"""
    raw = json.dumps(payload).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def _seed_project(
    tmp_path: Path,
    *,
    units: list[dict[str, Any]],
    engine_profiles: dict[str, Any],
) -> Path:
    """初始化带参考图片和自定义 ``engine_profiles`` 的测试项目。"""
    import contract
    from studio_paths import atomic_write_json

    project_dir = tmp_path / "proj"
    project, bible = contract.init_project(
        project_dir,
        project_name="DirectModel 测试项目",
        domain_id="film-commercial",
        user_brief_plain="冷调钛金属腕表广告测试",
        studio_root=REPO_ROOT,
        default_adapter="direct_model",
    )

    (project_dir / "refs" / "watch.png").write_bytes(_make_valid_png((10, 20, 30)))
    bible["global_sections"] = {"visual_style": "dark studio"}
    bible["reference_assets"] = [
        {"id": "ref_watch", "path": "refs/watch.png", "kind": "product"},
    ]
    bible["subjects"] = {"hero_watch": {"material": "titanium"}}
    bible["audit_hash"] = contract.compute_audit_hash(bible)

    for stage in project["stages"]:
        if stage["id"] == "intake":
            stage["status"] = "completed"
        elif stage["id"] == "plan":
            stage["status"] = "approved"
        elif stage["id"] == "keyframe_production":
            stage["status"] = "in_progress"
    project["current_stage_id"] = "keyframe_production"
    project["engine_profiles"] = engine_profiles
    project["groups"] = [{"id": "scene_01", "title_plain": "开场", "spec_pro": {}}]
    project["units"] = units
    project["synced_bible_hash"] = bible["audit_hash"]

    atomic_write_json(project_dir / "assets_bible.json", bible)
    atomic_write_json(project_dir / "project.json", project)
    return project_dir


def _make_unit(
    unit_id: str,
    *,
    capability: str = "image_generation",
    prompt: str = "Studio macro close-up of titanium watch",
    inputs: dict[str, Any] | list[str] | None = None,
    seed: int | None = 1001,
) -> dict[str, Any]:
    """构造测试单元字典。"""
    params: dict[str, Any] = {}
    if seed is not None:
        params["seed"] = seed
    return {
        "id": unit_id,
        "stage_id": "keyframe_production",
        "group_id": "scene_01",
        "status": "pending",
        "current_revision": 0,
        "summary_plain": f"{unit_id} 测试镜头",
        "deps": {
            "global_sections": ["visual_style"],
            "subjects": ["hero_watch"],
            "references": ["ref_watch"],
        },
        "spec_pro": {
            "capability": capability,
            "prompt": prompt,
            "inputs": ["refs/watch.png"] if inputs is None else inputs,
            "params": params,
        },
        "depends_on": [],
        "artifacts": [],
        "lineage": {},
    }


def test_direct_model_openai_compatible_generation_and_single_image_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 openai_compatible 的文生图与单图编辑真实 HTTP 协议、落盘与 sync_run 血缘回填。"""
    import adapter_loader
    from studio_paths import read_json

    secret = "sk-test-openai-secret-987654"
    monkeypatch.setenv("TEST_OPENAI_API_KEY", secret)
    gen_png = _make_valid_png((10, 100, 200))
    edit_png = _make_valid_png((200, 80, 30))

    def handler(req: BaseHTTPRequestHandler, body: bytes) -> None:
        del body
        if req.path == "/v1/images/generations":
            _send_json(
                req,
                200,
                {"data": [{"b64_json": base64.b64encode(gen_png).decode("ascii")}]},
            )
        elif req.path == "/v1/images/edits":
            _send_json(
                req,
                200,
                {"data": [{"b64_json": base64.b64encode(edit_png).decode("ascii")}]},
            )
        else:
            _send_json(req, 404, {"error": "not_found"})

    with _LocalMockServer(handler) as srv:
        shared_profile = {
            "adapter": "direct_model",
            "execution_mode": "http_api",
            "provider": "openai_compatible",
            "model": "gpt-image-test",
            "base_url": srv.base_url,
            "api_key_env": "TEST_OPENAI_API_KEY",
            "timeout_sec": 10,
            "options": {"resolution": "1280x720"},
        }
        project_dir = _seed_project(
            tmp_path,
            units=[
                _make_unit("shot_01_kf", capability="image_generation", seed=1001),
                _make_unit(
                    "shot_02_edit",
                    capability="single_image_edit",
                    prompt="Replace strap with matte black leather",
                    inputs={"image": "refs/watch.png"},
                    seed=1002,
                ),
            ],
            engine_profiles={
                "image_generation": shared_profile,
                "single_image_edit": shared_profile,
            },
        )

        # 验证受信任注册表已包含 direct_model
        adapter = adapter_loader.load_adapter("direct_model", studio_root=REPO_ROOT)
        assert adapter.adapter_id == "direct_model"
        assert adapter.is_paid is True

        manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
        run_id = manifest["run_id"]
        run_dir = project_dir / "work" / "runs" / run_id
        assert (run_dir / "direct_jobs.json").is_file()

        adapter_loader.authorize_run(project_dir, run_id, max_dispatches=2, note="M2 测试")
        exec_res = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
        assert exec_res["status"] == "succeeded"

        # 核对真实 HTTP 请求线协议
        assert [r["path"] for r in srv.requests] == [
            "/v1/images/generations",
            "/v1/images/edits",
        ]
        gen_req, edit_req = srv.requests
        assert gen_req["headers"]["authorization"] == f"Bearer {secret}"
        gen_payload = json.loads(gen_req["body"].decode("utf-8"))
        assert gen_payload["model"] == "gpt-image-test"
        assert gen_payload["prompt"] == "Studio macro close-up of titanium watch"
        assert gen_payload["response_format"] == "b64_json"

        assert edit_req["headers"]["authorization"] == f"Bearer {secret}"
        assert edit_req["headers"]["content-type"].startswith("multipart/form-data; boundary=")
        assert b'name="prompt"' in edit_req["body"]
        assert b"Replace strap with matte black leather" in edit_req["body"]
        assert b'name="model"' in edit_req["body"]
        assert b"gpt-image-test" in edit_req["body"]
        assert b'name="response_format"' in edit_req["body"]
        assert b"b64_json" in edit_req["body"]
        assert b'name="image"' in edit_req["body"]
        assert (project_dir / "refs" / "watch.png").read_bytes() in edit_req["body"]

        # 核对产物落盘与 sync_run 血缘回填
        sync_res = adapter_loader.sync_run(project_dir, run_id, studio_root=REPO_ROOT)
        assert sorted(sync_res["published"]) == ["shot_01_kf", "shot_02_edit"]

        assert (project_dir / "outputs" / "shot_01_kf" / "v001" / "primary.png").read_bytes() == gen_png
        assert (project_dir / "outputs" / "shot_02_edit" / "v001" / "primary.png").read_bytes() == edit_png

        proj = read_json(project_dir / "project.json")
        by_id = {u["id"]: u for u in proj["units"]}
        for uid, expected_requested_seed in (("shot_01_kf", 1001), ("shot_02_edit", 1002)):
            lineage = by_id[uid]["lineage"]
            assert lineage["resolved_adapter"] == "direct_model"
            assert lineage["resolved_provider"] == "openai_compatible"
            assert lineage["resolved_model"] == "gpt-image-test"
            # 服务端未显式返回 seed 时绝不伪造 resolved_seed；requested.seed 保持可审计
            assert lineage["resolved_seed"] is None

            meta = read_json(project_dir / "outputs" / uid / "v001" / "meta.json")
            assert meta["seed"] is None
            assert meta["requested"]["seed"] == expected_requested_seed

            raw_meta_text = (
                project_dir / "outputs" / uid / "v001" / "raw.meta.json"
            ).read_text(encoding="utf-8")
            assert secret not in raw_meta_text
            raw_meta = json.loads(raw_meta_text)
            assert raw_meta["provider"] == "openai_compatible"
            assert raw_meta["model"] == "gpt-image-test"
            assert raw_meta["seed"] is None
            assert raw_meta["http_status"] == 200

        assert secret not in (run_dir / "direct_jobs.json").read_text(encoding="utf-8")
        assert secret not in (run_dir / "manifest.json").read_text(encoding="utf-8")


def test_direct_model_openai_url_fallback_downloads_without_auth_header(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """openai_compatible 仅返回 data[0].url 时应下载非空字节且不向图片 URL 转发 API Key。"""
    import adapter_loader

    secret = "sk-test-openai-url-fallback-555"
    monkeypatch.setenv("TEST_OPENAI_URL_KEY", secret)
    img_bytes = _make_valid_png((12, 220, 90))
    server_ref: dict[str, str] = {}

    def handler(req: BaseHTTPRequestHandler, body: bytes) -> None:
        del body
        if req.path == "/v1/images/generations":
            _send_json(req, 200, {"data": [{"url": f"{server_ref['base']}/cdn/out.png"}]})
        elif req.path == "/cdn/out.png":
            req.send_response(200)
            req.send_header("Content-Type", "image/png")
            req.send_header("Content-Length", str(len(img_bytes)))
            req.end_headers()
            req.wfile.write(img_bytes)
        else:
            _send_json(req, 404, {"error": "not_found"})

    with _LocalMockServer(handler) as srv:
        server_ref["base"] = srv.base_url
        profile = {
            "adapter": "direct_model",
            "execution_mode": "http_api",
            "provider": "openai_compatible",
            "model": "gpt-image-url",
            "base_url": srv.base_url,
            "api_key_env": "TEST_OPENAI_URL_KEY",
        }
        project_dir = _seed_project(
            tmp_path,
            units=[_make_unit("shot_url")],
            engine_profiles={"image_generation": profile},
        )
        manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
        run_id = manifest["run_id"]
        adapter_loader.authorize_run(project_dir, run_id, max_dispatches=1)
        exec_res = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
        assert exec_res["status"] == "succeeded"
        assert (
            project_dir / "work" / "runs" / run_id / "raw" / "shot_url" / "primary.png"
        ).read_bytes() == img_bytes
        cdn_req = srv.requests[1]
        assert cdn_req["method"] == "GET"
        assert "authorization" not in cdn_req["headers"]


def test_direct_model_gemini_image_generation_and_edit_uses_header_key_not_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 gemini_image 使用 x-goog-api-key 请求头（绝不放 URL 查询串）、内联参考图与解码。"""
    import adapter_loader

    secret = "AIzaSy-test-gemini-secret-112233"
    monkeypatch.setenv("TEST_GEMINI_API_KEY", secret)
    gen_png = _make_valid_png((240, 200, 40))
    edit_png = _make_valid_png((90, 40, 210))
    call_counter = {"n": 0}

    def handler(req: BaseHTTPRequestHandler, body: bytes) -> None:
        del body
        call_counter["n"] += 1
        if call_counter["n"] == 1:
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
                                            "data": base64.b64encode(gen_png).decode("ascii"),
                                        }
                                    }
                                ]
                            }
                        }
                    ]
                },
            )
        else:
            # 第二次使用 snake_case inline_data 验证兼容解析
            _send_json(
                req,
                200,
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"text": "edited image"},
                                    {
                                        "inline_data": {
                                            "mime_type": "image/png",
                                            "data": base64.b64encode(edit_png).decode("ascii"),
                                        }
                                    },
                                ]
                            }
                        }
                    ]
                },
            )

    with _LocalMockServer(handler) as srv:
        shared_profile = {
            "adapter": "direct_model",
            "execution_mode": "http_api",
            "provider": "gemini_image",
            "model": "gemini-2.5-flash-image",
            "base_url": srv.base_url,
            "api_key_env": "TEST_GEMINI_API_KEY",
        }
        project_dir = _seed_project(
            tmp_path,
            units=[
                _make_unit("shot_g1", capability="image_generation", seed=2001),
                _make_unit(
                    "shot_g2",
                    capability="single_image_edit",
                    prompt="Warm gold rim highlight",
                    inputs={"image": "refs/watch.png"},
                    seed=2002,
                ),
            ],
            engine_profiles={
                "image_generation": shared_profile,
                "single_image_edit": shared_profile,
            },
        )

        manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
        run_id = manifest["run_id"]
        run_dir = project_dir / "work" / "runs" / run_id
        adapter_loader.authorize_run(project_dir, run_id, max_dispatches=2)
        exec_res = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
        assert exec_res["status"] == "succeeded"

        assert len(srv.requests) == 2
        for req in srv.requests:
            assert req["path"] == "/v1beta/models/gemini-2.5-flash-image:generateContent"
            assert "?" not in req["path"]
            assert secret not in req["path"]
            assert req["headers"]["x-goog-api-key"] == secret

        gen_body = json.loads(srv.requests[0]["body"].decode("utf-8"))
        assert gen_body["generationConfig"]["responseModalities"] == ["IMAGE"]
        assert gen_body["contents"][0]["parts"] == [
            {"text": "Studio macro close-up of titanium watch"}
        ]

        edit_body = json.loads(srv.requests[1]["body"].decode("utf-8"))
        assert edit_body["generationConfig"]["responseModalities"] == ["IMAGE"]
        edit_parts = edit_body["contents"][0]["parts"]
        expected_ref_b64 = base64.b64encode(
            (project_dir / "refs" / "watch.png").read_bytes()
        ).decode("ascii")
        assert any(
            p.get("inlineData", {}).get("mimeType") == "image/png"
            and p.get("inlineData", {}).get("data") == expected_ref_b64
            for p in edit_parts
        )
        assert any(p.get("text") == "Warm gold rim highlight" for p in edit_parts)

        assert (run_dir / "raw" / "shot_g1" / "primary.png").read_bytes() == gen_png
        assert (run_dir / "raw" / "shot_g2" / "primary.png").read_bytes() == edit_png
        for uid in ("shot_g1", "shot_g2"):
            raw_meta_text = (run_dir / "raw" / uid / "raw.meta.json").read_text(encoding="utf-8")
            assert secret not in raw_meta_text
        assert secret not in (run_dir / "direct_jobs.json").read_text(encoding="utf-8")
        assert secret not in (run_dir / "manifest.json").read_text(encoding="utf-8")


def test_direct_model_timeout_marks_unknown_and_forbids_blind_rerun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """请求超时时必须标记 unknown（T11）、不退还配额，并禁止重复 compile/execute。"""
    import adapter_loader
    from studio_paths import read_json

    monkeypatch.setenv("TEST_TIMEOUT_KEY", "sk-timeout-secret-000")
    stop_sleep = threading.Event()

    def slow_handler(req: BaseHTTPRequestHandler, body: bytes) -> None:
        del body
        stop_sleep.wait(timeout=1.5)
        try:
            _send_json(req, 200, {"data": []})
        except OSError:
            pass

    try:
        with _LocalMockServer(slow_handler) as srv:
            profile = {
                "adapter": "direct_model",
                "execution_mode": "http_api",
                "provider": "openai_compatible",
                "model": "gpt-image-slow",
                "base_url": srv.base_url,
                "api_key_env": "TEST_TIMEOUT_KEY",
                "timeout_sec": 0.3,
            }
            project_dir = _seed_project(
                tmp_path,
                units=[_make_unit("shot_slow")],
                engine_profiles={"image_generation": profile},
            )
            manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
            run_id = manifest["run_id"]
            adapter_loader.authorize_run(project_dir, run_id, max_dispatches=2)

            exec_res = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
            assert exec_res["status"] == "unknown"
            assert exec_res["items"][0]["item_status"] == "unknown"
            assert "sk-timeout-secret-000" not in json.dumps(exec_res)

            # 配额已扣减且不得退还
            auth_data = read_json(project_dir / "work" / "authorizations.json")
            assert auth_data["authorizations"][0]["used_dispatches"] == 1

            # 后续 compile_run 与 execute_run 均被拒绝
            with pytest.raises(adapter_loader.RunLifecycleError):
                adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
            with pytest.raises(adapter_loader.RunLifecycleError):
                adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
    finally:
        stop_sleep.set()


def test_direct_model_http_4xx_fails_and_5xx_marks_unknown_with_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 4xx 标记 failed（且脱敏回显密钥），HTTP 5xx 标记 unknown。"""
    import adapter_loader

    secret = "sk-echoed-by-upstream-777"
    monkeypatch.setenv("TEST_HTTP_ERR_KEY", secret)

    def handler(req: BaseHTTPRequestHandler, body: bytes) -> None:
        payload = json.loads(body.decode("utf-8"))
        if "unauthorized" in payload.get("prompt", ""):
            _send_json(req, 401, {"error": f"invalid key {secret}"})
        else:
            _send_json(req, 502, {"error": f"upstream bad gateway {secret}"})

    with _LocalMockServer(handler) as srv:
        profile = {
            "adapter": "direct_model",
            "execution_mode": "http_api",
            "provider": "openai_compatible",
            "model": "gpt-image-err",
            "base_url": srv.base_url,
            "api_key_env": "TEST_HTTP_ERR_KEY",
        }
        project_dir = _seed_project(
            tmp_path,
            units=[
                _make_unit("shot_401", prompt="trigger unauthorized"),
                _make_unit("shot_502", prompt="trigger gateway error"),
            ],
            engine_profiles={"image_generation": profile},
        )
        manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
        run_id = manifest["run_id"]
        adapter_loader.authorize_run(project_dir, run_id, max_dispatches=2)
        exec_res = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)

        items_by_id = {i["unit_id"]: i for i in exec_res["items"]}
        assert items_by_id["shot_401"]["item_status"] == "failed"
        assert items_by_id["shot_502"]["item_status"] == "unknown"
        assert exec_res["status"] == "unknown"
        assert secret not in json.dumps(exec_res)
        assert "[REDACTED]" in items_by_id["shot_401"]["error"]


def test_direct_model_missing_env_key_fails_cleanly_and_redacts_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺失 api_key_env 时干净失败且不发起网络请求；所有落盘文件零密钥泄漏。"""
    import adapter_loader

    monkeypatch.delenv("TEST_MISSING_KEY", raising=False)

    # 验证 adapter_loader._is_secret_key 支持短横线与 camelCase，同时保留 api_key_env 引用名
    assert adapter_loader._is_secret_key("x-api-key") is True
    assert adapter_loader._is_secret_key("x-goog-api-key") is True
    assert adapter_loader._is_secret_key("authToken") is True
    assert adapter_loader._is_secret_key("accessToken") is True
    assert adapter_loader._is_secret_key("apiKey") is True
    assert adapter_loader._is_secret_key("clientSecret") is True
    assert adapter_loader._is_secret_key("api_key_env") is False

    decoy_secrets = [
        "sk-hyphen-secret-111",
        "tok-camel-secret-222",
        "acc-camel-secret-333",
        "sk-snake-secret-444",
        "query-secret-555",
    ]
    profile = {
        "adapter": "direct_model",
        "execution_mode": "http_api",
        "provider": "openai_compatible",
        "model": "gpt-image-test",
        "base_url": "http://127.0.0.1:9?key=query-secret-555",
        "api_key_env": "TEST_MISSING_KEY",
        "x-api-key": "sk-hyphen-secret-111",
        "authToken": "tok-camel-secret-222",
        "accessToken": "acc-camel-secret-333",
        "api_key": "sk-snake-secret-444",
    }
    project_dir = _seed_project(
        tmp_path,
        units=[_make_unit("shot_no_key")],
        engine_profiles={"image_generation": profile},
    )

    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    run_id = manifest["run_id"]
    run_dir = project_dir / "work" / "runs" / run_id
    adapter_loader.authorize_run(project_dir, run_id, max_dispatches=1)

    exec_res = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
    assert exec_res["status"] == "failed"
    assert exec_res["items"][0]["item_status"] == "failed"
    assert exec_res["items"][0]["error"] == "missing_api_key_env:TEST_MISSING_KEY"

    jobs_text = (run_dir / "direct_jobs.json").read_text(encoding="utf-8")
    manifest_text = (run_dir / "manifest.json").read_text(encoding="utf-8")
    jobs_data = json.loads(jobs_text)
    assert jobs_data["jobs"][0]["api_key_env"] == "TEST_MISSING_KEY"
    assert "?" not in (jobs_data["jobs"][0]["base_url"] or "")
    for secret in decoy_secrets:
        assert secret not in jobs_text
        assert secret not in manifest_text
    assert not (run_dir / "raw" / "shot_no_key" / "raw.meta.json").exists()


def test_direct_model_dry_run_writes_nothing(tmp_path: Path) -> None:
    """dry_run=True 返回供应商/模型/端点预览且不在 run_dir 写入任何文件。"""
    from adapters.direct_model import DirectModelAdapter

    project_dir = tmp_path / "proj"
    run_dir = project_dir / "work" / "runs" / "run_dry"
    run_dir.mkdir(parents=True)

    adapter = DirectModelAdapter()
    res = adapter.execute_batch(
        project_dir,
        run_dir,
        {
            "run_id": "run_dry",
            "execution_mode": "http_api",
            "profile": {
                "provider": "gemini_image",
                "model": "gemini-2.5-flash-image",
                "base_url": "https://example.invalid?key=never-leak",
            },
            "items": [
                {
                    "unit_id": "shot_dry",
                    "capability": "image_generation",
                    "spec_pro": {
                        "capability": "image_generation",
                        "prompt": "dry run prompt",
                        "params": {},
                    },
                }
            ],
        },
        dry_run=True,
    )
    assert res["status"] == "dry_run"
    assert "never-leak" not in json.dumps(res)
    assert res["items"]["shot_dry"]["provider"] == "gemini_image"
    assert res["items"]["shot_dry"]["model"] == "gemini-2.5-flash-image"
    assert list(run_dir.iterdir()) == []


def test_direct_model_host_native_delegation_end_to_end(tmp_path: Path) -> None:
    """execution_mode=host_native 时写出 host_delegation.json，经 register_output 与 sync_run 发布且不伪造元数据。"""
    import adapter_loader
    from studio_paths import read_json

    project_dir = _seed_project(
        tmp_path,
        units=[
            _make_unit(
                "shot_host_01",
                capability="single_image_edit",
                prompt="Host native edited watch shot",
                inputs={"image": "refs/watch.png"},
                seed=None,
            )
        ],
        engine_profiles={
            "single_image_edit": {
                "adapter": "direct_model",
                "execution_mode": "host_native",
                "options": {"aspect_ratio": "16:9"},
            }
        },
    )

    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    run_id = manifest["run_id"]
    run_dir = project_dir / "work" / "runs" / run_id
    delegation_path = run_dir / "host_delegation.json"
    assert delegation_path.is_file()

    delegation = json.loads(delegation_path.read_text(encoding="utf-8"))
    assert delegation["adapter"] == "direct_model"
    assert delegation["execution_mode"] == "host_native"
    job = delegation["jobs"][0]
    assert job["unit_id"] == "shot_host_01"
    assert job["prompt"] == "Host native edited watch shot"
    assert "refs/watch.png" in json.dumps(job["reference_inputs"])
    assert "primary.png" in json.dumps(job["expected_outputs"])
    cmd_text = "\n".join(job["register_commands"])
    assert "studio_cli.py register-output" in cmd_text
    assert f"--run-id {run_id}" in cmd_text
    assert "--unit-id shot_host_01" in cmd_text
    assert "--artifact-id primary" in cmd_text

    adapter_loader.authorize_run(project_dir, run_id, max_dispatches=1)
    exec_res = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
    assert exec_res["status"] == "awaiting_host"

    host_png = tmp_path / "host_generated.png"
    host_png.write_bytes(_make_valid_png((180, 180, 180)))
    adapter_loader.register_output(
        project_dir,
        run_id,
        "shot_host_01",
        "primary",
        host_png,
        seed=None,
        model=None,
        provider="host",
    )

    sync_res = adapter_loader.sync_run(project_dir, run_id, studio_root=REPO_ROOT)
    assert sync_res["published"] == ["shot_host_01"]

    published_png = project_dir / "outputs" / "shot_host_01" / "v001" / "primary.png"
    assert published_png.read_bytes() == host_png.read_bytes()

    meta = read_json(project_dir / "outputs" / "shot_host_01" / "v001" / "meta.json")
    assert meta["adapter"] == "direct_model"
    assert meta["provider"] == "host"
    assert meta["model"] is None
    assert meta["seed"] is None

    proj = read_json(project_dir / "project.json")
    lineage = proj["units"][0]["lineage"]
    assert lineage["resolved_adapter"] == "direct_model"
    assert lineage["resolved_provider"] == "host"
    assert lineage["resolved_model"] is None
    assert lineage["resolved_seed"] is None


def test_direct_model_blocks_http_redirect_and_marks_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """付费 API 遭遇 307 重定向时严禁跟随跳转或重放 POST，不泄漏密钥且标记 unknown。"""
    import adapter_loader

    secret = "AIzaSy-redirect-must-not-leak-888"
    monkeypatch.setenv("TEST_REDIRECT_GEMINI_KEY", secret)
    target_hits: list[dict[str, Any]] = []

    def target_handler(req: BaseHTTPRequestHandler, body: bytes) -> None:
        del body
        target_hits.append({"path": req.path, "headers": dict(req.headers.items())})
        _send_json(req, 200, {"candidates": []})

    with _LocalMockServer(target_handler) as target_srv:
        def redirect_handler(req: BaseHTTPRequestHandler, body: bytes) -> None:
            del body
            req.send_response(307)
            req.send_header(
                "Location",
                f"{target_srv.base_url}/redirected?leak={secret}",
            )
            req.send_header("Content-Length", "0")
            req.end_headers()

        with _LocalMockServer(redirect_handler) as srv:
            profile = {
                "adapter": "direct_model",
                "execution_mode": "http_api",
                "provider": "gemini_image",
                "model": "gemini-2.5-flash-image",
                "base_url": srv.base_url,
                "api_key_env": "TEST_REDIRECT_GEMINI_KEY",
            }
            project_dir = _seed_project(
                tmp_path,
                units=[_make_unit("shot_redir")],
                engine_profiles={"image_generation": profile},
            )
            manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
            run_id = manifest["run_id"]
            adapter_loader.authorize_run(project_dir, run_id, max_dispatches=1)
            exec_res = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)

            assert exec_res["status"] == "unknown"
            assert exec_res["items"][0]["item_status"] == "unknown"
            assert exec_res["items"][0]["error"] == "http_redirect_blocked_307"
            assert target_hits == []
            assert secret not in json.dumps(exec_res)


def test_direct_model_malformed_api_key_env_fails_closed_without_default_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非法 api_key_env 必须脱敏为哨兵并失败关闭，严禁静默回退到宿主 OPENAI_API_KEY。"""
    import adapter_loader

    default_secret = "sk-default-host-must-not-be-billed"
    bad_env_secret = "sk-mistakenly-pasted-into-env-field"
    monkeypatch.setenv("OPENAI_API_KEY", default_secret)
    hits: list[dict[str, Any]] = []

    def handler(req: BaseHTTPRequestHandler, body: bytes) -> None:
        del body
        hits.append({"path": req.path})
        _send_json(req, 200, {"data": []})

    with _LocalMockServer(handler) as srv:
        profile = {
            "adapter": "direct_model",
            "execution_mode": "http_api",
            "provider": "openai_compatible",
            "model": "gpt-image-test",
            "base_url": srv.base_url,
            "api_key_env": bad_env_secret,
        }
        project_dir = _seed_project(
            tmp_path,
            units=[_make_unit("shot_bad_env")],
            engine_profiles={"image_generation": profile},
        )
        manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
        run_id = manifest["run_id"]
        run_dir = project_dir / "work" / "runs" / run_id

        jobs_text = (run_dir / "direct_jobs.json").read_text(encoding="utf-8")
        manifest_text = (run_dir / "manifest.json").read_text(encoding="utf-8")
        assert bad_env_secret not in jobs_text
        assert bad_env_secret not in manifest_text
        assert manifest["profile"]["api_key_env"] == "__INVALID_API_KEY_ENV__"
        assert json.loads(jobs_text)["jobs"][0]["api_key_env"] == "__INVALID_API_KEY_ENV__"

        adapter_loader.authorize_run(project_dir, run_id, max_dispatches=1)
        exec_res = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
        assert exec_res["status"] == "failed"
        assert exec_res["items"][0]["item_status"] == "failed"
        assert exec_res["items"][0]["error"] == "invalid_api_key_env_name"
        assert hits == []
        assert default_secret not in json.dumps(exec_res)


def test_direct_model_preserves_explicit_response_seed_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """服务端显式返回整数 seed 时保留真实值，未返回时严格保持 None。"""
    import adapter_loader

    monkeypatch.setenv("TEST_SEED_KEY", "sk-seed-test-key")
    img_bytes = _make_valid_png((55, 66, 77))

    def dispatch(req: BaseHTTPRequestHandler, body: bytes) -> None:
        payload = json.loads(body.decode("utf-8"))
        if "with-seed" in payload.get("prompt", ""):
            _send_json(
                req,
                200,
                {
                    "seed": 4242,
                    "data": [{"b64_json": base64.b64encode(img_bytes).decode("ascii")}],
                },
            )
        else:
            _send_json(
                req,
                200,
                {"data": [{"b64_json": base64.b64encode(img_bytes).decode("ascii")}]},
            )

    with _LocalMockServer(dispatch) as srv:
        profile = {
            "adapter": "direct_model",
            "execution_mode": "http_api",
            "provider": "openai_compatible",
            "model": "gpt-image-seed",
            "base_url": srv.base_url,
            "api_key_env": "TEST_SEED_KEY",
        }
        project_dir = _seed_project(
            tmp_path,
            units=[
                _make_unit("shot_with_seed", prompt="with-seed test", seed=9999),
                _make_unit("shot_no_seed", prompt="without seed test", seed=8888),
            ],
            engine_profiles={"image_generation": profile},
        )
        manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
        run_id = manifest["run_id"]
        adapter_loader.authorize_run(project_dir, run_id, max_dispatches=2)
        exec_res = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
        assert exec_res["status"] == "succeeded"

        by_id = {i["unit_id"]: i for i in exec_res["items"]}
        assert by_id["shot_with_seed"]["seed"] == 4242
        assert by_id["shot_no_seed"]["seed"] is None


def test_adapter_loader_drops_malformed_and_non_http_url_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_strip_url_credentials 与 compile_run 必须将非 http(s) 或畸形 URL 替换为哨兵并失败关闭。"""
    import adapter_loader

    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-hit-public-openai")

    assert adapter_loader._strip_url_credentials("api.example.com?key=sk-typo-1") is None
    assert adapter_loader._strip_url_credentials("ftp://user:pass@host/path") is None
    assert adapter_loader._strip_url_credentials("http://user:pass@host:badport/path") is None
    assert (
        adapter_loader._strip_url_credentials("https://user:pass@api.example.com:8443/v1?key=sk-2#frag")
        == "https://api.example.com:8443/v1"
    )

    project_dir = _seed_project(
        tmp_path,
        units=[_make_unit("shot_bad_url")],
        engine_profiles={
            "image_generation": {
                "adapter": "direct_model",
                "execution_mode": "http_api",
                "provider": "openai_compatible",
                "model": "gpt-image-test",
                "base_url": "ftp://user:secret-pass-999@host/path",
                "options": {
                    "endpoint_url": "api.example.com?key=sk-typo-secret-777",
                },
            }
        },
    )
    manifest = adapter_loader.compile_run(project_dir, studio_root=REPO_ROOT)
    run_id = manifest["run_id"]
    run_dir = project_dir / "work" / "runs" / run_id
    manifest_text = (run_dir / "manifest.json").read_text(encoding="utf-8")
    jobs_text = (run_dir / "direct_jobs.json").read_text(encoding="utf-8")
    assert "secret-pass-999" not in manifest_text
    assert "sk-typo-secret-777" not in manifest_text
    assert "secret-pass-999" not in jobs_text
    assert "sk-typo-secret-777" not in jobs_text
    assert manifest["profile"]["base_url"] == "__INVALID_URL__"
    assert manifest["profile"]["options"]["endpoint_url"] == "__INVALID_URL__"
    jobs_data = json.loads(jobs_text)
    assert jobs_data["jobs"][0]["base_url"] == "__INVALID_URL__"
    assert jobs_data["jobs"][0]["endpoint"] is None

    # 即使宿主存在默认 OPENAI_API_KEY，非法 base_url 也必须失败关闭，严禁静默回退至公网默认端点
    adapter_loader.authorize_run(project_dir, run_id, max_dispatches=1)
    exec_res = adapter_loader.execute_run(project_dir, run_id, studio_root=REPO_ROOT)
    assert exec_res["status"] == "failed"
    assert exec_res["items"][0]["item_status"] == "failed"
    assert exec_res["items"][0]["error"] == "invalid_base_url"
