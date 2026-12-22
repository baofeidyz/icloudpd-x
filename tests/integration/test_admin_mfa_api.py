"""管理员 MFA API 集成测试：TOTP 登录两步流、通行密钥禁用密码策略（2026-12）。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from fido2 import cbor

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


# ---------- 完整 WebAuthn 仪式（软件认证器） ----------
# 既有用例只测开关策略、直接注入凭据，不经过 fido2 校验——前端把凭据字段平铺发送的
# 契约错误因此漏网。以下用例用软件认证器（ES256）真实走完注册 + 断言，
# 载荷形状与前端 webauthn.ts 一致（凭据字段嵌套在 response 下）。

# TestClient 默认 base_url；rp_id / origin 由后端从 Host 头推导
RP_ID = "testserver"
ORIGIN = f"http://{RP_ID}"
FLAG_UP = 0x01


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


class _SoftAuthenticator:
    """最小 WebAuthn 软件认证器：仅实现仪式所需的 attestation（fmt=none）与断言签名。"""

    def __init__(self) -> None:
        self._key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)

    def _auth_data(self, flags: int, counter: int, tail: bytes = b"") -> bytes:
        return hashlib.sha256(RP_ID.encode()).digest() + bytes([flags]) + counter.to_bytes(4, "big") + tail

    @staticmethod
    def _client_data(kind: str, challenge: str) -> tuple[bytes, str]:
        raw = json.dumps({"type": kind, "challenge": challenge, "origin": ORIGIN, "crossOrigin": False}).encode()
        return raw, _b64u(raw)

    def registration(self, challenge: str) -> dict:
        """与前端 registerPasskey() 输出同形：PublicKeyCredential JSON 表示法。"""
        client_data, client_data_b64u = self._client_data("webauthn.create", challenge)
        pub = self._key.public_key().public_numbers()
        cose_key = cbor.encode({1: 2, 3: -7, -1: 1, -2: pub.x.to_bytes(32, "big"), -3: pub.y.to_bytes(32, "big")})
        attested_credential_data = b"\0" * 16 + len(self.cred_id).to_bytes(2, "big") + self.cred_id + cose_key
        auth_data = self._auth_data(FLAG_UP | 0x40, 0, attested_credential_data)  # UP | AT
        attestation_object = cbor.encode({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return {
            "id": _b64u(self.cred_id),
            "rawId": _b64u(self.cred_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": client_data_b64u,
                "attestationObject": _b64u(attestation_object),
                "transports": ["internal"],
            },
            "clientExtensionResults": {},
            "authenticatorAttachment": "platform",
        }

    def assertion(self, challenge: str, *, tamper: bool = False) -> dict:
        """与前端 authenticatePasskey() 输出同形；tamper=True 签名不匹配。"""
        client_data, client_data_b64u = self._client_data("webauthn.get", challenge)
        auth_data = self._auth_data(FLAG_UP, 1)
        # fido2 的 ES256.verify 把签名字节原样交给 cryptography，故保持 DER 编码
        signature = self._key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        if tamper:
            signature = signature[:-1] + bytes([signature[-1] ^ 0xFF])
        return {
            "id": _b64u(self.cred_id),
            "rawId": _b64u(self.cred_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": client_data_b64u,
                "authenticatorData": _b64u(auth_data),
                "signature": _b64u(signature),
                "userHandle": None,
            },
            "clientExtensionResults": {},
            "authenticatorAttachment": None,
        }


def test_passkey_full_ceremony_register_then_login(mfa_client):
    c, _ = mfa_client
    h = _setup(c)
    auth = _SoftAuthenticator()

    # 注册：前端载荷形状 → fido2 校验通过 → 落库 → 密码登录被禁用
    r = c.post("/api/v1/auth/passkeys/register/options", headers=h)
    assert r.status_code == 200
    options, state_key = r.json()["options"], r.json()["state_key"]
    assert options["rp"]["id"] == RP_ID
    r = c.post(
        "/api/v1/auth/passkeys/register",
        headers=h,
        json={"state_key": state_key, "response": auth.registration(options["challenge"])},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "registered", "password_login_disabled": True}

    c.cookies.clear()
    r = c.post("/api/v1/auth/login", json={"password": "correct horse"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "PASSWORD_DISABLED"

    # 登录：断言验签通过 → 发会话
    r = c.get("/api/v1/auth/passkey/login-options")
    assert r.status_code == 200
    options, state_key = r.json()["options"], r.json()["state_key"]
    r = c.post(
        "/api/v1/auth/passkey/login",
        json={"state_key": state_key, "response": auth.assertion(options["challenge"])},
    )
    assert r.status_code == 200, r.text
    csrf = r.json()["csrf_token"]
    r = c.get("/api/v1/auth/mfa", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200
    assert [p["id"] for p in r.json()["passkeys"]] == [_b64u(auth.cred_id)]
    # 断言里的签名计数已回写（克隆检测的最低保障）
    assert c.app.state.admin_mfa._passkeys_raw()[0]["sign_count"] == 1


def test_passkey_registration_rejects_flat_payload(mfa_client):
    """回归：凭据字段平铺在顶层（无 response）是无效载荷 → 400，且不落库。"""
    c, _ = mfa_client
    h = _setup(c)
    auth = _SoftAuthenticator()
    r = c.post("/api/v1/auth/passkeys/register/options", headers=h)
    options, state_key = r.json()["options"], r.json()["state_key"]
    flat = dict(auth.registration(options["challenge"]))
    flat.update(flat.pop("response"))

    r = c.post("/api/v1/auth/passkeys/register", headers=h, json={"state_key": state_key, "response": flat})

    assert r.status_code == 400 and r.json()["error"]["code"] == "PASSKEY_INVALID"
    assert c.app.state.admin_mfa.passkeys() == []


def test_passkey_login_rejects_bad_signature(mfa_client):
    """断言验签失败：不区分原因，401 BAD_CREDENTIALS，不发会话。"""
    c, _ = mfa_client
    h = _setup(c)
    auth = _SoftAuthenticator()
    r = c.post("/api/v1/auth/passkeys/register/options", headers=h)
    options, state_key = r.json()["options"], r.json()["state_key"]
    c.post("/api/v1/auth/passkeys/register", headers=h, json={"state_key": state_key, "response": auth.registration(options["challenge"])})

    c.cookies.clear()
    r = c.get("/api/v1/auth/passkey/login-options")
    options, state_key = r.json()["options"], r.json()["state_key"]
    r = c.post(
        "/api/v1/auth/passkey/login",
        json={"state_key": state_key, "response": auth.assertion(options["challenge"], tamper=True)},
    )
    assert r.status_code == 401 and r.json()["error"]["code"] == "BAD_CREDENTIALS"
    assert "icloudx_session" not in c.cookies
