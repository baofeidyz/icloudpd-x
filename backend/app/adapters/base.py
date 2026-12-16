"""Adapter 协议 —— 领域层与任何 iCloud 实现（Fake/真实）之间的唯一边界。

实现约束：
- 本协议不 import 任何上游内部对象；所有出入参均为 backend.app.domain.dtos DTO。
- 枚举必须在显式终止信号或异常之间二选一，绝不允许静默提前结束。
- 认证相关方法可编程驱动（非 TTY），状态用 AuthState 枚举表达。
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from backend.app.domain.dtos import (
    DownloadInstruction,
    DownloadOutcome,
    LibraryScopeDTO,
    ScanPageDTO,
)


class AdapterError(Exception):
    """Adapter 层错误基类。code 用于日志/任务错误分类。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class AuthRequiredError(AdapterError):
    """需要用户认证处理（2FA/密码/过期）—— 队列应暂停而非重试。"""


class RateLimitedError(AdapterError):
    """429 或等效限流信号。retry_after_seconds 优先于本地退避。"""

    def __init__(self, retry_after_seconds: int | None = None) -> None:
        super().__init__("RATE_LIMITED", "rate limited by upstream")
        self.retry_after_seconds = retry_after_seconds


class PaginationProtocolError(AdapterError):
    """分页协议异常：游标循环、意外空页、无进展、截断等（spec §6）。"""


class DownloadURLExpiredError(AdapterError):
    """下载 URL 过期，应重新解析后重试（区别于普通传输失败）。"""


class DownloadPausedError(AdapterError):
    """用户暂停同步：中断当前流式下载，任务无损退回队列（不消耗重试次数）。"""


@runtime_checkable
class ICloudAdapter(Protocol):
    """真实实现见 adapters/icloud/；测试实现见 adapters/fake/。"""

    def auth_state(self) -> str:
        """返回 AuthState 枚举值（不发请求的快速视图）。"""
        ...

    def begin_login(self, username: str, domain: str = "com") -> str:
        """发起认证。domain: "com"（国际）| "cn"（云上贵州中国区），默认 "com"。

        返回下一步动作描述（如 mfa_required），供 WebUI 引导。
        """
        ...

    def submit_mfa(self, code: str) -> str:
        """程序化提交 2FA 验证码（spec 硬性要求：非 TTY）。"""
        ...

    def ensure_authenticated(self) -> None:
        """校验会话可用；不可用抛 AuthRequiredError。"""
        ...

    def list_library_scopes(self) -> list[LibraryScopeDTO]:
        """图库范围及 supported/unsupported/unknown 标记。"""
        ...

    def fetch_page(self, library_id: str, cursor: str | None, page_size: int) -> ScanPageDTO:
        """分页枚举。cursor=None 表示首页。协议异常抛 PaginationProtocolError。"""
        ...

    def build_download(self, resource_key: str, version_key: str) -> DownloadInstruction:
        """解析临时下载 URL（即用即取）。过期抛 DownloadURLExpiredError。"""
        ...

    def stream_download(
        self, instruction: DownloadInstruction, write_chunk  # noqa: ANN001
    ) -> DownloadOutcome:
        """流式下载：每收到一块调用 write_chunk(bytes)。
        Adapter 只负责传输与证据收集，完整性判定由 Verifier 完成。"""
        ...

    # ---------- 以下为真实适配器完整公开面（架构还债 5.3：fake/real 漂移防线） ----------
    # 声明在此使 runtime_checkable isinstance 对 fake 成为真实类型检查：
    # fake 缺任何成员即漂移暴露（tests/unit/test_fake_adapter.py 守护）。

    def store_password(self, password: str) -> None:
        """写入 Apple ID 密码（真实实现落加密库；fake 只标记不持久化）。"""
        ...

    def start(self) -> None:
        """显式启动后台生命周期（会话恢复）。幂等；构造不得有登录副作用。"""
        ...

    def auth_next(self) -> str:
        """WebUI 引导信号：connecting / mfa_required / mfa_sms_available /
        2sa_required / authenticated / login_failed / not_configured。"""
        ...

    def login_error(self) -> str | None:
        """最近一次登录失败的详情（已脱敏）；无失败为 None。"""
        ...

    def login_error_code(self) -> str | None:
        """最近一次登录失败的稳定错误码（供前端 i18n）；无失败为 None。"""
        ...

    def list_scope_options(self) -> list[dict]:
        """备份范围菜单（route/label/scope/supported[...]）。"""
        ...

    def list_trusted_phone_numbers(self) -> list[dict[str, Any]]:
        """可信号码列表（SMS 2FA 目标），元素含 id 与 obfuscated_number。"""
        ...

    def send_sms_code(self, device_id: int) -> bool:
        """请求 Apple 向指定可信号码发送验证码。"""
        ...

    def submit_sms_code(self, device_id: int, code: str) -> str:
        """提交短信验证码；成功 → AUTHENTICATED，被拒抛 AuthRequiredError。"""
        ...

    def list_2sa_devices(self) -> list[dict[str, Any]]:
        """旧版两步验证（2SA）的可信设备列表。"""
        ...

    def send_2sa_code(self, device: dict[str, Any]) -> bool:
        """向 2SA 可信设备发送验证码。"""
        ...

    def submit_2sa(self, device: dict[str, Any], code: str) -> str:
        """提交 2SA 验证码；成功 → AUTHENTICATED，被拒抛 AuthRequiredError。"""
        ...

    def refresh_download_url(self, resource_key: str, version_key: str) -> str | None:
        """过期 URL 重解析；无法解析返回 None（调用方走既有重试路径）。"""
        ...
