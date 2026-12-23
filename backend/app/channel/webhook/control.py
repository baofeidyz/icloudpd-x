"""Webhook 控制面（对标 TelegramControl）：配置读写、热生效、测试发送、MT Photos 辅助。

配置来源唯一：加密 SecretStore（key = STORE_KEY）。无 env 覆盖层——webhook
配置含多个端点与密钥，用环境变量表达既啰嗦又易泄漏，故只走 WebUI/API。

热生效：渠道每次投递时现读配置（endpoints_fn），保存/删除/启停【无需重启】
渠道或线程；配置变更只发布一条状态事件通知 WebUI 刷新。
store 写入失败 → 明确报错（不静默降级为「仅本次进程内有效」）。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from backend.app.channel.base import ChannelManager
from backend.app.channel.webhook.channel import WebhookChannel
from backend.app.channel.webhook.delivery import public_result, send
from backend.app.channel.webhook.models import (
    MAX_ENDPOINTS,
    STORE_KEY,
    WebhookConfigError,
    build_endpoint,
    dump_endpoints,
    is_masked_value,
    mask_endpoint,
    merge_masked_url,
    parse_endpoints,
)
from backend.app.channel.webhook.mtphotos import list_galleries, probe, summarize_scan_response

logger = logging.getLogger(__name__)


class WebhookControl:
    """持有 WebhookChannel 与配置的读写入口。API 层经本类操作，不直接碰 store。"""

    def __init__(
        self,
        hub: Any,
        store: Any = None,
        *,
        manager: ChannelManager | None = None,
        sender: Any = send,
    ) -> None:
        self.hub = hub
        self._store = store
        self._lock = threading.RLock()
        # 复用外部 ChannelManager（与 Telegram 同一扇出线程）或独立新建（测试）
        self.manager = manager if manager is not None else ChannelManager(hub)
        self.channel = WebhookChannel(self.endpoints, sender=sender)
        self.manager.register(self.channel)

    # ---------- 生命周期 ----------

    def start(self) -> None:
        """启动投递线程，并确保扇出循环在跑。

        不假设同管理器上的其他渠道已启动管理器（测试/API-only 部署里
        TelegramControl 可能从未 start）；ensure_running 幂等，重复调用无副作用。
        """
        self.manager.ensure_running()
        self.channel.start()

    def stop(self) -> None:
        """只停【本渠道】的投递线程并从管理器注销。

        不停管理器：那是共享的扇出线程，其上可能还挂着 Telegram 等渠道。
        """
        self.channel.stop()

    # ---------- store 注入（与 TelegramControl 同样的延迟绑定） ----------

    def set_store(self, store: Any) -> None:
        if store is not None:
            self._store = store

    # ---------- 配置读取 ----------

    def endpoints(self) -> list[dict[str, Any]]:
        """内部形态（含明文密钥）。扇出线程会调用：只读 store 内存快照，无磁盘 IO。"""
        store = self._store
        if store is None:
            return []
        try:
            return parse_endpoints(store.get(STORE_KEY))
        except Exception:  # noqa: BLE001 —— 含 SecretStoreError（密文损坏）与配置损坏
            logger.exception("webhook endpoints unreadable")
            return []

    def masked_endpoints(self) -> list[dict[str, Any]]:
        return [mask_endpoint(e) for e in self.endpoints()]

    def status(self) -> dict[str, Any]:
        endpoints = self.endpoints()
        return {
            "running": self.channel.is_running(),
            "pending": self.channel.pending(),
            "total": len(endpoints),
            "enabled": sum(1 for e in endpoints if e.get("enabled", True)),
            "store_available": self._store is not None,
        }

    # ---------- 配置写入 ----------

    def _write(self, endpoints: list[dict[str, Any]]) -> None:
        if self._store is None:
            raise WebhookConfigError(500, "STORE_UNAVAILABLE", "secret store not initialized")
        try:
            self._store.set(STORE_KEY, dump_endpoints(endpoints))
        except Exception as exc:  # noqa: BLE001
            logger.warning("webhook config persist failed: %s", type(exc).__name__)
            raise WebhookConfigError(500, "STORE_WRITE_FAILED", "failed to persist webhook config") from exc
        self._publish({"kind": "status_changed"})

    def save(self, payload: dict[str, Any]) -> dict[str, Any]:
        """新建或更新端点。payload 含 id = 更新；不含 = 新建。

        密钥字段留空/掩码（****xxxx）= 保持原值（与 Telegram token 契约一致），
        用户不必为改个名字重新输入 API Key。
        """
        with self._lock:
            endpoints = self.endpoints()
            endpoint_id = (payload.get("id") or "").strip()
            existing = next((e for e in endpoints if e["id"] == endpoint_id), None) if endpoint_id else None
            if endpoint_id and existing is None:
                raise WebhookConfigError(404, "NOT_FOUND", "webhook endpoint not found")
            if existing is None and len(endpoints) >= MAX_ENDPOINTS:
                raise WebhookConfigError(409, "LIMIT", f"at most {MAX_ENDPOINTS} endpoints are allowed")
            merged = _merge_secrets(payload, existing)
            built = _build_from_payload(merged, endpoint_id=existing["id"] if existing else None)
            others = [e for e in endpoints if existing is None or e["id"] != existing["id"]]
            self._write([*others, built])
            logger.info(
                "webhook endpoint %s: %s (%s)", "updated" if existing else "created",
                built["id"], built["kind"],
            )
            return mask_endpoint(built)

    def delete(self, endpoint_id: str) -> None:
        with self._lock:
            endpoints = self.endpoints()
            remaining = [e for e in endpoints if e["id"] != endpoint_id]
            if len(remaining) == len(endpoints):
                raise WebhookConfigError(404, "NOT_FOUND", "webhook endpoint not found")
            self._write(remaining)
            logger.info("webhook endpoint deleted: %s", endpoint_id)

    def set_enabled(self, endpoint_id: str, enabled: bool) -> dict[str, Any]:
        with self._lock:
            endpoints = self.endpoints()
            target = next((e for e in endpoints if e["id"] == endpoint_id), None)
            if target is None:
                raise WebhookConfigError(404, "NOT_FOUND", "webhook endpoint not found")
            # 经校验重建（与保存同一条路径），不就地改字段后直写
            rebuilt = _rebuild(target, enabled=bool(enabled))
            self._write([rebuilt if e["id"] == endpoint_id else e for e in endpoints])
            return mask_endpoint(rebuilt)

    # ---------- 测试发送（调试：仅手动发送） ----------

    def _send(self, endpoint: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        """与真实投递走【同一个】sender：测试发送看到的行为就是线上行为。"""
        return self.channel._sender(endpoint, context)  # noqa: SLF001 —— 渠道与控制面同属一个模块边界

    def test_send(self, endpoint_id: str) -> dict[str, Any]:
        """用【样例事件】真实发送一次，回显掩码后的请求与响应。不记入任何历史。"""
        endpoint = self._get(endpoint_id)
        context = sample_context()
        result = summarize_scan_response(self._send(endpoint, context))
        return public_result(result, endpoint, context)

    def test_send_preview(self, payload: dict[str, Any]) -> dict[str, Any]:
        """对【尚未保存】的表单做测试发送：用户不必先保存一个可能配错的端点。"""
        existing = None
        endpoint_id = (payload.get("id") or "").strip()
        if endpoint_id:
            existing = next((e for e in self.endpoints() if e["id"] == endpoint_id), None)
        merged = _merge_secrets(payload, existing)
        endpoint = _build_from_payload(merged, endpoint_id=existing["id"] if existing else "preview")
        context = sample_context()
        result = summarize_scan_response(self._send(endpoint, context))
        return public_result(result, endpoint, context)

    def _resolve_api_key(self, value: Any, endpoint_id: Any) -> str:
        """MT Photos API Key：留空或掩码 → 取已保存端点的 Key；否则用提交值。"""
        text = str(value or "").strip()
        if text and not is_masked_value(text):
            return text
        eid = str(endpoint_id or "").strip()
        if eid:
            existing = next((e for e in self.endpoints() if e["id"] == eid), None)
            if existing is not None and existing.get("kind") == "mtphotos":
                return str(existing.get("headers", {}).get("x-api-key") or "")
        return ""

    def _get(self, endpoint_id: str) -> dict[str, Any]:
        endpoint = next((e for e in self.endpoints() if e["id"] == endpoint_id), None)
        if endpoint is None:
            raise WebhookConfigError(404, "NOT_FOUND", "webhook endpoint not found")
        return endpoint

    # ---------- MT Photos 辅助 ----------

    def mtphotos_galleries(self, payload: dict[str, Any]) -> dict[str, Any]:
        base_url = str(payload.get("base_url") or "").strip()
        if not base_url:
            raise WebhookConfigError(422, "VALIDATION", "base_url is required")
        api_key = self._resolve_api_key(payload.get("api_key"), payload.get("id"))
        info = probe(base_url)
        galleries = list_galleries(base_url, api_key)  # 抛错 → 502，消息不含 key
        return {"server": info, "galleries": galleries}

    # ---------- 事件 ----------

    def _publish(self, payload: dict[str, Any]) -> None:
        try:
            self.hub.publish("webhook", payload)
        except Exception as exc:  # noqa: BLE001 —— 事件发布是旁路
            logger.warning("webhook control event publish failed: %s", type(exc).__name__)


# ---------- 纯函数辅助（便于单测） ----------


def sample_context() -> dict[str, Any]:
    """测试发送用的样例事件（形态与真实 sync 事件一致，数值明显为示例）。"""
    event = {
        "type": "sync",
        "time": "2026-01-01T00:00:00+00:00",
        "state": "completed",
        "verified": 12,
        "failed": 0,
        "has_failures": False,
        "auth_required": 0,
    }
    return {**event, "event": event}


def _merge_secrets(payload: dict[str, Any], existing: dict[str, Any] | None) -> dict[str, Any]:
    """把「留空 / 掩码」的密钥字段替换为已保存的明文。返回新的 payload 副本。"""
    if existing is None:
        return dict(payload)
    merged = dict(payload)
    headers = dict(payload.get("headers") or {})
    old_headers = existing.get("headers") or {}
    for name, value in list(headers.items()):
        lowered = str(name).lower()
        if (not str(value).strip() or is_masked_value(str(value))) and lowered in old_headers:
            headers[name] = old_headers[lowered]
    if headers:
        merged["headers"] = headers
    # URL query 里的密钥参数同理（?token=**** 回传 → 沿用已保存的明文）
    if "url" in merged and "url" in existing:
        merged["url"] = merge_masked_url(str(merged["url"]), str(existing["url"]))
    if isinstance(payload.get("mtphotos"), dict) and existing.get("kind") == "mtphotos":
        # 预设表单只认 mtphotos.api_key 这一处；留空/掩码 → 沿用已保存的 Key
        # （内部形态里 Key 存于展开后的 x-api-key 头）
        mt = dict(payload["mtphotos"])
        key = str(mt.get("api_key") or "")
        if (not key.strip() or is_masked_value(key)) and "x-api-key" in old_headers:
            mt["api_key"] = old_headers["x-api-key"]
        merged["mtphotos"] = mt
    return merged


def _rebuild(endpoint: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    """内部形态 → 重新走校验构造（局部修改的统一出口，防止绕过校验直写）。

    内部形态里预设的 Key 存于展开后的 x-api-key 头、预设参数存于 mtphotos 字段；
    这里还原成「API 入参形态」后交给 _build_from_payload，两条路径合一。
    """
    payload = {
        "kind": endpoint.get("kind"),
        "name": endpoint.get("name"),
        "stages": endpoint.get("stages"),
        "url": endpoint.get("url"),
        "method": endpoint.get("method"),
        "headers": endpoint.get("headers"),
        "body": endpoint.get("body"),
        "enabled": endpoint.get("enabled", True),
        "timeout_seconds": endpoint.get("timeout_seconds"),
    }
    if endpoint.get("kind") == "mtphotos":
        mt = dict(endpoint.get("mtphotos") or {})
        mt["api_key"] = endpoint.get("headers", {}).get("x-api-key", "")
        payload["mtphotos"] = mt
    payload.update(overrides)
    return _build_from_payload(payload, endpoint_id=endpoint.get("id"))


def _build_from_payload(payload: dict[str, Any], *, endpoint_id: str | None) -> dict[str, Any]:
    """API payload → 内部端点形态。mtphotos 预设先展开为 generic 请求。"""
    kind = payload.get("kind")
    if kind not in ("generic", "mtphotos"):
        # 显式拒绝：不能把未知类型静默当成 generic（那等于绕过类型校验）
        raise WebhookConfigError(422, "VALIDATION", "kind must be 'generic' or 'mtphotos'")
    if kind == "mtphotos":
        mt = payload.get("mtphotos") or {}
        api_key = str(mt.get("api_key") or "")
        from backend.app.channel.webhook.models import mtphotos_endpoint

        return mtphotos_endpoint(
            base_url=str(mt.get("base_url") or ""),
            api_key=api_key,
            gallery_id=str(mt.get("gallery_id") or ""),
            name=str(payload.get("name") or "MT Photos 图库扫描"),
            scan_type=mt.get("scan_type") or None,
            enabled=bool(payload.get("enabled", True)),
            timeout_seconds=payload.get("timeout_seconds"),
            endpoint_id=endpoint_id,
        )
    return build_endpoint(
        kind="generic",
        name=str(payload.get("name") or ""),
        stages=list(payload.get("stages") or []),
        url=str(payload.get("url") or ""),
        method=str(payload.get("method") or "GET"),
        headers=dict(payload.get("headers") or {}),
        body=str(payload.get("body") or ""),
        enabled=bool(payload.get("enabled", True)),
        timeout_seconds=payload.get("timeout_seconds"),
        endpoint_id=endpoint_id,
    )
