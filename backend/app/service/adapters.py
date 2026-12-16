"""适配器选择：real/fake/unavailable 的选择语义（spec §2 诚实原则）。

build_default_adapter 对 real 栈的 import 保持延迟：选择过程本身不触碰
网络栈（fake/不可用路径零网络依赖，测试环境不加载 vendor）。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from backend.app.adapters.base import AdapterError, ICloudAdapter
from backend.app.adapters.fake.adapter import (
    FakeAdapter,
    FakeAssetSpec,
    FakeFaults,
    FakeResourceSpec,
)
from backend.app.domain.enums import MediaType, ResourceRole

logger = logging.getLogger(__name__)


class UnavailableAdapter:
    """真实适配器被要求/被自动选中但依赖栈不可用时的显式占位实现。

    绝不静默回退 Fake 演示库（spec §2 诚实原则）：所有认证/枚举/下载调用
    都以 ADAPTER_UNAVAILABLE 失败，WebUI/API 能看到真实原因，而不是收到
    一次假的 PENDING_MFA。
    """

    kind = "unavailable"

    def __init__(self, reason: str) -> None:
        self.unavailable_reason = reason

    def _reject(self) -> None:
        raise AdapterError("ADAPTER_UNAVAILABLE", self.unavailable_reason)

    def auth_state(self) -> str:
        return "UNAVAILABLE"

    def store_password(self, password: str) -> None:
        """与真实适配器签名对齐（API 层接受密码字段）；不可用适配器不落盘任何凭据。"""
        _ = password

    def begin_login(self, username: str, domain: str = "com") -> str:
        self._reject()
        return ""  # pragma: no cover

    def submit_mfa(self, code: str) -> str:
        self._reject()
        return ""  # pragma: no cover

    def ensure_authenticated(self) -> None:
        self._reject()

    def list_library_scopes(self) -> list:
        self._reject()
        return []  # pragma: no cover

    def fetch_page(self, library_id: str, cursor, page_size: int):
        self._reject()

    def build_download(self, resource_key: str, version_key: str):
        self._reject()

    def stream_download(self, instruction, write_chunk):
        self._reject()

def build_default_adapter(config_dir: str) -> ICloudAdapter | None:
    """选择 iCloud 适配器；返回 None 表示显式 fake（由容器构造演示库）。

    优先级：环境变量 ADAPTER > CONFIG_DIR/adapter 文件（内容 real/fake）>
    自动探测（真实适配器栈可导入 → real）。

    - real（显式或自动探测可用）→ RealICloudAdapter（延迟 import）。
    - fake（显式）→ None：仅当用户明确要求时才使用模拟库。
    - 要求 real 但依赖缺失/导入失败 → UnavailableAdapter：启动日志告警 +
      认证 API 返回 ADAPTER_UNAVAILABLE，绝不静默回退 fake。
    - 未知 ADAPTER 值：告警后按自动探测处理。
    fake 路径不触碰网络栈。
    """
    kind = os.environ.get("ADAPTER", "").strip().lower()
    if not kind:
        marker = Path(config_dir) / "adapter"
        if marker.is_file():
            kind = marker.read_text().strip().lower()

    if kind and kind not in ("real", "fake"):
        logger.warning("unknown ADAPTER value %r; falling back to auto-detection", kind)
        kind = ""

    if kind == "fake":
        logger.info("adapter selection: fake (explicitly requested)")
        return None


    from backend.app.adapters.icloud import real as real_mod

    available, detail = real_mod.real_adapter_available()
    if not available:
        if kind == "real":
            logger.error(
                "ADAPTER=real requested but the real adapter stack is unavailable: %s", detail
            )
        else:
            logger.warning(
                "real iCloud adapter unavailable (%s); iCloud authentication is disabled. "
                "Set ADAPTER=fake to use the demo library instead.",
                detail,
            )
        return UnavailableAdapter(detail)

    logger.info("adapter selection: real (config_dir=%s)", config_dir)
    return real_mod.RealICloudAdapter(config_dir=config_dir)

def _default_fake_adapter() -> FakeAdapter:
    """开发/无账号环境的默认模拟库：含 Live Photo、视频、版本与错误场景资源。"""
    assets: list[FakeAssetSpec] = [
        FakeAssetSpec(
            asset_id=f"demo-{i:04d}",
            media_type=MediaType.IMAGE,
            resources=[FakeResourceSpec(key=f"demo-img-{i:04d}", version="v1", size=1024 * 100)],
        )
        for i in range(50)
    ]
    assets.append(
        FakeAssetSpec(
            asset_id="demo-live-0001",
            media_type=MediaType.IMAGE,
            resources=[
                FakeResourceSpec(key="demo-live-0001-img", version="v1", size=2048),
                FakeResourceSpec(
                    key="demo-live-0001-mov", version="v1", role=ResourceRole.LIVE_MOTION,
                    media_type=MediaType.VIDEO, size=4096,
                ),
            ],
        )
    )
    return FakeAdapter(assets, faults=FakeFaults(require_mfa=True), page_size=20)
