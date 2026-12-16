"""服务容器 facade：按域分模块后的统一导出（既有导入路径零变更）。

域模块：runtime（运行时数据）/ accounts（账号装配）/ adapters（适配器选择）/
scanning（扫描编排）/ syncing（同步编排）/ pacing（节流画像）/ core（容器装配）。
"""

from backend.app.service.adapters import (
    UnavailableAdapter,
    _default_fake_adapter,
    build_default_adapter,
)
from backend.app.service.core import ServiceContainer
from backend.app.service.runtime import AccountRuntime, SyncControl
from backend.app.service.scanning import _scan_log_message

__all__ = [
    "AccountRuntime",
    "ServiceContainer",
    "SyncControl",
    "UnavailableAdapter",
    "_default_fake_adapter",
    "_scan_log_message",
    "build_default_adapter",
]
