"""管理员 MFA API 集成测试：TOTP 登录两步流、通行密钥禁用密码策略（2026-12）。"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from backend.app.adapters.fake.adapter import FakeAdapter
from backend.app.api.admin_mfa import totp_at
from backend.app.api.app import create_app
from backend.app.service import ServiceContainer


@pytest.fixture()
def mfa_client(tmp_path, monkeypatch):
    """带 config_dir 的容器：AdminSessionManager 与 AdminMfa 共用同一 SecretStore。"""
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "mfa.db"))
    photos = tmp_path / "photos"
    photos.mkdir()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'mfa.db'}",
        adapter=FakeAdapter([]),
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    app = create_app(container, config_dir=str(config_dir))
    with TestClient(app) as c:
        yield c, config_dir


def _setup(c: TestClient) -> dict:
    r = c.post("/api/v1/auth/setup", json={"password": "correct horse"})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def test_totp_two_step_login(mfa_client):
    c, _ = mfa_client
    h = _setup(c)

    # 绑定 TOTP：setup → 有效码确认
    r = c.post("/api/v1/auth/totp/setup", headers=h)
    assert r.status_code == 200
    secret = r.json()["secret"]
    assert r.json()["otpauth_uri"].startswith("otpauth://totp/")
    r = c.post("/api/v1/auth/totp/confirm", headers=h, json={"code": "000000"})
    assert r.status_code == 401  # 错误码不能确认
    r = c.post("/api/v1/auth/totp/confirm", headers=h, json={"code": totp_at(secret, time.time())})
    assert r.status_code == 200

    # 登录两步：只给密码 → TOTP_REQUIRED；密码 + 动态码 → 通过
    c.cookies.clear()
    r = c.post("/api/v1/auth/login", json={"password": "correct horse"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "TOTP_REQUIRED"
    r = c.post(
        "/api/v1/auth/login",
        json={"password": "correct horse", "code": totp_at(secret, time.time())},
    )
    assert r.status_code == 200 and r.json()["status"] == "authenticated"

    # 状态可见
    r = c.get("/api/v1/auth/mfa", headers={"X-CSRF-Token": r.json()["csrf_token"]})
    assert r.status_code == 200
    body = r.json()
    assert body["totp_enabled"] is True and body["password_login_disabled"] is False


def test_passkey_registration_disables_password_login(mfa_client):
    c, _config = mfa_client
    _setup(c)

    # 注入一条结构合法的凭据（完整 WebAuthn 仪式需真实认证器，此处只测开关策略）；
    # 必须走应用同一实例——SecretStore 是内存快照，外部写文件不影响已加载副本
    from cryptography.hazmat.primitives.asymmetric import ec
    from fido2.cose import ES256
    from fido2.webauthn import AttestedCredentialData

    priv = ec.generate_private_key(ec.SECP256R1())
    cose = ES256.from_cryptography_key(priv.public_key())  # fido2 2.x：算法类即密钥类
    acd = AttestedCredentialData.create(b"\0" * 16, b"cred-id-test-1", cose)
    from backend.app.api.admin_mfa import b64url_encode
    c.app.state.admin_mfa._passkeys_save([
        {
            "id": b64url_encode(b"cred-id-test-1"),
            "credential": b64url_encode(bytes(acd)),
            "sign_count": 0,
            "label": "test",
            "created_at": "2026-12-16",
        }
    ])

    c.cookies.clear()
    r = c.post("/api/v1/auth/login", json={"password": "correct horse"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "PASSWORD_DISABLED"

    # 登录页可发起通行密钥断言（凭据记录存在即返回挑战；真实签名需认证器）
    r = c.get("/api/v1/auth/passkey/login-options")
    assert r.status_code == 200
    assert "options" in r.json() and "state_key" in r.json()

    # 未注册场景：零凭据 → 404（前端据此隐藏 passkey 入口）
    c.app.state.admin_mfa._passkeys_save([])
    r = c.get("/api/v1/auth/passkey/login-options")
    assert r.status_code == 404 and r.json()["error"]["code"] == "NO_PASSKEY"


def test_totp_disable_requires_valid_code(mfa_client):
    c, _ = mfa_client
    h = _setup(c)
    r = c.post("/api/v1/auth/totp/setup", headers=h)
    secret = r.json()["secret"]
    c.post("/api/v1/auth/totp/confirm", headers=h, json={"code": totp_at(secret, time.time())})

    r = c.post("/api/v1/auth/totp/disable", headers=h, json={"code": "000000"})
    assert r.status_code == 401  # 无效码拆不掉 2FA
    assert c.get("/api/v1/auth/mfa", headers=h).json()["totp_enabled"] is True

    r = c.post("/api/v1/auth/totp/disable", headers=h, json={"code": totp_at(secret, time.time())})
    assert r.status_code == 200
    assert c.get("/api/v1/auth/mfa", headers=h).json()["totp_enabled"] is False
