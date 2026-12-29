"""Task 1 单元测试：路径安全、项目写锁、原子 JSON 读写与最小领域包声明。"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

# 将 skills/studio-orchestrator/scripts 加入模块搜索路径
REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def test_resolve_studio_root_from_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认应反推定位到包含 domains/film-commercial/domain.json 的工作树根目录。"""
    import studio_paths

    monkeypatch.delenv("STUDIO_HOME", raising=False)
    root = studio_paths.resolve_studio_root()
    assert root == REPO_ROOT.resolve()
    assert (root / "domains" / "film-commercial" / "domain.json").is_file()


def test_resolve_studio_root_env_and_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """支持 STUDIO_HOME 与显式参数覆盖，并在路径无效时抛出 StudioError。"""
    import studio_paths

    fake_root = tmp_path / "custom_studio"
    domain_file = fake_root / "domains" / "film-commercial" / "domain.json"
    domain_file.parent.mkdir(parents=True)
    domain_file.write_text('{"schema_version": "1.0"}\n', encoding="utf-8")

    monkeypatch.setenv("STUDIO_HOME", str(fake_root))
    assert studio_paths.resolve_studio_root() == fake_root.resolve()

    # 显式参数优先级高于 STUDIO_HOME
    assert studio_paths.resolve_studio_root(REPO_ROOT) == REPO_ROOT.resolve()

    # 无效根目录应显式失败
    invalid_root = tmp_path / "not_a_studio"
    invalid_root.mkdir()
    with pytest.raises(studio_paths.StudioError):
        studio_paths.resolve_studio_root(invalid_root)

    monkeypatch.setenv("STUDIO_HOME", str(invalid_root))
    with pytest.raises(studio_paths.StudioError):
        studio_paths.resolve_studio_root()


def test_resolve_default_project_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """应按规则解析默认项目目录，尊重 STUDIO_PROJECTS_DIR，并拒绝非法 slug。"""
    import studio_paths

    monkeypatch.delenv("STUDIO_PROJECTS_DIR", raising=False)
    resolved = studio_paths.resolve_default_project_dir("watch_ad", tmp_path)
    assert resolved == (tmp_path / "projects" / "watch_ad").resolve()

    # 环境变量非空时优先生效
    custom_projects = tmp_path / "my_projects_vault"
    monkeypatch.setenv("STUDIO_PROJECTS_DIR", str(custom_projects))
    assert (
        studio_paths.resolve_default_project_dir("watch_ad", tmp_path)
        == custom_projects.resolve() / "watch_ad"
    )

    # 非法 slug 必须被拒绝
    for bad_slug in ("../evil", "a/b", "a\\b", "", "BadUpper", ".hidden"):
        with pytest.raises(studio_paths.SecurityError):
            studio_paths.resolve_default_project_dir(bad_slug, tmp_path)


@pytest.mark.parametrize(
    "valid_id",
    ["film-commercial", "mock_media", "a", "01_shot-kf", "watch_ad"],
)
def test_validate_identifier_accepts_valid(valid_id: str) -> None:
    """合法标识符应原样返回。"""
    import studio_paths

    assert studio_paths.validate_identifier(valid_id) == valid_id


@pytest.mark.parametrize(
    "bad_id",
    [
        "../evil",
        "a/b",
        "a\\b",
        "",
        "BadUpper",
        ".hidden",
        "-leading",
        "_leading",
        "has space",
        "trail_nl\n",
    ],
)
def test_validate_identifier_rejects_invalid(bad_id: str) -> None:
    """非法标识符必须抛出 SecurityError（StudioError 子类）。"""
    import studio_paths

    with pytest.raises(studio_paths.SecurityError):
        studio_paths.validate_identifier(bad_id)


def test_ensure_within_allows_child_and_blocks_traversal_and_prefix_bypass(
    tmp_path: Path,
) -> None:
    """ensure_within 应允许受控子路径，拦截 .. 穿越与兄弟前缀绕过。"""
    import studio_paths

    refs_dir = tmp_path / "project" / "refs"
    refs_dir.mkdir(parents=True)
    valid_child = refs_dir / "watch_front.png"
    valid_child.write_bytes(b"png")

    # 相对路径与绝对路径合法子文件均可解析通过
    assert studio_paths.ensure_within(refs_dir, "watch_front.png") == valid_child.resolve()
    assert studio_paths.ensure_within(refs_dir, valid_child) == valid_child.resolve()
    assert studio_paths.ensure_within(refs_dir, ".") == refs_dir.resolve()

    # 兄弟目录前缀绕过（refs vs refs_evil）
    evil_dir = tmp_path / "project" / "refs_evil"
    evil_dir.mkdir(parents=True)
    evil_file = evil_dir / "secret.png"
    evil_file.write_bytes(b"secret")

    with pytest.raises(studio_paths.SecurityError):
        studio_paths.ensure_within(refs_dir, "../refs_evil/secret.png")
    with pytest.raises(studio_paths.SecurityError):
        studio_paths.ensure_within(refs_dir, evil_file)

    # .. 路径穿越与空字节
    with pytest.raises(studio_paths.SecurityError):
        studio_paths.ensure_within(refs_dir, "../../etc/passwd")
    with pytest.raises(studio_paths.SecurityError):
        studio_paths.ensure_within(refs_dir, "bad\x00name.png")


def test_atomic_write_json_and_read_json_utf8_roundtrip(tmp_path: Path) -> None:
    """atomic_write_json 与 read_json 应完整往返 UTF-8 中文数据且不遗留临时文件。"""
    import studio_paths

    target = tmp_path / "nested" / "contract.json"
    payload = {
        "schema_version": "1.0",
        "title": "钛金属智能手表广告",
        "notes": ["冷色轮廓光", "深石板背景"],
        "count": 3,
    }

    studio_paths.atomic_write_json(target, payload)
    assert target.is_file()
    raw_text = target.read_text(encoding="utf-8")
    assert "钛金属智能手表广告" in raw_text
    assert studio_paths.read_json(target) == payload

    # 覆盖写入并确保目录下无残留 .tmp 文件
    payload_v2 = {**payload, "count": 4}
    studio_paths.atomic_write_json(target, payload_v2)
    assert studio_paths.read_json(target) == payload_v2
    leftovers = [p for p in target.parent.iterdir() if p.name != target.name]
    assert leftovers == []


def test_project_lock_exclusive_and_clean_release(tmp_path: Path) -> None:
    """ProjectLock 应互斥阻止并发获取并抛出 LockTimeoutError，退出后干净释放。"""
    import studio_paths

    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    lock_file = project_dir / "work" / ".lock"

    with studio_paths.ProjectLock(project_dir, timeout_sec=0.5, poll_sec=0.01):
        assert lock_file.is_file()
        with pytest.raises(studio_paths.LockTimeoutError):
            with studio_paths.ProjectLock(project_dir, timeout_sec=0.08, poll_sec=0.01):
                pass

    # 正常退出后锁文件应已被清理，且可再次获取
    assert not lock_file.exists()

    # 异常退出时也必须释放锁
    with pytest.raises(RuntimeError):
        with studio_paths.ProjectLock(project_dir, timeout_sec=0.5, poll_sec=0.01):
            assert lock_file.is_file()
            raise RuntimeError("boom")
    assert not lock_file.exists()

    # 多线程竞争测试：第二线程应等待直到第一线程释放后才成功获取
    acquired_order: list[str] = []
    ready = threading.Event()

    def holder() -> None:
        with studio_paths.ProjectLock(project_dir, timeout_sec=1.0, poll_sec=0.01):
            acquired_order.append("first_enter")
            ready.set()
            time.sleep(0.1)
            acquired_order.append("first_exit")

    t = threading.Thread(target=holder)
    t.start()
    ready.wait(timeout=1.0)
    with studio_paths.ProjectLock(project_dir, timeout_sec=1.0, poll_sec=0.01):
        acquired_order.append("second_enter")
    t.join(timeout=2.0)

    assert acquired_order == ["first_enter", "first_exit", "second_enter"]


def test_domain_packs_valid_minimal_schemas() -> None:
    """film-commercial（M2）与 report-brief（M1 夹具）领域声明必须合法且符合规范。"""
    film_path = REPO_ROOT / "domains" / "film-commercial" / "domain.json"
    report_path = REPO_ROOT / "tests" / "fixtures" / "domains" / "report-brief" / "domain.json"

    assert film_path.is_file()
    assert report_path.is_file()

    film = json.loads(film_path.read_text(encoding="utf-8"))
    assert film["schema_version"] == "1.0"
    assert film["domain_id"] == "film-commercial"
    assert len(film["stages"]) >= 3

    for cap in ("image_generation", "single_image_edit"):
        profile = film["default_engine_profiles"][cap]
        assert profile["adapter"] == "direct_model"
        assert profile["execution_mode"] == "http_api"
        assert profile["alternatives"] == ["colab_media", "mock_media"]

    film_stages = {s["id"]: s for s in film["stages"]}
    assert film_stages["intake"]["ui_widget"] == "intake_upload"
    assert film_stages["plan"]["ui_widget"] == "plan_cards"
    assert film_stages["plan"]["gate"]["id"] == "gate_1_plan"
    assert film_stages["plan"]["gate"]["gate_kind"] == "plan_approval"
    assert film_stages["keyframe_production"]["ui_widget"] == "gallery_review"
    assert film_stages["keyframe_production"]["critic"]["enabled"] is True
    assert film_stages["keyframe_production"]["critic"]["max_auto_retries"] == 2
    assert film_stages["keyframe_production"]["gate"]["id"] == "gate_2_keyframes"
    assert film_stages["keyframe_production"]["gate"]["gate_kind"] == "artifact_lock"
    assert film_stages["video_production"].get("status_hint") != "planned"
    assert film_stages["video_production"]["gate"]["gate_kind"] == "artifact_lock"
    assert film_stages["post_delivery"].get("status_hint") != "planned"
    assert film_stages["post_delivery"]["gate"]["gate_kind"] == "delivery_accept"

    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["schema_version"] == "1.0"
    assert report["domain_id"] == "report-brief"
    assert len(report["stages"]) >= 3

    text_profile = report["default_engine_profiles"]["text_generation"]
    assert text_profile["adapter"] == "mock_media"
    assert text_profile["options"] == {"output_format": "markdown"}

    report_stages = {s["id"]: s for s in report["stages"]}
    assert report_stages["plan"]["gate"]["id"] == "gate_1_outline"
    assert report_stages["plan"]["gate"]["gate_kind"] == "plan_approval"
    assert report_stages["draft_production"]["critic"]["enabled"] is False
    assert report_stages["draft_production"]["critic"]["max_auto_retries"] == 0
    assert report_stages["draft_production"]["gate"]["id"] == "gate_2_drafts"
    assert report_stages["draft_production"]["gate"]["gate_kind"] == "artifact_lock"
    assert report_stages["final_delivery"]["ui_widget"] == "delivery_view"
    assert report_stages["final_delivery"]["gate"]["id"] == "gate_3_delivery"
    assert report_stages["final_delivery"]["gate"]["gate_kind"] == "delivery_accept"
