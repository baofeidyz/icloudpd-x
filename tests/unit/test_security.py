"""安全原语单元测试（change: security-contract-fixes）：

- LoginRateLimiter 有界内存 + 过期清理 + 阈值不变
- session/CSRF token 常量时间比较
- cookie secure 条件标志
- AdminSessionManager 公开密钥接口（同一 SecretStore 实例语义）
"""

from __future__ import annotations

import time

import pytest

from backend.app.api.security import AdminSessionManager, LoginRateLimiter, request_is_https

# ---------- 登录限速器 ----------

def test_rate_limiter_blocks_after_threshold() -> None:
    limiter = LoginRateLimiter(max_failures=5, window_seconds=900)
    for _ in range(5):
        assert not limiter.is_blocked("1.2.3.4")
        limiter.record_failure("1.2.3.4")
    assert limiter.is_blocked("1.2.3.4")
    assert not limiter.is_blocked("5.6.7.8")  # 其他 key 不受影响


def test_rate_limiter_expires_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    limiter = LoginRateLimiter(max_failures=2, window_seconds=900)
    for _ in range(2):
        limiter.record_failure("1.2.3.4")
    assert limiter.is_blocked("1.2.3.4")
    # 时间前进越过窗口 → 条目过期清理，解除封锁
    monkeypatch.setattr(time, "monotonic", lambda: time.time() + 901)
    assert not limiter.is_blocked("1.2.3.4")


def test_rate_limiter_bounded_keys() -> None:
    """恶意 IP 灌字典不超内存上限：超限驱逐最旧条目。"""
    limiter = LoginRateLimiter(max_failures=5, window_seconds=900, max_keys=50)
    for i in range(500):
        limiter.record_failure(f"10.0.0.{i}")
    assert len(limiter._failures) <= 50
    # 驱逐的是最旧（先记录）的 key
    assert "10.0.0.0" not in limiter._failures
    assert "10.0.0.499" in limiter._failures


# ---------- 常量时间比较 ----------

def _manager_with_session() -> AdminSessionManager:
    m = AdminSessionManager()
    m.issue_session()
    return m


def test_validate_accepts_valid_rejects_tampered() -> None:
    m = _manager_with_session()
    token = m._token
    assert m.validate(token)
    assert not m.validate(None)
    assert not m.validate("")
    assert not m.validate(token[:-1] + ("A" if token[-1] != "A" else "B"))
    assert not m.validate("x" * len(token))


def test_validate_csrf_accepts_valid_rejects_tampered() -> None:
    m = _manager_with_session()
    _token, csrf = m._token, m._csrf_token
    assert m.validate_csrf(csrf)
    assert not m.validate_csrf(None)
    assert not m.validate_csrf(csrf + "x")
    assert not m.validate_csrf("x" * len(csrf))


# ---------- cookie secure 条件标志 ----------

class _FakeRequest:
    def __init__(self, scheme: str, forwarded: str | None) -> None:
        from types import SimpleNamespace

        self.url = SimpleNamespace(scheme=scheme)
        headers = {}
        if forwarded is not None:
            headers["x-forwarded-proto"] = forwarded
        self.headers = headers


def test_https_detection_forwarded_proto_wins() -> None:
    """Tailscale serve 终止 TLS 后反代到本进程：scheme 是 http，靠反代头判定。"""
    assert request_is_https(_FakeRequest("http", "https"))
    assert not request_is_https(_FakeRequest("http", "http"))
    assert request_is_https(_FakeRequest("https", None))
    assert not request_is_https(_FakeRequest("http", None))
    # 链式代理取第一个 hop
    assert request_is_https(_FakeRequest("http", "https, http"))


def test_cookie_secure_flag_roundtrip() -> None:
    from fastapi import Response

    from backend.app.api.security import apply_csrf_cookie, apply_session_cookie

    secure_resp = Response()
    apply_session_cookie(secure_resp, "tok", secure=True)
    apply_csrf_cookie(secure_resp, "csrf", secure=True)
    plain_resp = Response()
    apply_session_cookie(plain_resp, "tok")
    apply_csrf_cookie(plain_resp, "csrf")
    secure_headers = "; ".join(
        v.decode() for k, v in secure_resp.raw_headers if k == b"set-cookie"
    )
    plain_headers = "; ".join(
        v.decode() for k, v in plain_resp.raw_headers if k == b"set-cookie"
    )
    assert "Secure" in secure_headers
    assert "Secure" not in plain_headers  # 纯 http 部署不受影响


# ---------- 公开密钥接口（telegram 同实例语义） ----------

def test_secret_store_public_interface(tmp_path) -> None:
    """get_secret/set_secret 代理与 secret_store 属性指向同一底层 store。"""
    m = AdminSessionManager(config_dir=str(tmp_path))
    m.set_secret("probe", "value")
    assert m.get_secret("probe") == "value"
    assert m.secret_store.get("probe") == "value"


def test_secret_interface_without_config_dir() -> None:
    m = AdminSessionManager()
    assert m.secret_store is None
    assert m.get_secret("any") is None
    with pytest.raises(RuntimeError):
        m.set_secret("any", "v")
