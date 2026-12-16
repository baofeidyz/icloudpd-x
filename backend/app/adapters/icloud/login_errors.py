"""登录异常 → 可读错误解析。

上游 pyicloud_ipd 的登录失败异常是嵌套结构：
PyiCloudFailedLoginException("Failed to initiate srp authentication.",
    PyiCloudAPIResponseException(reason=<JSON 响应体>, code=<HTTP 状态码>))
直接 str() 给前端是一坨原始 repr（serviceErrors JSON + 异常类名），不可读。

这里解析为 (稳定错误码, 简短详情)：错误码供前端 i18n 映射成本地语言文案，
详情保留 Apple 返回的关键信息（HTTP 状态、Apple serviceErrors code/message）。
"""

from __future__ import annotations

import json
from typing import Any

# 上游 signin/init 阶段失败（SRP 握手第一步被 Apple 拒绝，vendor base.py:459）。
# 优先按异常类型匹配（PyiCloudFailedLoginException），文案仅作兜底。
_STAGE_INIT_MSG = "Failed to initiate srp authentication."

# Apple serviceErrors 已知错误码（Apple ID 认证端点）
APPLE_CODE_INVALID_CREDENTIALS = "-20283"

# 会话失效类响应码（vendored session.py:_raise_error 的形态）：
# - "421"/"450"：HTTP 层会话被拒（Authentication required for Account.）
# - "AUTHENTICATION_FAILED"：vendor 转抛 PyiCloudServiceNotActivatedException(reason, code)
# - "ACCESS_DENIED"：PCS 未确认/节流等待
# - 2SA required：独立异常类型（PyiCloud2SARequiredException / PyiCloud2SARequiredError）
SESSION_EXPIRED_CODES = frozenset({"421", "450", "AUTHENTICATION_FAILED", "ACCESS_DENIED"})

# 按异常类型名匹配（鸭子类型，不 import vendor；文案不可靠，类型可靠）
_FAILED_LOGIN_TYPE = "PyiCloudFailedLoginException"
_2SA_TYPE_NAMES = frozenset({"PyiCloud2SARequiredException", "PyiCloud2SARequiredError"})
_SERVICE_NOT_ACTIVATED_TYPE_NAMES = frozenset(
    {"PyiCloudServiceNotActivatedException", "PyiCloudServiceNotActivatedErrror"}
)

# 解析结果错误码（稳定枚举，前端按 auth.err.<CODE> 映射文案）
INVALID_CREDENTIALS = "INVALID_CREDENTIALS"  # Apple ID 或密码错误
SRP_INIT_REFUSED = "SRP_INIT_REFUSED"  # SRP 握手初始化被拒（密码错误/ADP/区域不符等）
SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"  # Apple 服务端不可用（503）
TWO_STEP_REQUIRED = "TWO_STEP_REQUIRED"  # 旧版两步验证（2SA/HSA1）required
SERVICE_NOT_ACTIVATED = "SERVICE_NOT_ACTIVATED"  # iCloud 服务未开通/未激活
UPSTREAM_ERROR = "UPSTREAM_ERROR"  # 未识别的失败，详情透传

# classify_upstream_exception 的分类结果
KIND_AUTH_REQUIRED = "AUTH_REQUIRED"  # 会话失效 → 引导重新认证


def _iter_exception_chain(exc: BaseException, max_depth: int = 5):
    """广度优先展开异常链（args 内嵌套的上游异常），有界防循环。"""
    frontier: list[BaseException] = [exc]
    depth = 0
    while frontier and depth < max_depth:
        current = frontier.pop(0)
        yield current
        for arg in current.args:
            if isinstance(arg, BaseException):
                frontier.append(arg)
        depth += 1


def _find_response_exception(exc: BaseException) -> Any:
    """从异常链中找带 .reason/.code 的上游响应异常（鸭子类型，不 import vendor）。"""
    for candidate in _iter_exception_chain(exc):
        if hasattr(candidate, "reason") and hasattr(candidate, "code"):
            return candidate
    return None


def parse_service_errors(reason: str) -> list[dict[str, Any]]:
    """从响应体 JSON 中提取 serviceErrors（body 可能不是 JSON，返回空列表）。"""
    try:
        body = json.loads(reason)
    except (ValueError, TypeError):
        return []
    if not isinstance(body, dict):
        return []
    errors = body.get("serviceErrors") or body.get("service_errors")
    if not isinstance(errors, list):
        return []
    return [e for e in errors if isinstance(e, dict)]


def classify_upstream_exception(exc: BaseException) -> str | None:
    """判定上游异常是否为会话失效类（应引导重新认证）。

    按异常类型与响应码判定（vendored session.py:_raise_error 的形态），不匹配
    异常消息文案。返回 KIND_AUTH_REQUIRED 或 None（非认证问题）。
    """
    for candidate in _iter_exception_chain(exc):
        if type(candidate).__name__ in _2SA_TYPE_NAMES:
            return KIND_AUTH_REQUIRED
        if hasattr(candidate, "reason") and hasattr(candidate, "code"):
            code = str(getattr(candidate, "code", "") or "")
            if code in SESSION_EXPIRED_CODES:
                return KIND_AUTH_REQUIRED
    return None


def describe_login_exception(exc: Exception) -> tuple[str, str]:
    """解析登录异常，返回 (错误码, 详情)。

    按异常类型匹配为主（不硬编码 vendor 文案），文案子串仅作兜底。已知映射：
    - 401 或 Apple code -20283 → INVALID_CREDENTIALS（Apple ID/密码组合错误）
    - PyiCloudFailedLoginException（SRP 握手第一步被拒）→ SRP_INIT_REFUSED
      （常见原因：主密码错误、账户开启高级数据保护（ADP）、账号区域与端点不符）
    - PyiCloud2SARequiredException/Error → TWO_STEP_REQUIRED（旧版两步验证）
    - PyiCloudServiceNotActivatedException/Error → SERVICE_NOT_ACTIVATED
    - 503 → SERVICE_UNAVAILABLE
    - 其余 → UPSTREAM_ERROR，详情保留原始异常文本（经脱敏层后展示）
    """
    text = str(exc)
    inner = _find_response_exception(exc)
    status = str(getattr(inner, "code", "") or "") if inner else ""
    reason = str(getattr(inner, "reason", "") or "") if inner else ""
    errors = parse_service_errors(reason)
    apple_code = str(errors[0].get("code", "") or "") if errors else ""
    apple_msg = str(errors[0].get("message", "") or "") if errors else ""

    # 按异常类型名识别形态（类型可靠，文案会随上游版本漂移）
    type_names = {type(c).__name__ for c in _iter_exception_chain(exc)}
    if type_names & _2SA_TYPE_NAMES:
        return TWO_STEP_REQUIRED, text
    if type_names & _SERVICE_NOT_ACTIVATED_TYPE_NAMES:
        # AUTHENTICATION_FAILED 形态也是此类型（vendor 转抛），码保留在详情里
        return SERVICE_NOT_ACTIVATED, apple_code or reason or text

    if apple_code == APPLE_CODE_INVALID_CREDENTIALS or status == "401":
        return INVALID_CREDENTIALS, apple_msg or text
    if _FAILED_LOGIN_TYPE in type_names or _STAGE_INIT_MSG in text:
        detail = f"HTTP {status or '?'}"
        if apple_code:
            detail += f", apple code {apple_code}"
        return SRP_INIT_REFUSED, detail
    if status == "503":
        return SERVICE_UNAVAILABLE, apple_msg or text
    return UPSTREAM_ERROR, text
