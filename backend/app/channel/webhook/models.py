"""Webhook 端点配置：持久化形态、校验与掩码。

持久化：全部端点序列化为一个 JSON 字符串，存入加密 SecretStore
（key = ``STORE_KEY``），与 Telegram token 同等保护。原因：端点里含
密钥（自定义 header 的 Authorization / x-api-key、URL 中的 token、
body 里的 key），不能进明文的 settings 表。

两种端点类型：
- ``generic``：用户自定义 GET/POST + URL + headers + body 模板
- ``mtphotos``：MT Photos 图库扫描预设，只收 base_url / api_key / gallery_id，
  由 mtphotos_endpoint() 展开为等价的 generic 请求（预设即语法糖，投递路径唯一）

掩码契约（与 Telegram token 一致）：密钥字段的值绝不以明文回传 API。
``_SECRET_MARK`` 标记「值整体是密钥」的字段，``mask_endpoint`` 逐字段处理；
未标记 secret 的 header 原样回传（如 Content-Type）。
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit

from backend.app.channel.webhook.templating import TemplateValueError, validate_templates

STORE_KEY = "webhook.endpoints"
MAX_ENDPOINTS = 20
MAX_URL_LEN = 2048
MAX_BODY_LEN = 16 * 1024
MAX_HEADERS = 20
_TIMEOUT_RANGE = (1, 60)

# 通知阶段 → 该阶段可用的事件变量（文档与 WebUI 变量提示的数据源）
STAGES: dict[str, dict[str, Any]] = {
    "backup_completed": {
        "label": "备份完成",
        "event_type": "sync",
        "variables": {
            "event": "完整事件载荷（对象）",
            "state": "状态（completed）",
            "verified": "本轮成功下载的文件数",
            "failed": "本轮最终失败的文件数",
            "has_failures": "是否存在失败（true/false）",
            "auth_required": "因需要重新认证而暂停的文件数",
            "time": "事件时间（ISO 8601）",
        },
    },
}

# 仅允许 http/https：服务端会向该 URL 发起请求，file:// gopher:// 等 scheme
# 可被用来读取本机文件或探测内网其他协议
_ALLOWED_SCHEMES = ("http", "https")
# 禁止携带 userinfo：URL 里的 user:pass 会在日志/响应掩码中难以彻底清除
_FORBIDDEN_HEADERS = {"host", "content-length", "transfer-encoding", "connection"}


class WebhookConfigError(Exception):
    """配置非法（API 层翻译为 422/404/409 等统一错误信封）。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _fail(message: str, code: str = "VALIDATION", status: int = 422) -> None:
    raise WebhookConfigError(status, code, message)


def _require_str(value: Any, label: str, *, max_len: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(f"{label} must be a string")
    text = value.strip()
    if not text and not allow_empty:
        _fail(f"{label} is required")
    if len(text) > max_len:
        _fail(f"{label} exceeds {max_len} characters")
    return text


def _validate_url(url: str, label: str = "url") -> str:
    parts = urlsplit(url)
    if parts.scheme not in _ALLOWED_SCHEMES:
        _fail(f"{label} must start with http:// or https://")
    if not parts.netloc or parts.hostname is None:
        _fail(f"{label} is missing a host")
    if "@" in parts.netloc:
        _fail(f"{label} must not embed credentials (user:pass@host); use a header instead")
    return url


def _validate_headers(headers: Any) -> dict[str, str]:
    if not isinstance(headers, dict):
        _fail("headers must be an object")
    if len(headers) > MAX_HEADERS:
        _fail(f"at most {MAX_HEADERS} headers are allowed")
    clean: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        name = _require_str(raw_name, "header name", max_len=200).lower()
        if name in _FORBIDDEN_HEADERS:
            _fail(f"header {name!r} is set by the sender and cannot be overridden")
        clean[name] = _require_str(raw_value, f"header {name!r} value", max_len=4096)
    return clean


def _validate_timeout(value: Any) -> int:
    if value is None:
        return 10
    if isinstance(value, bool) or not isinstance(value, int):
        _fail("timeout_seconds must be an integer")
    low, high = _TIMEOUT_RANGE
    if not low <= value <= high:
        _fail(f"timeout_seconds must be between {low} and {high}")
    return value


def _new_id() -> str:
    import uuid

    return uuid.uuid4().hex[:12]


def _check_templates(url: str, headers: dict[str, str], body: str) -> None:
    try:
        validate_templates(
            {"url": url, **{f"header {k!r}": v for k, v in headers.items()}, "body": body}
        )
    except TemplateValueError as exc:
        _fail(f"invalid template: {exc}")


def build_endpoint(
    *,
    kind: str,
    name: str,
    stages: list[str],
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: str = "",
    enabled: bool = True,
    timeout_seconds: int | None = None,
    mtphotos: dict[str, Any] | None = None,
    endpoint_id: str | None = None,
) -> dict[str, Any]:
    """校验并规范化一个端点配置（API 保存路径的唯一入口）。

    返回内部形态（含明文密钥），仅供持久化与投递使用；对外必须经
    mask_endpoint()。
    """
    if kind not in ("generic", "mtphotos"):
        _fail("kind must be 'generic' or 'mtphotos'")
    name = _require_str(name, "name", max_len=80)
    if not isinstance(stages, list) or not stages:
        _fail("stages must be a non-empty array")
    for stage in stages:
        if stage not in STAGES:
            _fail(f"unknown stage: {stage} (available: {', '.join(sorted(STAGES))})")
    method = str(method).upper()
    if method not in ("GET", "POST"):
        _fail("method must be GET or POST")
    url = _validate_url(_require_str(url, "url", max_len=MAX_URL_LEN))
    clean_headers = _validate_headers(headers or {})
    if not isinstance(body, str):
        _fail("body must be a string")
    if len(body) > MAX_BODY_LEN:
        _fail(f"body exceeds {MAX_BODY_LEN} characters")
    if method == "GET" and body.strip():
        _fail("GET requests cannot carry a body; use POST or put data in the URL")
    _check_templates(url, clean_headers, body)
    return {
        "id": endpoint_id or _new_id(),
        "kind": kind,
        "name": name,
        "stages": list(dict.fromkeys(stages)),
        "enabled": bool(enabled),
        "url": url,
        "method": method,
        "headers": clean_headers,
        "body": body,
        "timeout_seconds": _validate_timeout(timeout_seconds),
        # 密钥字段标记：掩码/日志脱敏的依据（见 mask_endpoint）。
        # url 仅在 query 带密钥参数时标记——普通地址对用户可见可核对。
        "_secret_fields": sorted(
            {f"header:{k}" for k in clean_headers if header_is_secret(k)}
            | ({"url"} if url_has_secret(url) else set())
        ),
        **({"mtphotos": mtphotos} if mtphotos is not None else {}),
    }


# 头名含这些片段 ⇒ 值整体视为密钥（Authorization / x-api-key / X-Auth-Token …）
_SECRET_HEADER_HINTS = ("authorization", "api-key", "apikey", "token", "secret", "password")
# URL query 中参数名含这些片段 ⇒ 该参数的值视为密钥（?api_key=… / ?token=… / ?sign=…）
_SECRET_QUERY_HINTS = ("key", "token", "secret", "sign", "password", "passwd", "auth")


def header_is_secret(header_name: str) -> bool:
    lowered = header_name.lower()
    return any(hint in lowered for hint in _SECRET_HEADER_HINTS)


def url_has_secret(url: str) -> bool:
    """URL 的 query 里是否带密钥参数（path 段中的 id 类参数不算）。"""
    query = urlsplit(url).query
    if not query:
        return False
    for part in query.split("&"):
        name = part.split("=", 1)[0].lower()
        if any(hint in name for hint in _SECRET_QUERY_HINTS):
            return True
    return False


def mtphotos_endpoint(
    *,
    base_url: str,
    api_key: str,
    gallery_id: str,
    name: str = "MT Photos 图库扫描",
    scan_type: str | None = None,
    enabled: bool = True,
    timeout_seconds: int | None = None,
    endpoint_id: str | None = None,
) -> dict[str, Any]:
    """MT Photos 图库扫描预设 → 等价的 generic GET。

    契约（MT Photos OpenAPI，GalleryController_scanGallery）：
        GET {base}/gallery/scan/{id}[?type=...]   头 x-api-key: sk_live_xxx
    响应 200 {"scanResult": "...", "msg": "..."}；该接口「仅限管理员调用」，
    API Key 须由 MT Photos 管理员账号创建。
    """
    base = _require_str(base_url, "base_url", max_len=MAX_URL_LEN).rstrip("/")
    api_key = _require_str(api_key, "api_key", max_len=512)
    gallery_id = _require_str(gallery_id, "gallery_id", max_len=200)
    if "/" in gallery_id or "?" in gallery_id or "#" in gallery_id:
        _fail("gallery_id must not contain '/', '?' or '#'")
    url = f"{base}/gallery/scan/{gallery_id}"
    if scan_type:
        scan_type = _require_str(scan_type, "scan_type", max_len=64)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", scan_type):
            _fail("scan_type may only contain letters, digits, '-' and '_'")
        url += f"?type={scan_type}"
    endpoint = build_endpoint(
        kind="mtphotos",
        name=name,
        stages=["backup_completed"],
        url=url,
        method="GET",
        headers={"x-api-key": api_key},
        enabled=enabled,
        timeout_seconds=timeout_seconds,
        mtphotos={"base_url": base, "gallery_id": gallery_id, "scan_type": scan_type or None},
        endpoint_id=endpoint_id,
    )
    return endpoint


def parse_endpoints(raw: str | None) -> list[dict[str, Any]]:
    """SecretStore 中的 JSON → 端点列表。

    任一条目损坏即抛 STORE_CORRUPT：绝不静默丢弃——用户保存的端点无声消失
    比整体报错更糟（失败不静默）。
    """
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise WebhookConfigError(500, "STORE_CORRUPT", "webhook config is not valid JSON") from exc
    if not isinstance(data, list):
        raise WebhookConfigError(500, "STORE_CORRUPT", "webhook config must be an array")
    out: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict) or not item.get("id"):
            raise WebhookConfigError(500, "STORE_CORRUPT", "webhook endpoint entry is malformed")
        try:
            # 持久化键 id ↔ 构造参数 endpoint_id；其余键同名。回读必须重新校验：
            # 存储可能被绕过 API 写入（手工编辑 / 旧版本格式），非法值不得进内存。
            kwargs = {k: v for k, v in item.items() if k not in ("_secret_fields", "id")}
            out.append(build_endpoint(endpoint_id=str(item["id"]), **kwargs))
        except WebhookConfigError as exc:
            raise WebhookConfigError(500, "STORE_CORRUPT", f"stored endpoint is invalid: {exc.message}") from exc
    return out


def dump_endpoints(endpoints: list[dict[str, Any]]) -> str:
    """端点列表 → SecretStore 字符串（按 id 排序，保证同一配置字节稳定）。"""
    ordered = sorted(endpoints, key=lambda e: e["id"])
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))



# ---------- 对外掩码（API 回传的唯一形态） ----------

MASK = "****"


def mask_secret(value: str) -> str:
    """密钥掩码：保留尾 4 位便于用户核对，长度不足则整体掩码。"""
    if not value:
        return ""
    return MASK + value[-4:] if len(value) > 8 else MASK


def mask_url(url: str) -> str:
    """URL 掩码：仅替换 query 中密钥参数的值，path 与普通参数原样保留。"""
    parts = urlsplit(url)
    if not parts.query:
        return url
    masked: list[str] = []
    for part in parts.query.split("&"):
        name, sep, value = part.partition("=")
        lowered = name.lower()
        if sep and any(hint in lowered for hint in _SECRET_QUERY_HINTS):
            masked.append(f"{name}={MASK}")
        else:
            masked.append(part)
    return parts._replace(query="&".join(masked)).geturl()


def mask_endpoint(endpoint: dict[str, Any]) -> dict[str, Any]:
    """内部形态 → API 回传形态：密钥字段的明文绝不出现。"""
    out = {k: v for k, v in endpoint.items() if k != "_secret_fields"}
    headers: dict[str, str] = {}
    for name, value in endpoint.get("headers", {}).items():
        headers[name] = mask_secret(value) if header_is_secret(name) else value
    out["headers"] = headers
    out["url"] = mask_url(endpoint.get("url", ""))
    if isinstance(endpoint.get("mtphotos"), dict):
        out["mtphotos"] = dict(endpoint["mtphotos"])
    return out


def merge_masked_url(submitted: str, existing: str) -> str:
    """更新端点时合并 URL 里的密钥参数：提交值为掩码 → 沿用已保存的明文。

    与 header 密钥同一契约（留空/掩码 = 保持原值）。仅替换值为 MASK 的
    密钥参数；用户新写了一个真实密钥值（非掩码）时以提交值为准。
    其余参数与 path 以提交值为准——用户改地址不需要重输 token。
    """
    if not submitted or not existing or MASK not in submitted:
        return submitted
    old_parts: dict[str, str] = {}
    for part in urlsplit(existing).query.split("&"):
        name, sep, value = part.partition("=")
        if sep:
            old_parts[name] = value
    kept: list[str] = []
    for part in urlsplit(submitted).query.split("&"):
        name, sep, value = part.partition("=")
        if sep and value == MASK and name in old_parts:
            kept.append(f"{name}={old_parts[name]}")
        else:
            kept.append(part)
    sp = urlsplit(submitted)
    return sp._replace(query="&".join(kept)).geturl()


def is_masked_value(value: str) -> bool:
    """用户提交的是否为掩码值（回传的 ****xxxx）。掩码值不能当密钥保存。"""
    return isinstance(value, str) and value.startswith(MASK)
