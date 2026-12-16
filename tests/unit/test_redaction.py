"""T19：日志/报告脱敏 —— 无密码、验证码、cookie 或签名 URL 泄露。"""

from __future__ import annotations

import logging

from backend.app.observability.redaction import (
    RedactingFilter,
    redact_mapping,
    redact_text,
)


def test_signed_url_redacted():
    url = "https://cv.icloud.com/download?token=SECRET&sig=XYZ&id=123"
    assert "SECRET" not in redact_text(url)
    assert "https://cv.icloud.com/download?[REDACTED]" in redact_text(url)
    assert "id=123" not in redact_text(url)  # 整个 query 丢弃


def test_plain_url_untouched():
    assert redact_text("see https://example.com/docs") == "see https://example.com/docs"


def test_mfa_code_redacted_in_context():
    text = "MFA code 482913 entered by user"
    assert "482913" not in redact_text(text)


def test_apple_negative_error_code_not_redacted():
    # Apple serviceErrors 错误码带负号（如 -20283/-900007），不是验证码，必须保留
    body = '{"iteration": 0, "serviceErrors": [ { "code": "-900007", "suppressDismissal": false } ]}'
    out = redact_text(body)
    assert "-900007" in out
    assert "[REDACTED]" not in out


def test_sensitive_keys_masked():
    out = redact_mapping(
        {"password": "hunter2", "websession_cookie": "abc", "note": "https://x.com/d?t=1"}
    )
    assert out["password"] == "[REDACTED]"
    assert out["websession_cookie"] == "[REDACTED]"
    assert "t=1" not in out["note"]


def test_logging_filter_direct():
    url = "https://cv.icloud.com/d?token=SUPERSECRET"
    record = logging.LogRecord(
        "t19", logging.ERROR, __file__, 1, "download failed for %s", (url,), None
    )
    assert RedactingFilter().filter(record) is True
    assert "SUPERSECRET" not in record.getMessage()
