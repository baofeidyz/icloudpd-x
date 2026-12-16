"""真实适配器接线后的认证 API 流：/auth/icloud → status(next) → phones → sms → mfa。"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.app.adapters.icloud.real import RealICloudAdapter
from backend.app.api.app import create_app
from backend.app.service import ServiceContainer


class SmsService:
    requires_2fa = True
    requires_2sa = False

    def __init__(self, *args, **kwargs):
        self.calls: list[tuple] = []

    def trigger_push_notification(self):
        return True

    def get_trusted_phone_numbers(self):
        return [SimpleNamespace(id=7, obfuscated_number="••99")]

    def send_2fa_code_sms(self, device_id):
        self.calls.append(("send_sms", device_id))
        return device_id == 7

    def validate_2fa_code_sms(self, device_id, code):
        self.calls.append(("validate_sms", device_id, code))
        return code == "123456"

    def validate_2fa_code(self, code):
        self.calls.append(("validate_push", code))
        return code == "654321"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "real.db"))
    photos = tmp_path / "photos"
    photos.mkdir()
    adapter = RealICloudAdapter(
        config_dir=str(tmp_path / "config"),
        service_factory=lambda u, p, c: SmsService(),
    )
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'real.db'}",
        adapter=adapter,
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    app = create_app(container)
    with TestClient(app) as c:
        yield c, container


def login(c: TestClient) -> dict:
    r = c.post("/api/v1/auth/setup", json={"password": "correct horse"})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def test_domain_cn_passed_via_api(client):
    """云上贵州：domain=cn 转发到 adapter；缺省 com；非法值 400。"""
    c, container = client
    headers = login(c)

    r = c.post(
        "/api/v1/auth/icloud",
        json={"username": "user@example.com", "password": "apple-id-password", "domain": "cn"},
        headers=headers,
    )
    assert r.status_code == 200
    assert container.adapter._domain == "cn"

    r = c.post(
        "/api/v1/auth/icloud",
        json={"username": "user@example.com", "domain": "de"},
        headers=headers,
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "VALIDATION"
    assert "com" in r.json()["error"]["message"] and "cn" in r.json()["error"]["message"]


def test_full_sms_flow_via_api(client):
    c, container = client
    headers = login(c)

    r = c.post(
        "/api/v1/auth/icloud", json={"username": "user@example.com", "password": "apple-id-password"}, headers=headers
    )
    assert r.status_code == 200
    assert r.json()["next"] == "connecting"

    deadline = time.monotonic() + 5
    status = {"state": "CONNECTING"}
    while status["state"] == "CONNECTING" and time.monotonic() < deadline:
        status = c.get("/api/v1/auth/status", headers=headers).json()
        time.sleep(0.01)
    assert status["state"] == "PENDING_MFA"
    assert status["next"] == "mfa_sms_available"

    # 可信号码列表（脱敏由上游解析层完成，包装层透传）
    r = c.get("/api/v1/auth/phones", headers=headers)
    assert r.status_code == 200
    assert r.json() == {"phones": [{"id": 7, "obfuscated_number": "••99"}], "supported": True}

    # 发送短信验证码
    r = c.post("/api/v1/auth/sms", json={"device_id": 7}, headers=headers)
    assert r.status_code == 200
    assert r.json() == {"status": "sent", "device_id": 7}

    # 未知设备 → 上游 False → 502
    r = c.post("/api/v1/auth/sms", json={"device_id": 8}, headers=headers)
    assert r.status_code == 502

    # 短信验证码提交（device_id 走 validate_2fa_code_sms 路径）；错误验证码 → 401
    r = c.post(
        "/api/v1/auth/mfa", json={"code": "000000", "device_id": 7}, headers=headers
    )
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "AUTH_EXPIRED"
    r = c.post(
        "/api/v1/auth/mfa", json={"code": "123456", "device_id": 7}, headers=headers
    )
    assert r.status_code == 200
    assert r.json()["status"] == "AUTHENTICATED"
    assert ("validate_sms", 7, "123456") in container.adapter._service.calls

    status = c.get("/api/v1/auth/status", headers=headers).json()
    assert status["state"] == "AUTHENTICATED"
    assert status["next"] == "authenticated"
    # 响应不含验证码明文（T19）
    assert "123456" not in status


def test_push_code_path_still_works_via_api(client):
    """无 device_id 的 mfa 提交保持推送码路径兼容（validate_2fa_code）。"""
    c, container = client
    headers = login(c)
    c.post("/api/v1/auth/icloud", json={"username": "user@example.com", "password": "apple-id-password"}, headers=headers)
    deadline = time.monotonic() + 5
    while c.get("/api/v1/auth/status", headers=headers).json()["state"] == "CONNECTING":
        if time.monotonic() > deadline:
            break
        time.sleep(0.01)

    r = c.post("/api/v1/auth/mfa", json={"code": "654321"}, headers=headers)
    assert r.status_code == 200
    assert r.json()["status"] == "AUTHENTICATED"
    assert ("validate_push", "654321") in container.adapter._service.calls
    assert not any(call[0] == "validate_sms" for call in container.adapter._service.calls)


def test_unavailable_adapter_reports_reason_via_api(tmp_path, monkeypatch):
    """依赖缺失：认证 API 返回 ADAPTER_UNAVAILABLE，状态披露真实原因，绝不假装 PENDING_MFA。"""
    from fastapi.testclient import TestClient

    from backend.app.service import UnavailableAdapter

    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "unavail.db"))
    photos = tmp_path / "photos"
    photos.mkdir()
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'unavail.db'}",
        adapter=UnavailableAdapter("pyicloud_ipd import failed: boom"),
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    app = create_app(container)
    with TestClient(app) as c:
        r = c.post("/api/v1/auth/setup", json={"password": "correct horse"})
        assert r.status_code == 200
        headers = {"X-CSRF-Token": r.json()["csrf_token"]}

        # 登录请求 → 明确的 ADAPTER_UNAVAILABLE 错误（502），而非假 PENDING_MFA
        r = c.post(
            "/api/v1/auth/icloud", json={"username": "user@example.com", "password": "apple-id-password"}, headers=headers
        )
        assert r.status_code == 502
        assert r.json()["error"]["code"] == "ADAPTER_UNAVAILABLE"
        assert "boom" in r.json()["error"]["message"]

        # 状态端点诚实披露：adapter=unavailable + 原因
        status = c.get("/api/v1/auth/status", headers=headers).json()
        assert status["adapter"] == "unavailable"
        assert status["state"] == "UNAVAILABLE"
        assert "boom" in status["adapter_reason"]

        # 全局状态同样披露
        global_status = c.get("/api/v1/status", headers=headers).json()
        assert global_status["adapter"] == "unavailable"


def test_password_flow_via_api(client):
    """密码契约：带密码 → 写受限文件并进入登录流；缺密码 → PASSWORD_REQUIRED（502 透出）。"""
    c, container = client
    headers = login(c)

    # 缺密码 → 适配器明确拒绝
    r = c.post(
        "/api/v1/auth/icloud", json={"username": "user@example.com"}, headers=headers
    )
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "PASSWORD_REQUIRED"

    # 带密码 → 写入加密库（secrets.json 0600，无明文）并正常进入登录流
    r = c.post(
        "/api/v1/auth/icloud",
        json={"username": "user@example.com", "password": "secret-apple-pw"},
        headers=headers,
    )
    assert r.status_code == 200
    assert container.adapter._password_provider() == "secret-apple-pw"
    secrets_file = Path(container.adapter.config_dir) / "secrets.json"
    assert secrets_file.exists()
    assert (secrets_file.stat().st_mode & 0o777) == 0o600
    assert "secret-apple-pw" not in secrets_file.read_text()
    assert not (Path(container.adapter.config_dir) / "apple-id-password").exists()
    # 响应与日志零泄露：密码绝不回显
    assert "secret-apple-pw" not in r.text
