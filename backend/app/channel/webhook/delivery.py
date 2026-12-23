"""Webhook HTTP 投递：渲染 → 发请求 → 结构化结果（供真实投递与「发送测试请求」共用）。

安全约束（与 Telegram 渠道一致）：
- 异常只记 ``type(exc).__name__``：requests 的异常消息含完整 URL，
  而 URL 的 query 里可能有 token。
- 投递结果里的 url / headers 经掩码后才可回传 API 或写日志。
- 不跟随重定向：3xx 视为失败。跟随重定向可能把密钥 header 带到第三方主机。
- 响应体只保留有限长度做摘要，不解析、不外发。
"""

from __future__ import annotations

import logging
import time
from typing import Any

import requests

from backend.app.channel.webhook.models import mask_endpoint
from backend.app.channel.webhook.templating import render_body, render_text, render_url

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 10
MAX_RESPONSE_PREVIEW = 2000
# 2xx = 成功；其余（含 3xx，因不跟随重定向）均为失败，状态码原样回报供用户排查
_SUCCESS_RANGE = range(200, 300)


class DeliveryError(Exception):
    """投递失败（网络层/超时/渲染），message 不含密钥。"""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind  # 稳定原因码：timeout / connection / ssl / redirect_blocked / render / error
        self.detail = detail


def render_request(endpoint: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """端点模板 + 事件上下文 → 待发送请求（明文，仅供 send 使用）。"""
    try:
        return {
            "method": endpoint["method"],
            "url": render_url(endpoint["url"], context),
            "headers": {k: render_text(v, context) for k, v in endpoint.get("headers", {}).items()},
            "body": render_body(endpoint.get("body", ""), context) if endpoint["method"] == "POST" else "",
        }
    except Exception as exc:  # noqa: BLE001 —— 渲染失败归为可回报的错误，不带原始异常文本
        raise DeliveryError("render", f"template render failed ({type(exc).__name__})") from exc


def send(
    endpoint: dict[str, Any],
    context: dict[str, Any],
    *,
    timeout: float | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """渲染并发送一次。返回结构化结果（success / status / 耗时 / 响应摘要）。

    本函数不抛「网络类」异常——失败以 ``success: False`` + ``error`` 返回，
    调用方（投递线程 / 测试端点）按需决定记录还是回报。配置级错误
    （渲染失败）同样转为失败结果。
    """
    started = time.monotonic()
    result: dict[str, Any] = {
        "success": False,
        "status": None,
        "duration_ms": None,
        "response": None,
        "error": None,
    }
    try:
        req = render_request(endpoint, context)
    except DeliveryError as exc:
        result["error"] = {"kind": exc.kind, "detail": exc.detail}
        result["duration_ms"] = _elapsed_ms(started)
        return result

    http = session or requests
    headers = dict(req["headers"])
    # 有请求体但未显式声明类型 → 默认 JSON（body 模板以 JSON 为主）；
    # 用户自己配置的 Content-Type（如 application/x-www-form-urlencoded）优先。
    if req["body"] and not any(k.lower() == "content-type" for k in headers):
        headers["Content-Type"] = "application/json"
    try:
        resp = http.request(
            req["method"],
            req["url"],
            headers=headers,
            data=req["body"].encode("utf-8") if req["body"] else None,
            timeout=timeout or endpoint.get("timeout_seconds") or DEFAULT_TIMEOUT_S,
            allow_redirects=False,
        )
    except requests.exceptions.Timeout as exc:
        result["error"] = {"kind": "timeout", "detail": type(exc).__name__}
    except requests.exceptions.SSLError as exc:
        result["error"] = {"kind": "ssl", "detail": type(exc).__name__}
    except requests.exceptions.ConnectionError as exc:
        result["error"] = {"kind": "connection", "detail": type(exc).__name__}
    except requests.exceptions.RequestException as exc:
        result["error"] = {"kind": "error", "detail": type(exc).__name__}
    except Exception as exc:  # noqa: BLE001 —— 兜底：绝不把未预期异常带入投递线程
        result["error"] = {"kind": "error", "detail": type(exc).__name__}
    else:
        result["status"] = resp.status_code
        result["response"] = _preview(resp)
        if 300 <= resp.status_code < 400:
            result["error"] = {"kind": "redirect_blocked", "detail": "redirects are not followed"}
        elif resp.status_code not in _SUCCESS_RANGE:
            result["error"] = {"kind": "http_status", "detail": f"HTTP {resp.status_code}"}
        else:
            result["success"] = True
    result["duration_ms"] = _elapsed_ms(started)
    return result


def _elapsed_ms(started: float) -> int:
    return int(round((time.monotonic() - started) * 1000))


def _preview(resp: requests.Response) -> dict[str, Any]:
    body = resp.text or ""
    truncated = len(body) > MAX_RESPONSE_PREVIEW
    content_type = resp.headers.get("Content-Type", "")
    return {
        "content_type": content_type.split(";")[0].strip() or None,
        "body": body[:MAX_RESPONSE_PREVIEW],
        "truncated": truncated,
    }


def public_result(result: dict[str, Any], endpoint: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """投递结果 → 可回传 API 的形态：附带「实际发出的请求」的掩码视图。

    用户调试时需要看到发了什么（URL / 头 / 体），但密钥必须掩码。
    请求体由事件数据渲染而来，不含用户配置的密钥，原样回显。
    """
    masked = mask_endpoint(endpoint)
    sent_body = None
    if endpoint.get("method") == "POST":
        try:
            sent_body = render_body(endpoint.get("body", ""), context)
        except Exception:  # noqa: BLE001
            sent_body = None
    return {
        **result,
        "request": {
            "method": endpoint["method"],
            "url": masked["url"],
            "headers": masked["headers"],
            "body": sent_body,
        },
    }


def loggable(result: dict[str, Any]) -> str:
    """一行可安全写日志的摘要（无 URL、无响应体）。"""
    if result.get("success"):
        return f"delivered status={result.get('status')} in {result.get('duration_ms')}ms"
    err = result.get("error") or {}
    return f"failed kind={err.get('kind')} status={result.get('status')} detail={err.get('detail')}"
