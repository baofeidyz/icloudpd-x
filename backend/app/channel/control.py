"""Telegram 渠道控制面（change: telegram-webui-channel）。

WebUI / REST API 与 TelegramChannel 之间的中介：
- 三层配置解析（env > secrets store > 旧文件，design D1）与 WebUI 保存（只写 store）；
- 生命周期热重启（stop join → 新建 → start，design D4）；
- 状态快照聚合（token 只以尾 4 位掩码出现，design D2）；
- pending chat 授权（allow 时持久化进 store 的 chat_ids 条目，design D3）；
- 测试消息（无目标/未运行 → 明确失败）。

错误以 TelegramControlError 表达，API 层翻译为统一 ApiError 信封；
所有错误消息不含 token。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from backend.app.channel.base import ChannelManager
from backend.app.channel.telegram import (
    STORE_CHATS_KEY,
    STORE_TOKEN_KEY,
    TelegramChannel,
    mask_token,
    migrate_legacy_config,
    resolve_telegram_config,
)

logger = logging.getLogger(__name__)


class TelegramControlError(Exception):
    """控制面操作失败（API 层翻译为 ApiError 信封）。message 绝不含 token。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class TelegramControl:
    """单例控制面：持有独立的 ChannelManager（事件扇出线程 + telegram 渠道）。

    store 为该 config_dir 的 SecretStore；生产路径由 create_app 重绑为
    sessions._secrets 同一实例——多个 SecretStore 实例各自持有内存快照，
    交叉写入会相互覆盖整份 secrets.json，必须共享。
    """

    def __init__(self, container: Any, config_dir: str | None = None, store: Any = None) -> None:
        self.container = container
        self.config_dir = config_dir
        self._store = store
        self.manager = ChannelManager(container.hub)
        self._lock = threading.RLock()

    # ---------- store 注入 ----------

    def set_store(self, store: Any) -> None:
        """由 create_app 重绑为与 admin sessions 共享的 SecretStore 实例。"""
        if store is not None:
            self._store = store

    # ---------- 配置 ----------

    def resolve_config(self) -> tuple[str | None, list[int], str]:
        return resolve_telegram_config(self.config_dir, self._store)

    def save_config(self, token: str, chat_ids: list[int]) -> None:
        """WebUI 保存（design D1/D2）：只写 secrets store，随后热重启。"""
        if self._store is None:
            raise TelegramControlError(500, "STORE_UNAVAILABLE", "secret store not initialized")
        try:
            self._store.set(STORE_TOKEN_KEY, token)
            self._store.set(STORE_CHATS_KEY, ",".join(str(c) for c in chat_ids))
        except Exception as exc:  # noqa: BLE001 —— 落盘失败不静默降级到明文文件
            logger.warning("telegram config persist failed: %s", type(exc).__name__)
            raise TelegramControlError(500, "STORE_WRITE_FAILED", "failed to persist telegram config") from exc
        self.restart(token, chat_ids, source="store")
        logger.info("telegram config saved via WebUI (allowed chats: %d)", len(chat_ids))

    def migrate_legacy(self) -> dict:
        """旧文件迁移：写 store、删文件（删除失败仅警告）；随后以新配置热重启。"""
        if self.config_dir is None:
            raise TelegramControlError(409, "NOTHING_TO_MIGRATE", "no config directory to migrate from")
        result = migrate_legacy_config(self.config_dir, self._store)
        if not result["migrated"]:
            raise TelegramControlError(409, "NOTHING_TO_MIGRATE", "no legacy telegram config files found")
        # 迁移后重读：env 存在时 env 仍优先（D1），否则以 store 配置热重启
        token, chats, source = self.resolve_config()
        if token and source == "store":
            self.restart(token, chats, source=source)
        return {
            "status": "migrated",
            "token_migrated": result["token_migrated"],
            "chat_ids_migrated": result["chat_ids_migrated"],
            "warnings": result["warnings"],
            "config_source": source,
        }

    # ---------- 生命周期 ----------

    def start(self) -> None:
        """进程启动装配：有 token 即注册并启动（chat_ids 为空时以发现模式运行）。"""
        token, chats, source = self.resolve_config()
        if token:
            self._spawn(token, chats, source)
        self.manager.start()

    def stop(self) -> None:
        self.manager.stop()

    def refresh_commands(self) -> None:
        """WebUI 语种（ui_language）变更后重注册命令菜单：说明文字跟随页面语言。

        渠道未运行时为无操作（下次 start 时按最新语言注册）。
        """
        channel = self._channel()
        if channel is not None:
            channel.register_commands()

    def ensure_started(self) -> None:
        """store 注入后补启动渠道（幂等）。

        进程启动路径（main.py）先 start() 再经 create_app 注入 store：启动时
        secrets 层读不到 token（渠道未注册），store 就绪后在此补装配。
        """
        with self._lock:
            if self._channel() is not None:
                return
            token, chats, source = self.resolve_config()
            if token:
                self.restart(token, chats, source)
                logger.info("telegram channel started via ensure_started (store 注入后补启动)")

    def _channel(self) -> TelegramChannel | None:
        for channel in self.manager.channels:
            if channel.name == "telegram":
                return channel  # type: ignore[return-value]
        return None

    def restart(self, token: str, chat_ids: list[int], source: str = "store") -> TelegramChannel:
        """配置热生效（design D4）：旧线程 join → 新建渠道 → 启动。"""
        with self._lock:
            old = self._channel()
            if old is not None:
                old.stop()
                self.manager.channels = [c for c in self.manager.channels if c is not old]
            channel = TelegramChannel(
                self.container,
                token,
                chat_ids,
                config_source=source,
            )
            self.manager.register(channel)
            channel.start()
            logger.info("telegram channel restarted (source=%s, allowed chats: %d)", source, len(chat_ids))
            # 状态变化事件（SSE 实时刷新）：payload 不带全量状态（客户端自行 GET 刷新），
            # 避免事件体与快照逻辑双份维护；无 token
            self._publish({"kind": "status_changed"})
            return channel

    def _publish(self, payload: dict[str, Any]) -> None:
        try:
            self.manager.hub.publish("telegram", payload)
        except Exception as exc:  # noqa: BLE001 —— 事件发布是旁路
            logger.warning("telegram control event publish failed: %s", type(exc).__name__)

    # ---------- 状态 ----------

    def status(self) -> dict[str, Any]:
        """GET /telegram/status 的数据源（token 只以掩码出现，design D2）。"""
        token, chats, source = self.resolve_config()
        channel = self._channel()
        if channel is not None:
            snap = channel.status_snapshot()
        else:
            snap = {
                "running": False,
                "allowed_chats": chats,
                "last_poll_error": None,
                "last_inbound_at": None,
                "proxy_configured": None,
            }
        return {
            "configured": token is not None,
            "token_masked": mask_token(token),
            "config_source": source,
            "running": snap["running"],
            "allowed_chats": snap["allowed_chats"],
            "last_poll_error": snap["last_poll_error"],
            "last_inbound_at": snap["last_inbound_at"],
            # None = 未知（渠道未运行 / 旧 transport）；bool = Telegram 流量是否经代理（HTTPS_PROXY 等）
            "proxy_configured": snap.get("proxy_configured"),
        }

    # ---------- 测试消息 ----------

    def test_message(self, chat_id: int | None = None) -> dict:
        channel = self._channel()
        if channel is None or not channel.is_running():
            raise TelegramControlError(409, "CHANNEL_NOT_RUNNING", "telegram channel is not running")
        if chat_id is not None:
            if chat_id not in channel.allowed:
                raise TelegramControlError(400, "NOT_ALLOWED", f"chat {chat_id} is not in the allowed list")
            targets = [chat_id]
        else:
            targets = sorted(channel.allowed)
        if not targets:
            raise TelegramControlError(409, "NO_TARGET", "no allowed chat to send a test message")
        text = "✅ iCloudPD X 测试消息：Telegram 渠道连接正常。"
        failed = [cid for cid in targets if not channel.send_test_message(cid, text)]
        return {
            "status": "sent" if not failed else "failed",
            "targets": targets,
            "failed": failed,
        }

    # ---------- pending chat 授权 ----------

    def pending_chats(self) -> list[dict[str, Any]]:
        channel = self._channel()
        return channel.pending_snapshot() if channel is not None else []

    def resolve_pending(self, chat_id: int, action: str) -> dict:
        channel = self._channel()
        if channel is None or not channel.has_pending(chat_id):
            raise TelegramControlError(404, "NOT_FOUND", "unknown pending chat")
        if action == "allow":
            self._persist_allowed_chat(chat_id, channel)
            channel.allow_chat(chat_id)
        elif action == "deny":
            channel.deny_chat(chat_id)
        else:
            raise TelegramControlError(422, "VALIDATION", "action must be 'allow' or 'deny'")
        return {"status": action, "chat_id": chat_id}

    def _persist_allowed_chat(self, chat_id: int, channel: TelegramChannel) -> None:
        """allow 持久化（design D3）：合并进 store 的 chat_ids 条目。

        env 来源时 store 写入虽被 env 压制（D1 优先级），仍持久化——运营者
        移除 env 覆盖后授权不丢；当前进程内经 channel.allow_chat 即时生效。
        """
        merged = sorted(set(channel.allowed) | {chat_id})
        if self._store is not None:
            try:
                self._store.set(STORE_CHATS_KEY, ",".join(str(c) for c in merged))
            except Exception as exc:  # noqa: BLE001 —— 持久化失败不阻断本次进程内授权
                logger.warning("telegram allowed chat persist failed: %s", type(exc).__name__)
