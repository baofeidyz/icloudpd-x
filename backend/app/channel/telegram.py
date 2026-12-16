"""Telegram 渠道（可选功能）：远程命令操控 + 事件推送。

实现 channel.base.InteractiveChannel：
- 命令语义与 REST API 一致（/status /accounts /tasks /scan /pause /resume
  /retry_failed /verify /scrub /settings /help）。
- 事件推送由 ChannelManager 统一扇出（本渠道只负责格式化与发送）。
- 安全：仅响应允许列表中的 chat_id；token 只来自环境变量、secrets store 或
  受限 /config 文件，绝不入库/日志/响应。
- 凭证零经手：疑似凭证形态的非命令文本不处理、不回显、不落日志，仅引导 WebUI。
- 未配置 token 时零活动（不启动线程、不发任何请求）。

生命周期（change: telegram-webui-channel，design D4/D8）：
- 网络层抽为可注入 transport（getUpdates/sendMessage/setMyCommands），
  测试注入 fake 驱动全链路；
- 显式 start（幂等）/ stop（join 带超时），配置热重启由 TelegramControl 负责；
- 状态快照（running / allowed_chats / last_poll_error / last_inbound_at）；
- pending chat 发现：未授权 chat 记入内存有界列表（上限 20、TTL 24h、FIFO），
  未授权消息绝不执行命令。

token 泄漏修复（design D6）：异常日志只记 ``type(exc).__name__`` + 非敏感上下文，
异常消息体（requests 异常含 ``/bot<token>/`` 路径段）绝不落日志。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import requests

from backend.app.channel.base import InteractiveChannel
from backend.app.observability.redaction import redact_text
from backend.app.service import ServiceContainer

logger = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org/bot{token}"

TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
CHATS_ENV = "TELEGRAM_CHAT_IDS"
STORE_TOKEN_KEY = "telegram.token"
STORE_CHATS_KEY = "telegram.chat_ids"

# pending chat 发现（design D3）：内存有界 + TTL
PENDING_MAX_ENTRIES = 20
PENDING_TTL_SECONDS = 24 * 3600

# 命令菜单全集（不含任何登录类命令：登录与凭证仅经 WebUI）
BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "status", "description": "备份状态与完整率"},
    {"command": "accounts", "description": "逐账号备份进度"},
    {"command": "tasks", "description": "失败/等待任务"},
    {"command": "scan", "description": "触发全量扫描"},
    {"command": "pause", "description": "暂停同步"},
    {"command": "resume", "description": "恢复同步"},
    {"command": "retry_failed", "description": "重试全部失败任务"},
    {"command": "verify", "description": "完成度与校验等级摘要"},
    {"command": "scrub", "description": "手动触发完整性校验"},
    {"command": "settings", "description": "调度设置（只读）"},
    {"command": "help", "description": "帮助（登录仅限 WebUI）"},
]

# 疑似凭证形态（从宽触发）：bot token（数字:字母混排长串）/ Apple ID（含 @ 与 .）/
# 长混排 token 串 / 提及 password/密码 的提交内容
_CREDENTIAL_PATTERNS = [
    re.compile(r"\b\d{4,}:[A-Za-z0-9_-]{15,}\b"),  # bot token 形态
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),  # 邮箱（Apple ID 形态）
    re.compile(r"\b[A-Za-z0-9+/_-]{24,}\b"),  # 其他长混排密钥串
]
_CREDENTIAL_KEYWORDS = re.compile(r"(?i)password|passwd|密码|口令")


def _looks_like_credential(text: str) -> bool:
    if _CREDENTIAL_KEYWORDS.search(text):
        return True
    return any(p.search(text) for p in _CREDENTIAL_PATTERNS)


def _merge_summaries(summaries: list[dict], all_complete_label: str) -> dict:
    """多库/多账号聚合（诚实 AND 语义，与 WebUI _merge_evaluations 同方向）：分母求和、布尔 AND。"""
    if len(summaries) == 1:
        return summaries[0]

    def total(key: str) -> int:
        return sum(int(s.get(key) or 0) for s in summaries)

    complete = all(bool(s.get("complete")) for s in summaries)
    label = (
        all_complete_label
        if complete
        else next((s["state_label"] for s in summaries if not s.get("complete")), "覆盖不确定")
    )
    asset_den = total("asset_denominator")
    resource_den = total("resource_denominator")
    return {
        "complete": complete,
        "state_label": label,
        "asset_rate": None if asset_den == 0 else round(total("asset_complete") / asset_den, 4),
        "resource_rate": None if resource_den == 0 else round(total("resource_complete") / resource_den, 4),
        "denominators": {"assets": asset_den, "resources": resource_den},
        "factors": {
            "validation_passed": all(bool((s.get("factors") or {}).get("validation_passed")) for s in summaries),
            "waiting_auth": any(bool((s.get("factors") or {}).get("waiting_auth")) for s in summaries),
            "coverage_ok": all(bool((s.get("factors") or {}).get("coverage_ok")) for s in summaries),
        },
    }


def _fmt_rate(rate: float | None) -> str:
    return "—" if rate is None else f"{rate * 100:.1f}%"


def parse_chat_ids(raw: str | None) -> list[int]:
    """逗号/分号分隔的 chat_id 串 → int 列表（忽略非法段，去重保序）。"""
    chat_ids: list[int] = []
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            value = int(part)
            if value not in chat_ids:
                chat_ids.append(value)
    return chat_ids


def mask_token(token: str | None) -> str | None:
    """尾 4 位掩码（design D2）：完整 token 永不回传。"""
    if not token:
        return None
    return f"****{token[-4:]}" if len(token) >= 4 else "****"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


class HttpTransport:
    """生产 transport：requests 会话封装 Telegram Bot API 的两个网络调用。

    方法签名即注入契约（design D8）：fake transport 实现同样的两个方法即可驱动全链路。
    异常向上抛出（RequestException 等），由调用方统一记录异常类型（D6）。
    """

    def __init__(self, token: str, api_base: str = API_BASE) -> None:
        self._api = api_base.format(token=token)
        self._session = requests.Session()

    def get_updates(self, offset: int, timeout: int) -> dict:
        resp = self._session.get(
            f"{self._api}/getUpdates",
            params={"offset": offset, "timeout": timeout},
            timeout=timeout + 10,
        )
        return resp.json()

    def send_message(self, chat_id: int, text: str) -> bool:
        resp = self._session.post(
            f"{self._api}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=15,
        )
        return resp.ok

    def set_my_commands(self, commands: list[dict[str, str]]) -> bool:
        resp = self._session.post(
            f"{self._api}/setMyCommands",
            json={"commands": commands},
            timeout=15,
        )
        return resp.ok


class Transport(Protocol):
    """TelegramChannel 依赖的网络接口（结构化类型，fake 无需继承）。

    set_my_commands 可缺省（getattr 探测）：缺省时跳过菜单注册。
    """

    def get_updates(self, offset: int, timeout: int) -> dict: ...

    def send_message(self, chat_id: int, text: str) -> bool: ...


class PendingChatRegistry:
    """待发现 chat 的内存注册表：容量有界、TTL、FIFO 淘汰（design D3）。

    瞬态 UX 数据：重启丢失可接受（用户再发一条消息即可），不落库。
    on_remove 回调在条目因任何原因移除（allow/deny/FIFO 淘汰/TTL 过期）时
    以 chat_id 调用——用于发布 pending_chat_removed 事件。
    """

    def __init__(
        self,
        max_entries: int = PENDING_MAX_ENTRIES,
        ttl_seconds: float = PENDING_TTL_SECONDS,
        clock: Any = time.time,
        on_remove: Any = None,
    ) -> None:
        self._entries: dict[int, dict[str, Any]] = {}  # 插入序即 FIFO 序
        self._max = max_entries
        self._ttl = ttl_seconds
        self._clock = clock
        self._on_remove = on_remove

    def _discard(self, chat_id: int) -> None:
        if self._entries.pop(chat_id, None) is not None and self._on_remove is not None:
            self._on_remove(chat_id)

    def record(self, chat_id: int, name: str) -> str | None:
        """记录新 chat；返回其首次发现时间（ISO），已存在返回 None（保留首见时间）。"""
        if chat_id in self._entries:
            return None
        while len(self._entries) >= self._max:
            oldest = next(iter(self._entries))
            self._discard(oldest)  # FIFO 淘汰
        first_seen = self._clock()
        self._entries[chat_id] = {
            "chat_id": chat_id,
            "name": name,
            "first_seen": first_seen,
        }
        return _iso(first_seen)

    def remove(self, chat_id: int) -> None:
        self._discard(chat_id)

    def has(self, chat_id: int) -> bool:
        return chat_id in self._entries

    def snapshot(self) -> list[dict[str, Any]]:
        """TTL 内的条目（按发现先后排序）；过期条目顺手清除。"""
        now = self._clock()
        cutoff = now - self._ttl
        out: list[dict[str, Any]] = []
        for chat_id, entry in list(self._entries.items()):
            if entry["first_seen"] < cutoff:
                self._discard(chat_id)
                continue
            out.append(
                {
                    "chat_id": chat_id,
                    "name": entry["name"],
                    "first_seen_at": _iso(entry["first_seen"]),
                }
            )
        return out


def resolve_telegram_config(
    config_dir: str | None = None,
    store: Any = None,
) -> tuple[str | None, list[int], str]:
    """三层优先级解析（design D1）：env > secrets store > 旧文件（只读兼容）。

    返回 ``(token, chat_ids, source)``，source ∈ ``env|store|file|none``；
    chat_ids 与 token 取同一层（部署时二者成对配置，跨层混用只会造成难排查的半生效状态）。
    store 读取失败（master key 错误/密文损坏）降级为该层缺失并告警，绝不让
    渠道因配置问题崩溃。
    """
    env_token = (os.environ.get(TOKEN_ENV, "") or "").strip() or None
    if env_token:
        return env_token, parse_chat_ids(os.environ.get(CHATS_ENV, "")), "env"

    if store is not None:
        try:
            store_token = (store.get(STORE_TOKEN_KEY) or "").strip() or None
            if store_token:
                raw = store.get(STORE_CHATS_KEY) or ""
                return store_token, parse_chat_ids(raw), "store"
        except Exception as exc:  # noqa: BLE001 —— SecretStoreError 等：降级为该层缺失
            logger.warning("telegram config in secret store unreadable: %s", type(exc).__name__)

    if config_dir:
        token_file = Path(config_dir) / "telegram.token"
        chat_file = Path(config_dir) / "telegram.chat_ids"
        if token_file.exists():
            file_token = token_file.read_text().strip() or None
            if file_token:
                chats_raw = chat_file.read_text().strip() if chat_file.exists() else ""
                return file_token, parse_chat_ids(chats_raw), "file"

    return None, [], "none"


def migrate_legacy_config(config_dir: str, store: Any) -> dict:
    """旧明文文件迁移（design D1）：读文件 → 加密入库 → 删文件。

    删除失败仅警告不阻断（SecretStore.import_legacy 语义：绝不出现
    「明文删了、密文没有」）。返回迁移结果摘要供 API 响应。
    """
    token_file = Path(config_dir) / "telegram.token"
    chat_file = Path(config_dir) / "telegram.chat_ids"
    token_migrated = store.import_legacy(STORE_TOKEN_KEY, token_file) is not None
    chats_migrated = store.import_legacy(STORE_CHATS_KEY, chat_file) is not None
    migrated = token_migrated or chats_migrated
    if migrated:
        logger.info("telegram legacy file config migrated into secret store")
    return {
        "migrated": migrated,
        "token_migrated": token_migrated,
        "chat_ids_migrated": chats_migrated,
        "warnings": [],
    }


def _chat_display_name(chat: dict[str, Any]) -> str:
    for key in ("title", "username", "first_name"):
        value = chat.get(key)
        if value:
            return str(value)
    return "unknown"


class TelegramChannel(InteractiveChannel):
    name = "telegram"

    def __init__(
        self,
        container: ServiceContainer,
        token: str,
        allowed_chat_ids: list[int] | None = None,
        poll_timeout: int = 50,
        transport: Transport | None = None,
        config_source: str = "env",
        clock: Any = time.time,
    ) -> None:
        self.container = container
        self.token = token
        self.allowed = set(allowed_chat_ids or [])
        self.poll_timeout = poll_timeout
        self.config_source = config_source
        self._clock = clock
        self._transport: Transport = transport if transport is not None else HttpTransport(token)
        self._offset = 0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        # pending 移除（allow/deny/FIFO 淘汰/TTL）统一经回调发布事件（2.8）
        self._pending = PendingChatRegistry(
            clock=clock,
            on_remove=lambda chat_id: self._publish(
                {"kind": "pending_chat_removed", "chat_id": chat_id}
            ),
        )
        self.last_poll_error: dict[str, str] | None = None  # {"type", "at"}
        self.last_inbound_at: str | None = None

    # ---------- 渠道生命周期（design D4）----------

    def start(self) -> None:
        """幂等启动：已运行直接返回（ChannelManager.start 与热重启双路径安全）。"""
        with self._lock:
            if self.is_running():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._poll_loop, name="telegram-poll", daemon=True)
            self._thread.start()
        logger.info("telegram channel started (allowed chats: %d)", len(self.allowed))

    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def stop(self, timeout: float = 10.0) -> bool:
        """停止轮询并 join 线程（带超时）。返回是否在超时内退出。"""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        return not (thread is not None and thread.is_alive())

    def status_snapshot(self) -> dict[str, Any]:
        """运行状态快照（无 token 内容，可安全进 API 响应）。"""
        return {
            "running": self.is_running(),
            "allowed_chats": sorted(self.allowed),
            "last_poll_error": dict(self.last_poll_error) if self.last_poll_error else None,
            "last_inbound_at": self.last_inbound_at,
        }

    # ---------- pending chat 发现 ----------

    def _publish(self, payload: dict[str, Any]) -> None:
        """向 EventHub 发布 telegram 事件（SSE 实时刷新数据源）。

        payload 绝不含 token；发布失败只告警，绝不影响轮询主流程。
        """
        try:
            self.container.hub.publish("telegram", payload)
        except Exception as exc:  # noqa: BLE001 —— 事件发布是旁路，不拖垮渠道
            logger.warning("telegram event publish failed: %s", type(exc).__name__)

    def pending_snapshot(self) -> list[dict[str, Any]]:
        return self._pending.snapshot()

    def has_pending(self, chat_id: int) -> bool:
        return self._pending.has(chat_id)

    def allow_chat(self, chat_id: int) -> None:
        """授权 chat：移入 allowed 集合并移出 pending（持久化由 TelegramControl 负责）。

        pending 移除事件由注册表 on_remove 回调统一发布。
        """
        self.allowed.add(chat_id)
        self._pending.remove(chat_id)
        logger.info("telegram chat %s allowed", chat_id)

    def deny_chat(self, chat_id: int) -> None:
        self._pending.remove(chat_id)
        logger.info("telegram chat %s denied", chat_id)

    # ---------- 事件推送（格式化 + 发送到允许聊天）----------

    def on_event(self, event: dict[str, Any]) -> None:
        text = self.format_event(event)
        if text is None:
            return
        for chat in self.allowed:
            self._send(chat, text)

    # ---------- 命令轮询 ----------

    def _poll_loop(self) -> None:
        self._register_commands()
        while not self._stop_event.is_set():
            try:
                data = self._transport.get_updates(self._offset, self.poll_timeout)
                self.last_poll_error = None
                for update in data.get("result", []):
                    self._offset = update["update_id"] + 1
                    msg = update.get("message")
                    if msg:
                        self._handle_message(msg)
            except Exception as exc:  # noqa: BLE001 —— 只记异常类型（D6），消息体含 /bot<token>/ 不落日志
                self._record_poll_error(exc)
                self._stop_event.wait(10)

    def _record_poll_error(self, exc: Exception) -> None:
        self.last_poll_error = {"type": type(exc).__name__, "at": _iso(self._clock())}
        logger.warning("telegram poll error #%d: %s", self._offset, type(exc).__name__)

    def _register_commands(self) -> None:
        """启动时注册命令菜单（2.9）：失败仅警告，绝不阻断轮询启动。"""
        register = getattr(self._transport, "set_my_commands", None)
        if register is None:  # fake/旧 transport 无此方法 → 跳过
            return
        try:
            if not register(BOT_COMMANDS):
                logger.warning("telegram setMyCommands rejected by telegram api")
        except Exception as exc:  # noqa: BLE001 —— 只记类型名（D6）
            logger.warning("telegram setMyCommands failed: %s", type(exc).__name__)

    def _handle_message(self, msg: dict[str, Any]) -> None:
        chat = msg.get("chat", {})
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            return
        self.last_inbound_at = _iso(self._clock())
        if chat_id not in self.allowed:
            # 未授权消息：记入待发现列表（有界 + TTL），绝不执行命令（design D3）
            name = _chat_display_name(chat)
            first_seen_at = self._pending.record(chat_id, name)
            logger.info("telegram message from unauthorized chat %s recorded as pending", chat_id)
            if first_seen_at is not None:
                # 事件 payload 形态与前端 TelegramView 契约一致（kind 字段）
                self._publish(
                    {
                        "kind": "pending_chat",
                        "chat": {"chat_id": chat_id, "name": name, "first_seen_at": first_seen_at},
                    }
                )
            return
        text = (msg.get("text") or "").strip()
        reply = self.handle_command(text, str(chat_id))
        if reply is not None:
            self._send(chat_id, reply)

    def handle_command(self, text: str, sender_id: str) -> str | None:
        """命令入口。未授权 sender 返回 None（静默忽略）。

        凭证零经手（2.12）：疑似凭证形态的非命令文本不处理、不回显、不落原文，
        仅回复「请经 WebUI 登录」引导。
        """
        try:
            chat_id = int(sender_id)
        except ValueError:
            return None
        if chat_id not in self.allowed:
            logger.warning("telegram command from unauthorized chat %s ignored", chat_id)
            return None

        text = text or ""
        if not text.startswith("/"):
            if _looks_like_credential(text):
                # 不回显、不落原文日志（只记 chat_id + 形态判定）
                logger.warning("telegram credential-like message from chat %s ignored", chat_id)
                return "🔒 出于安全考虑，Bot 不处理任何凭证（token/密码/验证码）。请经 WebUI 登录完成认证。"
            text = text.strip()
        command = text.split("@")[0].split()[0].lower() if text else ""
        handlers = {
            "/start": self._cmd_help,
            "/help": self._cmd_help,
            "/status": self._cmd_status,
            "/accounts": self._cmd_accounts,
            "/scan": self._cmd_scan,
            "/pause": self._cmd_pause,
            "/resume": self._cmd_resume,
            "/retry_failed": self._cmd_retry_failed,
            "/tasks": self._cmd_tasks,
            "/verify": self._cmd_verify,
            "/scrub": self._cmd_scrub,
            "/settings": self._cmd_settings,
        }
        handler = handlers.get(command)
        if handler is None:
            return f"未知命令：{command}\n发送 /help 查看可用命令。"
        try:
            return handler()
        except Exception as exc:  # noqa: BLE001 —— 命令错误只回异常类型，不泄漏堆栈/消息体
            logger.warning("telegram command %s failed: %s", command, type(exc).__name__)
            return f"命令执行失败：{type(exc).__name__}"

    # ---------- 多账号评估聚合（与 WebUI 同语义：逐库评估 AND 合并）----------

    def _collect_evaluations(self) -> tuple[dict, list[tuple[str, dict]], str | None] | None:
        """(聚合 summary, 逐账号 (display_name, summary), 全局最低校验等级)。

        无多账号装配信息（旧容器/测试桩）时返回 None，调用方退回单运行旧路径。
        """
        order = getattr(self.container, "account_order", None)
        runtimes = getattr(self.container, "account_runtimes", None)
        if not isinstance(order, (list, tuple)) or not isinstance(runtimes, dict) or not order:
            return None
        per_account: list[tuple[str, dict]] = []
        all_summaries: list[dict] = []
        min_verify_level: str | None = None
        for aid in order:
            runtime = runtimes.get(aid)
            evals = []
            if runtime is not None:
                for pointers in (getattr(runtime, "library_runs", None) or {}).values():
                    last = pointers.get("last_scan_run_id")
                    if last is not None:
                        evals.append(
                            self.container.evaluator.evaluate(
                                last, confirmation_run_id=pointers.get("confirmation_run_id")
                            )
                        )
            if not evals:
                evals.append(self.container.evaluator.evaluate(None))
            for e in evals:
                level = getattr(e, "min_verify_level", None)
                if level and (min_verify_level is None or level < min_verify_level):
                    min_verify_level = level
            summaries = [e.summary() for e in evals]
            name = getattr(runtime, "display_name", None) or f"账号 {aid}"
            per_account.append((name, _merge_summaries(summaries, "全部库已验证")))
            all_summaries.extend(summaries)
        return _merge_summaries(all_summaries, "全部账号已验证"), per_account, min_verify_level

    # ---------- 各命令（语义与 REST API 一致）----------

    def _cmd_status(self) -> str:
        from backend.app.metrics import collect_metrics

        collected = self._collect_evaluations()
        if collected is not None:
            c, per_account, _level = collected
        else:
            # 旧路径：单运行指针（测试桩/旧容器兼容）
            c = self.container.evaluator.evaluate(
                self.container.last_scan_run_id,
                confirmation_run_id=self.container.confirmation_run_id,
            ).summary()
            per_account = []
        metrics = collect_metrics(self.container)
        lines = [
            "📊 iCloudPD X 状态",
            f"结论：{c['state_label']}" + (" ✅" if c["complete"] else ""),
            f"Asset 完整率：{_fmt_rate(c['asset_rate'])}（分母 {c['denominators']['assets']}）",
            f"Resource 完整率：{_fmt_rate(c['resource_rate'])}（分母 {c['denominators']['resources']}）",
            f"队列：待处理 {metrics['queue_depth']['pending']} · 重试 {metrics['queue_depth']['retry_wait']}"
            f" · 失败 {metrics['queue_depth']['failed']}",
            f"同步：{'已暂停' if metrics['sync_paused'] else '运行中'}",
        ]
        # 多账号概要（与 WebUI 同语义）
        for name, s in per_account:
            lines.append(f"· {name}：{s['state_label']}" + (" ✅" if s["complete"] else ""))
        return redact_text("\n".join(lines))

    def _cmd_accounts(self) -> str:
        """逐账号进度（2.10）：多账号语义与 WebUI 一致；无多账号装配时诚实说明。"""
        collected = self._collect_evaluations()
        if collected is None:
            return "ℹ️ 当前为单账号部署。发送 /status 查看聚合状态。"
        _aggregate, per_account, _level = collected
        lines = ["👥 逐账号进度："]
        for name, s in per_account:
            lines.append(
                f"· {name}：{s['state_label']}" + (" ✅" if s["complete"] else "")
                + f"（Asset {_fmt_rate(s['asset_rate'])} / Resource {_fmt_rate(s['resource_rate'])}）"
            )
        return redact_text("\n".join(lines))

    def _cmd_verify(self) -> str:
        """完成度 + 校验等级摘要（2.10）。"""
        collected = self._collect_evaluations()
        if collected is not None:
            c, per_account, level = collected
        else:
            c = self.container.evaluator.evaluate(
                self.container.last_scan_run_id,
                confirmation_run_id=self.container.confirmation_run_id,
            ).summary()
            per_account, level = [], None
        factors = c.get("factors") or {}
        lines = [
            "🔬 完成度与校验",
            f"结论：{c['state_label']}" + (" ✅" if c["complete"] else ""),
            f"Asset 完整率：{_fmt_rate(c['asset_rate'])} · Resource 完整率：{_fmt_rate(c['resource_rate'])}",
            f"覆盖判定：{'通过' if factors.get('coverage_ok') else '未通过/未知'}",
            f"校验判定：{'通过' if factors.get('validation_passed') else '未通过/未知'}",
            f"等待认证：{'是（请经 WebUI 重新认证）' if factors.get('waiting_auth') else '否'}",
        ]
        if level:
            lines.append(f"最低校验等级：{level}")
        for name, s in per_account:
            lines.append(f"· {name}：{s['state_label']}" + (" ✅" if s["complete"] else ""))
        return redact_text("\n".join(lines))

    def _cmd_scrub(self) -> str:
        """手动触发完整性校验并回执（2.10）：复用 service 层 trigger_scrub（同步执行）。"""
        result = self.container.trigger_scrub()
        checked = result.get("checked") if isinstance(result, dict) else None
        if isinstance(result, dict):
            lines = [
                "🧪 完整性校验结果：",
                f"· 已检查：{checked}",
                f"· 损坏：{result.get('corrupt')}",
                f"· 磁盘缺失：{result.get('missing')}",
                f"· 修复任务：{result.get('repair_tasks')}",
            ]
            return redact_text("\n".join(lines))
        return redact_text(f"🧪 完整性校验结果：{result}")

    def _cmd_settings(self) -> str:
        """调度设置只读视图（2.10）：与 WebUI settings 白名单同键集。"""
        with self.container.session_factory() as session:
            from sqlalchemy import select

            from backend.app.persistence.models import Setting

            rows = session.scalars(select(Setting)).all()
        parsed: dict = {}
        for r in rows:
            try:
                import json as _json

                parsed[r.key] = _json.loads(r.value)
            except (TypeError, ValueError):
                parsed[r.key] = r.value
        labels = {
            "download_workers": "下载并发",
            "daily_scan_enabled": "每日自动扫描",
            "confirmation_scan_interval_minutes": "确认扫描间隔（分钟）",
            "scrub_interval_days": "完整性校验间隔（天）",
            "min_verify_level": "最低校验等级",
        }
        lines = ["⚙️ 调度设置（只读，修改请经 WebUI）："]
        for key, label in labels.items():
            if key in parsed:
                lines.append(f"· {label}：{parsed[key]}")
        if len(lines) == 1:
            lines.append("·（尚未自定义任何设置，全部为默认值）")
        return redact_text("\n".join(lines))

    def _cmd_scan(self) -> str:
        # start_scan 现返回 {account:library: run_id}（多账号语义）；适配 dict 契约
        results = self.container.start_scan()
        if results is None:
            return "⟳ 已有扫描进行中（并发扫描自动合并）。"
        run_ids = sorted(set(results.values()))
        if not run_ids:
            return "⟳ 扫描已启动，但当前备份范围内没有可扫描的库。"
        ids = " ".join(f"#{rid}" for rid in run_ids)
        suffix = "" if len(run_ids) == 1 else f"（共 {len(run_ids)} 个库）"
        return f"⟳ 全量扫描已启动：run {ids}{suffix}。完成后会在此通知。"

    def _cmd_pause(self) -> str:
        self.container.sync_control.set_paused(True)
        return "⏸ 同步已暂停。发送 /resume 恢复。"

    def _cmd_resume(self) -> str:
        self.container.sync_control.set_paused(False)
        return "▶️ 同步已恢复。"

    def _cmd_retry_failed(self) -> str:
        count = self.container.queue.retry_all_failed()
        return f"↻ 已重新入队 {count} 个失败任务。"

    def _cmd_tasks(self) -> str:
        with self.container.session_factory() as session:
            from sqlalchemy import select

            from backend.app.persistence.models import SyncTask

            rows = session.scalars(
                select(SyncTask)
                .where(SyncTask.state.in_(["FAILED", "RETRY_WAIT", "AUTH_REQUIRED"]))
                .order_by(SyncTask.id)
                .limit(10)
            ).all()
        if not rows:
            return "✅ 无失败/等待任务。"
        lines = ["最近的问题任务："]
        for t in rows:
            lines.append(f"  #{t.id} {t.state} · {t.last_error_code or '—'}")
        lines.append(f"（共 {len(rows)} 条，发送 /retry_failed 全部重试）")
        return "\n".join(lines)

    def _cmd_help(self) -> str:
        return (
            "iCloudPD X 远程控制\n"
            "/status — 备份状态与完整率\n"
            "/accounts — 逐账号备份进度\n"
            "/verify — 完成度与校验等级摘要\n"
            "/scan — 触发全量扫描\n"
            "/pause / /resume — 暂停/恢复同步\n"
            "/retry_failed — 重试全部失败任务\n"
            "/tasks — 查看失败/等待任务\n"
            "/scrub — 手动触发完整性校验\n"
            "/settings — 查看调度设置（只读）\n"
            "/help — 本帮助\n"
            "🔒 登录与凭证仅经 WebUI，Bot 不接受任何 token/密码/验证码。"
        )

    # ---------- 发送 ----------

    def _send(self, chat_id: int, text: str) -> bool:
        try:
            return bool(self._transport.send_message(chat_id, text))
        except Exception as exc:  # noqa: BLE001 —— 只记异常类型（D6）：requests 异常消息含 /bot<token>/
            logger.warning("telegram sendMessage failed: %s", type(exc).__name__)
            return False

    def send_test_message(self, chat_id: int, text: str) -> bool:
        """测试消息入口（POST /telegram/test）：返回明确成功/失败。"""
        return self._send(chat_id, text)
