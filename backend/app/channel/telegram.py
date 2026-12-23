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

import json
import logging
import os
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import requests
from requests.utils import select_proxy

from backend.app.channel.base import InteractiveChannel
from backend.app.observability.redaction import mask_username, redact_text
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

# 轮询失败重试：指数退避（10s → 20s → 40s → 60s 封顶），成功即复位。
# 过去是固定 10s 无退避：断网/需代理的网络里每 10s 刷一条告警且无节奏；
# 有界退避既保留自动恢复（网络/代理恢复后下一次 getUpdates 即接续，offset 不丢），
# 又不再刷屏。等待经 _stop_event.wait，stop() 仍即时响应。
POLL_RETRY_BASE_S = 10.0
POLL_RETRY_MAX_S = 60.0

# 命令菜单全集（不含任何登录类命令：登录与凭证仅经 WebUI）
BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "status", "description": "备份状态与完整率"},
    {"command": "accounts", "description": "逐账号备份进度"},
    {"command": "tasks", "description": "失败/等待任务"},
    {"command": "scan", "description": "触发全量扫描"},
    {"command": "pause", "description": "暂停备份"},
    {"command": "resume", "description": "恢复备份"},
    {"command": "retry_failed", "description": "重试全部失败任务"},
    {"command": "verify", "description": "完成度与校验等级摘要"},
    {"command": "scrub", "description": "手动触发完整性校验"},
    {"command": "settings", "description": "调度设置（只读）"},
    {"command": "help", "description": "帮助（登录仅限 WebUI）"},
]

# 命令菜单说明跟随 WebUI 语种（ui_language 设置）；缺省/非法 → zh-Hans。
# 命令名本身保持不变（跨语言稳定的机器人接口），仅描述文字本地化。
BOT_COMMANDS_I18N: dict[str, list[dict[str, str]]] = {
    "zh-Hans": BOT_COMMANDS,
    "zh-Hant": [
        {"command": "status", "description": "備份狀態與完整率"},
        {"command": "accounts", "description": "逐帳號備份進度"},
        {"command": "tasks", "description": "失敗/等待任務"},
        {"command": "scan", "description": "觸發全量掃描"},
        {"command": "pause", "description": "暫停備份"},
        {"command": "resume", "description": "恢復備份"},
        {"command": "retry_failed", "description": "重試全部失敗任務"},
        {"command": "verify", "description": "完成度與校驗等級摘要"},
        {"command": "scrub", "description": "手動觸發完整性校驗"},
        {"command": "settings", "description": "排程設定（唯讀）"},
        {"command": "help", "description": "說明（登入僅限 WebUI）"},
    ],
    "en": [
        {"command": "status", "description": "Backup status & completeness"},
        {"command": "accounts", "description": "Per-account backup progress"},
        {"command": "tasks", "description": "Failed / waiting tasks"},
        {"command": "scan", "description": "Trigger full scan"},
        {"command": "pause", "description": "Pause backup"},
        {"command": "resume", "description": "Resume backup"},
        {"command": "retry_failed", "description": "Retry all failed tasks"},
        {"command": "verify", "description": "Completeness & verify-level summary"},
        {"command": "scrub", "description": "Run integrity scrub manually"},
        {"command": "settings", "description": "Schedule settings (read-only)"},
        {"command": "help", "description": "Help (login is WebUI-only)"},
    ],
    "ja": [
        {"command": "status", "description": "バックアップ状態と完全率"},
        {"command": "accounts", "description": "アカウント別バックアップ進捗"},
        {"command": "tasks", "description": "失敗/待ちタスク"},
        {"command": "scan", "description": "フルスキャンを実行"},
        {"command": "pause", "description": "バックアップを一時停止"},
        {"command": "resume", "description": "バックアップを再開"},
        {"command": "retry_failed", "description": "失敗タスクを再試行"},
        {"command": "verify", "description": "完成度と検証レベルの概要"},
        {"command": "scrub", "description": "整合性チェックを手動実行"},
        {"command": "settings", "description": "スケジュール設定（読み取り専用）"},
        {"command": "help", "description": "ヘルプ（ログインはWebUIのみ）"},
    ],
    "ko": [
        {"command": "status", "description": "백업 상태 및 완전도"},
        {"command": "accounts", "description": "계정별 백업 진행 상황"},
        {"command": "tasks", "description": "실패/대기 작업"},
        {"command": "scan", "description": "전체 스캔 실행"},
        {"command": "pause", "description": "백업 일시중지"},
        {"command": "resume", "description": "백업 재개"},
        {"command": "retry_failed", "description": "실패 작업 모두 재시도"},
        {"command": "verify", "description": "완성도·검증 수준 요약"},
        {"command": "scrub", "description": "무결성 검사 수동 실행"},
        {"command": "settings", "description": "스케줄 설정(읽기 전용)"},
        {"command": "help", "description": "도움말(로그인은 WebUI만)"},
    ],
}


def bot_commands_for(language: str) -> list[dict[str, str]]:
    """按语言取命令菜单；缺省/未收录 → 简体中文。"""
    return BOT_COMMANDS_I18N.get(language, BOT_COMMANDS)


# ---------- 命令回复 / 事件推送文案（跟随 ui_language，缺省回退 zh-Hans）----------

_TG_STRINGS: dict[str, dict[str, str]] = {
    "zh-Hans": {
        "credential_refused": "🔒 出于安全考虑，Bot 不处理任何凭证（token/密码/验证码）。请经 WebUI 登录完成认证。",
        "unknown_cmd": "未知命令：{cmd}\n发送 /help 查看可用命令。",
        "cmd_failed": "命令执行失败：{err}",
        "account_name": "账号 {aid}",
        "libs_verified": "全部库已验证",
        "accounts_verified": "全部账号已验证",
        "st_title": "📊 iCloudPD X 状态",
        "conclusion": "结论：{label}{ok}",
        "st_asset": "Asset 完整率：{rate}（分母 {n}）",
        "st_resource": "Resource 完整率：{rate}（分母 {n}）",
        "st_queue": "队列：待处理 {p} · 重试 {r} · 失败 {f}",
        "st_sync": "备份：{state}",
        "st_bytes": "已下载体积：{have} / {total}",
        "st_last_scan": "最近成功扫描：{time}",
        "st_scan_live": "扫描进行中：已 {pages} 页 · 累计 {obs} 项",
        "sync_paused": "已暂停",
        "sync_running": "运行中",
        "acc_title": "👥 逐账号进度：",
        "acc_line": "· {name}：{label}{ok}（Asset {a} / Resource {r}）",
        "acc_line_short": "· {name}：{label}{ok}",
        "acc_single": "ℹ️ 当前为单账号部署。发送 /status 查看聚合状态。",
        "v_title": "🔬 完成度与校验",
        "v_rates": "Asset 完整率：{a} · Resource 完整率：{r}",
        "v_coverage": "覆盖判定：{v}",
        "v_validation": "校验判定：{v}",
        "v_auth": "等待认证：{v}",
        "v_min_level": "最低校验等级：{level}",
        "verdict_pass": "通过",
        "verdict_fail": "未通过/未知",
        "yes_reauth": "是（请经 WebUI 重新认证）",
        "no_label": "否",
        "sc_result": "🧪 完整性校验结果：",
        "sc_checked": "已检查",
        "sc_corrupt": "损坏",
        "sc_missing": "磁盘缺失",
        "sc_repair": "修复任务",
        "set_title": "⚙️ 调度设置（只读，修改请经 WebUI）：",
        "set_empty": "·（尚未自定义任何设置，全部为默认值）",
        "set_download_workers": "下载并发",
        "set_daily_scan": "每日自动扫描",
        "set_confirm": "确认扫描间隔（分钟）",
        "set_scrub": "完整性校验间隔（天）",
        "set_min_verify": "最低校验等级",
        "set_photo_size": "照片版本",
        "scan_running": "⟳ 已有扫描进行中（并发扫描自动合并）。",
        "scan_no_targets": "⟳ 扫描已启动，但当前备份范围内没有可扫描的库。",
        "scan_started": "⟳ 全量扫描已启动：run {ids}{suffix}。完成后会在此通知。",
        "scan_multi": "（共 {n} 个库）",
        "paused": "⏸ 备份已暂停。发送 /resume 恢复。",
        "resumed": "▶️ 备份已恢复。",
        "retried": "↻ 已重新入队 {n} 个失败任务。",
        "tasks_none": "✅ 无失败/等待任务。",
        "tasks_title": "最近的问题任务：",
        "tasks_footer": "（共 {n} 条，发送 /retry_failed 全部重试）",
        "help": (
            "iCloudPD X 远程控制\n"
            "/status — 备份状态与完整率\n"
            "/accounts — 逐账号备份进度\n"
            "/verify — 完成度与校验等级摘要\n"
            "/scan — 触发全量扫描\n"
            "/pause / /resume — 暂停/恢复备份\n"
            "/retry_failed — 重试全部失败任务\n"
            "/tasks — 查看失败/等待任务\n"
            "/scrub — 手动触发完整性校验\n"
            "/settings — 查看调度设置（只读）\n"
            "/help — 本帮助\n"
            "🔒 登录与凭证仅经 WebUI，Bot 不接受任何 token/密码/验证码。"
        ),
        "ev_task_ok": "✅ 任务 #{id} → {state}",
        "ev_task_fail": "❌ 任务 #{id} → {state}{detail}",
        "ev_scan_done": "⟳ 扫描 #{id} 完成：{state} / 覆盖 {coverage}",
        "ev_auth": "🔑 {msg}",
        "ev_auth_default": "需要重新认证（WebUI → iCloud 认证）",
        "ev_verify": "✓ 校验完成：{summary}",
        "tg_scan_head": "⟳ 扫描进行中：run #{run}",
        "tg_scan_expected": " · 云端计数 {n}",
        "tg_scan_pages": "已扫 {n} 页",
        "sd_title": "✅ 扫描完成：run #{id} · 用时 {dur}",
        "sd_title_failed": "❌ 扫描失败：run #{id} · 用时 {dur}",
        "sd_match": "观察到 {obs} 项 = 云端计数 {cloud} ✓ 一致",
        "sd_mismatch": "观察到 {obs} 项 ≠ 云端计数 {cloud} ⚠️ 不一致",
        "sd_new": "新增 {n} 项 · 预计占用 {size}",
        "sd_new_zero": "无新增资产",
        "sd_dup": "去重合并 {n} 项",
        "sd_problems": "问题 {n} 条：",
        "sd_problem_item": "· [{sev}] {code}：{detail}",
        "sd_more_problems": "（另有 {n} 条，详见 WebUI 扫描页）",
        "sd_manifest": "覆盖 {coverage} · manifest {digest}",
        "sd_error": "错误：{code}",
        "sd_next": "下一步：开始备份即可下载新内容",
        "sd_verified": "🏆 已验证备份：当前结论「{label}」——范围、时间点与校验等级全部达标",
        "dur_sec": "{n} 秒",
        "dur_min_sec": "{m} 分 {s} 秒",
        "tg_scan_page_line": "第 {page} 页：本页 {page_items} 项，累计 {total} 项（云端计数 {cloud}）",
        "tg_scan_page_line_nocloud": "第 {page} 页：本页 {page_items} 项，累计 {total} 项",
        "tg_scan_observed": "发现 {n} 项",
        "tg_scan_problems": "问题 {n} 条",
        "tg_sync_start": "⇣ 备份开始",
        "tg_sync_pending": "待处理 {n}",
        "tg_sync_progress": "⇣ 备份进行中 · 本次成功 {n}",
        "tg_sync_failed": "失败 {n}",
        "tg_sync_retry": "重试等待 {n}",
        "tg_sync_downloading": "下载中 {n}",
        "tg_sync_done": "✅ 备份完成：成功 {ok} · 失败 {fail}",
        "tg_sync_auth": " · 需认证 {n}（重新认证后可继续）",
        "stl_downloading": "下载中",
        "stl_waiting_retry": "等待重试",
        "stl_has_failures": "存在失败",
        "stl_waiting_auth": "等待认证",
        "stl_coverage_unknown": "覆盖不确定",
        "stl_verified": "已验证备份",
    },
    "en": {
        "credential_refused": "🔒 For security, the bot never handles credentials (tokens/passwords/codes). Please sign in via the WebUI.",
        "unknown_cmd": "Unknown command: {cmd}\nSend /help to see available commands.",
        "cmd_failed": "Command failed: {err}",
        "account_name": "Account {aid}",
        "libs_verified": "All libraries verified",
        "accounts_verified": "All accounts verified",
        "st_title": "📊 iCloudPD X status",
        "conclusion": "Conclusion: {label}{ok}",
        "st_asset": "Asset completeness: {rate} (denominator {n})",
        "st_resource": "Resource completeness: {rate} (denominator {n})",
        "st_queue": "Queue: pending {p} · retrying {r} · failed {f}",
        "st_sync": "Backup: {state}",
        "st_bytes": "Downloaded: {have} / {total}",
        "st_last_scan": "Last successful scan: {time}",
        "st_scan_live": "Scan in progress: {pages} pages · {obs} items so far",
        "sync_paused": "paused",
        "sync_running": "running",
        "acc_title": "👥 Per-account progress:",
        "acc_line": "· {name}: {label}{ok} (Asset {a} / Resource {r})",
        "acc_line_short": "· {name}: {label}{ok}",
        "acc_single": "ℹ️ Single-account deployment. Send /status for the aggregate status.",
        "v_title": "🔬 Completeness & verification",
        "v_rates": "Asset completeness: {a} · Resource completeness: {r}",
        "v_coverage": "Coverage verdict: {v}",
        "v_validation": "Validation verdict: {v}",
        "v_auth": "Waiting for auth: {v}",
        "v_min_level": "Minimum verify level: {level}",
        "verdict_pass": "passed",
        "verdict_fail": "not passed/unknown",
        "yes_reauth": "yes (please re-authenticate via the WebUI)",
        "no_label": "no",
        "sc_result": "🧪 Integrity scrub result:",
        "sc_checked": "checked",
        "sc_corrupt": "corrupt",
        "sc_missing": "missing on disk",
        "sc_repair": "repair tasks",
        "set_title": "⚙️ Schedule settings (read-only; edit via the WebUI):",
        "set_empty": "· (no settings customized yet; all defaults)",
        "set_download_workers": "Download workers",
        "set_daily_scan": "Daily auto scan",
        "set_confirm": "Confirmation scan interval (minutes)",
        "set_scrub": "Integrity scrub interval (days)",
        "set_min_verify": "Minimum verify level",
        "set_photo_size": "Photo sizes",
        "scan_running": "⟳ A scan is already running (concurrent scans merge automatically).",
        "scan_no_targets": "⟳ Scan started, but no libraries are in the current backup scope.",
        "scan_started": "⟳ Full scan started: run {ids}{suffix}. You will be notified here when it finishes.",
        "scan_multi": " ({n} libraries)",
        "paused": "⏸ Backup paused. Send /resume to continue.",
        "resumed": "▶️ Backup resumed.",
        "retried": "↻ Re-enqueued {n} failed tasks.",
        "tasks_none": "✅ No failed/waiting tasks.",
        "tasks_title": "Recent problem tasks:",
        "tasks_footer": " ({n} shown; send /retry_failed to retry all)",
        "help": (
            "iCloudPD X remote control\n"
            "/status — backup status & completeness\n"
            "/accounts — per-account backup progress\n"
            "/verify — completeness & verify-level summary\n"
            "/scan — trigger full scan\n"
            "/pause / /resume — pause/resume backup\n"
            "/retry_failed — retry all failed tasks\n"
            "/tasks — failed/waiting tasks\n"
            "/scrub — run integrity scrub manually\n"
            "/settings — view schedule settings (read-only)\n"
            "/help — this help\n"
            "🔒 Sign-in and credentials are WebUI-only; the bot never accepts tokens/passwords/codes."
        ),
        "ev_task_ok": "✅ Task #{id} → {state}",
        "ev_task_fail": "❌ Task #{id} → {state}{detail}",
        "ev_scan_done": "⟳ Scan #{id} finished: {state} / coverage {coverage}",
        "ev_auth": "🔑 {msg}",
        "ev_auth_default": "Re-authentication required (WebUI → iCloud sign-in)",
        "ev_verify": "✓ Scrub finished: {summary}",
        "tg_scan_head": "⟳ Scan in progress: run #{run}",
        "tg_scan_expected": " · cloud count {n}",
        "tg_scan_pages": "{n} pages scanned",
        "sd_title": "✅ Scan finished: run #{id} · took {dur}",
        "sd_title_failed": "❌ Scan failed: run #{id} · took {dur}",
        "sd_match": "Observed {obs} items = cloud count {cloud} ✓ consistent",
        "sd_mismatch": "Observed {obs} items ≠ cloud count {cloud} ⚠️ inconsistent",
        "sd_new": "{n} new items · est. {size}",
        "sd_new_zero": "No new assets",
        "sd_dup": "{n} duplicates merged",
        "sd_problems": "{n} problems:",
        "sd_problem_item": "· [{sev}] {code}: {detail}",
        "sd_more_problems": "({n} more, see the WebUI scans page)",
        "sd_manifest": "coverage {coverage} · manifest {digest}",
        "sd_error": "error: {code}",
        "sd_next": "Next: press Start backup in the WebUI to download new content",
        "sd_verified": "🏆 Verified backup: verdict '{label}' — scope, point-in-time and verification level all satisfied",
        "dur_sec": "{n}s",
        "dur_min_sec": "{m}m {s}s",
        "tg_scan_page_line": "Page {page}: {page_items} items on this page, {total} cumulative (cloud count {cloud})",
        "tg_scan_page_line_nocloud": "Page {page}: {page_items} items on this page, {total} cumulative",
        "tg_scan_observed": "{n} items found",
        "tg_scan_problems": "{n} problems",
        "tg_sync_start": "⇣ Backup started",
        "tg_sync_pending": "{n} pending",
        "tg_sync_progress": "⇣ Backup in progress · {n} done this run",
        "tg_sync_failed": "{n} failed",
        "tg_sync_retry": "{n} awaiting retry",
        "tg_sync_downloading": "{n} downloading",
        "tg_sync_done": "✅ Backup finished: {ok} succeeded · {fail} failed",
        "tg_sync_auth": " · {n} need re-auth (resume after signing in)",
        "stl_downloading": "Downloading",
        "stl_waiting_retry": "Waiting for retry",
        "stl_has_failures": "Failures present",
        "stl_waiting_auth": "Waiting for auth",
        "stl_coverage_unknown": "Coverage uncertain",
        "stl_verified": "Verified backup",
    },
    "zh-Hant": {
        "credential_refused": "🔒 基於安全考量，Bot 不處理任何憑證（token/密碼/驗證碼）。請經 WebUI 登入完成認證。",
        "unknown_cmd": "未知命令：{cmd}\n發送 /help 查看可用命令。",
        "cmd_failed": "命令執行失敗：{err}",
        "account_name": "帳號 {aid}",
        "libs_verified": "全部庫已驗證",
        "accounts_verified": "全部帳號已驗證",
        "st_title": "📊 iCloudPD X 狀態",
        "conclusion": "結論：{label}{ok}",
        "st_asset": "Asset 完整率：{rate}（分母 {n}）",
        "st_resource": "Resource 完整率：{rate}（分母 {n}）",
        "st_queue": "佇列：待處理 {p} · 重試 {r} · 失敗 {f}",
        "st_sync": "備份：{state}",
        "st_bytes": "已下載體積：{have} / {total}",
        "st_last_scan": "最近成功掃描：{time}",
        "st_scan_live": "掃描進行中：已 {pages} 頁 · 累計 {obs} 項",
        "sync_paused": "已暫停",
        "sync_running": "執行中",
        "acc_title": "👥 逐帳號進度：",
        "acc_line": "· {name}：{label}{ok}（Asset {a} / Resource {r}）",
        "acc_line_short": "· {name}：{label}{ok}",
        "acc_single": "ℹ️ 目前為單帳號部署。發送 /status 查看聚合狀態。",
        "v_title": "🔬 完成度與校驗",
        "v_rates": "Asset 完整率：{a} · Resource 完整率：{r}",
        "v_coverage": "覆蓋判定：{v}",
        "v_validation": "校驗判定：{v}",
        "v_auth": "等待認證：{v}",
        "v_min_level": "最低校驗等級：{level}",
        "verdict_pass": "通過",
        "verdict_fail": "未通過/未知",
        "yes_reauth": "是（請經 WebUI 重新認證）",
        "no_label": "否",
        "sc_result": "🧪 完整性校驗結果：",
        "sc_checked": "已檢查",
        "sc_corrupt": "損壞",
        "sc_missing": "磁碟缺失",
        "sc_repair": "修復任務",
        "set_title": "⚙️ 排程設定（唯讀，修改請經 WebUI）：",
        "set_empty": "·（尚未自訂任何設定，全部為預設值）",
        "set_download_workers": "下載並發",
        "set_daily_scan": "每日自動掃描",
        "set_confirm": "確認掃描間隔（分鐘）",
        "set_scrub": "完整性校驗間隔（天）",
        "set_min_verify": "最低校驗等級",
        "set_photo_size": "照片版本",
        "scan_running": "⟳ 已有掃描進行中（並發掃描自動合併）。",
        "scan_no_targets": "⟳ 掃描已啟動，但目前備份範圍內沒有可掃描的庫。",
        "scan_started": "⟳ 全量掃描已啟動：run {ids}{suffix}。完成後會在此通知。",
        "scan_multi": "（共 {n} 個庫）",
        "paused": "⏸ 備份已暫停。發送 /resume 恢復。",
        "resumed": "▶️ 備份已恢復。",
        "retried": "↻ 已重新入列 {n} 個失敗任務。",
        "tasks_none": "✅ 無失敗/等待任務。",
        "tasks_title": "最近的問題任務：",
        "tasks_footer": "（共 {n} 條，發送 /retry_failed 全部重試）",
        "help": (
            "iCloudPD X 遠端控制\n"
            "/status — 備份狀態與完整率\n"
            "/accounts — 逐帳號備份進度\n"
            "/verify — 完成度與校驗等級摘要\n"
            "/scan — 觸發全量掃描\n"
            "/pause / /resume — 暫停/恢復備份\n"
            "/retry_failed — 重試全部失敗任務\n"
            "/tasks — 查看失敗/等待任務\n"
            "/scrub — 手動觸發完整性校驗\n"
            "/settings — 查看排程設定（唯讀）\n"
            "/help — 本說明\n"
            "🔒 登入與憑證僅經 WebUI，Bot 不接受任何 token/密碼/驗證碼。"
        ),
        "ev_task_ok": "✅ 任務 #{id} → {state}",
        "ev_task_fail": "❌ 任務 #{id} → {state}{detail}",
        "ev_scan_done": "⟳ 掃描 #{id} 完成：{state} / 覆蓋 {coverage}",
        "ev_auth": "🔑 {msg}",
        "ev_auth_default": "需要重新認證（WebUI → iCloud 登入）",
        "ev_verify": "✓ 校驗完成：{summary}",
        "tg_scan_head": "⟳ 掃描進行中：run #{run}",
        "tg_scan_expected": " · 雲端計數 {n}",
        "tg_scan_pages": "已掃 {n} 頁",
        "sd_title": "✅ 掃描完成：run #{id} · 用時 {dur}",
        "sd_title_failed": "❌ 掃描失敗：run #{id} · 用時 {dur}",
        "sd_match": "觀察到 {obs} 項 = 雲端計數 {cloud} ✓ 一致",
        "sd_mismatch": "觀察到 {obs} 項 ≠ 雲端計數 {cloud} ⚠️ 不一致",
        "sd_new": "新增 {n} 項 · 預計佔用 {size}",
        "sd_new_zero": "無新增資產",
        "sd_dup": "去重合併 {n} 項",
        "sd_problems": "問題 {n} 條：",
        "sd_problem_item": "· [{sev}] {code}：{detail}",
        "sd_more_problems": "（另有 {n} 條，詳見 WebUI 掃描頁）",
        "sd_manifest": "覆蓋 {coverage} · manifest {digest}",
        "sd_error": "錯誤：{code}",
        "sd_next": "下一步：開始備份即可下載新內容",
        "sd_verified": "🏆 已驗證備份：當前結論「{label}」——範圍、時間點與校驗等級全部達標",
        "dur_sec": "{n} 秒",
        "dur_min_sec": "{m} 分 {s} 秒",
        "tg_scan_page_line": "第 {page} 頁：本頁 {page_items} 項，累計 {total} 項（雲端計數 {cloud}）",
        "tg_scan_page_line_nocloud": "第 {page} 頁：本頁 {page_items} 項，累計 {total} 項",
        "tg_scan_observed": "發現 {n} 項",
        "tg_scan_problems": "問題 {n} 條",
        "tg_sync_start": "⇣ 備份開始",
        "tg_sync_pending": "待處理 {n}",
        "tg_sync_progress": "⇣ 備份進行中 · 本次成功 {n}",
        "tg_sync_failed": "失敗 {n}",
        "tg_sync_retry": "重試等待 {n}",
        "tg_sync_downloading": "下載中 {n}",
        "tg_sync_done": "✅ 備份完成：成功 {ok} · 失敗 {fail}",
        "tg_sync_auth": " · 需認證 {n}（重新認證後可繼續）",
        "stl_downloading": "下載中",
        "stl_waiting_retry": "等待重試",
        "stl_has_failures": "存在失敗",
        "stl_waiting_auth": "等待認證",
        "stl_coverage_unknown": "覆蓋不確定",
        "stl_verified": "已驗證備份",
    },
    "ja": {
        "credential_refused": "🔒 セキュリティのため、Botは認証情報（トークン/パスワード/コード）を扱いません。WebUIからログインしてください。",
        "unknown_cmd": "不明なコマンド：{cmd}\n/help で利用可能なコマンドを確認できます。",
        "cmd_failed": "コマンド実行失敗：{err}",
        "account_name": "アカウント {aid}",
        "libs_verified": "全ライブラリ検証済み",
        "accounts_verified": "全アカウント検証済み",
        "st_title": "📊 iCloudPD X 状態",
        "conclusion": "結論：{label}{ok}",
        "st_asset": "Asset 完全率：{rate}（分母 {n}）",
        "st_resource": "Resource 完全率：{rate}（分母 {n}）",
        "st_queue": "キュー：待機 {p} · 再試行 {r} · 失敗 {f}",
        "st_sync": "バックアップ：{state}",
        "st_bytes": "ダウンロード済み：{have} / {total}",
        "st_last_scan": "最後の成功スキャン：{time}",
        "st_scan_live": "スキャン中：{pages} ページ · 累計 {obs} 件",
        "sync_paused": "一時停止中",
        "sync_running": "実行中",
        "acc_title": "👥 アカウント別進捗：",
        "acc_line": "· {name}：{label}{ok}（Asset {a} / Resource {r}）",
        "acc_line_short": "· {name}：{label}{ok}",
        "acc_single": "ℹ️ 単一アカウント構成です。/status で集計状態を確認できます。",
        "v_title": "🔬 完成度と検証",
        "v_rates": "Asset 完全率：{a} · Resource 完全率：{r}",
        "v_coverage": "カバレッジ判定：{v}",
        "v_validation": "検証判定：{v}",
        "v_auth": "認証待ち：{v}",
        "v_min_level": "最低検証レベル：{level}",
        "verdict_pass": "合格",
        "verdict_fail": "不合格/不明",
        "yes_reauth": "はい（WebUIで再認証してください）",
        "no_label": "いいえ",
        "sc_result": "🧪 整合性チェック結果：",
        "sc_checked": "検査済み",
        "sc_corrupt": "破損",
        "sc_missing": "ディスク欠落",
        "sc_repair": "修復タスク",
        "set_title": "⚙️ スケジュール設定（読み取り専用、変更はWebUIから）：",
        "set_empty": "·（設定は未カスタマイズ、すべて既定値）",
        "set_download_workers": "ダウンロード並列数",
        "set_daily_scan": "毎日自動スキャン",
        "set_confirm": "確認スキャン間隔（分）",
        "set_scrub": "整合性チェック間隔（日）",
        "set_min_verify": "最低検証レベル",
        "set_photo_size": "写真バージョン",
        "scan_running": "⟳ スキャンが既に実行中です（同時実行は自動マージ）。",
        "scan_no_targets": "⟳ スキャンを開始しましたが、対象ライブラリがありません。",
        "scan_started": "⟳ フルスキャン開始：run {ids}{suffix}。完了時にここへ通知します。",
        "scan_multi": "（計 {n} ライブラリ）",
        "paused": "⏸ バックアップを一時停止しました。/resume で再開します。",
        "resumed": "▶️ バックアップを再開しました。",
        "retried": "↻ 失敗タスク {n} 件を再キューしました。",
        "tasks_none": "✅ 失敗/待ちタスクはありません。",
        "tasks_title": "最近の問題タスク：",
        "tasks_footer": "（計 {n} 件。/retry_failed で全件再試行）",
        "help": (
            "iCloudPD X リモート操作\n"
            "/status — バックアップ状態と完全率\n"
            "/accounts — アカウント別バックアップ進捗\n"
            "/verify — 完成度と検証レベル概要\n"
            "/scan — フルスキャンを実行\n"
            "/pause / /resume — バックアップの一時停止/再開\n"
            "/retry_failed — 失敗タスクを再試行\n"
            "/tasks — 失敗/待ちタスクを表示\n"
            "/scrub — 整合性チェックを手動実行\n"
            "/settings — スケジュール設定を表示（読み取り専用）\n"
            "/help — このヘルプ\n"
            "🔒 ログインと認証情報はWebUIのみ。Botはトークン/パスワード/コードを受け付けません。"
        ),
        "ev_task_ok": "✅ タスク #{id} → {state}",
        "ev_task_fail": "❌ タスク #{id} → {state}{detail}",
        "ev_scan_done": "⟳ スキャン #{id} 完了：{state} / カバレッジ {coverage}",
        "ev_auth": "🔑 {msg}",
        "ev_auth_default": "再認証が必要です（WebUI → iCloud ログイン）",
        "ev_verify": "✓ 検証完了：{summary}",
        "tg_scan_head": "⟳ スキャン中：run #{run}",
        "tg_scan_expected": " · クラウド件数 {n}",
        "tg_scan_pages": "{n} ページ走査",
        "sd_title": "✅ スキャン完了：run #{id} · 所要時間 {dur}",
        "sd_title_failed": "❌ スキャン失敗：run #{id} · 所要時間 {dur}",
        "sd_match": "観測 {obs} 件 = クラウド計数 {cloud} ✓ 一致",
        "sd_mismatch": "観測 {obs} 件 ≠ クラウド計数 {cloud} ⚠️ 不一致",
        "sd_new": "新規 {n} 件 · 推定サイズ {size}",
        "sd_new_zero": "新規アセットなし",
        "sd_dup": "重複 {n} 件をマージ",
        "sd_problems": "問題 {n} 件：",
        "sd_problem_item": "· [{sev}] {code}：{detail}",
        "sd_more_problems": "（他 {n} 件は WebUI のスキャンページで確認）",
        "sd_manifest": "カバレッジ {coverage} · manifest {digest}",
        "sd_error": "エラー：{code}",
        "sd_next": "次：「バックアップを開始」すると新規コンテンツをダウンロードします",
        "sd_verified": "🏆 検証済みバックアップ：現在の判定「{label}」——範囲・時点・検証レベルすべて達成",
        "dur_sec": "{n} 秒",
        "dur_min_sec": "{m} 分 {s} 秒",
        "tg_scan_page_line": "{page} ページ目：このページ {page_items} 件、累計 {total} 件（クラウド計数 {cloud}）",
        "tg_scan_page_line_nocloud": "{page} ページ目：このページ {page_items} 件、累計 {total} 件",
        "tg_scan_observed": "{n} 件検出",
        "tg_scan_problems": "問題 {n} 件",
        "tg_sync_start": "⇣ バックアップ開始",
        "tg_sync_pending": "待機 {n}",
        "tg_sync_progress": "⇣ バックアップ中 · 今回成功 {n}",
        "tg_sync_failed": "失敗 {n}",
        "tg_sync_retry": "再試行待ち {n}",
        "tg_sync_downloading": "ダウンロード中 {n}",
        "tg_sync_done": "✅ バックアップ完了：成功 {ok} · 失敗 {fail}",
        "tg_sync_auth": " · 要認証 {n}（再認証後に継続可）",
        "stl_downloading": "ダウンロード中",
        "stl_waiting_retry": "再試行待ち",
        "stl_has_failures": "失敗あり",
        "stl_waiting_auth": "認証待ち",
        "stl_coverage_unknown": "カバレッジ不明",
        "stl_verified": "検証済みバックアップ",
    },
    "ko": {
        "credential_refused": "🔒 보안상 Bot은 자격 증명(토큰/비밀번호/코드)을 처리하지 않습니다. WebUI에서 로그인해 주세요.",
        "unknown_cmd": "알 수 없는 명령: {cmd}\n/help 를 보내면 사용 가능한 명령을 볼 수 있습니다.",
        "cmd_failed": "명령 실행 실패: {err}",
        "account_name": "계정 {aid}",
        "libs_verified": "모든 라이브러리 검증됨",
        "accounts_verified": "모든 계정 검증됨",
        "st_title": "📊 iCloudPD X 상태",
        "conclusion": "결론: {label}{ok}",
        "st_asset": "Asset 완전도: {rate} (분모 {n})",
        "st_resource": "Resource 완전도: {rate} (분모 {n})",
        "st_queue": "대기열: 대기 {p} · 재시도 {r} · 실패 {f}",
        "st_sync": "백업: {state}",
        "st_bytes": "다운로드 용량: {have} / {total}",
        "st_last_scan": "마지막 성공 스캔: {time}",
        "st_scan_live": "스캔 진행 중: {pages}페이지 · 누적 {obs}건",
        "sync_paused": "일시중지",
        "sync_running": "실행 중",
        "acc_title": "👥 계정별 진행 상황:",
        "acc_line": "· {name}: {label}{ok} (Asset {a} / Resource {r})",
        "acc_line_short": "· {name}: {label}{ok}",
        "acc_single": "ℹ️ 단일 계정 배포입니다. /status 로 집계 상태를 확인하세요.",
        "v_title": "🔬 완성도 및 검증",
        "v_rates": "Asset 완전도: {a} · Resource 완전도: {r}",
        "v_coverage": "커버리지 판정: {v}",
        "v_validation": "검증 판정: {v}",
        "v_auth": "인증 대기: {v}",
        "v_min_level": "최소 검증 수준: {level}",
        "verdict_pass": "통과",
        "verdict_fail": "미통과/알 수 없음",
        "yes_reauth": "예(WebUI에서 다시 인증해 주세요)",
        "no_label": "아니요",
        "sc_result": "🧪 무결성 검사 결과:",
        "sc_checked": "검사됨",
        "sc_corrupt": "손상",
        "sc_missing": "디스크 누락",
        "sc_repair": "복구 작업",
        "set_title": "⚙️ 스케줄 설정(읽기 전용, 변경은 WebUI에서):",
        "set_empty": "·(아직 사용자 지정 설정 없음, 모두 기본값)",
        "set_download_workers": "다운로드 동시 수",
        "set_daily_scan": "매일 자동 스캔",
        "set_confirm": "확인 스캔 간격(분)",
        "set_scrub": "무결성 검사 간격(일)",
        "set_min_verify": "최소 검증 수준",
        "set_photo_size": "사진 버전",
        "scan_running": "⟳ 이미 스캔이 진행 중입니다(동시 스캔은 자동 병합).",
        "scan_no_targets": "⟳ 스캔이 시작되었으나 현재 백업 범위에 대상 라이브러리가 없습니다.",
        "scan_started": "⟳ 전체 스캔 시작: run {ids}{suffix}. 완료 시 여기로 알려드립니다.",
        "scan_multi": " (총 {n}개 라이브러리)",
        "paused": "⏸ 백업이 일시중지되었습니다. /resume 으로 재개하세요.",
        "resumed": "▶️ 백업이 재개되었습니다.",
        "retried": "↻ 실패한 작업 {n}개를 다시 대기열에 넣었습니다.",
        "tasks_none": "✅ 실패/대기 작업이 없습니다.",
        "tasks_title": "최근 문제 작업:",
        "tasks_footer": " (총 {n}건, /retry_failed 로 전체 재시도)",
        "help": (
            "iCloudPD X 원격 제어\n"
            "/status — 백업 상태 및 완전도\n"
            "/accounts — 계정별 백업 진행 상황\n"
            "/verify — 완성도·검증 수준 요약\n"
            "/scan — 전체 스캔 실행\n"
            "/pause / /resume — 백업 일시중지/재개\n"
            "/retry_failed — 실패한 작업 모두 재시도\n"
            "/tasks — 실패/대기 작업 보기\n"
            "/scrub — 무결성 검사 수동 실행\n"
            "/settings — 스케줄 설정 보기(읽기 전용)\n"
            "/help — 이 도움말\n"
            "🔒 로그인과 자격 증명은 WebUI 전용입니다. Bot은 토큰/비밀번호/코드를 받지 않습니다."
        ),
        "ev_task_ok": "✅ 작업 #{id} → {state}",
        "ev_task_fail": "❌ 작업 #{id} → {state}{detail}",
        "ev_scan_done": "⟳ 스캔 #{id} 완료: {state} / 커버리지 {coverage}",
        "ev_auth": "🔑 {msg}",
        "ev_auth_default": "재인증이 필요합니다(WebUI → iCloud 로그인)",
        "ev_verify": "✓ 검사 완료: {summary}",
        "tg_scan_head": "⟳ 스캔 진행 중: run #{run}",
        "tg_scan_expected": " · 클라우드 개수 {n}",
        "tg_scan_pages": "{n}페이지 스캔함",
        "sd_title": "✅ 스캔 완료: run #{id} · 소요 {dur}",
        "sd_title_failed": "❌ 스캔 실패: run #{id} · 소요 {dur}",
        "sd_match": "관측 {obs}건 = 클라우드 카운트 {cloud} ✓ 일치",
        "sd_mismatch": "관측 {obs}건 ≠ 클라우드 카운트 {cloud} ⚠️ 불일치",
        "sd_new": "신규 {n}건 · 예상 용량 {size}",
        "sd_new_zero": "신규 자산 없음",
        "sd_dup": "중복 {n}건 병합",
        "sd_problems": "문제 {n}건:",
        "sd_problem_item": "· [{sev}] {code}: {detail}",
        "sd_more_problems": "(나머지 {n}건은 WebUI 스캔 페이지 참조)",
        "sd_manifest": "커버리지 {coverage} · manifest {digest}",
        "sd_error": "오류: {code}",
        "sd_next": "다음: 「백업 시작」을 누르면 새 콘텐츠가 다운로드됩니다",
        "sd_verified": "🏆 검증된 백업: 현재 판정「{label}」— 범위·시점·검증 수준 모두 충족",
        "dur_sec": "{n}초",
        "dur_min_sec": "{m}분 {s}초",
        "tg_scan_page_line": "{page}페이지: 이번 페이지 {page_items}건, 누적 {total}건 (클라우드 카운트 {cloud})",
        "tg_scan_page_line_nocloud": "{page}페이지: 이번 페이지 {page_items}건, 누적 {total}건",
        "tg_scan_observed": "{n}개 발견",
        "tg_scan_problems": "문제 {n}건",
        "tg_sync_start": "⇣ 백업 시작",
        "tg_sync_pending": "대기 {n}",
        "tg_sync_progress": "⇣ 백업 중 · 이번 성공 {n}",
        "tg_sync_failed": "실패 {n}",
        "tg_sync_retry": "재시도 대기 {n}",
        "tg_sync_downloading": "다운로드 중 {n}",
        "tg_sync_done": "✅ 백업 완료: 성공 {ok} · 실패 {fail}",
        "tg_sync_auth": " · 인증 필요 {n}(재인증 후 계속 가능)",
        "stl_downloading": "다운로드 중",
        "stl_waiting_retry": "재시도 대기",
        "stl_has_failures": "실패 있음",
        "stl_waiting_auth": "인증 대기",
        "stl_coverage_unknown": "커버리지 불확실",
        "stl_verified": "검증된 백업",
    },
}


def tg_text(language: str, key: str, **params: Any) -> str:
    """按语言取文案模板并填充参数；未收录语言/键回退 zh-Hans。"""
    table = _TG_STRINGS.get(language) or _TG_STRINGS["zh-Hans"]
    template = table.get(key) or _TG_STRINGS["zh-Hans"][key]
    return template.format(**params) if params else template


_STATE_LABEL_KEYS = {
    "下载中": "stl_downloading",
    "等待重试": "stl_waiting_retry",
    "存在失败": "stl_has_failures",
    "等待认证": "stl_waiting_auth",
    "覆盖不确定": "stl_coverage_unknown",
}


def localize_state_label(label: str, language: str) -> str:
    """完成判定的 state_label（后端域层中文枚举）→ 目标语种；未知值原样返回。

    「已验证备份（范围…；时间点…）」带内嵌详情，只本地化前缀，详情原样保留。
    """
    if label.startswith("已验证备份"):
        return tg_text(language, "stl_verified") + label[len("已验证备份"):]
    key = _STATE_LABEL_KEYS.get(label)
    return tg_text(language, key) if key else label


def resolve_ui_language(container: Any) -> str:
    """读 ui_language 设置（WebUI 语种，PATCH /api/v1/settings 落库）。"""
    try:
        from backend.app.persistence.models import Setting

        with container.session_factory() as session:
            row = session.get(Setting, "ui_language")
        value = json.loads(row.value) if row is not None else None
    except Exception:  # noqa: BLE001 —— 设置读取失败回退默认语言
        return "zh-Hans"
    return value if isinstance(value, str) and value in BOT_COMMANDS_I18N else "zh-Hans"

# 疑似凭证形态（从宽触发）：bot token（数字:字母混排长串）/ Apple ID（含 @ 与 .）/
# 长混排 token 串 / 提及 password/密码 的提交内容
_CREDENTIAL_PATTERNS = [
    re.compile(r"\b\d{4,}:[A-Za-z0-9_-]{15,}\b"),  # bot token 形态
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),  # 邮箱（Apple ID 形态）
    re.compile(r"\b[A-Za-z0-9+/_-]{24,}\b"),  # 其他长混排密钥串
]
_CREDENTIAL_KEYWORDS = re.compile(r"(?i)password|passwd|密码|口令")

# 过程信息流式编辑节流（秒）：间隔内的进度更新直接丢弃（Telegram 无原生流式
# 消息，「流式」= 同一条消息反复 editMessageText，须自节流避免限频）
PROCESS_EDIT_INTERVAL_S = 5.0
# 计为「备份进行中」的任务状态：计数归零 → 队列清空 → 推送完成汇总
_ACTIVE_TASK_STATES = {"PENDING", "DOWNLOADING", "VERIFYING", "RETRY_WAIT"}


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


def _fmt_size(n: int | float | None) -> str:
    """自适应字节单位（与 WebUI 的 IEC 约定一致）：<1MiB → KiB，<1GiB → MiB，否则 GiB。"""
    v = float(n or 0)
    if v < 1024:
        return f"{v:.0f} B"
    if v < 1024 ** 2:
        return f"{v / 1024:.1f} KiB"
    if v < 1024 ** 3:
        return f"{v / 1024 ** 2:.1f} MiB"
    return f"{v / 1024 ** 3:.1f} GiB"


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


class TelegramApiError(Exception):
    """Telegram Bot API 明确返回 ``ok: false``（如 401 token 失效、409 并发 getUpdates）。

    只携带数字 error_code：description 不进快照/日志/响应（D6 保守口径）。
    """

    def __init__(self, error_code: int) -> None:
        super().__init__(f"telegram api error {error_code}")
        self.error_code = error_code


def classify_poll_error(exc: BaseException) -> str:
    """把轮询异常归类为稳定的原因码（前端据此本地化；绝不暴露 str(exc)，D6）。

    isinstance 顺序有意义：ConnectTimeout 同时继承 ConnectionError 与 Timeout，
    ProxyError / SSLError 是 ConnectionError 子类——先判子类再判父类。
    """
    if isinstance(exc, TelegramApiError):
        return "api"
    if isinstance(exc, requests.exceptions.ProxyError):
        return "proxy"
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return "connect_timeout"
    if isinstance(exc, requests.exceptions.SSLError):
        return "tls"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "connection"
    if isinstance(exc, requests.exceptions.Timeout):
        return "timeout"
    if isinstance(exc, (requests.exceptions.InvalidURL, requests.exceptions.InvalidSchema)):
        # 代理地址畸形 / 协议不支持（"Proxy URL had unsupported scheme foo"、"Missing dependencies
        # for SOCKS support"、"Failed to parse"）。本 transport 的目标 URL 是常量，这两类只可能来自
        # 代理设置；它们不是 ConnectionError 子类，必须单独归类，否则畸形代理会显示成"未知错误"。
        return "proxy_config"
    if isinstance(exc, requests.exceptions.HTTPError):
        return "http"
    if isinstance(exc, requests.exceptions.InvalidJSONError):
        return "bad_response"
    return "unknown"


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

    def send_message(self, chat_id: int, text: str) -> int | None:
        """发送消息；成功返回 message_id（流式编辑需要），失败返回 None。"""
        resp = self._session.post(
            f"{self._api}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=15,
        )
        if not resp.ok:
            return None
        try:
            return int(resp.json()["result"]["message_id"])
        except (ValueError, KeyError, TypeError):
            return None

    def edit_message_text(self, chat_id: int, message_id: int, text: str) -> bool:
        """流式过程消息：原位编辑（消息被删除等失败由调用方降级重发）。"""
        resp = self._session.post(
            f"{self._api}/editMessageText",
            json={"chat_id": chat_id, "message_id": message_id, "text": text},
            timeout=15,
        )
        if resp.ok:
            return True
        # 文本没有变化（Telegram 报 400 "message is not modified"）：消息已是目标内容，视为成功。
        # 否则调用方会误判成「消息已删除」而重发一条重复消息。
        try:
            return "message is not modified" in str(resp.json().get("description", ""))
        except ValueError:
            return False

    def set_my_commands(self, commands: list[dict[str, str]]) -> bool:
        resp = self._session.post(
            f"{self._api}/setMyCommands",
            json={"commands": commands},
            timeout=15,
        )
        return resp.ok

    def proxy_configured(self) -> bool:
        """当前 API URL 是否会经代理发出。

        requests 默认 trust_env：标准环境变量 HTTPS_PROXY / https_proxy / ALL_PROXY
        原生生效（尊重 NO_PROXY），本类从不关闭它——容器里只要把这些变量传进
        environment 即可，无需其他配置。只返回布尔：代理 URL 可能含凭证，绝不进响应/日志。
        """
        url = f"{self._api}/getUpdates"
        proxies = self._session.merge_environment_settings(url, {}, None, None, None)["proxies"]
        return bool(select_proxy(url, proxies))


class Transport(Protocol):
    """TelegramChannel 依赖的网络接口（结构化类型，fake 无需继承）。

    set_my_commands / edit_message_text 可缺省（getattr 探测）：
    缺省时分别跳过菜单注册 / 过程流式编辑（退化为逐条发送）。
    """

    def get_updates(self, offset: int, timeout: int) -> dict: ...

    def send_message(self, chat_id: int, text: str) -> int | None: ...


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
        retry_base: float = POLL_RETRY_BASE_S,
        retry_max: float = POLL_RETRY_MAX_S,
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
        # {"type", "kind", "at", "failures", "retry_in", ["error_code"]}；kind 为稳定原因码（见 classify_poll_error）
        self.last_poll_error: dict[str, Any] | None = None
        self._poll_failures = 0
        self._retry_base = retry_base
        self._retry_max = retry_max
        self._menu_registered = False
        self.last_inbound_at: str | None = None
        # ---------- 过程信息流式推送（扫描/备份） ----------
        # Telegram 无原生流式消息：与各家 LLM bot 一致，用同一条消息反复
        # editMessageText 实现「流式」；编辑间隔节流（PROCESS_EDIT_INTERVAL_S），
        # 避免触发 Bot API 限频（~30 msg/min/chat 量级）。
        self._streams: dict[str, list[tuple[int, int]]] = {}  # 流名 → [(chat_id, message_id)]
        self._stream_text: dict[str, str] = {}  # 流名 → 最近一次推送的文案（重发用）
        self._last_process_push = 0.0
        # 进度始终在最新消息里：按会话记「已知最新一条消息」的 message_id。用户发言、
        # bot 回复命令/推送通知都会把流式消息顶到上面——此后不再编辑旧消息，而是重发
        # 一条新的进度消息并改为编辑它（仅靠 editMessageText 的旧消息不会浮回底部）。
        self._chat_tail: dict[int, int] = {}  # chat_id → 最新 message_id（未知 = 不在表里）
        # 流状态（_streams/_stream_text/_chat_tail）跨线程访问：事件线程推送、轮询线程收消息
        self._stream_lock = threading.RLock()
        # 备份进度统计基线（plan 事件时快照 counts，完成汇总按本次增量）
        self._sync_active = False
        self._sync_start_counts: dict[str, int] | None = None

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
            "proxy_configured": self._proxy_configured(),
        }

    def _proxy_configured(self) -> bool | None:
        """transport 是否经代理访问 Telegram；fake / 旧 transport 无此探测 → None（未知）。"""
        probe = getattr(self._transport, "proxy_configured", None)
        return None if probe is None else bool(probe())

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
        etype = event.get("type")
        if etype == "scan_progress":
            self._on_scan_progress(event)
            return
        if etype == "plan":
            self._on_sync_start(event)
            return
        if etype == "task":
            self._on_task(event)
            return
        if etype == "sync":
            self._on_sync_completed(event)
            return
        # scan 终态 / auth / verify：逐条即时推送（原行为）
        text = self.format_event(event)
        if text is None:
            return
        for chat in self.allowed:
            self._send(chat, text)

    # ---------- 过程信息流式推送（同一条消息反复编辑，不连环发新消息）----------

    def format_event(self, event: dict[str, Any]) -> str | None:
        """事件推送文案本地化（跟随 ui_language）；未识别类型回退共享默认。"""
        etype = event.get("type")
        if etype == "task":
            state = event.get("state", "")
            key = {"VERIFIED": "ev_task_ok", "FAILED": "ev_task_fail", "AUTH_REQUIRED": "ev_task_fail"}.get(state)
            if key is None:
                return None
            detail = (
                f" · {event.get('error_code')}" if state != "VERIFIED" and event.get("error_code") else ""
            )
            return self._t(key, id=event.get("task_id"), state=state, detail=detail)
        if etype == "scan":
            return self._format_scan_done(event)
        if etype == "auth":
            return self._t("ev_auth", msg=event.get("message") or self._t("ev_auth_default"))
        if etype == "verify":
            return self._t("ev_verify", summary=event.get("summary", ""))
        return super().format_event(event)

    def _format_scan_done(self, event: dict[str, Any]) -> str:
        """扫描终态摘要：状态 + 用时 + 一致性 + 变化量 + 问题 + 覆盖凭据。

        数据全部来自 syncing 层的结构化载荷（hub.publish("scan")）；文案走 _t
        五语种。确认扫描且评估达标时，顶部加「已验证备份」行——这是本系统
        唯一使用该表述的位置（诚实原则：只有全条件满足才说验证完成）。
        """
        failed = event.get("state") != "COMPLETE"
        dur = ""
        seconds = event.get("duration_seconds")
        if seconds is not None:
            dur = (
                self._t("dur_sec", n=seconds) if seconds < 60
                else self._t("dur_min_sec", m=seconds // 60, s=seconds % 60)
            )
        lines = [
            self._t(
                "sd_title_failed" if failed else "sd_title",
                id=event.get("scan_run_id"),
                dur=dur,
            )
        ]
        if failed and event.get("error_code"):
            lines.append(self._t("sd_error", code=event["error_code"]))
        else:
            obs, cloud = event.get("observed_unique"), event.get("expected_total")
            if obs is not None and cloud is not None:
                key = "sd_match" if obs == cloud else "sd_mismatch"
                lines.append(self._t(key, obs=obs, cloud=cloud))
            new_n = event.get("new_assets")
            if new_n is not None:
                if new_n > 0:
                    lines.append(
                        self._t("sd_new", n=new_n, size=_fmt_size(event.get("new_assets_bytes") or 0))
                    )
                else:
                    lines.append(self._t("sd_new_zero"))
            dup = event.get("duplicate_count") or 0
            if dup:
                lines.append(self._t("sd_dup", n=dup))
            problems = event.get("problems") or []
            ptotal = event.get("problem_count") or 0
            if ptotal:
                lines.append(self._t("sd_problems", n=ptotal))
                for pr in problems[:3]:
                    lines.append(
                        self._t(
                            "sd_problem_item",
                            sev=pr.get("severity", "?"),
                            code=pr.get("code", "?"),
                            detail=(pr.get("detail") or "")[:120],
                        )
                    )
                if ptotal > len(problems):
                    lines.append(self._t("sd_more_problems", n=ptotal - len(problems)))
            digest = event.get("manifest_digest")
            cov = event.get("coverage") or "?"
            lines.append(
                self._t(
                    "sd_manifest",
                    coverage=localize_state_label(cov, self._lang()),
                    digest=(digest or "?")[:12],
                )
            )
            lines.append(self._t("sd_next"))
            # 确认扫描 + 全账号评估达标 → 「已验证备份」行（唯一允许的表述位置）
            if event.get("confirmation"):
                collected = self._collect_evaluations()
                if collected is not None:
                    c, _per, _level = collected
                    if c.get("complete"):
                        lines.append(
                            self._t(
                                "sd_verified",
                                label=localize_state_label(c["state_label"], self._lang()),
                            )
                        )
        return "\n".join(lines)

    def _now(self) -> float:
        return float(self._clock())

    def _lang(self) -> str:
        """当前 UI 语种（每次现读：sqlite 主键查询开销极低，且语言切换即时生效）。"""
        return resolve_ui_language(self.container)

    def _t(self, key: str, **params: Any) -> str:
        return tg_text(self._lang(), key, **params)

    def _stream_send(self, stream: str, text: str, *, only_chats: set[int] | None = None) -> None:
        """流式过程消息：流已存在且仍是会话最新一条则编辑原消息，否则（重）发一条新消息。

        only_chats：只处理这些会话（其余会话的目标原样保留）；None = 全部 allowed。
        """
        with self._stream_lock:
            self._stream_text[stream] = text
            wanted = set(self.allowed) if only_chats is None else (only_chats & self.allowed)
            targets = self._streams.get(stream) or []
            remaining = [(chat, mid) for chat, mid in targets if chat not in wanted]
            for chat in wanted:
                mid = next((m for c, m in targets if c == chat), None)
                if (
                    mid is not None
                    and self._stream_is_latest(chat, mid)
                    and self._edit(chat, mid, text)
                ):
                    remaining.append((chat, mid))
                    continue
                # 以下三种情况都重发一条，保持流可用且进度在最下面：该会话尚无流消息 /
                # 流消息已被新消息顶上去 / 原消息可能已被删除（编辑失败）
                new_mid = self._send(chat, text)
                if new_mid is not None:
                    remaining.append((chat, new_mid))
            self._streams[stream] = remaining

    def _stream_is_latest(self, chat_id: int, message_id: int) -> bool:
        """流消息是否仍是该会话已知最新的一条（会话尾部未知时视为是）。"""
        tail = self._chat_tail.get(chat_id)
        return tail is None or tail == message_id

    def _stream_buried_chats(self, stream: str) -> set[int]:
        """流消息已被新消息顶上去（不再是会话最新一条）的会话集合。"""
        with self._stream_lock:
            return {chat for chat, mid in self._streams.get(stream) or [] if not self._stream_is_latest(chat, mid)}

    def _stream_restow(self, chat_id: int) -> None:
        """会话里出现了新消息：把该会话被顶上去的流式进度立即重发为最新一条。"""
        with self._stream_lock:
            for stream in list(self._streams):
                text = self._stream_text.get(stream)
                if text is not None and chat_id in self._stream_buried_chats(stream):
                    self._stream_send(stream, text, only_chats={chat_id})

    def _stream_finish(self, stream: str, final_text: str | None) -> None:
        """结束流：有终稿则原位编辑为终稿（结果即最后一条流消息），并清除记录。

        终稿同样遵循「进度在最新消息里」：流消息已被顶上去时改为新发一条终稿。
        """
        with self._stream_lock:
            targets = self._streams.pop(stream, None)
            self._stream_text.pop(stream, None)
            if final_text and targets:
                for chat, mid in targets:
                    if self._stream_is_latest(chat, mid) and self._edit(chat, mid, final_text):
                        continue
                    self._send(chat, final_text)

    def _on_scan_progress(self, event: dict[str, Any]) -> None:
        phase = event.get("phase")
        if phase == "started":
            # 新扫描开始：弃用旧流，立即新建一条流式消息
            self._stream_drop("scan")
            self._last_process_push = self._now()
            self._stream_send("scan", self._scan_progress_text(event))
            return
        if phase == "done":
            # 结果由 scan 终态事件单独推送；此处只关流，不追加终态编辑（避免重复）
            self._stream_drop("scan")
            return
        # scanning / validating：节流编辑同一条消息；被新消息顶上去时不等节流
        if not self._stream_buried_chats("scan") and self._now() - self._last_process_push < PROCESS_EDIT_INTERVAL_S:
            return
        self._last_process_push = self._now()
        self._stream_send("scan", self._scan_progress_text(event))

    def _stream_drop(self, stream: str) -> None:
        """丢弃流（不发终稿）：清目标与文案缓存。"""
        with self._stream_lock:
            self._streams.pop(stream, None)
            self._stream_text.pop(stream, None)

    def _scan_progress_text(self, event: dict[str, Any]) -> str:
        # 前缀与 WebUI 日志行同构：本地时间 + 脱敏账号（Apple ID 绝不明文出 Telegram）
        prefix = ""
        raw_time = event.get("time")
        if raw_time:
            try:
                ts = datetime.fromisoformat(raw_time).astimezone().strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                ts = ""
            if ts:
                prefix = ts
        display = event.get("display_name")
        if display:
            prefix += f" [{mask_username(display)}]"
        if prefix:
            prefix += " · "
        if event.get("phase") == "started":
            expected = event.get("expected_total")
            head = self._t("tg_scan_head", run=event.get("scan_run_id"))
            return prefix + head + (self._t("tg_scan_expected", n=expected) if expected else "")
        # 逐页扫描中：页级一行式「第 N 页：本页 X 项，累计 Y 项（云端计数 Z）」
        if event.get("page_no") is not None and event.get("page_items") is not None:
            cloud = event.get("expected_total")
            line = self._t(
                "tg_scan_page_line" if cloud is not None else "tg_scan_page_line_nocloud",
                # scanner 的 page_no 为 0 基，展示语义与 WebUI 日志一致（+1）
                page=event["page_no"] + 1,
                page_items=event["page_items"],
                total=event.get("observed_unique"),
                cloud=cloud,
            )
            problems = event.get("problem_count") or 0
            if problems:
                line += " · " + self._t("tg_scan_problems", n=problems)
            return prefix + line
        # validating / 无页级字段的兜底：沿用旧的汇总式
        parts = []
        if event.get("pages_done") is not None:
            parts.append(self._t("tg_scan_pages", n=event["pages_done"]))
        if event.get("observed_unique") is not None:
            parts.append(self._t("tg_scan_observed", n=event["observed_unique"]))
        problems = event.get("problem_count") or 0
        if problems:
            parts.append(self._t("tg_scan_problems", n=problems))
        return prefix + (" · ".join(parts) if parts else "").strip()

    def _on_sync_start(self, event: dict[str, Any]) -> None:
        """备份开始（start_sync 显式触发；扫描绝不自动带起备份）。"""
        try:
            counts = dict(self.container.queue.counts_by_state())
        except Exception:  # noqa: BLE001 —— 统计失败不阻断推送
            counts = {}
        self._sync_active = True
        self._sync_start_counts = counts
        pending = sum(v for k, v in counts.items() if k in _ACTIVE_TASK_STATES)
        lib = event.get("library") or ""
        self._stream_drop("sync")
        self._last_process_push = self._now()
        text = self._t("tg_sync_start") + (f" · {lib}" if lib else "") + (
            f" · {self._t('tg_sync_pending', n=pending)}" if pending else ""
        )
        self._stream_send("sync", text)

    def _on_task(self, event: dict[str, Any]) -> None:
        state = event.get("state", "")
        # 失败/需认证逐条即时可见（可行动）；成功不逐条推送——过程聚合进流式摘要
        if state in ("FAILED", "AUTH_REQUIRED"):
            text = self.format_event(event)
            if text:
                for chat in self.allowed:
                    self._send(chat, text)
        # 「备份完成」的判定不在本渠道：服务层 SyncCompletionWatcher 发布 sync 事件
        # （本条 task 事件之后到达），此处只负责过程进度的流式更新。
        self._on_sync_progress()

    def _on_sync_completed(self, event: dict[str, Any]) -> None:
        """备份完成（服务层 sync 事件）：原位收尾流式摘要为完成汇总。

        计数与「是否完成」均来自服务层判定（与 Webhook 通知同源），
        本渠道不再自行查库判定，避免两处口径分叉。
        """
        ok = int(event.get("verified") or 0)
        fail = int(event.get("failed") or 0)
        auth = int(event.get("auth_required") or 0)
        self._sync_active = False
        self._sync_start_counts = None
        final = self._t("tg_sync_done", ok=ok, fail=fail)
        if auth:
            final += self._t("tg_sync_auth", n=auth)
        self._stream_finish("sync", final)

    def _on_sync_progress(self) -> None:
        """备份过程：节流编辑流式摘要（完成收尾见 _on_sync_completed）。

        统计口径：按开始时的计数基线取本次增量（counts 是历史累计，
        直接展示会虚高）。统计失败只告警，不影响逐条推送。
        """
        try:
            counts = dict(self.container.queue.counts_by_state())
        except Exception:  # noqa: BLE001
            logger.warning("telegram sync summary counts unavailable")
            return
        if not self._sync_active:
            # 无显式开始信号（如手动重试单条）：以当前计数为基线，诚实统计
            self._sync_active = True
            self._sync_start_counts = counts
        base = self._sync_start_counts or {}

        def delta(key: str) -> int:
            return max(0, counts.get(key, 0) - base.get(key, 0))

        active = sum(v for k, v in counts.items() if k in _ACTIVE_TASK_STATES)
        if active == 0:
            # 队列已清空：不再推进度文案。完成收尾由随后到达的 sync 事件负责
            # （_on_sync_completed），否则会先推一条「进行中 · 待处理 0」再收尾。
            return
        # 被新消息顶上去时（用户发言 / bot 刚推了失败通知等）不等节流，立即重发到最下面
        if not self._stream_buried_chats("sync") and self._now() - self._last_process_push < PROCESS_EDIT_INTERVAL_S:
            return
        self._last_process_push = self._now()
        parts = [self._t("tg_sync_progress", n=delta("VERIFIED"))]
        failed = delta("FAILED")
        if failed:
            parts.append(self._t("tg_sync_failed", n=failed))
        parts.append(self._t("tg_sync_pending", n=counts.get("PENDING", 0)))
        retry = counts.get("RETRY_WAIT", 0)
        if retry:
            parts.append(self._t("tg_sync_retry", n=retry))
        downloading = counts.get("DOWNLOADING", 0) + counts.get("VERIFYING", 0)
        if downloading:
            parts.append(self._t("tg_sync_downloading", n=downloading))
        self._stream_send("sync", " · ".join(parts))

    # ---------- 流式底层：编辑失败降级重发 ----------

    def _edit(self, chat_id: int, message_id: int, text: str) -> bool:
        edit = getattr(self._transport, "edit_message_text", None)
        if edit is None:
            return False  # transport 不支持编辑（旧 stub）→ 调用方降级重发
        try:
            return bool(edit(chat_id, message_id, text))
        except Exception as exc:  # noqa: BLE001 —— 只记异常类型（消息可能含 /bot<token>/）
            logger.warning("telegram editMessageText failed: %s", type(exc).__name__)
            return False

    # ---------- 命令轮询 ----------

    def _poll_loop(self) -> None:
        # 菜单注册可能因启动时断网/需代理而失败：记下结果，轮询首次成功后补注册。
        self._menu_registered = self._register_commands()
        while not self._stop_event.is_set():
            try:
                data = self._transport.get_updates(self._offset, self.poll_timeout)
                if data.get("ok") is False:
                    # Telegram 明确拒绝（401 token 失效 / 409 并发 getUpdates 等）：过去被当作
                    # "成功但无更新"而显示运行中，这里按失败进入退避重试并在状态里给出原因。
                    code = data.get("error_code")
                    raise TelegramApiError(code if isinstance(code, int) else 0)
                self.last_poll_error = None
                self._poll_failures = 0
                if not self._menu_registered:
                    self._menu_registered = self._register_commands()
                for update in data.get("result", []):
                    self._offset = update["update_id"] + 1
                    msg = update.get("message")
                    if msg:
                        self._handle_message(msg)
            except Exception as exc:  # noqa: BLE001 —— 只记异常类型（D6），消息体含 /bot<token>/ 不落日志
                self._record_poll_error(exc)
                self._stop_event.wait(self._next_retry_delay())

    def _next_retry_delay(self) -> float:
        """第 n 次连续失败后的等待：base·2^(n-1)，封顶 max；成功后计数复位。"""
        return min(self._retry_max, self._retry_base * (2 ** max(self._poll_failures - 1, 0)))

    def _record_poll_error(self, exc: Exception) -> None:
        kind = classify_poll_error(exc)
        prev_kind = self.last_poll_error.get("kind") if self.last_poll_error else None
        self._poll_failures += 1
        record: dict[str, Any] = {
            "type": type(exc).__name__,
            "kind": kind,
            "at": _iso(self._clock()),
            "failures": self._poll_failures,
            "retry_in": self._next_retry_delay(),  # 秒（浮点，前端取整展示）
        }
        if isinstance(exc, TelegramApiError):
            record["error_code"] = exc.error_code
        self.last_poll_error = record
        # 首次失败或原因变化告警；重复失败降为 info（配合有界退避不再刷屏）
        log = logger.warning if prev_kind != kind else logger.info
        log(
            "telegram poll error #%d: %s (%s, consecutive failures: %d)",
            self._offset,
            type(exc).__name__,
            kind,
            self._poll_failures,
        )

    def _register_commands(self) -> bool:
        """启动时注册命令菜单（2.9）：说明文字跟随 WebUI 语种；失败仅警告。"""
        return self.register_commands()

    def register_commands(self) -> bool:
        """按当前 ui_language（重）注册命令菜单；WebUI 语种变更后可再次调用。

        返回是否已注册：transport 无 set_my_commands 视为成功（无可注册之物，轮询线程
        不再重试）；被拒/异常仅警告并返回 False，轮询线程在网络恢复后补注册。
        """
        register = getattr(self._transport, "set_my_commands", None)
        if register is None:  # fake/旧 transport 无此方法 → 跳过
            return True
        try:
            if not register(bot_commands_for(resolve_ui_language(self.container))):
                logger.warning("telegram setMyCommands rejected by telegram api")
                return False
        except Exception as exc:  # noqa: BLE001 —— 只记类型名（D6）
            logger.warning("telegram setMyCommands failed: %s", type(exc).__name__)
            return False
        return True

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
        # 用户发言让本会话的流式进度被顶上去：记下新的会话尾部
        inbound_id = msg.get("message_id")
        if not isinstance(inbound_id, int):
            inbound_id = self._chat_tail.get(chat_id, 0) + 1
        with self._stream_lock:
            self._chat_tail[chat_id] = max(self._chat_tail.get(chat_id, 0), inbound_id)
        text = (msg.get("text") or "").strip()
        reply = self.handle_command(text, str(chat_id))
        if reply is not None:
            self._send(chat_id, reply)
        # 回复（若有）已在最下面：把进度重发为最新一条，后续继续编辑这条新消息
        self._stream_restow(chat_id)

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
                return self._t("credential_refused")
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
            return self._t("unknown_cmd", cmd=command)
        try:
            return handler()
        except Exception as exc:  # noqa: BLE001 —— 命令错误只回异常类型，不泄漏堆栈/消息体
            logger.warning("telegram command %s failed: %s", command, type(exc).__name__)
            return self._t("cmd_failed", err=type(exc).__name__)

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
            name = getattr(runtime, "display_name", None) or self._t("account_name", aid=aid)
            per_account.append((name, _merge_summaries(summaries, self._t("libs_verified"))))
            all_summaries.extend(summaries)
        return _merge_summaries(all_summaries, self._t("accounts_verified")), per_account, min_verify_level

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
            self._t("st_title"),
            self._t("conclusion", label=localize_state_label(c["state_label"], self._lang()),
                    ok=" ✅" if c["complete"] else ""),
            self._t("st_asset", rate=_fmt_rate(c["asset_rate"]), n=c["denominators"]["assets"]),
            self._t("st_resource", rate=_fmt_rate(c["resource_rate"]), n=c["denominators"]["resources"]),
        ]
        # 已下载体积：与仪表盘「已下载体积」卡片同源（byte_progress）
        bp = c.get("byte_progress") or {}
        have, total = bp.get("bytes"), bp.get("expected_bytes")
        if total:
            lines.append(self._t("st_bytes", have=_fmt_size(have or 0), total=_fmt_size(total)))
        # 扫描进行中 → 实时进度行（与扫描页同源）；否则给最近一次成功扫描时间
        if self.container.scan_in_progress():
            live = self.container.scan_progress_snapshot()
            if live:
                p0 = live[0]
                lines.append(self._t(
                    "st_scan_live",
                    pages=p0.get("pages_done", 0),
                    obs=p0.get("observed_unique", 0),
                ))
        elif metrics.get("last_successful_scan_at"):
            lines.append(self._t(
                "st_last_scan",
                time=datetime.fromisoformat(metrics["last_successful_scan_at"])
                .astimezone().strftime("%Y-%m-%d %H:%M"),
            ))
        lines.extend([
            self._t(
                "st_queue",
                p=metrics["queue_depth"]["pending"],
                r=metrics["queue_depth"]["retry_wait"],
                f=metrics["queue_depth"]["failed"],
            ),
            self._t(
                "st_sync",
                state=self._t("sync_paused" if metrics["sync_paused"] else "sync_running"),
            ),
        ])
        # 多账号概要（与 WebUI 同语义）
        for name, s in per_account:
            lines.append(
                self._t("acc_line_short", name=name,
                        label=localize_state_label(s["state_label"], self._lang()),
                        ok=" ✅" if s["complete"] else "")
            )
        return redact_text("\n".join(lines))

    def _cmd_accounts(self) -> str:
        """逐账号进度（2.10）：多账号语义与 WebUI 一致；无多账号装配时诚实说明。"""
        collected = self._collect_evaluations()
        if collected is None:
            return self._t("acc_single")
        _aggregate, per_account, _level = collected
        lines = [self._t("acc_title")]
        for name, s in per_account:
            lines.append(
                self._t(
                    "acc_line",
                    name=name,
                    label=localize_state_label(s["state_label"], self._lang()),
                    ok=" ✅" if s["complete"] else "",
                    a=_fmt_rate(s["asset_rate"]),
                    r=_fmt_rate(s["resource_rate"]),
                )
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
            self._t("v_title"),
            self._t("conclusion", label=localize_state_label(c["state_label"], self._lang()),
                    ok=" ✅" if c["complete"] else ""),
            self._t("v_rates", a=_fmt_rate(c["asset_rate"]), r=_fmt_rate(c["resource_rate"])),
            self._t(
                "v_coverage",
                v=self._t("verdict_pass" if factors.get("coverage_ok") else "verdict_fail"),
            ),
            self._t(
                "v_validation",
                v=self._t("verdict_pass" if factors.get("validation_passed") else "verdict_fail"),
            ),
            self._t(
                "v_auth",
                v=self._t("yes_reauth" if factors.get("waiting_auth") else "no_label"),
            ),
        ]
        if level:
            lines.append(self._t("v_min_level", level=level))
        for name, s in per_account:
            lines.append(
                self._t("acc_line_short", name=name,
                        label=localize_state_label(s["state_label"], self._lang()),
                        ok=" ✅" if s["complete"] else "")
            )
        return redact_text("\n".join(lines))

    def _cmd_scrub(self) -> str:
        """手动触发完整性校验并回执（2.10）：复用 service 层 trigger_scrub（同步执行）。"""
        result = self.container.trigger_scrub()
        checked = result.get("checked") if isinstance(result, dict) else None
        if isinstance(result, dict):
            lines = [
                self._t("sc_result"),
                f"· {self._t('sc_checked')}：{checked}",
                f"· {self._t('sc_corrupt')}：{result.get('corrupt')}",
                f"· {self._t('sc_missing')}：{result.get('missing')}",
                f"· {self._t('sc_repair')}：{result.get('repair_tasks')}",
            ]
            return redact_text("\n".join(lines))
        return redact_text(self._t("sc_result") + f" {result}")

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
            "download_workers": "set_download_workers",
            "daily_scan_enabled": "set_daily_scan",
            "confirmation_scan_interval_minutes": "set_confirm",
            "scrub_interval_days": "set_scrub",
            "min_verify_level": "set_min_verify",
            "photo_size": "set_photo_size",
        }
        lines = [self._t("set_title")]
        for key, label_key in labels.items():
            if key in parsed:
                lines.append(f"· {self._t(label_key)}：{parsed[key]}")
        if len(lines) == 1:
            lines.append(self._t("set_empty"))
        return redact_text("\n".join(lines))

    def _cmd_scan(self) -> str:
        # start_scan 现返回 {account:library: run_id}（多账号语义）；适配 dict 契约
        results = self.container.start_scan()
        if results is None:
            return self._t("scan_running")
        run_ids = sorted(set(results.values()))
        if not run_ids:
            return self._t("scan_no_targets")
        ids = " ".join(f"#{rid}" for rid in run_ids)
        suffix = "" if len(run_ids) == 1 else self._t("scan_multi", n=len(run_ids))
        return self._t("scan_started", ids=ids, suffix=suffix)

    def _cmd_pause(self) -> str:
        self.container.sync_control.set_paused(True)
        return self._t("paused")

    def _cmd_resume(self) -> str:
        self.container.sync_control.set_paused(False)
        return self._t("resumed")

    def _cmd_retry_failed(self) -> str:
        count = self.container.queue.retry_all_failed()
        return self._t("retried", n=count)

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
            return self._t("tasks_none")
        lines = [self._t("tasks_title")]
        for t in rows:
            lines.append(f"  #{t.id} {t.state} · {t.last_error_code or '—'}")
        lines.append(self._t("tasks_footer", n=len(rows)))
        return "\n".join(lines)

    def _cmd_help(self) -> str:
        return self._t("help")

    # ---------- 发送 ----------

    def _send(self, chat_id: int, text: str) -> int | None:
        """发送消息；成功返回 message_id（流式编辑需要），失败返回 None。

        兼容旧 stub（返回 bool）：仅接受 int 的 message_id。
        """
        try:
            result = self._transport.send_message(chat_id, text)
        except Exception as exc:  # noqa: BLE001 —— 只记异常类型（D6）：requests 异常消息含 /bot<token>/
            logger.warning("telegram sendMessage failed: %s", type(exc).__name__)
            return None
        if isinstance(result, int):
            with self._stream_lock:
                self._chat_tail[chat_id] = result
        return result if isinstance(result, int) else None

    def send_test_message(self, chat_id: int, text: str) -> bool:
        """测试消息入口（POST /telegram/test）：返回明确成功/失败。"""
        return self._send(chat_id, text) is not None
