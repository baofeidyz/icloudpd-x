"""日志/报告统一脱敏层（spec §14，T19）。

脱敏对象：密码、2FA 验证码、cookie、临时签名 URL（含 token/签名参数）。
规则：URL 保留 scheme/host，查询串整体脱敏（下载 URL 即用即取，不留痕迹）。
"""

from __future__ import annotations

import logging
import re
from typing import Any

# 已知敏感键名（JSON/日志字典场景）
SENSITIVE_KEYS = re.compile(
    r"(password|passwd|secret|token|cookie|code|verification|credentials|websession)",
    re.IGNORECASE,
)

# 签名 URL：query 中出现 token/signature/sign/oss 之类的参数
_URL_QUERY = re.compile(r"(https?://[^?\s'\"<]+)\?[^?\s'\"<]*")

# 6-8 位纯数字验证码（独立词，前后非数字）—— 只在明确标注的验证码上下文使用，
# 全局正则误伤率过高，这里保守处理：仅当同行出现 verify/mfa/code 关键词时脱敏。
# 前置排除 `-`：Apple serviceErrors 的错误码（如 "code": "-20283"）带负号，
# 不是验证码，脱掉反而让登录失败信息不可读（2026-12 用户反馈）。
_CODE_CONTEXT = re.compile(
    r"(?i)(mfa|2fa|verif|code)[^\d]{0,20}(?<![\d-])(\d{6,8})(?!\d)"
)


def redact_url(url: str) -> str:
    """URL 脱敏：保留 scheme+host，丢弃全部 query（临时签名 URL 即用即取原则）。"""
    if not url:
        return url
    return _URL_QUERY.sub(lambda m: m.group(1) + "?[REDACTED]", url)


def redact_text(text: str) -> str:
    if not text:
        return text
    result = _URL_QUERY.sub(lambda m: m.group(1) + "?[REDACTED]", text)
    result = _CODE_CONTEXT.sub(lambda m: f"{m.group(1)} [REDACTED]", result)
    return result


def redact_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    """结构化日志字段脱敏：命中敏感键名的值整体替换。"""
    out: dict[str, Any] = {}
    for key, value in mapping.items():
        if SENSITIVE_KEYS.search(key or ""):
            out[key] = "[REDACTED]"
        elif isinstance(value, str):
            out[key] = redact_text(value)
        elif isinstance(value, dict):
            out[key] = redact_mapping(value)
        else:
            out[key] = value
    return out


class RedactingFilter(logging.Filter):
    """logging 过滤器：对 record.msg 与 args 做脱敏后再放行。"""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            if isinstance(record.msg, str) and record.args:
                record.msg = redact_text(record.msg % record.args)
                record.args = None
            elif isinstance(record.msg, str):
                record.msg = redact_text(record.msg)
        except Exception:  # noqa: BLE001 —— 脱敏绝不影响主流程
            pass
        return True


def configure_root_logging(level: int = logging.INFO) -> None:
    """统一入口：所有 handler 挂脱敏过滤器（部署入口与测试共用）。"""
    root = logging.getLogger()
    root.setLevel(level)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s %(message)s")
        )
        root.addHandler(handler)
    redacting = RedactingFilter()
    for h in root.handlers:
        h.addFilter(redacting)
    # pyicloud_ipd / icloudpd 的 logger 也统一走根 handler
    for name in ("pyicloud_ipd", "icloudpd"):
        logging.getLogger(name).addHandler(logging.NullHandler())


def mask_username(username: str) -> str:
    """Apple ID 脱敏展示名：j***@icloud.com（与 api/common._mask_username 同一语义）。"""
    if "@" in username:
        local, _, domain = username.partition("@")
        head = local[:1] if local else "*"
        return f"{head}***@{domain}"
    return f"{username[:1]}***" if username else "account"
