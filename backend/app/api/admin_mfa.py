"""管理员 MFA：TOTP 2FA + WebAuthn 通行密钥（2026-12）。

设计决定（用户确认 2026-12-16）：
- TOTP 可选启用：启用后密码登录需附 6 位动态码（RFC 6238，标准库实现，零新依赖）
- 通行密钥（passkey）可选注册；注册 ≥1 把后密码登录禁用（免密码直接过）；
  删除最后一把后自动恢复密码登录（否则删完即永远进不去）
- 不提供任何「忘记密码 / 重置」路径：全部因素丢失 = 停服清空 config_dir 重建
  （备份进度数据在 database/，不受影响）

WebAuthn 依赖已存在的 fido2==2.2.1（pyicloud 传递依赖）。
挑战状态仅存内存（单管理员，重启后重新发起即可）；凭据公钥经 SecretStore
AES-256-GCM 加密落盘，与 Apple ID 密码同一套存储。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets as _secrets
import struct
import time
from typing import Any

from fido2.server import Fido2Server
from fido2.webauthn import (
    AttestedCredentialData,
    AuthenticationResponse,
    PublicKeyCredentialRpEntity,
    PublicKeyCredentialUserEntity,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

logger = logging.getLogger(__name__)

# ---------- TOTP（RFC 6238，SHA1 / 6 位 / 30s，兼容主流验证器 App） ----------


def b32_encode(data: bytes) -> str:
    return base64.b32encode(data).decode("ascii").rstrip("=")


def b32_decode(s: str) -> bytes:
    pad = "=" * ((8 - len(s) % 8) % 8)
    return base64.b32decode(s + pad, casefold=True)


def generate_totp_secret() -> str:
    return b32_encode(_secrets.token_bytes(20))


def totp_at(secret: str, timestamp: float) -> str:
    counter = int(timestamp // 30)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(b32_decode(secret), msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{code % 1_000_000:06d}"


def verify_totp(secret: str, code: str, window: int = 1, now: float | None = None) -> bool:
    """±window 步容错（默认 ±30s）；常数时间比较。"""
    if not code or not code.isdigit() or len(code) != 6:
        return False
    ts = time.time() if now is None else now
    return any(hmac.compare_digest(totp_at(secret, ts + step * 30), code) for step in range(-window, window + 1))


def otpauth_uri(secret: str, issuer: str = "icloudpd-x") -> str:
    from urllib.parse import quote

    return f"otpauth://totp/{quote(issuer)}?secret={secret}&issuer={quote(issuer)}&digits=6&period=30"


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + pad)


# ---------- WebAuthn options 的浏览器规范 JSON 序列化 ----------
# fido2 返回 dataclass 且含 bytes；WebAuthn JSON 表示要求 bytes 字段用 base64url，
# 浏览器端再转 ArrayBuffer。


def creation_options_json(o: Any) -> dict:
    pk = o.public_key
    sel = pk.authenticator_selection
    return {
        "challenge": b64url_encode(pk.challenge),
        "rp": {"id": pk.rp.id, "name": pk.rp.name},
        "user": {
            "id": b64url_encode(pk.user.id),
            "name": pk.user.name,
            "displayName": pk.user.display_name,
        },
        "pubKeyCredParams": [{"type": "public-key", "alg": p.alg} for p in pk.pub_key_cred_params],
        "timeout": pk.timeout or 60000,
        "excludeCredentials": [_descriptor_json(c) for c in (pk.exclude_credentials or [])],
        "authenticatorSelection": {
            "residentKey": getattr(sel, "resident_key", None) or "required",
            "userVerification": getattr(sel, "user_verification", None) or "preferred",
        } if sel else {"residentKey": "required", "userVerification": "preferred"},
        "attestation": pk.attestation or "none",
    }


def request_options_json(o: Any) -> dict:
    pk = o.public_key
    return {
        "challenge": b64url_encode(pk.challenge),
        "rpId": pk.rp_id,
        "timeout": pk.timeout or 60000,
        "allowCredentials": [_descriptor_json(c) for c in (pk.allow_credentials or [])],
        "userVerification": getattr(pk, "user_verification", None) or "preferred",
    }


def _descriptor_json(c: Any) -> dict:
    d: dict = {"type": "public-key", "id": b64url_encode(c.id)}
    if getattr(c, "transports", None):
        d["transports"] = list(c.transports)
    return d


# ---------- 管理员 MFA 状态 ----------

# 单管理员固定用户标识（WebAuthn user handle；发现型凭据按此回传）
USER_HANDLE = b"icloudpd-x-admin"


class AdminMfa:
    """TOTP 与通行密钥状态管理。机密经 SecretStore 加密落盘；store=None 时仅内存（测试）。"""

    KEY_TOTP = "admin_totp_secret"  # 已启用的 TOTP secret（base32）
    KEY_TOTP_PENDING = "admin_totp_pending"  # setup 生成、待确认的 secret
    KEY_PASSKEYS = "admin_passkeys"  # JSON：[{id, credential, label, created_at, sign_count}]

    # 挑战状态内存 TTL（秒）：begin 之后超时未完成的仪式作废
    CHALLENGE_TTL = 300

    def __init__(self, store: Any = None) -> None:
        self._store = store
        # 挑战状态：{key: (state, expires_at)}；单管理员并发场景简单覆盖即可
        self._reg_states: dict[str, tuple[Any, float]] = {}
        self._auth_states: dict[str, tuple[Any, float]] = {}

    # ---------- TOTP ----------

    def totp_enabled(self) -> bool:
        return bool(self._store and self._store.get(self.KEY_TOTP))

    def totp_setup(self) -> str:
        """生成待确认 secret（不启用）；确认后进入 enabled。重复 setup 覆盖 pending。"""
        secret = generate_totp_secret()
        if self._store is not None:
            self._store.set(self.KEY_TOTP_PENDING, secret)
        return secret

    def totp_confirm(self, code: str) -> bool:
        """验证一次有效动态码后正式启用；pending 不存在返回 False。"""
        pending = self._store.get(self.KEY_TOTP_PENDING) if self._store else None
        if not pending or not verify_totp(pending, code):
            return False
        self._store.set(self.KEY_TOTP, pending)
        self._store.delete(self.KEY_TOTP_PENDING)
        return True

    def totp_disable(self, code: str) -> bool:
        """关闭 TOTP 需提供当前有效动态码（防会话被劫持后直接拆掉 2FA）。"""
        secret = self._store.get(self.KEY_TOTP) if self._store else None
        if not secret or not verify_totp(secret, code):
            return False
        self._store.delete(self.KEY_TOTP)
        return True

    def verify_code(self, secret: str | None, code: str) -> bool:
        return bool(secret) and verify_totp(secret, code)

    # ---------- 通行密钥 ----------

    def _passkeys_raw(self) -> list[dict]:
        if not self._store:
            return []
        raw = self._store.get(self.KEY_PASSKEYS)
        return json.loads(raw) if raw else []

    def _passkeys_save(self, items: list[dict]) -> None:
        if self._store is not None:
            self._store.set(self.KEY_PASSKEYS, json.dumps(items))

    def passkeys(self) -> list[dict]:
        return [
            {"id": p["id"], "label": p.get("label", ""), "created_at": p.get("created_at")}
            for p in self._passkeys_raw()
        ]

    def password_login_disabled(self) -> bool:
        """注册 ≥1 把通行密钥即禁用密码登录（更强 phishing 抵抗）。"""
        return len(self._passkeys_raw()) > 0

    def _server(self, rp_id: str, origin: str) -> Fido2Server:
        return Fido2Server(
            PublicKeyCredentialRpEntity(id=rp_id, name="icloudpd-x"),
            verify_origin=lambda o: o.rstrip("/") == origin,
        )

    @staticmethod
    def _cred_descriptors(items: list[dict]) -> list[AttestedCredentialData]:
        out = []
        for p in items:
            try:
                out.append(AttestedCredentialData(b64url_decode(p["credential"])))
            except Exception:  # noqa: BLE001 —— 单条损坏不拖垮整体
                logger.warning("passkey entry %s unreadable, skipping", p.get("id"))
        return out

    def passkey_register_begin(self, rp_id: str, origin: str) -> tuple[dict, str]:
        """返回 (creation_options_json, state_key)。"""
        server = self._server(rp_id, origin)
        existing = self._cred_descriptors(self._passkeys_raw())
        options, state = server.register_begin(
            PublicKeyCredentialUserEntity(id=USER_HANDLE, name="admin", display_name="管理员"),
            credentials=existing,
            resident_key_requirement=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        )
        key = _secrets.token_urlsafe(16)
        self._reg_states[key] = (state, time.time() + self.CHALLENGE_TTL)
        self._gc_states()
        return options, key

    def passkey_register_complete(self, state_key: str, response: dict, rp_id: str, origin: str) -> None:
        entry = self._reg_states.pop(state_key, None)
        if entry is None or entry[1] < time.time():
            raise ValueError("registration challenge expired or unknown")
        server = self._server(rp_id, origin)
        auth_data = server.register_complete(entry[0], response)
        cred_bytes = bytes(auth_data.credential_data)
        items = self._passkeys_raw()
        items.append(
            {
                "id": b64url_encode(auth_data.credential_data.credential_id),
                "credential": b64url_encode(cred_bytes),
                "sign_count": 0,
                # 自动命名（纯备注，重命名接口可改）：通行密钥-XXXX 随机后缀
                "label": f"passkey-{_secrets.token_hex(2).upper()}",
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
        self._passkeys_save(items)

    def passkey_rename(self, cred_id: str, label: str) -> bool:
        """重命名通行密钥备注（纯展示，不影响凭据有效性）。"""
        items = self._passkeys_raw()
        for p in items:
            if p["id"] == cred_id:
                p["label"] = label.strip() or p["label"]
                self._passkeys_save(items)
                return True
        return False

    def passkey_auth_begin(self, rp_id: str, origin: str) -> tuple[dict, str]:
        """登录仪式：无凭据时抛 ValueError（前端隐藏 passkey 入口，不应走到）。"""
        items = self._passkeys_raw()
        creds = self._cred_descriptors(items)
        if not creds:
            raise ValueError("no passkey registered")
        server = self._server(rp_id, origin)
        options, state = server.authenticate_begin(
            credentials=creds, user_verification=UserVerificationRequirement.PREFERRED
        )
        key = _secrets.token_urlsafe(16)
        self._auth_states[key] = (state, time.time() + self.CHALLENGE_TTL)
        self._gc_states()
        return options, key

    def passkey_auth_complete(self, state_key: str, response: dict, rp_id: str, origin: str) -> bool:
        """验证断言；成功更新签名计数并返回 True。失败由 fido2 抛异常。"""
        entry = self._auth_states.pop(state_key, None)
        if entry is None or entry[1] < time.time():
            return False
        items = self._passkeys_raw()
        creds = self._cred_descriptors(items)
        server = self._server(rp_id, origin)
        matched = server.authenticate_complete(entry[0], creds, response)
        # 更新签名计数（克隆检测的最低保障）：计数在本次断言的 authenticatorData 里，
        # authenticate_complete 只返回凭据记录（AttestedCredentialData，fido2 2.x 不带计数）
        sign_count = AuthenticationResponse.from_dict(response).response.authenticator_data.counter
        cid = b64url_encode(matched.credential_id)
        for p in items:
            if p["id"] == cid:
                p["sign_count"] = sign_count
        self._passkeys_save(items)
        return True

    def passkey_delete(self, cred_id: str) -> bool:
        """删除指定通行密钥；删最后一把自动恢复密码登录（返回是否命中）。"""
        items = self._passkeys_raw()
        remaining = [p for p in items if p["id"] != cred_id]
        if len(remaining) == len(items):
            return False
        self._passkeys_save(remaining)
        return True

    def _gc_states(self) -> None:
        now = time.time()
        for cache in (self._reg_states, self._auth_states):
            for k in [k for k, (_, exp) in cache.items() if exp < now]:
                cache.pop(k, None)


def webauthn_context_from_request(request: Any) -> tuple[str, str]:
    """从请求推导 (rp_id, origin)。

    rp_id = Host 去端口；origin = X-Forwarded-Proto（反代/Tailscale serve 场景）
    或请求 scheme。WebAuthn 要求安全上下文：浏览器仅在 HTTPS 或 localhost
    提供 navigator.credentials，纯 HTTP + IP 访问时前端隐藏该入口。
    """
    host = (request.headers.get("host") or "").split(":")[0]
    if not host:
        raise ValueError("missing Host header")
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    return host, f"{proto}://{request.headers.get('host')}"
