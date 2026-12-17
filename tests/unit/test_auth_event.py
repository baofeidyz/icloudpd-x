"""会话失效主动提醒（auth 事件）单元测试：边沿触发、恢复重置、载荷无敏感文本。"""

from __future__ import annotations

import pytest

from backend.app.adapters.base import AuthRequiredError
from backend.app.adapters.icloud.real import RealICloudAdapter
from backend.app.domain.enums import AuthState
from backend.app.events import EventHub


def test_auth_event_edge_triggered(tmp_path):
    """会话失效 → 发布一条 auth 事件；同周期不重复；恢复认证后重置再发。"""
    adapter = RealICloudAdapter(config_dir=str(tmp_path))
    hub = EventHub()
    q = hub.subscribe()
    adapter.set_event_hub(hub)

    adapter._service = type("FakeService", (), {"requires_2fa": True})()
    adapter._state = AuthState.AUTHENTICATED.value

    # 会话失效探测 → 事件发布（载荷不含 message 文本，渠道各自本地化）
    with pytest.raises(AuthRequiredError):
        adapter.ensure_authenticated()
    assert adapter.auth_state() == AuthState.EXPIRED.value
    assert q.qsize() == 1
    ev = q.get_nowait()
    assert ev["type"] == "auth" and ev["state"] == "AUTH_REQUIRED"
    assert "message" not in ev

    # 同一失效周期内的后续请求：不重复发布
    with pytest.raises(AuthRequiredError):
        adapter.ensure_authenticated()
    assert q.qsize() == 0

    # 恢复认证 → 边沿重置 → 再次失效时再发一条
    adapter._state = AuthState.AUTHENTICATED.value
    adapter._mark_authenticated()
    with pytest.raises(AuthRequiredError):
        adapter.ensure_authenticated()
    assert q.qsize() == 1
    assert q.get_nowait()["type"] == "auth"


def test_auth_event_no_hub_no_crash(tmp_path):
    """未注入 EventHub（如旧装配路径）：探测失效照常抛错，绝不因提醒崩溃。"""
    adapter = RealICloudAdapter(config_dir=str(tmp_path))
    adapter._service = type("FakeService", (), {"requires_2fa": True})()
    adapter._state = AuthState.AUTHENTICATED.value
    with pytest.raises(AuthRequiredError):
        adapter.ensure_authenticated()
    assert adapter.auth_state() == AuthState.EXPIRED.value


def test_auth_event_publish_failure_retries(tmp_path):
    """publish 失败不置边沿标志：同周期后续探测可重试（修复前被静默抑制）。"""
    adapter = RealICloudAdapter(config_dir=str(tmp_path))
    calls: list[int] = []

    class FlakyHub:
        def publish(self, *args):
            calls.append(1)
            raise RuntimeError("sse down")

    adapter.set_event_hub(FlakyHub())
    adapter._notify_auth_event()
    adapter._notify_auth_event()
    assert len(calls) == 2  # 第一次发布失败 → 边沿未置位，第二次照常重试

    # 发布成功后才置位：同周期不重复刷屏（两条探测只发出一条事件）
    hub = EventHub()
    q = hub.subscribe()
    adapter.set_event_hub(hub)
    adapter._notify_auth_event()
    adapter._notify_auth_event()
    assert q.qsize() == 1
