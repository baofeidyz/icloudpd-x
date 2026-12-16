"""登录异常解析：把 pyicloud_ipd 的嵌套异常转为 (错误码, 详情)。

样例来自真实报错（2026-12 用户截图）：
- 401：('Invalid email/password combination.', PyiCloudAPIResponseException('{"serviceErrors": [{"code": "-20283", ...}] (401)'))
- 400：('Failed to initiate srp authentication.', PyiCloudAPIResponseException('{"iteration": 0, "serviceErrors": [{"code": "-900007", ...}] (400)'))
"""

from __future__ import annotations

import sys
from pathlib import Path

from backend.app.adapters.icloud.login_errors import (
    INVALID_CREDENTIALS,
    SERVICE_UNAVAILABLE,
    SRP_INIT_REFUSED,
    UPSTREAM_ERROR,
    describe_login_exception,
    parse_service_errors,
)


def _vendor_exceptions():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend" / "vendor"))
    from pyicloud_ipd.exceptions import (
        PyiCloudAPIResponseException,
        PyiCloudFailedLoginException,
    )

    return PyiCloudAPIResponseException, PyiCloudFailedLoginException


def test_parse_service_errors_from_json_body():
    body = '{"serviceErrors": [ {\n "code": "-20283",\n "message": "Check the account information",\n "suppressDismissal": false }\n ]\n}'
    errors = parse_service_errors(body)
    assert errors[0]["code"] == "-20283"
    assert errors[0]["message"] == "Check the account information"


def test_parse_service_errors_non_json_returns_empty():
    assert parse_service_errors("not json at all") == []
    assert parse_service_errors("") == []


def test_invalid_credentials_401():
    ResponseExc, FailedLoginExc = _vendor_exceptions()
    inner = ResponseExc(
        '{"serviceErrors": [ {\n "code": "-20283",\n "message": "Check the account information you '
        'entered and try again.",\n "suppressDismissal": false }\n ]\n}',
        "401",
    )
    exc = FailedLoginExc("Invalid email/password combination.", inner)
    code, detail = describe_login_exception(exc)
    assert code == INVALID_CREDENTIALS
    assert "Check the account information" in detail


def test_srp_init_refused_400_keeps_apple_code():
    ResponseExc, FailedLoginExc = _vendor_exceptions()
    inner = ResponseExc(
        '{"iteration": 0,\n "serviceErrors": [ {\n "code": "-900007",\n "suppressDismissal": false }\n]\n}',
        "400",
    )
    exc = FailedLoginExc("Failed to initiate srp authentication.", inner)
    code, detail = describe_login_exception(exc)
    assert code == SRP_INIT_REFUSED
    assert "400" in detail
    assert "-900007" in detail  # Apple 错误码保留（非验证码，不脱敏）


def test_service_unavailable_503():
    ResponseExc, _ = _vendor_exceptions()
    exc = ResponseExc("Service Unavailable", "503")
    code, _detail = describe_login_exception(exc)
    assert code == SERVICE_UNAVAILABLE


def test_unknown_exception_falls_back_to_upstream_error():
    code, detail = describe_login_exception(RuntimeError("boom"))
    assert code == UPSTREAM_ERROR
    assert "boom" in detail


def _vendor_exceptions_full():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend" / "vendor"))
    from pyicloud_ipd.exceptions import (
        PyiCloud2SARequiredException,
        PyiCloudAPIResponseException,
        PyiCloudFailedLoginException,
        PyiCloudServiceNotActivatedException,
    )

    return (
        PyiCloudAPIResponseException,
        PyiCloudFailedLoginException,
        PyiCloud2SARequiredException,
        PyiCloudServiceNotActivatedException,
    )


def test_classify_session_expired_codes():
    """421/450/AUTHENTICATION_FAILED/ACCESS_DENIED → 会话失效（应引导重新认证）。"""
    ResponseExc, _FailedLogin, _2SA, _SNA = _vendor_exceptions_full()
    from backend.app.adapters.icloud.login_errors import (
        KIND_AUTH_REQUIRED,
        classify_upstream_exception,
    )

    for code in ("421", "450", "ACCESS_DENIED"):
        assert classify_upstream_exception(ResponseExc("Authentication required for Account.", code)) == KIND_AUTH_REQUIRED
    # vendor 把 AUTHENTICATION_FAILED 转抛为 ServiceNotActivatedException(reason, code)
    assert classify_upstream_exception(
        _SNA("setup incomplete", "AUTHENTICATION_FAILED")
    ) == KIND_AUTH_REQUIRED
    # 普通错误不误报
    assert classify_upstream_exception(ResponseExc("boom", "500")) is None
    assert classify_upstream_exception(RuntimeError("boom")) is None


def test_classify_2sa_required_by_type_not_text():
    """2SA 形态按异常类型识别，不依赖消息文案。"""
    _Resp, _Failed, TwoSA, _SNA = _vendor_exceptions_full()
    from backend.app.adapters.icloud.login_errors import (
        KIND_AUTH_REQUIRED,
        classify_upstream_exception,
    )

    assert classify_upstream_exception(TwoSA("user@icloud.com")) == KIND_AUTH_REQUIRED


def test_describe_2sa_and_service_not_activated():
    """新增形态映射：TWO_STEP_REQUIRED / SERVICE_NOT_ACTIVATED。"""
    _Resp, _Failed, TwoSA, SNA = _vendor_exceptions_full()
    from backend.app.adapters.icloud.login_errors import (
        SERVICE_NOT_ACTIVATED,
        TWO_STEP_REQUIRED,
        describe_login_exception,
    )

    code, _detail = describe_login_exception(TwoSA("user@icloud.com"))
    assert code == TWO_STEP_REQUIRED
    code, _detail = describe_login_exception(SNA("Webservice not available", "UNKNOWN"))
    assert code == SERVICE_NOT_ACTIVATED


def test_srp_refused_matched_by_exception_type():
    """SRP_INIT_REFUSED 优先按 PyiCloudFailedLoginException 类型匹配；文案仅兜底。"""
    ResponseExc, FailedLoginExc, _2SA, _SNA = _vendor_exceptions_full()
    inner = ResponseExc("{}", "400")
    # 文案与 vendor 不同（上游版本漂移场景），类型仍可识别
    exc = FailedLoginExc("srp handshake refused by apple", inner)
    code, detail = describe_login_exception(exc)
    assert code == SRP_INIT_REFUSED
    assert "400" in detail
