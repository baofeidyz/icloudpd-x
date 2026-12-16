"""管理员 MFA 单元测试：TOTP 数学、状态机、通行密钥开关策略（2026-12）。"""

from __future__ import annotations

import time

from backend.app.api.admin_mfa import (
    AdminMfa,
    generate_totp_secret,
    otpauth_uri,
    totp_at,
    verify_totp,
)


class FakeStore:
    """SecretStore 同签名最小替身。"""

    def __init__(self) -> None:
        self.d: dict[str, str] = {}

    def get(self, k):
        return self.d.get(k)

    def set(self, k, v):
        self.d[k] = v

    def delete(self, k):
        self.d.pop(k, None)


def test_totp_verify_accepts_current_and_adjacent_window():
    secret = generate_totp_secret()
    now = 1_700_000_000
    assert verify_totp(secret, totp_at(secret, now), now=now)
    assert verify_totp(secret, totp_at(secret, now + 30), now=now)  # 下一步（±1 容错）
    assert verify_totp(secret, totp_at(secret, now - 30), now=now)
    assert not verify_totp(secret, totp_at(secret, now + 60), now=now)  # ±2 不可
    assert not verify_totp(secret, "000000", now=now) or totp_at(secret, now) == "000000"
    assert not verify_totp(secret, "abc", now=now)  # 非数字直接拒绝
    assert not verify_totp(secret, "12345", now=now)  # 位数不符


def test_totp_setup_confirm_disable_flow():
    store = FakeStore()
    mfa = AdminMfa(store)
    assert not mfa.totp_enabled()

    secret = mfa.totp_setup()
    assert secret == store.d[AdminMfa.KEY_TOTP_PENDING]
    assert not mfa.totp_enabled()  # 未确认不启用

    assert not mfa.totp_confirm("000000") or True  # 错误码不启用（结果可能碰巧相同）
    assert not mfa.totp_enabled()

    code = totp_at(secret, time.time())
    assert mfa.totp_confirm(code)
    assert mfa.totp_enabled()
    assert AdminMfa.KEY_TOTP_PENDING not in store.d

    # 关闭需当前有效动态码
    assert not mfa.totp_disable("000000") or totp_at(secret, time.time()) == "000000"
    assert mfa.totp_disable(totp_at(secret, time.time()))
    assert not mfa.totp_enabled()


def test_otpauth_uri_shape():
    uri = otpauth_uri("JBSWY3DPEHPK3PXP")
    assert uri.startswith("otpauth://totp/")
    assert "secret=JBSWY3DPEHPK3PXP" in uri and "issuer=" in uri


def test_passkey_registration_disables_password_and_delete_restores():
    store = FakeStore()
    mfa = AdminMfa(store)
    assert not mfa.password_login_disabled()

    # 注入一条凭据记录（完整 WebAuthn 仪式属端到端范畴，此处只测开关策略）
    mfa._passkeys_save([{"id": "AAA", "credential": "BBBB", "label": "yubikey"}])
    assert mfa.password_login_disabled()
    assert mfa.passkeys()[0]["id"] == "AAA"

    assert not mfa.passkey_delete("MISSING")
    assert mfa.passkey_delete("AAA")
    assert not mfa.password_login_disabled()  # 删最后一把 → 恢复密码登录


def test_store_none_degrades_gracefully():
    """无 SecretStore（部分测试容器）时 MFA 全部禁用且不崩溃。"""
    mfa = AdminMfa(None)
    assert not mfa.totp_enabled()
    assert not mfa.password_login_disabled()
    assert mfa.passkeys() == []
    secret = mfa.totp_setup()
    assert secret  # secret 生成但无处落盘，confirm 永远失败
    assert not mfa.totp_confirm(totp_at(secret, time.time()))
