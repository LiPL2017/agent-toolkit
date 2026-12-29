"""pytest 公共夹具：仅在测试会话内注册离线 MockMediaAdapter，保持生产环境零假后端。"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "studio-orchestrator" / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


@pytest.fixture(autouse=True)
def _register_test_only_mock_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅在测试进程中挂载 ``mock_media_adapter:MockMediaAdapter``。"""
    import adapter_loader

    real_import = adapter_loader._import_studio_module

    def _import_with_test_mock(module_path: str, studio_root: Path | None = None) -> Any:
        if module_path == "mock_media_adapter":
            return importlib.import_module(module_path)
        return real_import(module_path, studio_root=studio_root)

    monkeypatch.setitem(
        adapter_loader.TRUSTED_ADAPTER_REGISTRY,
        "mock_media",
        "mock_media_adapter:MockMediaAdapter",
    )
    monkeypatch.setattr(adapter_loader, "_import_studio_module", _import_with_test_mock)
