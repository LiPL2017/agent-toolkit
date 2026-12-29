"""三段式执行适配器抽象基类与 §5.3 标准化元数据构造工具。

本模块仅依赖 Python 3.11+ 标准库，为所有可插拔执行后端（``mock_media``、``direct_model``、
``colab_media`` 等）提供统一协议与元数据契约规范。
"""

from __future__ import annotations

import copy
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any


class AdapterError(Exception):
    """执行适配器编译、调度或产物校验失败异常。"""


class BaseAdapter(ABC):
    """可插拔执行引擎适配器抽象基类。"""

    adapter_id: str = ""
    execution_mode: str = ""
    is_paid: bool = False

    @abstractmethod
    def prepare_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        items: list[dict[str, Any]],
        profile: dict[str, Any],
    ) -> dict[str, Any]:
        """将抽象执行单元编译为后端原生任务文件并写入 ``run_dir``。

        返回摘要字典，至少包含：
        - ``native_files``: 相对于 ``run_dir`` 的已写入原生任务文件列表
        - ``estimated_dispatches``: 预估外部/本地调度次数
        """

    @abstractmethod
    def execute_batch(
        self,
        project_dir: Path,
        run_dir: Path,
        manifest: dict[str, Any],
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """执行 ``manifest`` 中的批次任务（或执行 ``dry_run`` 演练）。

        返回结构：
        ``{"status": "succeeded" | "partial_succeeded" | "failed" | "dry_run", "items": {...}}``
        其中每个 ``unit_id`` 对应：
        ``{"item_status": "succeeded" | "failed", "provider": str, "model": str | None,
        "seed": int | None, "raw_outputs": {artifact_id: relative_path_under_run_dir},
        "raw_meta_path": str | None, "error": str | None}``
        """


def build_standard_meta(
    *,
    unit_id: str,
    run_id: str,
    revision: int,
    adapter: str,
    provider: str,
    model: str | None,
    seed: int | None,
    prompt: str | None,
    full_prompt: str | None,
    requested: dict[str, Any],
    resolved: dict[str, Any],
    inputs: dict[str, Any],
    artifacts: list[dict[str, Any]],
    generated_at: str | None,
    synced_at: str,
) -> dict[str, Any]:
    """按架构规范 §5.3 构造不可变标准化 ``meta.json`` 字典。

    显式保留可空字段（``model``、``seed``、``prompt``、``full_prompt``、``generated_at``），
    绝不伪造缺失的后端推理元数据。
    """
    if not isinstance(requested, dict):
        raise AdapterError("requested 必须是字典对象")
    if not isinstance(resolved, dict):
        raise AdapterError("resolved 必须是字典对象")
    if not isinstance(inputs, dict):
        raise AdapterError("inputs 必须是字典对象")
    if not isinstance(artifacts, list) or not all(isinstance(a, dict) for a in artifacts):
        raise AdapterError("artifacts 必须是由字典组成的列表")

    return {
        "id": unit_id,
        "run_id": run_id,
        "revision": revision,
        "adapter": adapter,
        "provider": provider,
        "model": model,
        "seed": seed,
        "prompt": prompt,
        "full_prompt": full_prompt,
        "requested": copy.deepcopy(requested),
        "resolved": copy.deepcopy(resolved),
        "inputs": copy.deepcopy(inputs),
        "artifacts": copy.deepcopy(artifacts),
        "generated_at": generated_at,
        "synced_at": synced_at,
    }
