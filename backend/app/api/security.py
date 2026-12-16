"""API 基础设施：统一错误结构、请求 ID、管理员会话、CSRF、登录限速（spec §12/§13）。"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import Response
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

SESSION_COOKIE = "icloudx_session"
CSRF_COOKIE = "icloudx_csrf"  # 非 HttpOnly：前端 double-submit 实时读取，内存丢失不再可能


def error_response(status_code: int, code: str, message: str, request_id: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "request_id": request_id}},
    )


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


@dataclass
class LoginRateLimiter:
    """内存登录限速：每 15 分钟窗口最多 5 次失败（spec §13）。

    取舍（change: security-contract-fixes D3）：
    - key 取 client.host；反代部署下所有客户端共享同一 key，攻击者可锁出
      合法用户（可用性自锁风险，非安全绕过）。刻意不信任 X-Forwarded-For：
      该头可伪造，信任即绕过。15 分钟窗口自然解除，单管理员场景可接受。
    - 条目上限 max_keys：恶意 IP 灌字典不再无界增长内存；超限驱逐最旧 key。
    """

    max_failures: int = 5
    window_seconds: int = 900
    max_keys: int = 1024
    _failures: dict[str, list[float]] = field(default_factory=dict)

    def _prune(self, now: float) -> None:
        """清理全过期条目。"""
        expired = [k for k, v in self._failures.items() if all(now - t >= self.window_seconds for t in v)]
        for k in expired:
            del self._failures[k]

    def _enforce_cap(self) -> None:
        """条目数强制 ≤ max_keys：按最后失败时间驱逐最旧 key（写入路径调用）。"""
        while len(self._failures) > self.max_keys:
            oldest = min(self._failures, key=lambda k: max(self._failures[k]))
            del self._failures[oldest]

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        self._prune(now)
        bucket = [t for t in self._failures.get(key, []) if now - t < self.window_seconds]
        bucket.append(now)
        self._failures[key] = bucket
        self._enforce_cap()

    def is_blocked(self, key: str) -> bool:
        now = time.monotonic()
        self._prune(now)
        recent = [t for t in self._failures.get(key, []) if now - t < self.window_seconds]
        return len(recent) >= self.max_failures


class AdminSessionManager:
    """单管理员会话（spec §13）：密码哈希持久化到受限配置目录，cookie HttpOnly+SameSite，CSRF token。

    2026-12：哈希从独立 admin.password 文件迁入 SecretStore（secrets.json，
    AES-256-GCM 加密落盘，与 Apple ID 密码同一套加密存储）；旧文件读到时
    自动迁移并删除。哈希本身是 PBKDF2 单向摘要，加密层是纵深防御 + 统一管理。
    """

    _SECRET_KEY = "admin_password_hash"

    def __init__(self, config_dir: str | None = None) -> None:
        self._password_hash: str | None = None
        self._token: str | None = None
        self._csrf_token: str | None = None
        self.rate_limiter = LoginRateLimiter()
        self._secrets = None
        self._legacy_hash_file: Path | None = (
            Path(config_dir) / "admin.password" if config_dir else None
        )
        if config_dir:
            from backend.app.secrets.store import SecretStore

            self._secrets = SecretStore(config_dir)
            self._password_hash = self._secrets.get(self._SECRET_KEY)
            if self._password_hash is None and self._legacy_hash_file is not None:
                # 旧文件迁移：读到哈希入库，旧文件删除
                self._password_hash = self._secrets.import_legacy(
                    self._SECRET_KEY, self._legacy_hash_file
                )

    def set_password(self, password: str) -> None:
        salt = secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000)
        self._password_hash = f"{salt}${digest.hex()}"
        # 持久化（加密库内，仅哈希不存明文）——重启后仍可登录
        if self._secrets is not None:
            self._secrets.set(self._SECRET_KEY, self._password_hash)
            if self._legacy_hash_file is not None:
                try:
                    self._legacy_hash_file.unlink(missing_ok=True)
                except OSError:
                    pass
        self._invalidate_sessions()

    def change_password(self, old_password: str, new_password: str) -> bool:
        """管理员修改密码：验证旧密码 → 设置新密码 → 作废全部会话。

        旧密码错误返回 False（不消耗登录限速之外的额外惩罚，调用方可自行
        记录限速）；未设置过密码（setup 未完成）返回 False。
        """
        if self._password_hash is None or not self._verify(old_password):
            return False
        self.set_password(new_password)
        return True

    def has_password(self) -> bool:
        return self._password_hash is not None

    def login(self, password: str, client_key: str) -> tuple[str, str] | None:
        """返回 (session_token, csrf_token)；失败返回 None（限速时抛 ApiError）。"""
        if self.rate_limiter.is_blocked(client_key):
            raise ApiError(429, "RATE_LIMITED", "too many failed logins; try later")
        ok = self._password_hash is not None and self._verify(password)
        if not ok:
            self.rate_limiter.record_failure(client_key)
            return None
        self.rate_limiter._failures.get(client_key, []).clear()
        return self.issue_session()

    def issue_session(self) -> tuple[str, str]:
        """直接签发会话（已通过其他因素验证的路径，如通行密钥断言）。"""
        self._token = secrets.token_urlsafe(32)
        self._csrf_token = secrets.token_urlsafe(32)
        return self._token, self._csrf_token

    def _verify(self, password: str) -> bool:
        salt, digest_hex = self._password_hash.split("$", 1)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000)
        return hmac.compare_digest(digest.hex(), digest_hex)

    def validate(self, token: str | None) -> bool:
        # 常量时间比较：不泄露前缀匹配长度（security-contract-fixes D4）
        return bool(token) and hmac.compare_digest(token, self._token or "")

    def validate_csrf(self, csrf_header: str | None) -> bool:
        return bool(csrf_header) and hmac.compare_digest(csrf_header, self._csrf_token or "")

    def current_csrf_token(self) -> str | None:
        """供已鉴权会话在页面刷新后重新获取 CSRF token（cookie 在，内存 token 丢）。"""
        return self._csrf_token

    # ---------- 公开密钥接口（security-contract-fixes D5）----------
    # 调用方（AdminMfa 装配 / TelegramControl store / TOTP 校验）一律走这里，
    # 不再直取 sessions._secrets 私有属性。secret_store 返回同一实例——
    # telegram-webui-channel 语义：控制面与 sessions 共享一个 SecretStore
    # （多实例各持内存快照会互相覆盖整份 secrets.json），装配时同 id() 断言。

    @property
    def secret_store(self):
        """与实例绑定的 SecretStore（无 config_dir 时为 None）。"""
        return self._secrets

    def get_secret(self, name: str) -> str | None:
        return None if self._secrets is None else self._secrets.get(name)

    def set_secret(self, name: str, value: str) -> None:
        if self._secrets is None:
            raise RuntimeError("no secret store configured (CONFIG_DIR unset)")
        self._secrets.set(name, value)

    def logout(self) -> None:
        self._invalidate_sessions()

    def _invalidate_sessions(self) -> None:
        self._token = None
        self._csrf_token = None


def apply_session_cookie(response: Response, token: str, secure: bool = False) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="strict",
        secure=secure,  # HTTPS（含反代 X-Forwarded-Proto）时开启；http localhost 不设否则浏览器丢弃
        max_age=7 * 24 * 3600,
        path="/",
    )


def apply_csrf_cookie(response: Response, csrf: str, secure: bool = False) -> None:
    """CSRF token 经非 HttpOnly cookie 下发：JS 每次请求实时读取（double-submit），
    刷新/多标签页/bfcache 等任何内存丢失场景天然自愈。"""
    response.set_cookie(
        CSRF_COOKIE,
        csrf,
        httponly=False,
        samesite="strict",
        secure=secure,
        max_age=7 * 24 * 3600,
        path="/",
    )


def request_is_https(request) -> bool:  # noqa: ANN001 —— Request，避免循环导入签名负担
    """TLS 判定：反代头优先（Tailscale serve 终止 TLS 后反代到本进程，scheme 是 http）。"""
    proto = request.headers.get("x-forwarded-proto", "")
    if proto:
        return proto.split(",")[0].strip().lower() == "https"
    return request.url.scheme == "https"


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
