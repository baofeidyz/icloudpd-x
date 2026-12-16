"""真实 Adapter 的 SMS 2FA / 2SA 路径：方法映射与异常转换（mock 上游服务，无网络）。"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from backend.app.adapters.base import AdapterError, AuthRequiredError
from backend.app.adapters.icloud.real import RealICloudAdapter


def wait_for_state(adapter: RealICloudAdapter, *states: str, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while adapter.auth_state() == "CONNECTING" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert adapter.auth_state() in states
    return adapter.auth_state()


class SmsService:
    """2FA + 可信号码齐全的会话（SMS 分支）。"""

    requires_2fa = True
    requires_2sa = False

    def __init__(self, *args, **kwargs):
        self.calls: list[tuple] = []

    def trigger_push_notification(self):
        self.calls.append(("push",))
        return True

    def get_trusted_phone_numbers(self):
        self.calls.append(("phones",))
        return [SimpleNamespace(id=1, obfuscated_number="••12"), SimpleNamespace(id=2, obfuscated_number="••34")]

    def send_2fa_code_sms(self, device_id):
        self.calls.append(("send_sms", device_id))
        return device_id in (1, 2)

    def validate_2fa_code_sms(self, device_id, code):
        self.calls.append(("validate_sms", device_id, code))
        return code == "123456"


class TwoSaService:
    """旧版两步验证（HSA1）：requires_2sa 为真。"""

    requires_2fa = False
    requires_2sa = True

    def __init__(self, *args, **kwargs):
        self.calls: list[tuple] = []
        self.trusted_devices = [
            {"deviceId": "dev-1", "deviceType": "SMS"},
            {"deviceId": "dev-2", "deviceType": "SMS"},
        ]

    def send_verification_code(self, device):
        self.calls.append(("send_2sa", device.get("deviceId")))
        return {"success": True}.get("success", False)

    def validate_verification_code(self, device, code):
        self.calls.append(("validate_2sa", device.get("deviceId"), code))
        return code == "654321"


class FidoOnlyService(SmsService):
    """无可信号码 = FIDO 分支信号（审计 §2）：WebUI 无法替代，退回推送码。"""

    def get_trusted_phone_numbers(self):
        return []


def make_adapter(tmp_path, service_cls):
    adapter = RealICloudAdapter(
        config_dir=str(tmp_path / "config"),
        service_factory=lambda u, p, c: service_cls(),
    )
    adapter.store_password("test-password")  # 新契约：begin_login 前必须有密码
    return adapter


def test_sms_flow_mapping(tmp_path):
    adapter = make_adapter(tmp_path, SmsService)
    assert adapter.begin_login("user@icloud.com") == "connecting"
    assert wait_for_state(adapter, "PENDING_MFA") == "PENDING_MFA"
    # 推送码触发 + 号码探测都发生；next 信号区分出 SMS 可用
    assert adapter.auth_next() == "mfa_sms_available"

    phones = adapter.list_trusted_phone_numbers()
    # 脱敏（• → *）由上游解析层（sms._map_to_trusted_device）完成，包装层透传
    assert phones == [
        {"id": 1, "obfuscated_number": "••12"},
        {"id": 2, "obfuscated_number": "••34"},
    ]

    assert adapter.send_sms_code(1) is True

    # 错误验证码 → AuthRequiredError，状态不变
    with pytest.raises(AuthRequiredError):
        adapter.submit_sms_code(1, "000000")
    assert adapter.auth_state() == "PENDING_MFA"
    # 正确验证码 → AUTHENTICATED（映射到 validate_2fa_code_sms(device_id, code)）
    assert adapter.submit_sms_code(1, "123456") == "AUTHENTICATED"
    assert adapter.auth_next() == "authenticated"
    service = adapter._service
    assert ("send_sms", 1) in service.calls
    assert ("validate_sms", 1, "123456") in service.calls


def test_sms_unsent_code_reports_false(tmp_path):
    adapter = make_adapter(tmp_path, SmsService)
    adapter.begin_login("u@icloud.com")
    wait_for_state(adapter, "PENDING_MFA")
    # 上游返回 False（未知设备）→ 透传 False，由 API 层转 502
    assert adapter.send_sms_code(99) is False


def test_fido_branch_signal(tmp_path):
    """空号码列表 → next 停在 mfa_required（推送码路径），不冒充 SMS 可用。"""
    adapter = make_adapter(tmp_path, FidoOnlyService)
    adapter.begin_login("u@icloud.com")
    wait_for_state(adapter, "PENDING_MFA")
    assert adapter.auth_next() == "mfa_required"
    assert adapter.list_trusted_phone_numbers() == []


def test_2sa_flow_mapping(tmp_path):
    adapter = make_adapter(tmp_path, TwoSaService)
    adapter.begin_login("u@icloud.com")
    assert wait_for_state(adapter, "PENDING_MFA") == "PENDING_MFA"
    assert adapter.auth_next() == "2sa_required"

    devices = adapter.list_2sa_devices()
    assert [d["deviceId"] for d in devices] == ["dev-1", "dev-2"]

    assert adapter.send_2sa_code({"deviceId": "dev-1"}) is True
    with pytest.raises(AuthRequiredError):
        adapter.submit_2sa({"deviceId": "dev-1"}, "111111")
    assert adapter.submit_2sa({"deviceId": "dev-1"}, "654321") == "AUTHENTICATED"
    assert ("validate_2sa", "dev-1", "654321") in adapter._service.calls


def test_upstream_exception_mapped_to_adapter_error(tmp_path):
    class BoomService(SmsService):
        def get_trusted_phone_numbers(self):
            raise RuntimeError("network down")

    adapter = make_adapter(tmp_path, BoomService)
    adapter.begin_login("u@icloud.com")
    # 探测失败不阻断登录流
    assert wait_for_state(adapter, "PENDING_MFA") == "PENDING_MFA"
    assert adapter.auth_next() == "mfa_required"
    with pytest.raises(AdapterError) as exc_info:
        adapter.list_trusted_phone_numbers()
    assert exc_info.value.code == "UPSTREAM_ERROR"
    # 异常消息只含类型名，不透传上游文本（脱敏 T19）
    assert "network down" not in exc_info.value.message


def test_methods_require_active_session(tmp_path):
    adapter = RealICloudAdapter(config_dir=str(tmp_path / "config"))
    for fn in (
        adapter.list_trusted_phone_numbers,
        lambda: adapter.send_sms_code(1),
        lambda: adapter.submit_sms_code(1, "123456"),
        adapter.list_2sa_devices,
        lambda: adapter.send_2sa_code({"deviceId": "d"}),
        lambda: adapter.submit_2sa({"deviceId": "d"}, "123456"),
    ):
        with pytest.raises(AuthRequiredError):
            fn()
