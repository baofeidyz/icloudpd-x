"""MT Photos 适配（预设类型 ``mtphotos``）。

MT Photos OpenAPI（v1.59.x，GalleryController_scanGallery）：
    GET {base}/gallery/scan/{id}[?type=...]      头 x-api-key: sk_live_xxx
    → 200 {"scanResult": "...", "msg": "..."}
该接口「仅限管理员调用」：API Key 须由 MT Photos 的管理员账号创建
（Web 管理后台 → API Key，明文只显示一次）。

本模块只负责「配置期的辅助调用」：列出图库（供下拉选择）、连通性诊断。
真正的扫描请求由 delivery.send 按 mtphotos_endpoint() 展开的端点统一发送——
预设是语法糖，投递路径唯一，调试/日志/掩码行为与 generic 完全一致。
"""

from __future__ import annotations

import logging
from typing import Any

import requests

from backend.app.channel.webhook.models import WebhookConfigError

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_S = 8


def _base(base_url: str) -> str:
    return base_url.strip().rstrip("/")


def list_galleries(base_url: str, api_key: str, *, timeout: float = PROBE_TIMEOUT_S) -> list[dict[str, Any]]:
    """GET /gallery → [{id, name, folders}]。

    失败抛 WebhookConfigError（消息不含 api_key）：
    - 地址不通 / 非 MT Photos 服务 → 502 MTPHOTOS_UNREACHABLE
    - Key 无效或非管理员 → 502 MTPHOTOS_UNAUTHORIZED
    """
    base = _base(base_url)
    try:
        resp = requests.get(
            f"{base}/gallery",
            headers={"x-api-key": api_key},
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.exceptions.Timeout as exc:
        raise WebhookConfigError(502, "MTPHOTOS_UNREACHABLE", "MT Photos request timed out") from exc
    except requests.exceptions.SSLError as exc:
        raise WebhookConfigError(502, "MTPHOTOS_UNREACHABLE", "MT Photos TLS handshake failed") from exc
    except requests.exceptions.ConnectionError as exc:
        raise WebhookConfigError(502, "MTPHOTOS_UNREACHABLE", "cannot connect to MT Photos") from exc
    except requests.exceptions.RequestException as exc:
        raise WebhookConfigError(502, "MTPHOTOS_UNREACHABLE", "MT Photos request failed") from exc
    if resp.status_code in (401, 403):
        raise WebhookConfigError(
            502,
            "MTPHOTOS_UNAUTHORIZED",
            "MT Photos rejected the API key (invalid, expired, or not an admin key)",
        )
    if resp.status_code == 404:
        raise WebhookConfigError(
            502, "MTPHOTOS_UNREACHABLE", "not an MT Photos server (GET /gallery not found)"
        )
    if resp.status_code != 200:
        raise WebhookConfigError(502, "MTPHOTOS_UNREACHABLE", f"MT Photos returned HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise WebhookConfigError(502, "MTPHOTOS_UNREACHABLE", "MT Photos returned non-JSON response") from exc
    if not isinstance(data, list):
        raise WebhookConfigError(502, "MTPHOTOS_UNREACHABLE", "unexpected MT Photos response shape")
    galleries: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        galleries.append(
            {
                "id": str(item["id"]),
                "name": str(item.get("name") or f"图库 {item['id']}"),
                "folders": [
                    str(f.get("path") or f.get("name") or "")
                    for f in (item.get("folders") or [])
                    if isinstance(f, dict)
                ],
            }
        )
    return galleries


def probe(base_url: str, *, timeout: float = PROBE_TIMEOUT_S) -> dict[str, Any]:
    """GET /api-info（无需鉴权）：区分「地址不是 MT Photos」与「Key 有问题」。

    返回 reachable / version / build；任何失败都返回 reachable=False 而不抛错——
    这是诊断信息，不是断言。
    """
    try:
        resp = requests.get(f"{_base(base_url)}/api-info", timeout=timeout, allow_redirects=False)
    except requests.exceptions.RequestException:
        return {"reachable": False}
    if resp.status_code != 200:
        return {"reachable": False, "status": resp.status_code}
    try:
        data = resp.json()
    except ValueError:
        return {"reachable": False, "status": 200}
    if not isinstance(data, dict) or "version" not in data:
        return {"reachable": False, "status": 200}
    return {"reachable": True, "version": str(data.get("version")), "build": str(data.get("build") or "")}


def summarize_scan_response(result: dict[str, Any]) -> dict[str, Any]:
    """把扫描请求的投递结果补充为对用户更有用的摘要（识别 MT Photos 的典型回应）。"""
    if not result.get("success"):
        return result
    body = (result.get("response") or {}).get("body") or ""
    try:
        import json

        data = json.loads(body)
    except ValueError:
        return {**result, "note": "MT Photos 已响应，但返回的不是 JSON"}
    if isinstance(data, dict):
        scan_result = data.get("scanResult")
        msg = data.get("msg")
        parts = [str(x) for x in (scan_result, msg) if x]
        if parts:
            return {**result, "note": " · ".join(parts)}
    return result
