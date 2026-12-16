"""domain 参数（云上贵州 cn 域）测试：传递链路 + 非法值拒绝 + Fake 签名兼容。"""

from __future__ import annotations

import time

import pytest

from backend.app.adapters.base import AdapterError
from backend.app.adapters.fake.adapter import FakeAdapter, FakeAssetSpec
from backend.app.adapters.icloud.real import RealICloudAdapter


class PlainService:
    """无需 2FA/2SA 的最小会话。"""

    requires_2fa = False
    requires_2sa = False

    def __init__(self, *args, **kwargs):
        pass


def test_domain_passed_to_service_factory(tmp_path):
    """begin_login 的 domain 经 service_factory 第 4 参传入（PyiCloudService 第 1 参）。"""
    received_domains: list[str] = []

    def factory(username, password_provider, cookie_directory, domain="com"):
        received_domains.append(domain)
        return PlainService()

    adapter = RealICloudAdapter(config_dir=str(tmp_path / "config"), service_factory=factory)
    adapter.store_password("test-password")  # 新契约：begin_login 前必须有密码
    assert adapter.begin_login("u@icloud.com", domain="cn") == "connecting"

    deadline = time.monotonic() + 5
    while adapter.auth_state() == "CONNECTING" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert adapter.auth_state() == "AUTHENTICATED"
    assert received_domains == ["cn"]


def test_domain_defaults_to_com(tmp_path):
    received_domains: list[str] = []

    def factory(username, password_provider, cookie_directory, domain="com"):
        received_domains.append(domain)
        return PlainService()

    adapter = RealICloudAdapter(config_dir=str(tmp_path / "config"), service_factory=factory)
    adapter.store_password("test-password")  # 新契约：begin_login 前必须有密码
    adapter.begin_login("u@icloud.com")
    deadline = time.monotonic() + 5
    while adapter.auth_state() == "CONNECTING" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert received_domains == ["com"]


def test_legacy_three_arg_factory_still_works(tmp_path):
    """旧 3 参签名 factory 兼容（domain 不透传，仅签名兼容）。"""
    received_args: list[tuple] = []

    def factory(username, password_provider, cookie_directory):
        received_args.append((username, cookie_directory))
        return PlainService()

    adapter = RealICloudAdapter(config_dir=str(tmp_path / "config"), service_factory=factory)
    adapter.store_password("test-password")  # 新契约：begin_login 前必须有密码
    adapter.begin_login("u@icloud.com", domain="cn")
    deadline = time.monotonic() + 5
    while adapter.auth_state() == "CONNECTING" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert adapter.auth_state() == "AUTHENTICATED"
    assert received_args == [("u@icloud.com", str(tmp_path / "config"))]


def test_invalid_domain_rejected_by_adapter(tmp_path):
    adapter = RealICloudAdapter(config_dir=str(tmp_path / "config"))
    with pytest.raises(AdapterError) as exc_info:
        adapter.begin_login("u@icloud.com", domain="de")
    assert exc_info.value.code == "VALIDATION"


def test_fake_adapter_accepts_domain():
    """FakeAdapter 签名兼容：可接受 domain 参数（值被忽略）。"""
    adapter = FakeAdapter([FakeAssetSpec(asset_id="a")])
    assert adapter.begin_login("u@example.com", domain="cn") == "authenticated"
    assert adapter.begin_login("u@example.com", domain="com") == "authenticated"
