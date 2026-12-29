"""可插拔执行引擎适配器包。

本包仅依赖 Python 3.11+ 标准库，对外暴露适配器抽象基类与标准化元数据构造器。
"""

from __future__ import annotations

from .base import AdapterError, BaseAdapter, build_standard_meta

__all__ = [
    "AdapterError",
    "BaseAdapter",
    "build_standard_meta",
]
