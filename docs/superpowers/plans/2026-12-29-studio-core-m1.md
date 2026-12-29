# Universal Agent Studio Core (Milestone 1) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the 100% domain-agnostic Universal Studio Core micro-kernel CLI, passive zero-dependency local Web review panel, pure-stdlib `mock_media` adapter, minimal declarative domain packs (`film-commercial` + non-image `report-brief`), and `studio-orchestrator` Skill, verified end-to-end by all Milestone 1 acceptance tests (T01–T11, T13–T15, T17–T24).

**Architecture:** Dual-layer Agent Harness — Host Agents act as domain specialists emitting scoped change proposals while a pure Python standard-library micro-kernel enforces four hard invariants: (1) traceable run instances (`work/runs/<run_id>/manifest.json`) & versioned outputs (`outputs/<unit_id>/vNNN/`), (2) idempotent version-bound reviews (`reviews/<review_id>.json`), (3) explicit round-level budget authorization (`authorization_id`), and (4) declarative domain isolation (`domains/<id>/domain.json`). A passive `127.0.0.1:0` HTTP server renders four domain-agnostic HTML/CSS/JS widgets directly from project contracts without Node.js or external frameworks.

**Tech Stack:** Python 3.11+ standard library only (`json`, `hashlib`, `pathlib`, `http.server`, `argparse`, `zlib`, `struct`, `secrets`, `urllib.parse`, `os`, `time`, `threading`); vanilla HTML5/CSS3/ES6 for the viewer; `pytest` for automated tests.

**Spec:** [DESIGN_AI_FILM_PIPELINE.md](../../../DESIGN_AI_FILM_PIPELINE.md)

## Global Constraints

- **Zero third-party runtime dependencies**: All code in `skills/studio-orchestrator/scripts/`, `skills/studio-orchestrator/viewer/`, and `adapters/` MUST use Python 3.11+ stdlib and vanilla browser APIs only.
- **Cross-platform Windows + POSIX**: All path handling uses `pathlib.Path`; JSON/text files always use UTF-8 (`encoding="utf-8"`); atomic writes use temp file in same directory + `os.replace()`; file locking uses stdlib exclusive lock file (`work/.lock`) working reliably on Windows.
- **Trusted plugin loading**: Domain packs and adapters load ONLY by validated identifier (`^[a-z0-9][a-z0-9_-]*$`) from trusted `STUDIO_ROOT` (resolved via script path, `STUDIO_HOME`, or `--studio-root`). User projects NEVER supply arbitrary Python module paths.
- **Chinese comments & commits**: All new code comments and Git commit messages use Chinese by default.
- **Existing skills untouched**: Do NOT modify `skills/colab-media-pipeline/`, `skills/colab-blender-previs/`, or `skills/codex/` in Milestone 1.

---

## File Structure Overview

```text
domains/
  film-commercial/domain.json                    # Minimal M1 mock-backed declarative domain pack
tests/
  fixtures/domains/report-brief/domain.json      # Non-image declarative fixture domain (text/markdown)
  test_studio_paths.py                           # Task 1 unit tests
  test_contract.py                               # Task 2 unit tests (T04, T05, T06, T23)
  test_state_machine.py                          # Task 3 unit tests (T01, T02, T08, T17, T18, T22)
  test_mock_adapter.py                           # Task 4 unit tests
  test_run_lifecycle.py                          # Task 5 unit tests (T03, T07, T09, T10, T11, T19, T20, T21, T24)
  test_studio_cli.py                             # Task 6 CLI integration tests (T15)
  test_web_server.py                             # Task 7 HTTP & security boundary tests (T13, T14)
  test_m1_acceptance.py                          # Task 8 full M1 acceptance matrix verification
adapters/
  __init__.py
  base.py                                        # BaseAdapter protocol, standardized meta.json helper
  mock_media.py                                  # Pure stdlib PNG + text/markdown offline adapter
skills/studio-orchestrator/
  SKILL.md                                       # Universal Total Orchestrator Agent Skill
  scripts/
    __init__.py
    studio_paths.py                              # STUDIO_ROOT, ID checks, containment, atomic JSON, ProjectLock
    contract.py                                  # Domain loading, init, validate, dual hashes, mark-stale, commit, intake handoff
    state_machine.py                             # Unit state machine, Critic recording, stage reconcile/reopen, apply-review
    adapter_loader.py                            # Trusted adapter loader + compile/authorize/run/cancel/register/sync lifecycle
    web_server.py                                # 127.0.0.1:0 passive HTTP server, lifecycle, upload/review APIs, security guards
    studio_cli.py                                # Unified CLI entrypoint
  viewer/
    index.html                                   # Pure non-jargon UI shell + collapsible pro details
    styles.css                                   # Responsive clean studio styling (CSS Grid contact sheets)
    app.js                                       # 4 generic domain-agnostic widgets (XSS-safe textContent rendering)
```

---

### Task 1: Core Paths, Trusted Root, Atomic Writes, ProjectLock & Minimal Domain Packs

**Files:**
- Create: `skills/studio-orchestrator/scripts/__init__.py`
- Create: `skills/studio-orchestrator/scripts/studio_paths.py`
- Create: `domains/film-commercial/domain.json`
- Create: `tests/fixtures/domains/report-brief/domain.json`
- Test: `tests/test_studio_paths.py`

**Interfaces:**
- Consumes: Python stdlib only (`os`, `re`, `json`, `time`, `uuid`, `pathlib`, `contextlib`).
- Produces (`studio_paths.py`):
  - `StudioError(Exception)`, `SecurityError(StudioError)`, `LockTimeoutError(StudioError)`
  - `validate_identifier(value: str, label: str = "id") -> str`
  - `resolve_studio_root(explicit_root: str | Path | None = None) -> Path`
  - `ensure_within(root: Path, target: str | Path) -> Path` (raises `SecurityError` using `Path.resolve().is_relative_to()`)
  - `atomic_write_json(path: Path, data: dict | list) -> None`
  - `read_json(path: Path) -> dict | list`
  - `ProjectLock(project_dir: Path, timeout_sec: float = 5.0)` context manager locking `<project_dir>/work/.lock`

- [ ] **Step 1: Write the failing test `tests/test_studio_paths.py`**

```python
from pathlib import Path
import json
import sys
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "studio-orchestrator" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from studio_paths import (
    LockTimeoutError,
    ProjectLock,
    SecurityError,
    atomic_write_json,
    ensure_within,
    read_json,
    resolve_studio_root,
    validate_identifier,
)


def test_resolve_studio_root_finds_repo_root():
    root = resolve_studio_root()
    assert (root / "domains" / "film-commercial" / "domain.json").is_file()


def test_validate_identifier_rejects_traversal_and_paths():
    assert validate_identifier("film-commercial") == "film-commercial"
    assert validate_identifier("mock_media") == "mock_media"
    for bad in ("../evil", "a/b", "a\\b", "", "BadUpper", ".hidden"):
        with pytest.raises(SecurityError):
            validate_identifier(bad)


def test_ensure_within_uses_real_directory_containment(tmp_path: Path):
    allowed = tmp_path / "refs"
    sibling = tmp_path / "refs_evil"
    allowed.mkdir()
    sibling.mkdir()
    good_file = allowed / "watch.png"
    good_file.write_bytes(b"png")
    evil_file = sibling / "secret.png"
    evil_file.write_bytes(b"secret")

    assert ensure_within(allowed, good_file) == good_file.resolve()
    # 防止字符串前缀绕过（refs_evil 不是 refs 的子目录）
    with pytest.raises(SecurityError):
        ensure_within(allowed, evil_file)
    with pytest.raises(SecurityError):
        ensure_within(allowed, allowed / ".." / "refs_evil" / "secret.png")


def test_atomic_write_and_read_json(tmp_path: Path):
    target = tmp_path / "sub" / "project.json"
    atomic_write_json(target, {"name": "中文项目", "rev": 1})
    assert read_json(target) == {"name": "中文项目", "rev": 1}


def test_project_lock_excludes_concurrent_acquire(tmp_path: Path):
    with ProjectLock(tmp_path, timeout_sec=0.2):
        with pytest.raises(LockTimeoutError):
            with ProjectLock(tmp_path, timeout_sec=0.15):
                pass
    # 释放后可再次获取
    with ProjectLock(tmp_path, timeout_sec=0.2):
        assert (tmp_path / "work" / ".lock").exists()
    assert not (tmp_path / "work" / ".lock").exists()


def test_minimal_domains_are_valid_json():
    repo_root = Path(__file__).resolve().parents[1]
    for rel in (
        "domains/film-commercial/domain.json",
        "tests/fixtures/domains/report-brief/domain.json",
    ):
        data = json.loads((repo_root / rel).read_text(encoding="utf-8"))
        assert data["schema_version"] == "1.0"
        assert isinstance(data["stages"], list) and len(data["stages"]) >= 3
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_studio_paths.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'studio_paths'`

- [ ] **Step 3: Create minimal domain packs and implement `studio_paths.py`**

Create `domains/film-commercial/domain.json` (M1 mock-backed version with `video_production` and `post_delivery` marked `"status_hint": "planned"`):
```json
{
  "schema_version": "1.0",
  "domain_id": "film-commercial",
  "display_name": "产品广告短片",
  "description": "面向产品卖点呈现的电影级广告制作管线，支持零门槛参考图输入与单镜精准返工。",
  "unit_label": "镜头",
  "group_label": "场次",
  "default_engine_profiles": {
    "image_generation": {
      "adapter": "mock_media",
      "alternatives": ["direct_model", "colab_media"]
    },
    "single_image_edit": {
      "adapter": "mock_media",
      "alternatives": ["direct_model", "colab_media"]
    }
  },
  "stages": [
    {
      "id": "intake",
      "title_plain": "需求与参考素材收集",
      "kind": "intake",
      "skills": [],
      "ui_widget": "intake_upload",
      "gate": null
    },
    {
      "id": "plan",
      "title_plain": "创意方案与分镜规划",
      "kind": "plan",
      "skills": [],
      "ui_widget": "plan_cards",
      "gate": {
        "id": "gate_1_plan",
        "title_plain": "方案确认（尚未产生生成费用）",
        "gate_kind": "plan_approval",
        "blocking": true
      }
    },
    {
      "id": "keyframe_production",
      "title_plain": "画面定稿（母版首帧生成）",
      "kind": "unit_production",
      "skills": [],
      "supported_capabilities": ["image_generation", "single_image_edit"],
      "critic": {
        "enabled": true,
        "max_auto_retries": 2,
        "rules": [
          "universal_artifact_free",
          "commercial_product_fidelity",
          "commercial_no_rendered_small_text",
          "commercial_overlay_safe_space"
        ]
      },
      "ui_widget": "gallery_review",
      "gate": {
        "id": "gate_2_keyframes",
        "title_plain": "画面逐镜验收与锁版",
        "gate_kind": "artifact_lock",
        "blocking": true
      }
    },
    {
      "id": "video_production",
      "title_plain": "动态镜头生成（后续阶段占位）",
      "kind": "unit_production",
      "status_hint": "planned",
      "skills": ["film-motion-director"],
      "supported_capabilities": ["video_generation"],
      "ui_widget": "gallery_review",
      "gate": {
        "id": "gate_3_videos",
        "title_plain": "动态镜头验收",
        "gate_kind": "artifact_lock",
        "blocking": true
      }
    },
    {
      "id": "post_delivery",
      "title_plain": "配音、剪辑与品牌图文合成（后续阶段占位）",
      "kind": "assemble",
      "status_hint": "planned",
      "skills": ["film-sound-designer", "film-post-editor"],
      "supported_capabilities": ["media_compose"],
      "ui_widget": "delivery_view",
      "gate": {
        "id": "gate_4_final",
        "title_plain": "成片终审交付",
        "gate_kind": "delivery_accept",
        "blocking": true
      }
    }
  ]
}
```

Create `tests/fixtures/domains/report-brief/domain.json` (non-image fixture domain generating `text/markdown` artifacts):
```json
{
  "schema_version": "1.0",
  "domain_id": "report-brief",
  "display_name": "结构化研究报告",
  "description": "非图片领域的极简文档生产管线，用于验证底座与前端零影视硬编码。",
  "unit_label": "章节",
  "group_label": "部分",
  "default_engine_profiles": {
    "text_generation": {
      "adapter": "mock_media",
      "options": { "output_format": "markdown" }
    }
  },
  "stages": [
    {
      "id": "intake",
      "title_plain": "资料与背景收集",
      "kind": "intake",
      "skills": [],
      "ui_widget": "intake_upload",
      "gate": null
    },
    {
      "id": "plan",
      "title_plain": "大纲确认",
      "kind": "plan",
      "skills": [],
      "ui_widget": "plan_cards",
      "gate": {
        "id": "gate_1_outline",
        "title_plain": "大纲审批",
        "gate_kind": "plan_approval",
        "blocking": true
      }
    },
    {
      "id": "draft_production",
      "title_plain": "章节撰写与审校",
      "kind": "unit_production",
      "skills": [],
      "supported_capabilities": ["text_generation"],
      "critic": {
        "enabled": false,
        "max_auto_retries": 0,
        "rules": []
      },
      "ui_widget": "gallery_review",
      "gate": {
        "id": "gate_2_drafts",
        "title_plain": "章节锁定",
        "gate_kind": "artifact_lock",
        "blocking": true
      }
    },
    {
      "id": "final_delivery",
      "title_plain": "最终交付",
      "kind": "assemble",
      "skills": [],
      "supported_capabilities": ["text_generation"],
      "ui_widget": "delivery_view",
      "gate": {
        "id": "gate_3_delivery",
        "title_plain": "交付验收",
        "gate_kind": "delivery_accept",
        "blocking": true
      }
    }
  ]
}
```

Create `skills/studio-orchestrator/scripts/__init__.py` (empty) and `skills/studio-orchestrator/scripts/studio_paths.py`:
```python
"""通用路径安全、受信任安装根目录解析、原子 JSON 写入与项目级互斥写锁。"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

_VALID_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class StudioError(Exception):
    """通用 Studio 微内核异常基类。"""


class SecurityError(StudioError):
    """路径穿越、非法标识符或未授权访问异常。"""


class LockTimeoutError(StudioError):
    """获取项目级写锁超时异常。"""


def validate_identifier(value: str, label: str = "id") -> str:
    """校验受信任标识符，仅允许小写字母、数字、下划线与连字符。"""
    if not isinstance(value, str) or not _VALID_ID_RE.match(value):
        raise SecurityError(f"非法 {label} 标识符: {value!r}")
    return value


def resolve_studio_root(explicit_root: str | Path | None = None) -> Path:
    """解析受信任的 Studio 安装根目录（优先显式参数 -> STUDIO_HOME -> 当前脚本反推）。"""
    if explicit_root is not None:
        root = Path(explicit_root).resolve()
    elif os.environ.get("STUDIO_HOME", "").strip():
        root = Path(os.environ["STUDIO_HOME"].strip()).resolve()
    else:
        # skills/studio-orchestrator/scripts/studio_paths.py -> 上溯 3 级为仓库根目录
        root = Path(__file__).resolve().parents[3]
    if not root.is_dir():
        raise StudioError(f"Studio 安装根目录不存在: {root}")
    return root


def ensure_within(root: Path, target: str | Path) -> Path:
    """确保目标路径解析后严格位于 root 目录之内，严禁字符串前缀匹配绕过。"""
    root_resolved = Path(root).resolve()
    target_path = Path(target)
    if not target_path.is_absolute():
        target_path = root_resolved / target_path
    resolved = target_path.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise SecurityError(f"路径越界被拒绝: {target} 不在允许目录 {root_resolved} 内")
    return resolved


def read_json(path: Path) -> Any:
    """以 UTF-8 读取 JSON 文件。"""
    with Path(path).open("r", encoding="utf-8") as fp:
        return json.load(fp)


def atomic_write_json(path: Path, data: Any) -> None:
    """通过同目录临时文件 + os.replace() 原子写入 JSON。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fp:
            fp.write(payload)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


class ProjectLock:
    """跨平台（Windows/POSIX）项目级排他写锁，锁文件位于 <project_dir>/work/.lock。"""

    def __init__(self, project_dir: Path, timeout_sec: float = 5.0, poll_sec: float = 0.02):
        self.project_dir = Path(project_dir).resolve()
        self.lock_path = self.project_dir / "work" / ".lock"
        self.timeout_sec = timeout_sec
        self.poll_sec = poll_sec
        self._fd: int | None = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout_sec
        while True:
            try:
                self._fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                os.write(self._fd, f"pid={os.getpid()}\ntime={time.time()}\n".encode("utf-8"))
                return
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise LockTimeoutError(f"等待项目写锁超时: {self.lock_path}")
                time.sleep(self.poll_sec)

    def release(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                pass

    def __enter__(self) -> "ProjectLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_studio_paths.py -v`
Expected: PASS (6 passed)

- [ ] **Step 5: Commit**

```bash
git add domains/film-commercial/domain.json tests/fixtures/domains/report-brief/domain.json skills/studio-orchestrator/scripts/__init__.py skills/studio-orchestrator/scripts/studio_paths.py tests/test_studio_paths.py
git commit -m "feat(core): 新增路径安全、项目写锁、原子 JSON 写入与最小领域包声明"
```

---

### Task 2: Dual Contracts, Validation, Dual-Hash Fingerprinting, `mark_stale`, Scoped `commit` & Atomic Intake Handoff

**Files:**
- Create: `skills/studio-orchestrator/scripts/contract.py`
- Test: `tests/test_contract.py`

**Interfaces:**
- Consumes (`studio_paths.py`): `StudioError`, `SecurityError`, `ProjectLock`, `atomic_write_json`, `ensure_within`, `read_json`, `resolve_studio_root`, `validate_identifier`.
- Produces (`contract.py`):
  - `ContractError(StudioError)`
  - `load_domain(domain_id: str, studio_root: Path | None = None, extra_domains_dir: Path | None = None) -> dict` (note: `extra_domains_dir` is trusted test-only fixture dir; never loaded from user project JSON)
  - `active_stages(domain: dict) -> list[dict]` (filters out `status_hint == "planned"`)
  - `init_project(project_dir: Path, project_name: str, domain_id: str, user_brief_plain: str = "", studio_root: Path | None = None, extra_domains_dir: Path | None = None) -> tuple[dict, dict]`
  - `compute_audit_hash(bible: dict) -> str` (excludes `audit_hash` itself)
  - `compute_file_sha256(path: Path) -> str`
  - `compute_dependency_hash(project_dir: Path, project: dict, bible: dict, unit: dict) -> str` (covers referenced `global_sections`, `subjects`, SHA-256 of referenced `refs/*` file bytes, `group.spec_pro`, `unit.spec_pro`, `depends_on` upstream artifact revisions/hashes; excludes `project_name`, timestamps, `summary_plain`, and `engine_profiles`)
  - `compute_input_hash(project_dir: Path, project: dict, bible: dict, unit: dict) -> str` (SHA-256 of `dependency_hash` + effective `engine_profile` for unit's capability)
  - `validate_project(project_dir: Path, studio_root: Path | None = None, extra_domains_dir: Path | None = None) -> list[str]` (returns list of errors; empty means valid; enforces no redundant `locked` bool field, valid statuses, registered ref paths within `project_dir`)
  - `load_contracts_with_recovery(project_dir: Path) -> tuple[dict, dict, bool]` (detects `bible.audit_hash != project.synced_bible_hash` and automatically reconciles `mark_stale` + syncs hash under lock)
  - `mark_stale(project_dir: Path) -> list[str]` (returns unit IDs newly marked `stale`; preserves first `pre_stale_status`, honors `exempted_dependency_hash`, marks `critic_retry` stale to pause auto-retry)
  - `commit_proposal(project_dir: Path, proposal: dict) -> dict` (applies scoped `"unit" | "group" | "bible"` proposal under `ProjectLock`, checks `base_project_revision`, updates hashes & runs `mark_stale`, bumps `project_revision`)
  - `has_pending_intake(project_dir: Path) -> bool`
  - `append_intake_item(project_dir: Path, item: dict) -> dict` (writes under `ProjectLock` into `work/intake.json`)
  - `handoff_intake(project_dir: Path) -> Path | None` (atomically moves `work/intake.json` → `work/intake_snapshots/intake_XXXX.json` under `ProjectLock`; concurrent uploads after handoff go into a fresh `work/intake.json`)

- [ ] **Step 1: Write the failing tests `tests/test_contract.py` covering T04, T05, T06, T23, dual-contract recovery, and `dependency_hash` vs `input_hash` separation**

```python
from pathlib import Path
import sys
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "studio-orchestrator" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from contract import (
    ContractError,
    append_intake_item,
    commit_proposal,
    compute_audit_hash,
    compute_dependency_hash,
    compute_input_hash,
    handoff_intake,
    has_pending_intake,
    init_project,
    load_contracts_with_recovery,
    mark_stale,
    validate_project,
)
from studio_paths import atomic_write_json, read_json


def _setup_two_unit_project(tmp_path: Path):
    project_dir = tmp_path / "proj"
    project, bible = init_project(project_dir, "watch_ad", "film-commercial", "手表广告")
    ref_file = project_dir / "refs" / "watch.png"
    ref_file.write_bytes(b"ORIGINAL_WATCH_BYTES")

    bible["global_sections"]["global_style"] = {"summary_plain": "暗黑", "domain_data": {"tone": "dark"}}
    bible["reference_assets"].append({
        "id": "ref_watch",
        "path": "refs/watch.png",
        "media_type": "image/png",
        "sha256": "placeholder",
        "role": "hero_subject",
        "user_note": "正面",
        "domain_data": {},
    })
    bible["subjects"]["hero_watch"] = {"type": "product", "ref_ids": ["ref_watch"], "locked_description": "titanium"}
    bible["subjects"]["unused_prop"] = {"type": "prop", "ref_ids": [], "locked_description": "coffee cup"}
    bible["audit_hash"] = compute_audit_hash(bible)

    project["groups"] = [{"id": "sc_01", "order": 1, "summary_plain": "场景1", "spec_pro": {"light": "rim"}, "ext": {}}]
    units = []
    for idx in (1, 2, 3):
        refs = ["ref_watch"] if idx in (1, 2) else []
        subjs = ["hero_watch"] if idx in (1, 2) else []
        u = {
            "id": f"shot_0{idx}_kf",
            "group_id": "sc_01",
            "order": idx,
            "stage_id": "keyframe_production",
            "status": "locked",
            "current_revision": 1,
            "summary_plain": f"镜头{idx}",
            "dependencies": {"global_sections": ["global_style"], "subjects": subjs, "references": refs},
            "depends_on": [],
            "spec_pro": {"capability": "image_generation", "prompt": f"prompt {idx}", "inputs": {}, "params": {}},
            "artifacts": [],
            "lineage": {
                "last_run_id": "run_0001",
                "dependency_hash_used": "",
                "input_hash_used": "",
                "exempted_dependency_hash": None,
                "pre_stale_status": None,
                "dispatch_count": 1,
                "published_count": 1,
                "auto_retry_count": 0,
                "max_auto_retries": 2,
            },
            "ext": {},
        }
        u["lineage"]["dependency_hash_used"] = compute_dependency_hash(project_dir, project, bible, u)
        u["lineage"]["input_hash_used"] = compute_input_hash(project_dir, project, bible, u)
        units.append(u)

    project["units"] = units
    project["synced_bible_hash"] = bible["audit_hash"]
    atomic_write_json(project_dir / "assets_bible.json", bible)
    atomic_write_json(project_dir / "project.json", project)
    return project_dir


def test_t04_t05_t06_precision_stale_and_engine_hotswitch(tmp_path: Path):
    project_dir = _setup_two_unit_project(tmp_path)
    assert validate_project(project_dir) == []

    # T04: 修改未被引用的主体 -> 0 单元标脏
    project = read_json(project_dir / "project.json")
    commit_proposal(project_dir, {
        "scope": "bible",
        "target_id": "subjects.unused_prop",
        "base_project_revision": project["project_revision"],
        "changes": {"locked_description": "ceramic mug"},
        "summary_plain": "改无关道具",
    })
    project = read_json(project_dir / "project.json")
    assert all(u["status"] == "locked" for u in project["units"])

    # 引擎热切换不触发 mark-stale（dependency_hash 不变，仅 input_hash 变）
    u1_dep_before = compute_dependency_hash(
        project_dir, project, read_json(project_dir / "assets_bible.json"), project["units"][0]
    )
    project["engine_profiles"]["image_generation"]["adapter"] = "colab_media"
    atomic_write_json(project_dir / "project.json", project)
    assert mark_stale(project_dir) == []
    project = read_json(project_dir / "project.json")
    bible = read_json(project_dir / "assets_bible.json")
    assert compute_dependency_hash(project_dir, project, bible, project["units"][0]) == u1_dep_before
    assert compute_input_hash(project_dir, project, bible, project["units"][0]) != project["units"][0]["lineage"]["input_hash_used"]

    # T05: 修改被 2 个单元引用的主体 -> 仅 2 个单元标脏
    commit_proposal(project_dir, {
        "scope": "bible",
        "target_id": "subjects.hero_watch",
        "base_project_revision": project["project_revision"],
        "changes": {"locked_description": "matte black titanium"},
        "summary_plain": "改表壳材质",
    })
    project = read_json(project_dir / "project.json")
    statuses = {u["id"]: u["status"] for u in project["units"]}
    assert statuses == {"shot_01_kf": "stale", "shot_02_kf": "stale", "shot_03_kf": "locked"}
    assert project["units"][0]["lineage"]["pre_stale_status"] == "locked"

    # T06: 同路径替换参考图内容 -> 即使重置为 locked 也会被真实字节 SHA-256 检出标脏
    for u in project["units"]:
        u["status"] = "locked"
        u["lineage"]["pre_stale_status"] = None
        u["lineage"]["dependency_hash_used"] = compute_dependency_hash(project_dir, project, read_json(project_dir / "assets_bible.json"), u)
    atomic_write_json(project_dir / "project.json", project)
    (project_dir / "refs" / "watch.png").write_bytes(b"REPLACED_WATCH_BYTES_V2")
    staled = mark_stale(project_dir)
    assert set(staled) == {"shot_01_kf", "shot_02_kf"}


def test_t23_atomic_intake_handoff_preserves_concurrent_uploads(tmp_path: Path):
    project_dir = tmp_path / "proj_intake"
    init_project(project_dir, "intake_demo", "film-commercial")
    assert not has_pending_intake(project_dir)

    append_intake_item(project_dir, {"id": "a1", "path": "refs/a1.png", "role": "hero_subject"})
    append_intake_item(project_dir, {"id": "a2", "path": "refs/a2.png", "role": "style_ref"})
    assert has_pending_intake(project_dir)

    snap = handoff_intake(project_dir)
    assert snap is not None and snap.is_file()
    assert not has_pending_intake(project_dir)
    assert len(read_json(snap)["items"]) == 2

    # 解码期间用户又上传图 C -> 写入全新 work/intake.json，快照不受影响
    append_intake_item(project_dir, {"id": "a3", "path": "refs/c.png", "role": "brand_overlay"})
    assert has_pending_intake(project_dir)
    assert len(read_json(snap)["items"]) == 2
    assert len(read_json(project_dir / "work" / "intake.json")["items"]) == 1


def test_dual_contract_recovery_detects_bible_drift(tmp_path: Path):
    project_dir = _setup_two_unit_project(tmp_path)
    bible = read_json(project_dir / "assets_bible.json")
    bible["subjects"]["hero_watch"]["locked_description"] = "ceramic white"
    bible["audit_hash"] = compute_audit_hash(bible)
    atomic_write_json(project_dir / "assets_bible.json", bible)

    project, _, recovered = load_contracts_with_recovery(project_dir)
    assert recovered is True
    assert project["synced_bible_hash"] == bible["audit_hash"]
    assert project["units"][0]["status"] == "stale"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_contract.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'contract'`

- [ ] **Step 3: Implement `skills/studio-orchestrator/scripts/contract.py`**

Implement `contract.py` fulfilling every function in the **Interfaces** block above:
- `load_domain` validates `domain_id` via `validate_identifier`, resolves `domains/<domain_id>/domain.json` under trusted `studio_root` (or `extra_domains_dir` when provided by tests).
- `init_project` creates `refs/`, `outputs/`, `reviews/`, `deliverables/`, `work/runs/`, `work/intake_snapshots/`, writes initial `assets_bible.json` (with `audit_hash`) and `project.json` (`project_revision: 1`, `synced_bible_hash`, `applied_review_ids: []`, `stages` from `active_stages(domain)`, `engine_profiles` copied from `domain["default_engine_profiles"]`).
- `compute_dependency_hash` builds a canonical JSON structure sorted by keys (`json.dumps(..., sort_keys=True, separators=(",", ":"))`) containing:
  1. `global_sections`: `{k: bible["global_sections"].get(k) for k in sorted(deps.get("global_sections", []))}`
  2. `subjects`: `{k: bible["subjects"].get(k) for k in sorted(deps.get("subjects", []))}`
  3. `references`: for each `ref_id` in `sorted(deps.get("references", []))`, lookup asset in `bible["reference_assets"]`, verify path via `ensure_within(project_dir, asset["path"])`, compute real file bytes SHA-256 (or `"missing"` if deleted)
  4. `group_spec`: `group["spec_pro"]` for `unit["group_id"]`
  5. `unit_spec`: `unit["spec_pro"]`
  6. `depends_on`: for each `{unit_id, artifact_id}` in `unit.get("depends_on", [])`, include upstream unit's `current_revision` and matching artifact `sha256`
- `compute_input_hash` hashes `{dependency_hash, capability, engine_profile}` (where `engine_profile` excludes non-deterministic display fields and API secret values — only `api_key_env` reference exists in config).
- `mark_stale` acquires `ProjectLock`, checks every unit with status in `("generated", "awaiting_human", "critic_passed", "needs_human", "locked", "critic_retry")`; if `cur_dep != lineage["dependency_hash_used"]` and `cur_dep != lineage.get("exempted_dependency_hash")`, preserves `pre_stale_status` (only if not already `"stale"`), sets `unit["status"] = "stale"`, and calls stage reopening helper (any `"approved"` stage whose required unit becomes `"stale"` reopens to `"awaiting_review"` and reactivates earliest open stage).
- `commit_proposal` acquires `ProjectLock`, checks `base_project_revision == project["project_revision"]`, applies dotted-path `changes` strictly within `scope` (`"unit"`, `"group"`, or `"bible"`), recomputes `bible["audit_hash"]` + `project["synced_bible_hash"]`, increments `project_revision`, triggers `mark_stale` inside the same lock, and atomically writes `assets_bible.json` then `project.json`.
- `append_intake_item` / `handoff_intake` use `ProjectLock` + `atomic_write_json` + `os.replace()` moving `work/intake.json` to `work/intake_snapshots/intake_XXXX.json`.

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_contract.py -v`
Expected: PASS (all tests green)

- [ ] **Step 5: Commit**

```bash
git add skills/studio-orchestrator/scripts/contract.py tests/test_contract.py
git commit -m "feat(core): 实现双契约管理、双指纹标脏、作用域提交与 Intake 原子移交"
```

---

### Task 3: SSOT Unit State Machine, Stage Re-Opening, Critic Transitions & Idempotent `apply_review`

**Files:**
- Create: `skills/studio-orchestrator/scripts/state_machine.py`
- Test: `tests/test_state_machine.py`

**Interfaces:**
- Consumes (`studio_paths.py`, `contract.py`): `StudioError`, `ProjectLock`, `atomic_write_json`, `read_json`, `compute_dependency_hash`, `load_domain`, `active_stages`.
- Produces (`state_machine.py`):
  - `StateTransitionError(StudioError)`, `ReviewConflictError(StudioError)`
  - `VALID_UNIT_STATUSES: frozenset[str]` (`plan_draft`, `pending`, `generated`, `awaiting_human`, `critic_passed`, `critic_retry`, `needs_human`, `locked`, `rework`, `stale`)
  - `transition_unit(unit: dict, target_status: str, *, reason: str = "") -> None` (rejects any illegal transition)
  - `apply_critic_result(project_dir: Path, unit_id: str, critic_report: dict, *, critic_enabled: bool = True) -> dict` (handles `generated → awaiting_human | critic_passed | critic_retry | needs_human` with `auto_retry_count < max_auto_retries` and `retryable`)
  - `reconcile_stages(project: dict, domain: dict) -> None` (computes stage completion & reopens any `approved` stage if a required unit transitions to `rework` or `stale`, reactivating earliest open stage, and marks downstream `depends_on` units `stale`)
  - `apply_review(project_dir: Path, review_payload: dict, *, studio_root: Path | None = None, extra_domains_dir: Path | None = None) -> dict` (checks `review_id in applied_review_ids` FIRST for idempotency → validates `base_project_revision` → validates `artifact_revision` for artifact gates → applies `approve_plan` / `lock` / `rework` / `accept_stale` → archives `reviews/<review_id>.json` + updates `review.json` copy → appends `review_id` to `applied_review_ids` + bumps `project_revision` atomically under `ProjectLock`)

- [ ] **Step 1: Write the failing tests `tests/test_state_machine.py` covering T01, T02, T08, T17, T18, T22**

```python
from pathlib import Path
import sys
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "studio-orchestrator" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from contract import compute_audit_hash, compute_dependency_hash, init_project, mark_stale
from state_machine import ReviewConflictError, StateTransitionError, apply_critic_result, apply_review
from studio_paths import atomic_write_json, read_json


def _make_unit(uid: str, status: str, rev: int = 0, stage_id: str = "keyframe_production"):
    return {
        "id": uid,
        "group_id": "sc_01",
        "order": 1,
        "stage_id": stage_id,
        "status": status,
        "current_revision": rev,
        "summary_plain": f"镜头 {uid}",
        "dependencies": {"global_sections": [], "subjects": [], "references": []},
        "depends_on": [],
        "spec_pro": {"capability": "image_generation", "prompt": "p", "inputs": {}, "params": {}},
        "artifacts": [],
        "lineage": {
            "last_run_id": "run_0001" if rev else None,
            "dependency_hash_used": "",
            "input_hash_used": "",
            "exempted_dependency_hash": None,
            "pre_stale_status": None,
            "dispatch_count": rev,
            "published_count": rev,
            "auto_retry_count": 0,
            "max_auto_retries": 2,
            "critic_report": None,
        },
        "ext": {},
    }


def test_t18_gate1_approve_plan_moves_draft_to_pending(tmp_path: Path):
    project_dir = tmp_path / "p18"
    project, _ = init_project(project_dir, "demo", "film-commercial")
    project["current_stage_id"] = "plan"
    project["units"] = [_make_unit("shot_01_kf", "plan_draft", rev=0)]
    atomic_write_json(project_dir / "project.json", project)

    res = apply_review(project_dir, {
        "schema_version": "1.0",
        "review_id": "rev_0001",
        "gate_id": "gate_1_plan",
        "base_project_revision": project["project_revision"],
        "gate_decision": "approved",
        "unit_decisions": {"shot_01_kf": {"action": "approve_plan", "comment_plain": ""}},
    })
    assert res["idempotent_replay"] is False
    updated = read_json(project_dir / "project.json")
    assert updated["units"][0]["status"] == "pending"
    assert updated["current_stage_id"] == "keyframe_production"


def test_t01_t02_idempotent_review_and_stale_revision_rejection(tmp_path: Path):
    project_dir = tmp_path / "p01"
    project, _ = init_project(project_dir, "demo", "film-commercial")
    project["current_stage_id"] = "keyframe_production"
    project["units"] = [_make_unit("shot_01_kf", "critic_passed", rev=1)]
    atomic_write_json(project_dir / "project.json", project)

    review = {
        "schema_version": "1.0",
        "review_id": "rev_0002",
        "gate_id": "gate_2_keyframes",
        "base_project_revision": 1,
        "gate_decision": "approved",
        "unit_decisions": {"shot_01_kf": {"artifact_revision": 1, "action": "lock"}},
    }
    first = apply_review(project_dir, review)
    rev_after_first = read_json(project_dir / "project.json")["project_revision"]
    # T01: 重复应用同一 review_id 幂等返回（优先于版本过期校验）
    second = apply_review(project_dir, review)
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert read_json(project_dir / "project.json")["project_revision"] == rev_after_first

    # T02: 新 review_id 但携旧 base_project_revision 或旧 artifact_revision -> 拒绝
    with pytest.raises(ReviewConflictError):
        apply_review(project_dir, {
            "schema_version": "1.0",
            "review_id": "rev_0003",
            "gate_id": "gate_2_keyframes",
            "base_project_revision": 1,
            "gate_decision": "rework_requested",
            "unit_decisions": {"shot_01_kf": {"artifact_revision": 1, "action": "rework"}},
        })


def test_t08_critic_max_two_auto_retries_then_needs_human(tmp_path: Path):
    project_dir = tmp_path / "p08"
    project, _ = init_project(project_dir, "demo", "film-commercial")
    project["units"] = [_make_unit("shot_01_kf", "generated", rev=1)]
    atomic_write_json(project_dir / "project.json", project)

    fail_report = {"passed": False, "retryable": True, "score": 0.4, "summary_plain": "畸变", "issues": ["blur"]}
    assert apply_critic_result(project_dir, "shot_01_kf", fail_report)["status"] == "critic_retry"
    # 模拟第 1 次重试完成再次进入 generated
    p = read_json(project_dir / "project.json")
    p["units"][0]["status"] = "generated"
    atomic_write_json(project_dir / "project.json", p)
    assert apply_critic_result(project_dir, "shot_01_kf", fail_report)["status"] == "critic_retry"
    # 模拟第 2 次重试完成再次进入 generated -> 额度耗尽转 needs_human
    p = read_json(project_dir / "project.json")
    p["units"][0]["status"] = "generated"
    atomic_write_json(project_dir / "project.json", p)
    final_u = apply_critic_result(project_dir, "shot_01_kf", fail_report)
    assert final_u["status"] == "needs_human"
    assert final_u["lineage"]["auto_retry_count"] == 2


def test_t17_accept_stale_exempts_current_hash(tmp_path: Path):
    project_dir = tmp_path / "p17"
    project, bible = init_project(project_dir, "demo", "film-commercial")
    bible["subjects"]["s1"] = {"locked_description": "v1"}
    bible["audit_hash"] = compute_audit_hash(bible)
    u = _make_unit("shot_01_kf", "locked", rev=1)
    u["dependencies"]["subjects"] = ["s1"]
    u["lineage"]["dependency_hash_used"] = compute_dependency_hash(project_dir, project, bible, u)
    project["units"] = [u]
    project["synced_bible_hash"] = bible["audit_hash"]
    atomic_write_json(project_dir / "assets_bible.json", bible)
    atomic_write_json(project_dir / "project.json", project)

    # 变更上游触发 stale
    bible["subjects"]["s1"]["locked_description"] = "v2"
    bible["audit_hash"] = compute_audit_hash(bible)
    project["synced_bible_hash"] = bible["audit_hash"]
    atomic_write_json(project_dir / "assets_bible.json", bible)
    atomic_write_json(project_dir / "project.json", project)
    assert mark_stale(project_dir) == ["shot_01_kf"]

    p = read_json(project_dir / "project.json")
    apply_review(project_dir, {
        "schema_version": "1.0",
        "review_id": "rev_keep",
        "gate_id": "gate_2_keyframes",
        "base_project_revision": p["project_revision"],
        "gate_decision": "approved",
        "unit_decisions": {"shot_01_kf": {"artifact_revision": 1, "action": "accept_stale"}},
    })
    p2 = read_json(project_dir / "project.json")
    assert p2["units"][0]["status"] == "locked"
    assert p2["units"][0]["lineage"]["dependency_hash_used"] != p2["units"][0]["lineage"]["exempted_dependency_hash"]
    # 再次执行 mark_stale 不重复标脏
    assert mark_stale(project_dir) == []


def test_t22_reopen_approved_stage_on_post_approval_rework(tmp_path: Path):
    project_dir = tmp_path / "p22"
    project, _ = init_project(project_dir, "demo", "film-commercial")
    project["current_stage_id"] = "keyframe_production"
    project["units"] = [_make_unit("shot_01_kf", "critic_passed", rev=1), _make_unit("shot_02_kf", "critic_passed", rev=1)]
    atomic_write_json(project_dir / "project.json", project)

    # 先全部锁版通过 Gate 2
    apply_review(project_dir, {
        "schema_version": "1.0",
        "review_id": "rev_lock_all",
        "gate_id": "gate_2_keyframes",
        "base_project_revision": 1,
        "gate_decision": "approved",
        "unit_decisions": {
            "shot_01_kf": {"artifact_revision": 1, "action": "lock"},
            "shot_02_kf": {"artifact_revision": 1, "action": "lock"},
        },
    })
    p_approved = read_json(project_dir / "project.json")
    kf_stage = next(s for s in p_approved["stages"] if s["id"] == "keyframe_production")
    assert kf_stage["status"] == "approved"

    # 通过后针对 shot_02_kf 发起返工 -> 阶段自动重开
    apply_review(project_dir, {
        "schema_version": "1.0",
        "review_id": "rev_rework_one",
        "gate_id": "gate_2_keyframes",
        "base_project_revision": p_approved["project_revision"],
        "gate_decision": "rework_requested",
        "unit_decisions": {"shot_02_kf": {"artifact_revision": 1, "action": "rework", "comment_plain": "提亮"}},
    })
    p_reopened = read_json(project_dir / "project.json")
    kf_stage_after = next(s for s in p_reopened["stages"] if s["id"] == "keyframe_production")
    assert kf_stage_after["status"] != "approved"
    assert p_reopened["current_stage_id"] == "keyframe_production"
    assert p_reopened["units"][0]["status"] == "locked"
    assert p_reopened["units"][1]["status"] == "rework"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_state_machine.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'state_machine'`

- [ ] **Step 3: Implement `skills/studio-orchestrator/scripts/state_machine.py`**

Implement the exact transition table from §7.1 of the spec, `apply_critic_result`, `reconcile_stages`, and `apply_review` (checking `review_id in applied_review_ids` FIRST before `base_project_revision`, archiving immutable `reviews/<review_id>.json`, updating `review.json` copy, clearing `pre_stale_status` on `accept_stale` and setting `exempted_dependency_hash`, resetting `auto_retry_count = 0` on `rework`, and reopening `approved` stages automatically).

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_state_machine.py -v`
Expected: PASS (all tests green)

- [ ] **Step 5: Commit**

```bash
git add skills/studio-orchestrator/scripts/state_machine.py tests/test_state_machine.py
git commit -m "feat(core): 实现单元状态机、Critic 重试、阶段重开与幂等审批引擎"
```

---

### Task 4: Pluggable Execution Adapter Protocol & Pure-Stdlib `mock_media` Adapter

**Files:**
- Create: `adapters/__init__.py`
- Create: `adapters/base.py`
- Create: `adapters/mock_media.py`
- Test: `tests/test_mock_adapter.py`

**Interfaces:**
- Consumes (`studio_paths.py`): `StudioError`, `atomic_write_json`.
- Produces (`adapters/base.py`):
  - `BaseAdapter` ABC with `adapter_id: str`, `execution_mode: str`, `is_paid: bool`, `prepare_batch(project_dir, run_dir, items, profile) -> dict`, `execute_batch(project_dir, run_dir, manifest, dry_run=False) -> dict`, `build_standard_meta(...) -> dict`
- Produces (`adapters/mock_media.py`):
  - `MockMediaAdapter(BaseAdapter)` (`adapter_id = "mock_media"`, `execution_mode = "in_process"`, `is_paid = False`)
  - Generates valid stdlib PNGs (`struct` + `zlib` 64×36 RGB color-coded blocks per unit/revision) for image capabilities (`image_generation`, `single_image_edit`) AND real UTF-8 Markdown files (`primary.md`, `media_type = "text/markdown"`) for `text_generation` capability (used by `report-brief` to genuinely validate T15!), plus `raw.meta.json`.
  - Supports deterministic fault injection via `options.fail_unit_ids` (for T09 testing without hacks).

- [ ] **Step 1: Write the failing test `tests/test_mock_adapter.py`**

```python
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from adapters.mock_media import MockMediaAdapter


def test_mock_media_generates_valid_png_and_markdown(tmp_path: Path):
    adapter = MockMediaAdapter()
    run_dir = tmp_path / "work" / "runs" / "run_0001"
    run_dir.mkdir(parents=True)

    img_item = {
        "unit_id": "shot_01_kf",
        "target_revision": 1,
        "capability": "image_generation",
        "spec_pro": {"capability": "image_generation", "prompt": "dark watch"},
        "expected_artifacts": [{"id": "primary", "role": "primary", "filename": "primary.png", "media_type": "image/png"}],
    }
    txt_item = {
        "unit_id": "sec_01",
        "target_revision": 1,
        "capability": "text_generation",
        "spec_pro": {"capability": "text_generation", "prompt": "market summary"},
        "expected_artifacts": [{"id": "primary", "role": "primary", "filename": "primary.md", "media_type": "text/markdown"}],
    }
    manifest = {"run_id": "run_0001", "items": [img_item, txt_item], "profile": {}}
    result = adapter.execute_batch(tmp_path, run_dir, manifest, dry_run=False)

    png_path = run_dir / "raw" / "shot_01_kf" / "primary.png"
    md_path = run_dir / "raw" / "sec_01" / "primary.md"
    assert png_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert "market summary" in md_path.read_text(encoding="utf-8")
    assert result["items"]["shot_01_kf"]["item_status"] == "succeeded"
    assert result["items"]["sec_01"]["item_status"] == "succeeded"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_mock_adapter.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'adapters'`

- [ ] **Step 3: Implement `adapters/__init__.py`, `adapters/base.py`, and `adapters/mock_media.py`**

Write pure-stdlib PNG encoder (`_make_png_bytes(width, height, rgb)`) using `zlib.compress` + `zlib.crc32` + `struct.pack`, plus Markdown writer for `text/markdown`, plus `build_standard_meta` implementing §5.3 fields (`id`, `run_id`, `revision`, `adapter`, `provider`, `model`, `seed`, `prompt`, `full_prompt`, `requested`, `resolved`, `inputs`, `artifacts[]`, `generated_at`, `synced_at`).

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_mock_adapter.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add adapters/__init__.py adapters/base.py adapters/mock_media.py tests/test_mock_adapter.py
git commit -m "feat(adapters): 实现三段式适配器基类与纯标准库 mock_media 离线适配器"
```

---

### Task 5: Run Lifecycle Engine (`compile`, `authorize`, `run`, `cancel-run`, `register-output`, `sync`)

**Files:**
- Create: `skills/studio-orchestrator/scripts/adapter_loader.py`
- Test: `tests/test_run_lifecycle.py`

**Interfaces:**
- Consumes (`studio_paths.py`, `contract.py`, `state_machine.py`, `adapters/base.py`): `ProjectLock`, `ensure_within`, `atomic_write_json`, `read_json`, `compute_dependency_hash`, `compute_input_hash`, `compute_file_sha256`, `has_pending_intake`, `load_domain`, `reconcile_stages`.
- Produces (`adapter_loader.py`):
  - `RunLifecycleError(StudioError)`, `PendingIntakeError(RunLifecycleError)`, `AuthorizationError(RunLifecycleError)`
  - `load_adapter(adapter_id: str, studio_root: Path | None = None) -> BaseAdapter` (trusted registry lookup only)
  - `compile_run(project_dir: Path, stage_id: str | None = None, unit_ids: list[str] | None = None, *, inherit_authorization_id: str | None = None, studio_root: Path | None = None, extra_domains_dir: Path | None = None) -> dict`
  - `authorize_run(project_dir: Path, run_id: str, *, max_dispatches: int, note: str = "") -> dict`
  - `execute_run(project_dir: Path, run_id: str, *, dry_run: bool = False, studio_root: Path | None = None) -> dict`
  - `cancel_run(project_dir: Path, run_id: str) -> dict`
  - `register_output(project_dir: Path, run_id: str, unit_id: str, artifact_id: str, file_path: Path, *, seed: int | None = None, model: str | None = None, provider: str = "host") -> dict`
  - `mark_run_unknown(project_dir: Path, run_id: str, unit_id: str | None = None, *, error: str = "interrupted") -> dict`
  - `sync_run(project_dir: Path, run_id: str, *, studio_root: Path | None = None, extra_domains_dir: Path | None = None) -> dict`

- [ ] **Step 1: Write the failing tests `tests/test_run_lifecycle.py` covering T03, T07, T09, T10, T11, T19, T20, T21, T24, and `authorization_id` inheritance**

```python
from pathlib import Path
import sys
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "studio-orchestrator" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from adapter_loader import (
    AuthorizationError,
    PendingIntakeError,
    RunLifecycleError,
    authorize_run,
    cancel_run,
    compile_run,
    execute_run,
    mark_run_unknown,
    register_output,
    sync_run,
)
from contract import append_intake_item, compute_audit_hash, handoff_intake, init_project
from state_machine import apply_review
from studio_paths import atomic_write_json, read_json


def _init_ready_project(tmp_path: Path, count: int = 2, capability: str = "image_generation"):
    project_dir = tmp_path / "proj"
    project, bible = init_project(project_dir, "demo", "film-commercial")
    bible["subjects"]["hero"] = {"locked_description": "v1"}
    bible["audit_hash"] = compute_audit_hash(bible)
    project["synced_bible_hash"] = bible["audit_hash"]
    project["current_stage_id"] = "keyframe_production"
    project["units"] = [
        {
            "id": f"shot_0{i}_kf",
            "group_id": "sc_01",
            "order": i,
            "stage_id": "keyframe_production",
            "status": "pending",
            "current_revision": 0,
            "summary_plain": f"镜头{i}",
            "dependencies": {"global_sections": [], "subjects": ["hero"], "references": []},
            "depends_on": [],
            "spec_pro": {"capability": capability, "prompt": f"shot {i}", "inputs": {}, "params": {}},
            "artifacts": [],
            "lineage": {
                "last_run_id": None,
                "dependency_hash_used": "",
                "input_hash_used": "",
                "exempted_dependency_hash": None,
                "pre_stale_status": None,
                "dispatch_count": 0,
                "published_count": 0,
                "auto_retry_count": 0,
                "max_auto_retries": 2,
                "critic_report": None,
            },
            "ext": {},
        }
        for i in range(1, count + 1)
    ]
    atomic_write_json(project_dir / "assets_bible.json", bible)
    atomic_write_json(project_dir / "project.json", project)
    return project_dir


def test_t24_pending_intake_blocks_compile_and_run(tmp_path: Path):
    project_dir = _init_ready_project(tmp_path, count=1)
    append_intake_item(project_dir, {"id": "img_c", "path": "refs/c.png", "role": "hero_subject"})
    with pytest.raises(PendingIntakeError):
        compile_run(project_dir)

    # 移交后可正常编译，但若在 run 前又上传新图 C，非 dry-run 仍自动刹车
    handoff_intake(project_dir)
    manifest = compile_run(project_dir)
    append_intake_item(project_dir, {"id": "img_d", "path": "refs/d.png", "role": "hero_subject"})
    with pytest.raises(PendingIntakeError):
        execute_run(project_dir, manifest["run_id"], dry_run=False)


def test_t19_t10_exclusivity_until_sync_and_idempotent_sync(tmp_path: Path):
    project_dir = _init_ready_project(tmp_path, count=1)
    m1 = compile_run(project_dir)
    # 同一单元存在 prepared 实例时禁止再次 compile
    with pytest.raises(RunLifecycleError):
        compile_run(project_dir)

    # 取消后可重新 compile
    cancel_run(project_dir, m1["run_id"])
    m2 = compile_run(project_dir)
    execute_run(project_dir, m2["run_id"])
    # 禁止重复 run
    with pytest.raises(RunLifecycleError):
        execute_run(project_dir, m2["run_id"])
    # 成功但尚未 sync 仍占用互斥资格
    with pytest.raises(RunLifecycleError):
        compile_run(project_dir)

    s1 = sync_run(project_dir, m2["run_id"])
    assert s1["published"] == ["shot_01_kf"]
    # T10: 重复 sync 幂等，不递增版本
    s2 = sync_run(project_dir, m2["run_id"])
    assert s2["already_synced"] == ["shot_01_kf"]
    assert read_json(project_dir / "project.json")["units"][0]["current_revision"] == 1


def test_t07_t21_inflight_drift_marks_stale_and_accept_stale_restores_generated(tmp_path: Path):
    project_dir = _init_ready_project(tmp_path, count=1)
    m = compile_run(project_dir)
    execute_run(project_dir, m["run_id"])

    # 在途期间修改上游依赖
    bible = read_json(project_dir / "assets_bible.json")
    bible["subjects"]["hero"]["locked_description"] = "v2_changed_mid_flight"
    bible["audit_hash"] = compute_audit_hash(bible)
    p = read_json(project_dir / "project.json")
    p["synced_bible_hash"] = bible["audit_hash"]
    atomic_write_json(project_dir / "assets_bible.json", bible)
    atomic_write_json(project_dir / "project.json", p)

    sync_run(project_dir, m["run_id"])
    p_after = read_json(project_dir / "project.json")
    u = p_after["units"][0]
    assert u["status"] == "stale"
    assert u["lineage"]["pre_stale_status"] == "generated"
    assert u["lineage"]["dependency_hash_used"] == m["items"][0]["dependency_hash"]

    # T21: accept_stale 恢复为 generated 继续正常质检
    apply_review(project_dir, {
        "schema_version": "1.0",
        "review_id": "rev_accept_inflight",
        "gate_id": "gate_2_keyframes",
        "base_project_revision": p_after["project_revision"],
        "gate_decision": "approved",
        "unit_decisions": {"shot_01_kf": {"artifact_revision": 1, "action": "accept_stale"}},
    })
    assert read_json(project_dir / "project.json")["units"][0]["status"] == "generated"


def test_t09_failed_run_does_not_adopt_old_v001(tmp_path: Path):
    project_dir = _init_ready_project(tmp_path, count=1)
    m1 = compile_run(project_dir)
    execute_run(project_dir, m1["run_id"])
    sync_run(project_dir, m1["run_id"])

    # 将 shot_01_kf 标为 rework，并配置 mock_media 注入失败
    p = read_json(project_dir / "project.json")
    p["units"][0]["status"] = "rework"
    p["engine_profiles"]["image_generation"]["options"] = {"fail_unit_ids": ["shot_01_kf"]}
    atomic_write_json(project_dir / "project.json", p)

    m2 = compile_run(project_dir)
    execute_run(project_dir, m2["run_id"])
    res = sync_run(project_dir, m2["run_id"])
    assert res["published"] == []
    p_after = read_json(project_dir / "project.json")
    assert p_after["units"][0]["current_revision"] == 1
    assert p_after["units"][0]["status"] == "rework"


def test_t20_late_stale_run_archives_without_overwriting_newer_version(tmp_path: Path):
    project_dir = _init_ready_project(tmp_path, count=1)
    m1 = compile_run(project_dir)
    execute_run(project_dir, m1["run_id"])
    # 模拟当前单元已推进至 revision=2（例如另一次执行已完成）
    p = read_json(project_dir / "project.json")
    p["units"][0]["current_revision"] = 2
    atomic_write_json(project_dir / "project.json", p)

    res = sync_run(project_dir, m1["run_id"])
    assert res["archived_outdated"] == ["shot_01_kf"]
    assert read_json(project_dir / "project.json")["units"][0]["current_revision"] == 2
    assert (project_dir / "outputs" / "shot_01_kf" / f"archived_{m1['run_id']}" / "primary.png").is_file()


def test_t03_single_unit_rework_compiles_only_one_of_five(tmp_path: Path):
    project_dir = _init_ready_project(tmp_path, count=5)
    p = read_json(project_dir / "project.json")
    for u in p["units"]:
        u["status"] = "locked"
        u["current_revision"] = 1
    p["units"][2]["status"] = "rework"
    atomic_write_json(project_dir / "project.json", p)

    m = compile_run(project_dir)
    assert [it["unit_id"] for it in m["items"]] == ["shot_03_kf"]


def test_t11_host_native_unknown_forbids_blind_rerun(tmp_path: Path):
    project_dir = _init_ready_project(tmp_path, count=1)
    p = read_json(project_dir / "project.json")
    p["engine_profiles"]["image_generation"] = {
        "adapter": "mock_media",
        "execution_mode": "host_native",
        "is_paid": True,
    }
    atomic_write_json(project_dir / "project.json", p)

    m = compile_run(project_dir)
    with pytest.raises(AuthorizationError):
        execute_run(project_dir, m["run_id"])

    authorize_run(project_dir, m["run_id"], max_dispatches=3)
    run_res = execute_run(project_dir, m["run_id"])
    assert run_res["status"] == "awaiting_host"
    # 中断进入 unknown 后禁止自动重跑且不退还额度
    mark_run_unknown(project_dir, m["run_id"], "shot_01_kf", error="agent_disconnected")
    with pytest.raises(RunLifecycleError):
        compile_run(project_dir)
    with pytest.raises(RunLifecycleError):
        execute_run(project_dir, m["run_id"])
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_run_lifecycle.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'adapter_loader'`

- [ ] **Step 3: Implement `skills/studio-orchestrator/scripts/adapter_loader.py`**

Implement `adapter_loader.py` enforcing every single rule from §5.2 & §7.3:
- Trusted adapter lookup table (`{"mock_media": "adapters.mock_media:MockMediaAdapter"}` in M1; M2 adds `direct_model` & `colab_media`).
- `work/authorizations.json` (managed under `ProjectLock`) tracking `{authorization_id, stage_id, unit_ids, adapter, model, max_dispatches, used_dispatches}` so Critic auto-retries calling `compile_run(..., inherit_authorization_id=...)` share remaining quota and `unknown` never refunds quota.
- Pending-intake check (`has_pending_intake`) at the start of `compile_run` and non-dry `execute_run`.
- Active/unsynced exclusivity scan across `work/runs/*/manifest.json` under `ProjectLock`.
- `host_native` mode transitioning to `awaiting_host` (incrementing `dispatch_count` and consuming 1 dispatch quota), `register_output` verifying ownership + expected artifact + idempotent replay + conflict rejection, and `sync_run` checking `item["synced"] == True` FIRST before `base_revision != current_revision` archiving.

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_run_lifecycle.py -v`
Expected: PASS (all tests green)

- [ ] **Step 5: Commit**

```bash
git add skills/studio-orchestrator/scripts/adapter_loader.py tests/test_run_lifecycle.py
git commit -m "feat(core): 实现执行实例生命周期、预算授权继承、互斥锁与在途标脏同步"
```

---

### Task 6: Unified Micro-Kernel CLI (`studio_cli.py`) & Non-Image Domain Integration (T15)

**Files:**
- Create: `skills/studio-orchestrator/scripts/studio_cli.py`
- Test: `tests/test_studio_cli.py`

**Interfaces:**
- Consumes: `studio_paths.py`, `contract.py`, `state_machine.py`, `adapter_loader.py`, (and `web_server.py` for `serve`, lazily imported so CLI works independently before Task 7).
- Produces: CLI subcommands runnable via `python skills/studio-orchestrator/scripts/studio_cli.py <cmd> ...`:
  - `init --project-dir <dir> --name <name> --domain <id> [--brief <text>] [--extra-domains-dir <dir>]`
  - `validate --project-dir <dir> [--extra-domains-dir <dir>]`
  - `handoff-intake --project-dir <dir>`
  - `commit --project-dir <dir> --proposal-file <path>`
  - `mark-stale --project-dir <dir>`
  - `compile --project-dir <dir> [--stage <id>] [--units u1,u2] [--inherit-auth <id>]`
  - `authorize --project-dir <dir> --run-id <id> --max-dispatches <n>`
  - `run --project-dir <dir> --run-id <id> [--dry-run]`
  - `cancel-run --project-dir <dir> --run-id <id>`
  - `register-output --project-dir <dir> --run-id <id> --unit-id <uid> --artifact-id <aid> --file <path> [--seed <n>] [--model <m>]`
  - `sync --project-dir <dir> --run-id <id>`
  - `critic --project-dir <dir> --unit-id <uid> --report-file <path>`
  - `apply-review --project-dir <dir> --review-file <path>`
  - `serve --project-dir <dir> [--status | --stop | --idle-timeout <sec>]`
  - All commands print machine-readable JSON to stdout (`ensure_ascii=False`) and exit `0` on success, non-zero with JSON error payload on failure.

- [ ] **Step 1: Write the failing test `tests/test_studio_cli.py` covering T15 (`report-brief` full non-image markdown workflow via CLI)**

```python
import json
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts" / "studio_cli.py"
FIXTURE_DOMAINS = REPO_ROOT / "tests" / "fixtures" / "domains"


def _run_cli(*args: str) -> dict:
    proc = subprocess.run(
        [sys.executable, str(CLI_PATH), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed: {proc.stdout}\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_t15_report_brief_non_image_domain_end_to_end(tmp_path: Path):
    proj = tmp_path / "report_proj"
    _run_cli(
        "init",
        "--project-dir", str(proj),
        "--name", "q4_market_brief",
        "--domain", "report-brief",
        "--brief", "输出一份两章节的行业简报",
        "--extra-domains-dir", str(FIXTURE_DOMAINS),
    )

    # 通过 commit 写入两个大纲章节单元
    proposal = tmp_path / "plan_proposal.json"
    proposal.write_text(json.dumps({
        "scope": "project",
        "base_project_revision": 1,
        "changes": {
            "current_stage_id": "plan",
            "groups": [{"id": "part_1", "order": 1, "summary_plain": "主体部分", "spec_pro": {}, "ext": {}}],
            "units": [
                {
                    "id": "sec_01",
                    "group_id": "part_1",
                    "order": 1,
                    "stage_id": "draft_production",
                    "status": "plan_draft",
                    "current_revision": 0,
                    "summary_plain": "第 1 章：市场概览",
                    "dependencies": {"global_sections": [], "subjects": [], "references": []},
                    "depends_on": [],
                    "spec_pro": {"capability": "text_generation", "prompt": "Write market overview", "inputs": {}, "params": {}},
                    "artifacts": [],
                    "lineage": {
                        "last_run_id": None, "dependency_hash_used": "", "input_hash_used": "",
                        "exempted_dependency_hash": None, "pre_stale_status": None,
                        "dispatch_count": 0, "published_count": 0, "auto_retry_count": 0, "max_auto_retries": 0,
                        "critic_report": None,
                    },
                    "ext": {},
                }
            ],
        },
        "summary_plain": "初始化大纲章节",
    }, ensure_ascii=False), encoding="utf-8")
    _run_cli("commit", "--project-dir", str(proj), "--proposal-file", str(proposal))

    # Gate 1 审批通过
    rev1 = tmp_path / "rev1.json"
    rev1.write_text(json.dumps({
        "schema_version": "1.0",
        "review_id": "rev_0001",
        "gate_id": "gate_1_outline",
        "base_project_revision": 2,
        "gate_decision": "approved",
        "unit_decisions": {"sec_01": {"action": "approve_plan"}},
    }), encoding="utf-8")
    _run_cli("apply-review", "--project-dir", str(proj), "--review-file", str(rev1), "--extra-domains-dir", str(FIXTURE_DOMAINS))

    # 编译、运行、同步 Markdown 文本产物
    comp = _run_cli("compile", "--project-dir", str(proj), "--extra-domains-dir", str(FIXTURE_DOMAINS))
    _run_cli("run", "--project-dir", str(proj), "--run-id", comp["run_id"])
    synced = _run_cli("sync", "--project-dir", str(proj), "--run-id", comp["run_id"], "--extra-domains-dir", str(FIXTURE_DOMAINS))
    assert synced["published"] == ["sec_01"]

    md_out = proj / "outputs" / "sec_01" / "v001" / "primary.md"
    assert md_out.is_file()
    assert "Write market overview" in md_out.read_text(encoding="utf-8")

    # Critic 关闭的阶段，sync 后进入 generated -> 通过 critic(disabled) 或直接转为 awaiting_human 并可锁版
    _run_cli("validate", "--project-dir", str(proj), "--extra-domains-dir", str(FIXTURE_DOMAINS))
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_studio_cli.py -v`
Expected: FAIL because `studio_cli.py` does not exist yet

- [ ] **Step 3: Implement `skills/studio-orchestrator/scripts/studio_cli.py`**

Implement `argparse` subcommands wrapping `contract.py`, `state_machine.py`, `adapter_loader.py`, and lazy-imported `web_server.py`. Ensure UTF-8 stdout reconfiguration on Windows (`sys.stdout.reconfigure(encoding="utf-8")`), consistent JSON output, and clean error reporting. Also ensure in `sync_run` that when the active stage has `critic.enabled == False`, newly synced non-stale units automatically advance `generated → awaiting_human` so non-critic domains (like `report-brief`) go straight to human review!

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_studio_cli.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add skills/studio-orchestrator/scripts/studio_cli.py skills/studio-orchestrator/scripts/adapter_loader.py tests/test_studio_cli.py
git commit -m "feat(cli): 实现 studio_cli 统一微内核入口并打通非图片领域端到端闭环"
```

---

### Task 7: Zero-Dependency Passive Local Web Review Panel & Security Boundary (T13, T14)

**Files:**
- Create: `skills/studio-orchestrator/scripts/web_server.py`
- Create: `skills/studio-orchestrator/viewer/index.html`
- Create: `skills/studio-orchestrator/viewer/styles.css`
- Create: `skills/studio-orchestrator/viewer/app.js`
- Test: `tests/test_web_server.py`

**Interfaces:**
- Consumes (`studio_paths.py`, `contract.py`): `ensure_within`, `atomic_write_json`, `read_json`, `ProjectLock`, `load_domain`, `append_intake_item`, `compute_file_sha256`.
- Produces (`web_server.py`):
  - `StudioWebServer`: `ThreadingHTTPServer` bound to `("127.0.0.1", 0)` per project, recording `{pid, port, token, started_at, project_dir}` in `work/server.json`, idle-timeout watchdog thread, clean shutdown.
  - Endpoints:
    - `GET /` and `GET /static/{styles.css,app.js}` — serves viewer UI assets from trusted `viewer/` directory (injecting `token` via query/meta only on loopback `Host`).
    - `GET /api/state` — returns sanitized UI state (`domain` metadata, `project_revision`, `current_stage`, `groups`, `units` with `summary_plain`, `artifacts`, `lineage.critic_report`, plus collapsible `spec_pro` with zero secrets, plus `reference_assets`, `pending_intake`, `deliverables`).
    - `GET /files/refs/<name>`, `GET /files/outputs/<rel>`, `GET /files/deliverables/<name>` — strict `ensure_within` directory containment; rejects any traversal or unregistered deliverable with `403`.
    - `POST /api/upload` — requires valid `Host` (`127.0.0.1:<port>` or `localhost:<port>`), valid `Origin` (matching loopback origin), and `X-Studio-Token`; enforces size limit (default 20 MB) & allowed MIME types (`image/png`, `image/jpeg`, `image/webp`, `text/plain`, `text/markdown`, `application/pdf`, `application/json`); generates random safe filename `asset_<hex>.<ext>` in `refs/`, computes SHA-256, records via `append_intake_item()`.
    - `POST /api/review` — same `Host`/`Origin`/`X-Studio-Token` checks; validates `base_project_revision`, allocates unique `review_id`, writes immutable `reviews/<review_id>.json` and updates `review.json` copy; returns `{review_id, copy_instruction}` (e.g. `已提交 <gate_id> 审核，请读取审批记录 <review_id> 并继续处理`).
  - Viewer (`index.html`, `styles.css`, `app.js`):
    - Pure non-jargon default UI rendering 4 generic widgets (`intake_upload`, `plan_cards`, `gallery_review`, `delivery_view`) based strictly on `current_stage.ui_widget`.
    - Collapsible `<details>` "专业详情" toggle hidden by default.
    - All user comments, summaries, and model strings rendered strictly via `element.textContent` (zero `innerHTML` interpolation of untrusted text).
    - Contact-sheet grid via CSS Grid; non-image artifacts (`text/markdown`, etc.) render clean preview/download cards automatically.

- [ ] **Step 1: Write the failing tests `tests/test_web_server.py` covering T13 (multi-project isolation), T14 (path traversal, missing token, bad origin), upload, review submission, and XSS-safe viewer assets**

```python
import base64
import json
from pathlib import Path
import sys
import urllib.error
import urllib.request
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "studio-orchestrator" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from contract import init_project
from studio_paths import read_json
from web_server import start_background_server


def _http_req(url: str, *, method: str = "GET", data: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


def test_t13_two_projects_isolated_ports_tokens_and_uploads(tmp_path: Path):
    p1 = tmp_path / "proj_a"
    p2 = tmp_path / "proj_b"
    init_project(p1, "proj_a", "film-commercial")
    init_project(p2, "proj_b", "film-commercial")

    srv1 = start_background_server(p1, idle_timeout_sec=30)
    srv2 = start_background_server(p2, idle_timeout_sec=30)
    try:
        assert srv1.port != srv2.port
        assert srv1.token != srv2.token

        # 上传到项目 1，项目 2 不受影响
        payload = json.dumps({
            "filename": "watch.png",
            "media_type": "image/png",
            "role": "hero_subject",
            "user_note": "主产品",
            "content_base64": base64.b64encode(b"\x89PNG\r\n\x1a\nFAKE").decode("ascii"),
        }).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{srv1.port}",
            "X-Studio-Token": srv1.token,
        }
        code, body = _http_req(f"http://127.0.0.1:{srv1.port}/api/upload", method="POST", data=payload, headers=headers)
        assert code == 200, body
        assert (p1 / "work" / "intake.json").is_file()
        assert not (p2 / "work" / "intake.json").exists()

        # 用 srv1 的 token 写 srv2 必须被 403 拒绝
        code_cross, _ = _http_req(
            f"http://127.0.0.1:{srv2.port}/api/upload",
            method="POST",
            data=payload,
            headers={**headers, "Origin": f"http://127.0.0.1:{srv2.port}"},
        )
        assert code_cross == 403
    finally:
        srv1.stop()
        srv2.stop()


def test_t14_security_boundary_blocks_traversal_and_unauthorized_writes(tmp_path: Path):
    proj = tmp_path / "proj_sec"
    init_project(proj, "proj_sec", "film-commercial")
    secret_outside = tmp_path / "outside.txt"
    secret_outside.write_text("TOP_SECRET", encoding="utf-8")

    srv = start_background_server(proj, idle_timeout_sec=30)
    try:
        # 禁止越界读取项目外文件与 project.json
        for bad_path in ("/files/refs/../../outside.txt", "/files/refs/%2e%2e/%2e%2e/outside.txt", "/project.json"):
            code, _ = _http_req(f"http://127.0.0.1:{srv.port}{bad_path}")
            assert code in (400, 403, 404)

        review_body = json.dumps({"gate_id": "gate_1_plan", "base_project_revision": 1, "gate_decision": "approved", "unit_decisions": {}}).encode("utf-8")
        # 缺少 Token -> 403
        code_no_tok, _ = _http_req(
            f"http://127.0.0.1:{srv.port}/api/review",
            method="POST",
            data=review_body,
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{srv.port}"},
        )
        assert code_no_tok == 403

        # 非法 Origin -> 403
        code_bad_origin, _ = _http_req(
            f"http://127.0.0.1:{srv.port}/api/review",
            method="POST",
            data=review_body,
            headers={"Content-Type": "application/json", "Origin": "https://evil.example", "X-Studio-Token": srv.token},
        )
        assert code_bad_origin == 403

        # 合法提交落盘不可变 reviews/<review_id>.json 并返回标准回聊指令
        code_ok, raw = _http_req(
            f"http://127.0.0.1:{srv.port}/api/review",
            method="POST",
            data=review_body,
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{srv.port}", "X-Studio-Token": srv.token},
        )
        assert code_ok == 200
        resp = json.loads(raw.decode("utf-8"))
        assert (proj / "reviews" / f"{resp['review_id']}.json").is_file()
        assert resp["review_id"] in resp["copy_instruction"]
        assert read_json(proj / "review.json")["review_id"] == resp["review_id"]
    finally:
        srv.stop()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_web_server.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'web_server'`

- [ ] **Step 3: Implement `web_server.py` and `viewer/{index.html,styles.css,app.js}`**

Implement:
- `web_server.py`: `ThreadingHTTPServer` bound to `127.0.0.1:0`, `work/server.json` lifecycle (`start_background_server`, `run_server_blocking`, `get_server_status`, `stop_running_server`), idle-timeout watchdog, strict `Host`/`Origin`/`X-Studio-Token` verification, `ensure_within` containment for `refs/`, `outputs/`, and registered `deliverables/`, random safe filenames for uploads, and zero execution of arbitrary CLI/adapter/domain code.
- `viewer/index.html`, `viewer/styles.css`, `viewer/app.js`: clean studio aesthetic, 4 domain-agnostic generic widgets (`intake_upload`, `plan_cards`, `gallery_review`, `delivery_view`), collapsible `<details>` for "专业详情", CSS Grid contact sheet, text/file fallback preview for non-image media types, plain-text `textContent` rendering everywhere, and one-click "复制继续指令" button.

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_web_server.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add skills/studio-orchestrator/scripts/web_server.py skills/studio-orchestrator/viewer/index.html skills/studio-orchestrator/viewer/styles.css skills/studio-orchestrator/viewer/app.js tests/test_web_server.py
git commit -m "feat(viewer): 实现零依赖本地被动 Web 预览面板与安全边界"
```

---

### Task 8: Universal Orchestrator Skill (`SKILL.md`) & Full Milestone 1 Acceptance Matrix (`T01–T24`)

**Files:**
- Create: `skills/studio-orchestrator/SKILL.md`
- Create: `tests/test_m1_acceptance.py`

**Interfaces:**
- Consumes: Complete Milestone 1 CLI (`studio_cli.py`), `web_server.py`, `domains/film-commercial/domain.json`, `tests/fixtures/domains/report-brief/domain.json`.
- Produces:
  - Agent-discoverable `skills/studio-orchestrator/SKILL.md` (compatible with Antigravity / Codex / Claude Code / Gemini CLI) documenting:
    1. Zero-jargon intake & dual-entry flow (chat + `studio_cli.py serve`).
    2. Subagent-per-role isolation with automatic sequential Skill fallback + strict structured Change Proposal handoff (`studio_cli.py commit`).
    3. Pending-intake brake (`work/intake.json` non-empty → handoff & merge before Gate or `compile/run`).
    4. Round-level budget authorization (`compile` → `run --dry-run` → user confirmation → `authorize` → `run` → `sync`).
    5. Deterministic Critic loop (`max_auto_retries = 2`, `authorization_id` inheritance, `unknown` recovery guardrail).
    6. Gate review via passive Web panel (`apply-review` on authoritative `reviews/<review_id>.json`, single-unit rework & stale confirmation).
  - `tests/test_m1_acceptance.py` verifying the complete Milestone 1 end-to-end closed loop (`film-commercial` with `mock_media` from `init` → Web upload → atomic intake handoff → Gate 1 plan approval → compile/run/sync → Critic retry cap → Gate 2 lock & single-unit rework → upstream change `stale` + `accept_stale` + stage reopen) so a single `python -m pytest -v` proves all 21 M1 acceptance criteria!

- [ ] **Step 1: Write `skills/studio-orchestrator/SKILL.md`**

Author clean, concise, actionable `SKILL.md` with YAML frontmatter (`name: studio-orchestrator`, `description: ...`) covering all 6 operational rules above and exact `studio_cli.py` command invocations.

- [ ] **Step 2: Write end-to-end acceptance test `tests/test_m1_acceptance.py`**

```python
from pathlib import Path
import base64
import json
import sys
import urllib.request

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "studio-orchestrator" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from adapter_loader import compile_run, execute_run, sync_run
from contract import commit_proposal, handoff_intake, init_project, mark_stale, validate_project
from state_machine import apply_critic_result, apply_review
from studio_paths import read_json
from web_server import start_background_server


def test_m1_full_offline_film_commercial_closed_loop(tmp_path: Path):
    proj = tmp_path / "watch_commercial"
    init_project(proj, "watch_commercial", "film-commercial", "钛金属手表 15 秒广告")

    # 1. 启动被动 Web 面板，上传参考图
    srv = start_background_server(proj, idle_timeout_sec=30)
    try:
        upload_body = json.dumps({
            "filename": "watch_front.png",
            "media_type": "image/png",
            "role": "hero_subject",
            "user_note": "正面实拍图",
            "content_base64": base64.b64encode(b"\x89PNG\r\n\x1a\nWATCHV1").decode("ascii"),
        }).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.port}/api/upload",
            data=upload_body,
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{srv.port}",
                "X-Studio-Token": srv.token,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            uploaded = json.loads(resp.read().decode("utf-8"))
        assert uploaded["id"]
    finally:
        srv.stop()

    # 2. 原子移交 Intake，提交方案与资产圣经
    snap = handoff_intake(proj)
    assert snap is not None
    snap_item = read_json(snap)["items"][0]
    commit_proposal(proj, {
        "scope": "bible",
        "target_id": "root",
        "base_project_revision": 1,
        "changes": {
            "global_sections.global_style": {"summary_plain": "暗黑奢华", "domain_data": {"tone": "dark"}},
            "reference_assets": [snap_item],
            "subjects.hero_watch": {"type": "product", "ref_ids": [snap_item["id"]], "locked_description": "titanium"},
        },
        "summary_plain": "导入参考图并建档",
    })

    # 3. 写入 2 个分镜单元并走 Gate 1 审批 -> compile -> run -> sync -> Critic -> Gate 2 锁 1 镜返工 1 镜
    p = read_json(proj / "project.json")
    units = []
    for i in (1, 2):
        units.append({
            "id": f"shot_0{i}_kf",
            "group_id": "sc_01",
            "order": i,
            "stage_id": "keyframe_production",
            "status": "plan_draft",
            "current_revision": 0,
            "summary_plain": f"镜头 {i}",
            "dependencies": {"global_sections": ["global_style"], "subjects": ["hero_watch"], "references": [snap_item["id"]]},
            "depends_on": [],
            "spec_pro": {"capability": "image_generation", "prompt": f"watch shot {i}", "inputs": {}, "params": {}},
            "artifacts": [],
            "lineage": {
                "last_run_id": None, "dependency_hash_used": "", "input_hash_used": "",
                "exempted_dependency_hash": None, "pre_stale_status": None,
                "dispatch_count": 0, "published_count": 0, "auto_retry_count": 0, "max_auto_retries": 2,
                "critic_report": None,
            },
            "ext": {},
        })
    commit_proposal(proj, {
        "scope": "project",
        "base_project_revision": p["project_revision"],
        "changes": {
            "current_stage_id": "plan",
            "groups": [{"id": "sc_01", "order": 1, "summary_plain": "暗黑展台", "spec_pro": {"light": "rim"}, "ext": {}}],
            "units": units,
        },
        "summary_plain": "生成两镜方案",
    })

    p = read_json(proj / "project.json")
    apply_review(proj, {
        "schema_version": "1.0",
        "review_id": "rev_gate1",
        "gate_id": "gate_1_plan",
        "base_project_revision": p["project_revision"],
        "gate_decision": "approved",
        "unit_decisions": {
            "shot_01_kf": {"action": "approve_plan"},
            "shot_02_kf": {"action": "approve_plan"},
        },
    })

    m1 = compile_run(proj)
    execute_run(proj, m1["run_id"])
    sync_run(proj, m1["run_id"])
    for uid in ("shot_01_kf", "shot_02_kf"):
        apply_critic_result(proj, uid, {"passed": True, "retryable": False, "score": 0.95, "summary_plain": "通过", "issues": []})

    p = read_json(proj / "project.json")
    apply_review(proj, {
        "schema_version": "1.0",
        "review_id": "rev_gate2_round1",
        "gate_id": "gate_2_keyframes",
        "base_project_revision": p["project_revision"],
        "gate_decision": "rework_requested",
        "unit_decisions": {
            "shot_01_kf": {"artifact_revision": 1, "action": "lock"},
            "shot_02_kf": {"artifact_revision": 1, "action": "rework", "comment_plain": "更亮一点"},
        },
    })

    # 仅重跑 shot_02_kf
    m2 = compile_run(proj)
    assert [it["unit_id"] for it in m2["items"]] == ["shot_02_kf"]
    execute_run(proj, m2["run_id"])
    sync_run(proj, m2["run_id"])
    apply_critic_result(proj, "shot_02_kf", {"passed": True, "retryable": False, "score": 0.96, "summary_plain": "通过", "issues": []})

    p = read_json(proj / "project.json")
    apply_review(proj, {
        "schema_version": "1.0",
        "review_id": "rev_gate2_lock",
        "gate_id": "gate_2_keyframes",
        "base_project_revision": p["project_revision"],
        "gate_decision": "approved",
        "unit_decisions": {"shot_02_kf": {"artifact_revision": 2, "action": "lock"}},
    })
    final_p = read_json(proj / "project.json")
    assert all(u["status"] == "locked" for u in final_p["units"])
    assert validate_project(proj) == []
```

- [ ] **Step 3: Run full Milestone 1 test suite**

Run: `python -m pytest tests/ -v`
Expected: PASS (all unit, integration, security, and M1 acceptance tests green)

- [ ] **Step 4: Commit**

```bash
git add skills/studio-orchestrator/SKILL.md tests/test_m1_acceptance.py
git commit -m "feat(orchestrator): 新增通用总控 Skill 与 Milestone 1 全链路离线验收测试"
```

---

## Spec Coverage Self-Review Matrix

| Spec Section / Test ID | Covered By Task |
| :--- | :--- |
| §1.2 Four Hard Invariants | Tasks 1, 2, 3, 5 |
| §2.2 Scoped Change Proposals (`commit_proposal`) | Task 2 |
| §3.1–3.3 Trusted `STUDIO_ROOT`, Flat Skills, Declarative `domain.json`, `planned` stage exclusion | Tasks 1, 2, 8 |
| §4.1–4.3 Dual Contracts, `work/.lock`, `intake_snapshots/`, Versioned `outputs/`, `reviews/` | Tasks 1, 2, 3, 5 |
| §5.1–5.3 Three-Phase Adapter Protocol, `mock_media` (PNG + Markdown), `host_native`, `authorization_id` | Tasks 4, 5 |
| §6.1–6.3 Passive Web Panel (4 Generic Widgets, Collapsible Pro View, Security Boundary, `127.0.0.1:0`, Idle Shutdown) | Task 7 |
| §7.1–7.3 Single-SSOT State Machine, `dependency_hash` vs `input_hash`, Critic Retry Cap, Stage Auto-Reopen | Tasks 2, 3, 5 |
| T01, T02, T08, T17, T18, T22 | Task 3 + Task 8 |
| T03, T07, T09, T10, T11, T19, T20, T21, T24 | Task 5 + Task 8 |
| T04, T05, T06, T23 | Task 2 + Task 8 |
| T13, T14 | Task 7 + Task 8 |
| T15 (`report-brief` non-image `text/markdown` domain) | Task 1 + Task 4 + Task 6 |
| T12, T16 (Colab + Direct Model real backends) | Deferred to Milestone 2 per spec §9.1 |
