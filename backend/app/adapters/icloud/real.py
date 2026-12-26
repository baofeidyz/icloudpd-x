"""真实 iCloud Adapter —— vendored pyicloud_ipd (v1.35.0) 的窄接口封装。

审计依据：docs/upstream-audit.md。
- 认证：程序化驱动 PyiCloudService（非 TTY），密码经 provider 回调从
  受限 /config 文件读取；2FA 走 validate_2fa_code（源码确认路径，真实行为待验收）。
- 枚举：offset 分页 + 空 CPLAsset 页终止（ADR-0001）。
- 下载：即用即取临时 URL；v0.1 不做 Range 续传（ADR-0003）。

vendor 边界（架构还债 5.3）：对 pyicloud_ipd 的全部字段级依赖
（``PhotoAsset._asset_record``/``_master_record``、PhotoAsset/PyiCloudService
构造、photos 库 zone 结构、versions 属性）统一经
:mod:`backend.app.adapters.icloud.vendor_gateway` 访问——gateway 对每项依赖做
存在性断言，结构漂移显式报错（VENDOR_INCOMPATIBLE），绝不 getattr 静默产空数据。

构造副作用：``__init__`` 不再自动启动会话恢复（避免无人操作时触发 2FA 推送），
改显式幂等 :meth:`RealICloudAdapter.start`。装配路径（ServiceContainer 构造后
必调 ``set_metadata_provider``）经其惰性触发 start()，行为等价；**任何绕过
set_metadata_provider 的新调用方必须显式调 start()，否则重启静默恢复不生效**。
"""

from __future__ import annotations

import base64
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from backend.app.adapters.base import (
    AdapterError,
    AuthRequiredError,
    DownloadURLExpiredError,
    PaginationProtocolError,
    RateLimitedError,
)
from backend.app.adapters.icloud import vendor_gateway
from backend.app.adapters.icloud.vendor_gateway import (  # noqa: F401 —— 兼容再导出
    VendorCompatibilityError,
    ensure_vendor_on_path,
)
from backend.app.domain.dtos import (
    AssetDTO,
    CloudChecksum,
    DownloadInstruction,
    DownloadOutcome,
    LibraryScopeDTO,
    MediaType,
    ResourceDTO,
    ScanPageDTO,
)
from backend.app.domain.enums import AuthState, ResourceRole
from backend.app.lifecycle import stopping

logger = logging.getLogger(__name__)

# 上游 PHOTO_VERSION_LOOKUP 的原始版本字段前缀（审计 §3）——
# 单一事实来源在 vendor_gateway.VERSION_SPECS，此处为兼容再导出
VERSION_FIELDS = vendor_gateway.master_field_version_table()

DOWNLOADABLE_ROLES = vendor_gateway.DOWNLOADABLE_ROLE_KEYS

# _convert_photo_asset 的 config_sizes 未显式传入时的哨兵（None 是合法值 = 静态
# 基线，不能兼任默认值）：fetch_page 每扫描页解析一次后显式传入，避免逐资产
# DB 查询；省略时按当前扫描账号即时解析（既有单测/外部调用路径）
_UNSET_CONFIG_SIZES: Any = object()


def real_adapter_available() -> tuple[bool, str]:
    """探测真实适配器栈是否可导入（pyicloud_ipd + 传递依赖如 srp/fido2）。

    返回 (可用, 原因)。供适配器选择逻辑使用：不可用时绝不静默回退 fake。
    """
    try:
        ensure_vendor_on_path()
        import pyicloud_ipd.base  # noqa: F401
    except Exception as exc:  # noqa: BLE001 —— 任何导入失败都视为不可用
        return False, f"pyicloud_ipd import failed: {type(exc).__name__}: {exc}"
    return True, "ok"

# 上游 PHOTO_VERSION_LOOKUP 的原始版本字段前缀（审计 §3）
VERSION_FIELDS = {
    "original": "resOriginal",
    "original_alt": "resOriginalAlt",
    "live_motion_original": "resOriginalVidCompl",
    "medium": "resJPEGMed",
    "thumb": "resJPEGThumb",
    "adjusted": "resJPEGFull",
}

DOWNLOADABLE_ROLES = {"original", "original_alt", "live_motion_original"}


def cpl_checksum_to_hex(b64_checksum: str) -> str:
    """上游 fileChecksum 为 base64；解码为原始字节后转 hex（语义未验证，仅透传标识）。"""
    try:
        raw = base64.b64decode(b64_checksum)
        return raw.hex()
    except Exception as exc:  # noqa: BLE001
        raise AdapterError("UNKNOWN", f"invalid checksum encoding: {exc}") from exc


def parse_cpl_page(
    response: dict[str, Any],
    expected_roles_versions: set[str] | None = None,
    config_sizes: frozenset[str] | None = None,
) -> tuple[list[AssetDTO], bool]:
    """将 /records/query 响应转换为 DTO（记录级**参考解析**）。

    返回 (assets, terminal)。
    - 多 Asset 共享 Master：分别产出 Asset（逻辑照片数不丢失，T03）。
    - Master 缺失的 Asset：产出带 uncategorized_components 标记的 Asset，
      由扫描器记为问题 —— 上游是跳过+warning，我们绝不静默（审计 §6.4）。
    - 空 CPLAsset 页 = 正常终止（ADR-0001）。

    与生产路径（fetch_page → vendor PhotoAsset → _convert_photo_asset）的关系
    —— 架构还债 5.3 决策（见 change vendor-gateway-hardening design G4）：
    保留两条路径、字段级逻辑经 vendor_gateway 强制共用（VERSION_FIELDS 版本表、
    expected_roles、cpl_checksum_to_hex），角色/校验和/期望组件输出由构造保证
    一致。唯一的残差语义分叉：**master 缺失的 asset 在生产路径根本不可见**——
    vendor 枚举生成器（photos.py:798）对其「跳过 + warning」，无法产
    uncategorized_components；本函数是响应级解析，能看见并标记。合并（生产改走
    记录级解析）需自研 vendor 的分页/跨页 master 缓存/文件名解密，风险过大，
    故显式记录而非冒充「已消除」。
    """
    master_records: dict[str, dict[str, Any]] = {}
    asset_records: list[dict[str, Any]] = []
    for rec in response.get("records", []):
        rtype = rec.get("recordType")
        if rtype == "CPLAsset":
            asset_records.append(rec)
        elif rtype == "CPLMaster":
            master_records[rec["recordName"]] = rec

    if not asset_records:
        return [], True

    assets: list[AssetDTO] = []
    for asset in asset_records:
        master_ref = asset.get("fields", {}).get("masterRef", {}).get("value", {}).get("recordName")
        master = master_records.get(master_ref)
        resources: list[ResourceDTO] = []
        uncategorized: list[str] = []
        if master is None:
            uncategorized.append(f"master-{master_ref}-missing")
        else:
            resources = _parse_master_versions(master, config_sizes)

        # itemType.value 是 MIME 字符串（vendor photos.py ITEM_TYPES），不是整数
        item_type = asset.get("fields", {}).get("itemType", {}).get("value", "")
        is_video = item_type == "com.apple.quicktime-movie"
        media_type = MediaType.VIDEO if is_video else MediaType.IMAGE
        expected_roles = vendor_gateway.expected_roles(
            master,
            is_video,
            include_live=config_sizes is None or "live_motion_original" in config_sizes,
        )

        assets.append(
            AssetDTO(
                external_asset_id=asset.get("recordName", ""),
                media_type=media_type,
                resources=tuple(resources),
                expected_resource_roles=expected_roles,
                uncategorized_components=tuple(uncategorized),
            )
        )
    return assets, False


def _parse_master_versions(master: dict[str, Any], config_sizes: frozenset[str] | None = None) -> list[ResourceDTO]:
    fields = master.get("fields", {})
    resources: list[ResourceDTO] = []
    master_id = master.get("recordName", "")
    filename = None  # 文件名需解密逻辑，v0.1 以 asset id 命名（path_policy 兜底）
    for role_key, prefix in VERSION_FIELDS.items():
        # config_sizes=None → 静态基线（DOWNLOADABLE_ROLES）；提供时权威开关
        if config_sizes is None:
            if role_key not in DOWNLOADABLE_ROLES:
                continue  # 基线：medium/thumb 等不纳入备份集合（spec §5 默认策略）
        elif role_key not in config_sizes:
            continue
        entry = fields.get(f"{prefix}Res")  # 上游字段名为 {prefix}Res / {prefix}FileType
        if not entry or "value" not in entry:
            continue
        value = entry["value"]
        checksum = None
        if value.get("fileChecksum"):
            checksum = CloudChecksum(
                algorithm="fileChecksum(hex-of-base64)",
                value=cpl_checksum_to_hex(value["fileChecksum"]),
            )
        if role_key == "original":
            role = ResourceRole.ORIGINAL_IMAGE
            media_type = MediaType.IMAGE
        elif role_key in ("original_alt", "adjusted"):
            role = ResourceRole.EDITED_IMAGE
            media_type = MediaType.IMAGE
        elif role_key == "medium":
            role = ResourceRole.MEDIUM_IMAGE
            media_type = MediaType.IMAGE
        elif role_key == "thumb":
            role = ResourceRole.THUMB_IMAGE
            media_type = MediaType.IMAGE
        else:
            role = ResourceRole.LIVE_MOTION
            media_type = MediaType.VIDEO
        resources.append(
            ResourceDTO(
                external_resource_key=f"{master_id}:{prefix}",
                version_key=str(value.get("size", "unknown-size")),  # 推断键：审计 §3 无稳定版本 ID
                version_inferred=True,
                role=role,
                original_filename=filename,
                expected_size=value.get("size"),
                checksum=checksum,
                media_type=media_type,
                metadata={"download_prefix": prefix, "download_url": value.get("downloadURL")},
            )
        )
    return resources


def _expected_roles(master: dict[str, Any] | None, is_video: bool) -> tuple[str, ...]:
    """（兼容保留）已收敛至 vendor_gateway.expected_roles 的薄委托。"""
    return vendor_gateway.expected_roles(master, is_video)


class RealICloudAdapter:
    """ICloudAdapter 的真实实现。service_factory 可注入（测试用 mock）。"""

    kind = "real"  # 适配器种类标识（service 容器据此向 API 披露，诚实原则）

    # 会话恢复自动重试：覆盖新 2FA token 在 Apple 服务端的生效延迟窗口
    RESUME_RETRY_ATTEMPTS = 5
    RESUME_RETRY_DELAY_SECONDS = 90.0
    # 自动重登（begin_login）异步建连：轮询等 CONNECTING 落定再判定是否告警
    # （网络建连通常远快于此；超时仍 CONNECTING 视为需人工介入，照常提醒）
    AUTO_RELOGIN_SETTLE_SECONDS = 120.0
    _ACCOUNT_FILE = "icloud-account"  # 记录上次登录的 Apple ID 与 domain（username:domain）

    def __init__(
        self,
        config_dir: str,
        service_factory: Callable[[str, Callable[[str], str | None], str], Any] | None = None,
    ) -> None:
        self.config_dir = Path(config_dir)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self._username: str | None = None
        # 存的是 Apple ID 主密码（App 专用密码无法登录 iCloud 照片）——
        # 2026-12 起经 SecretStore AES-256-GCM 加密落盘，不再有明文文件；
        # 旧明文 apple-id-password 在首次读取/写入时自动迁移并删除
        from backend.app.secrets.store import SecretStore

        self._secrets = SecretStore(self.config_dir)
        self.cursor_store = SecretStore(Path(self.config_dir) / "scan-cursors")
        self._password_legacy_file = self.config_dir / "apple-id-password"
        self._service: Any = None
        self._state = AuthState.NOT_CONFIGURED.value
        self._lock = threading.Lock()
        self._service_factory = service_factory or self._default_service_factory
        # PENDING_MFA 的细分路径：push（默认）/ sms（有可信号码）/ 2sa（旧版两步验证）
        self._auth_method: str | None = None
        self._cached_sms_numbers: list[dict[str, Any]] = []
        # 共享图库枚举的真实结果（None=未试过 / True=成功 / False=失败）；
        # 供能力标记 shared_library_enumerable 取证（诚实原则：只反映已发生的事实）
        self.shared_enum_ok: bool | None = None
        self._domain = "com"
        self._resuming = False
        # 扫描时登记的下载 URL（resource_key → Apple 临时 URL，即用即取）
        # 下载 URL 缓存：resource_key → (url, 登记时间)。URL 时效极短（共享图库
        # 实测 <20 分钟），超过 URL_MAX_AGE_S 的缓存在下载前先刷新，省掉必败的 410
        self._url_registry: dict[str, tuple[str, float]] = {}
        self._url_registry_lock = threading.Lock()
        # 分页生成器状态（M5 修复：跨 fetch_page 复用 album，避免 O(n²) 重放）
        self._album: Any = None
        self._photos_gen: Any = None
        self._gen_pos = 0
        self._route: str = "library"
        # 云端期望总数缓存：按路由键控（路由切换不得串值；terminal 清当前路由）
        self._expected_total_cache: dict[str, int | None] = {}
        # 下载 URL 持久化兜底：容器注入回调 (resource_key, version_key) -> dict | None
        # （扫描时 URL 落库 metadata_json；重启后注册表为空，由此恢复）
        self._metadata_provider: Callable[[str, str], dict[str, Any] | None] | None = None
        # photo_size 设置回调（按账号）：入参 account_id（None = 全部账号并集，
        # 供 URL 刷新兜底），返回 vendor 角色键集合（photo_size.expand_config
        # 展开结果）或 None（无配置/读取失败 → 静态基线）。
        # 每次扫描页/URL 刷新现读（DB 主键查询开销极低），设置变更即时生效。
        self._photo_sizes_provider: Callable[[int | None], frozenset[str] | None] | None = None
        # 会话失效主动提醒：EventHub 注入（容器装配）；边沿触发——一次失效周期
        # 只发一条 auth 事件，恢复认证后重置，绝不逐请求刷屏
        self._event_hub: Any | None = None
        self._auth_event_notified = False
        # 当前扫描上下文的账号（scanner.run 前经 set_scan_account 登记；
        # 扫描由全局锁串行化，单适配器多账号复用安全）
        self._scan_account_id: int | None = None
        # 构造不再自动启动 resume（架构还债 5.3：构造副作用可能在无人操作时
        # 触发 2FA 推送）；显式 start() / set_metadata_provider 惰性触发
        self._resume_started = False

    def set_photo_size_provider(self, provider: Callable[[int | None], frozenset[str] | None]) -> None:
        """容器装配时注入 photo_size 设置读取回调（见 ServiceContainer）。"""
        self._photo_sizes_provider = provider

    def set_event_hub(self, hub: Any) -> None:
        """容器装配时注入 EventHub（会话失效 → auth 事件 → Telegram/SSE 提醒）。"""
        self._event_hub = hub

    def _notify_auth_event(self) -> None:
        """会话需要人工重新认证 → 发布 auth 事件（边沿触发，一次周期一条）。

        边沿标志仅在发布成功后置位：publish 失败（被捕获记 warning）不置位，
        本失效周期内的下一次探测可重试；无 hub 视为无需发布，直接置位避免
        后续每次探测都空转。
        """
        if self._auth_event_notified:
            return
        if self._event_hub is None:
            self._auth_event_notified = True
            return
        try:
            # 不带 message 文本：渠道各自本地化（Telegram 按页面语种渲染）
            self._event_hub.publish("auth", {"state": "AUTH_REQUIRED"})
        except Exception as exc:  # noqa: BLE001 —— 提醒是旁路，绝不阻断主流程
            logger.warning("auth event publish failed: %s", type(exc).__name__)
            return
        self._auth_event_notified = True

    def _mark_authenticated(self) -> None:
        """恢复/登录成功：重置失效提醒边沿（下次失效再发一条）。"""
        self._auth_event_notified = False

    def set_scan_account(self, account_id: int) -> None:
        """登记当前扫描的账号（photo_size 按账号解析的数据源）。"""
        self._scan_account_id = account_id

    def _photo_sizes_for(self, account_id: int | None) -> frozenset[str] | None:
        provider = self._photo_sizes_provider
        if provider is None:
            return None  # 无配置 → 静态基线
        try:
            result = provider(account_id)
        except Exception:  # noqa: BLE001 —— 设置读取失败绝不阻断扫描/下载
            logger.warning("photo_size provider failed; baseline sizes only")
            return None
        return frozenset(result) if result is not None else None

    def _config_sizes(self) -> frozenset[str] | None:
        """当前扫描账号的 photo_size 角色键集合（None → 基线）。"""
        return self._photo_sizes_for(self._scan_account_id)

    def _config_sizes_all(self) -> frozenset[str] | None:
        """全部账号 photo_size 并集（URL 刷新无账号上下文，取并集保证
        任一账号已纳管的资源总能刷新到 URL；只影响 URL 查找，不产生资源）。"""
        return self._photo_sizes_for(None)

    def set_metadata_provider(
        self, provider: Callable[[str, str], dict[str, Any] | None]
    ) -> None:
        """注入持久化元数据回调（容器装配时调用，见 ServiceContainer）。

        装配契约的一部分：既有装配路径（service.py 两条构造路径）构造后必调
        本方法 → 此处惰性触发 start()，保持 resume 行为等价（design G6）。
        """
        self._metadata_provider = provider
        self.start()

    def start(self) -> None:
        """显式启动后台会话恢复（幂等）。

        2026-12 架构还债 5.3：``__init__`` 直接起 resume 线程意味着任何构造
        （包括测试与多账号装配）都可能触发 2FA 推送。现在恢复只能经本方法启动；
        经 set_metadata_provider 装配的路径自动获得旧行为，绕过装配契约的调用方
        必须显式调用，否则重启静默恢复不生效（取舍已记录于模块 docstring）。
        """
        if self._resume_started:
            return
        self._resume_started = True
        self._try_resume_session()

    def _pcs_consent_async(self) -> None:
        """ADP（高级数据保护）账号解锁 PCS 保护数据（审计 M4）。

        上游 base.py request_pcs_consent：向用户设备推送 Web 访问批准请求，
        可能阻塞最长 120s —— 放后台线程，失败仅告警不阻断备份（非 ADP 账号
        一次调用直接跳到 requestPCS，幂等无害）。
        """
        service = self._service

        def _run() -> None:
            try:
                service.request_pcs_consent("photos")
                logger.info("pcs consent acknowledged (photos)")
            except Exception as exc:  # noqa: BLE001 —— 非 ADP 账号/网络抖动不阻断
                logger.warning(
                    "pcs consent unavailable (%s %s); downloads may fail with ACCESS_DENIED "
                    "if Advanced Data Protection is enabled",
                    type(exc).__name__, exc,
                )

        threading.Thread(target=_run, name="icloud-pcs-consent", daemon=True).start()

    def _invoke_service_factory(self, username: str) -> Any:
        """调用 service_factory：注入 factory 兼容 3 参（旧签名）与 4 参（含 domain）两种签名。"""
        return self._build_service(username, self._password_provider)

    def _build_service(self, username: str, password_provider: Any) -> Any:
        args = (username, password_provider, str(self.config_dir))
        try:
            import inspect

            if len(inspect.signature(self._service_factory).parameters) >= 4:
                return self._service_factory(*args, self._domain)
        except (TypeError, ValueError):  # 非标准 callable 无法内省 → 按旧签名调用
            pass
        return self._service_factory(*args)

    def _try_resume_session(self) -> None:
        """进程重启后静默恢复登录态（复用 pyicloud_ipd 落盘的 session token）。

        上游 authenticate() 先验证落盘 token（vendor base.py:301-310），有效则
        无需密码/2FA 直接恢复。token 失效时 provider 返回 None → 上游抛
        PyiCloudFailedLoginException，进入重试循环（新 2FA token 在 Apple 服务端
        有 ~5-7 分钟恢复拒绝窗口，cn 域更明显）；重试全部用尽仍失败时，用落盘
        密码自动发起完整登录（_auto_relogin_with_stored_password）。

        2026-12 设计取舍（推翻旧约束「绝不自动用落盘密码发起完整登录」）：
        旧约束担心 2FA 推送让用户困惑，但它把代价转嫁成了更糟的体验——重启后
        用户必须在 WebUI 重输 Apple ID 用户名密码。新策略下用户全程无需重输任何
        凭据，代价只是 iPhone 上多出一次 2FA 推送（批准即可）；推送不可用时走
        既有 PENDING_MFA/mfa_sms_available 流程输入验证码。目标：重启后任何
        情况下都不需要重新输入用户名和密码。
        """
        account_file = self.config_dir / self._ACCOUNT_FILE
        if not account_file.exists():
            return
        raw = account_file.read_text().strip()
        username, _, domain = raw.partition(":")
        if not username or (domain and domain not in ("com", "cn")):
            return
        domain = domain or "com"

        # 域必须在构建服务前就位：_build_service 经 self._domain 选端点
        # （setup.icloud.com vs setup.icloud.com.cn）。旧代码在恢复成功后才赋值
        # self._domain，导致 cn 账号冷启动恢复永远打全球端点而 421。
        self._domain = domain
        self._resuming = True
        self._state = "CONNECTING"

        def _resume_once() -> None:
            self._resume_attempt(username, domain)

        def _resume_with_retry() -> None:
            """恢复失败后自动重试：刚完成 2FA 的 token（尤其 cn 域）在 Apple 服务端
            需要几分钟才可用于会话恢复，启动时撞上该窗口会误报失败（实测 ~5-7 分钟）。
            期间用户手动登录（_resuming 被清）则立即停止重试。

            重试全部用尽仍失败 → 用落盘密码自动重登（而非每次失败都立即重登）：
            拒绝窗口内的失败多为暂时性，过早重登会让每次重启都多发一次 2FA 推送、
            徒增 Apple 侧登录频次；用完整个重试预算（~7.5 分钟）恰好覆盖实测窗口，
            大多数情况下静默恢复即成功，自动重登只是 token 确认失效后的兜底。"""
            _resume_once()
            for attempt in range(1, self.RESUME_RETRY_ATTEMPTS + 1):
                with self._lock:
                    if not self._resuming or self._state == AuthState.AUTHENTICATED.value:
                        return  # 用户已手动登录，重试作废
                if stopping.wait(self.RESUME_RETRY_DELAY_SECONDS):
                    return
                logger.info(
                    "icloud session resume retry %d/%d", attempt, self.RESUME_RETRY_ATTEMPTS
                )
                _resume_once()
                if self._state == AuthState.AUTHENTICATED.value:
                    return
            # 全部重试用尽：token 确认不可恢复 → 自动重登兜底。AUTH_REQUIRED
            # 提醒延后到重登尘埃落定：提前发会在自动重登随后成功（或用户批准
            # 推送即恢复）时变成假提醒；只有落定后仍未恢复认证（PENDING_MFA
            # 待输验证码 / ERROR / NOT_CONFIGURED 无密码）才需要人工介入。
            self._auto_relogin_with_stored_password(username, domain)
            deadline = time.monotonic() + self.AUTO_RELOGIN_SETTLE_SECONDS
            while self._state == "CONNECTING" and time.monotonic() < deadline:
                if stopping.wait(0.5):
                    return
            if self._state != AuthState.AUTHENTICATED.value:
                self._notify_auth_event()

        threading.Thread(target=_resume_with_retry, name="icloud-resume", daemon=True).start()

    def _resume_attempt(self, username: str, domain: str) -> None:
        """单次恢复尝试；成功置 AUTHENTICATED，失败回 NOT_CONFIGURED。

        入口互斥（审计 #5）：手动 begin_login 已接管（_resuming 被清）则直接放弃
        本次尝试——重试循环在 sleep 后唤醒的窗口内用户可能已完成手动登录，
        绝不能覆盖手动登录写入的 _service/_state。
        """
        with self._lock:
            if not self._resuming:
                return
        try:
            service = self._build_service(username, lambda: None)
            if getattr(service, "requires_2fa", False) or getattr(
                service, "requires_2sa", False
            ):
                raise RuntimeError("resumed session still requires mfa")  # token 半失效
            with self._lock:
                self._service = service
                self._username = username
                self._domain = domain
                self._auth_method = None
                self._state = AuthState.AUTHENTICATED.value
                self._mark_authenticated()
            self._pcs_consent_async()
            logger.info("icloud session resumed silently (%s)", username)
        except Exception as exc:  # noqa: BLE001 —— 恢复失败静默回退，不打扰用户
            logger.info("icloud session resume not possible: %s", type(exc).__name__)
            with self._lock:
                if self._resuming:
                    self._state = AuthState.NOT_CONFIGURED.value

    def _auto_relogin_with_stored_password(self, username: str, domain: str) -> None:
        """恢复重试用尽后的兜底：用落盘密码自动发起完整登录（begin_login）。

        用户只需在 iPhone 上批准 2FA 推送；推送不可用时 begin_login 走既有
        PENDING_MFA / mfa_sms_available 流程（WebUI 轮询自动引导输入验证码）。
        全程无需重输用户名/密码。

        互斥与状态机约定：
        - 手动 begin_login 已接管（_resuming 被清）时直接退出，绝不覆盖手动登录；
        - 密码文件缺失/为空/读取失败 → 保持 NOT_CONFIGURED，绝不抛未捕获异常；
        - begin_login 自身失败（PASSWORD_REQUIRED 等）→ 回 NOT_CONFIGURED，
          不卡在 CONNECTING。
        （check 与 begin_login 之间理论上存在极小的手动登录竞争窗口，与两次
        手动 begin_login 并发的既有语义一致，可接受。）
        """
        with self._lock:
            if not self._resuming or self._state != AuthState.NOT_CONFIGURED.value:
                logger.info("auto re-login skipped: manual login took over the state machine")
                return
        try:
            password = self._password_provider()
        except Exception as exc:  # noqa: BLE001 —— 文件不可读等 IO 失败不崩溃
            logger.warning("stored password unreadable, auto re-login skipped: %s", type(exc).__name__)
            password = None
        if not password:
            logger.info("no stored password; auto re-login skipped (manual login required)")
            with self._lock:
                self._resuming = False
            return
        logger.info(
            "resume retries exhausted; starting auto re-login with stored password "
            "(2FA push will be sent)"
        )
        try:
            self.begin_login(username, domain)
        except Exception as exc:  # noqa: BLE001 —— 启动失败保持 NOT_CONFIGURED，不卡 CONNECTING
            logger.warning("auto re-login failed to start: %s", type(exc).__name__)
            with self._lock:
                self._resuming = False
                if self._state == "CONNECTING":
                    self._state = AuthState.NOT_CONFIGURED.value

    # ---------- 认证（审计 §2 的程序化路径）----------

    def _default_service_factory(
        self,
        username: str,
        password_provider: Callable[[str], str | None],
        cookie_directory: str,
        domain: str = "com",
    ) -> Any:
        # 构造收口在 vendor_gateway（inspect 签名断言 + 关键字构造）：
        # 旧实现以第 4 个位置参数传 None（response_observer），vendor 改参数
        # 顺序会静默错位；现在签名漂移显式报 VENDOR_INCOMPATIBLE
        return vendor_gateway.build_service(username, password_provider, cookie_directory, domain)

    def store_password(self, password: str) -> None:
        self._secrets.set("apple_id_password", password)
        # 清掉可能残留的旧明文文件（迁移失败的兜底清理）
        try:
            self._password_legacy_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _password_provider(self) -> str | None:
        """vendored pyicloud_ipd 的 provider 约定为零参回调（base.py:313 `password_provider()`）。

        优先读加密库；读到旧明文文件时迁移进库并删除（一次性自愈）。
        仅剥离换行符（编辑器追加的 trailing newline 会破坏 SRP）；
        不 strip 空格 —— 以空格结尾的密码是合法密码。
        """
        stored = self._secrets.get("apple_id_password")
        if stored is not None:
            return stored.strip("\r\n") or None
        migrated = self._secrets.import_legacy("apple_id_password", self._password_legacy_file)
        if migrated is not None:
            return migrated.strip("\r\n") or None
        return None

    def auth_state(self) -> str:
        return self._state

    def begin_login(self, username: str, domain: str = "com") -> str:
        """构造 PyiCloudService（后台线程：网络调用不阻塞 API）。

        domain: "com"（国际）| "cn"（云上贵州运营的中国区 iCloud），默认 "com"；
        上游仅支持这两个值（base.py:108-119），其余值在此拒绝。
        完成后：requires_2fa → PENDING_MFA（按可信号码细分 push/sms）；
        requires_2sa → PENDING_MFA（方法标记 2sa）；否则 AUTHENTICATED。
        """
        domain = domain.strip().lower()
        if domain not in ("com", "cn"):
            raise AdapterError("VALIDATION", f"domain {domain!r} not supported (com/cn only)")

        # 真实登录需要 Apple ID 密码（登录表单写入受限文件后经 provider 读取）；
        # 缺失时明确报错，绝不静默发起注定失败的认证。
        if self._password_provider() is None:
            raise AdapterError(
                "PASSWORD_REQUIRED",
                "apple id password required: enter it in the login form",
            )

        with self._lock:
            if self._state == AuthState.PENDING_MFA.value:
                return self.auth_next()

        self._domain = domain
        # 记录账号信息供重启后静默恢复 session（_try_resume_session）；
        # 用户主动发起登录即接管状态机，未完成的 resume 不再回写状态
        self._resuming = False
        (self.config_dir / self._ACCOUNT_FILE).write_text(f"{username}:{domain}")

        def _connect() -> None:
            try:
                self._service = self._invoke_service_factory(username)
                if self._service.requires_2fa:
                    try:
                        self._service.trigger_push_notification()
                    except Exception:  # noqa: BLE001 —— 上游语义：失败非致命
                        logger.debug("push notification trigger failed; continuing")
                    self._auth_method = "2fa"
                    self._cached_sms_numbers = self._probe_sms_numbers()
                    self._state = AuthState.PENDING_MFA.value
                elif getattr(self._service, "requires_2sa", False):
                    # 旧版两步验证（HSA1）：走 trusted_devices 路径（审计 §2）
                    self._auth_method = "2sa"
                    self._state = AuthState.PENDING_MFA.value
                else:
                    self._state = AuthState.AUTHENTICATED.value
                    self._mark_authenticated()
                    self._pcs_consent_async()
            except Exception as exc:  # noqa: BLE001
                logger.error("login failed: %s", type(exc).__name__)
                self._state = AuthState.ERROR.value
                # 上游异常解析为 (错误码, 详情) 供前端 i18n 展示，再经脱敏层过滤
                # （详情可能含 URL/验证码形态内容，错误码保留 Apple serviceErrors code）
                from backend.app.adapters.icloud.login_errors import describe_login_exception
                from backend.app.observability.redaction import redact_text

                code, detail = describe_login_exception(exc)
                self._login_error_code = code
                self._login_error = redact_text(detail)

        self._state = "CONNECTING"
        self._login_error = None
        self._login_error_code = None
        self._username = username
        threading.Thread(target=_connect, name="icloud-auth", daemon=True).start()
        return "connecting"

    def auth_next(self) -> str:
        """WebUI 引导信号：mfa_required / mfa_sms_available / 2sa_required / authenticated 等。"""
        if self._state == "CONNECTING":
            return "connecting"
        if self._state == AuthState.PENDING_MFA.value:
            if self._auth_method == "2sa":
                return "2sa_required"
            if self._auth_method == "2fa" and self._cached_sms_numbers:
                return "mfa_sms_available"
            return "mfa_required"
        if self._state == AuthState.AUTHENTICATED.value:
            return "authenticated"
        if self._state == AuthState.ERROR.value:
            return "login_failed"
        return "not_configured"

    def login_error(self) -> str | None:
        return getattr(self, "_login_error", None)

    def login_error_code(self) -> str | None:
        """登录失败的稳定错误码（INVALID_CREDENTIALS / SRP_INIT_REFUSED 等），供前端 i18n。"""
        return getattr(self, "_login_error_code", None)

    def submit_mfa(self, code: str) -> str:
        if self._service is None:
            raise AuthRequiredError("AUTH_REQUIRED", "no active login session")
        ok = bool(self._service.validate_2fa_code(code))
        if ok:
            self._state = AuthState.AUTHENTICATED.value
            self._mark_authenticated()
            self._pcs_consent_async()
            return self._state
        raise AuthRequiredError("AUTH_EXPIRED", "2fa code rejected by Apple")

    # ---------- SMS 2FA / 2SA 路径（审计 §2：send_2fa_code_sms / validate_2fa_code_sms；
    # 2SA: trusted_devices + send_verification_code + validate_verification_code）----------

    def _require_service(self, label: str) -> Any:
        if self._service is None:
            raise AuthRequiredError("AUTH_REQUIRED", "no active login session")
        _ = label
        return self._service

    def _map_upstream(self, label: str, fn: Callable[[], Any]) -> Any:
        """上游调用包装：异常转 AdapterError（只记录异常类型，不透传可能含敏感信息的消息）。

        会话失效类（421/450/AUTHENTICATION_FAILED/ACCESS_DENIED/2SA）映射为
        AuthRequiredError：下载/扫描已有该语义的处理路径（引导重新认证），
        不能伪装成 UPSTREAM_ERROR 走无限退避重试（审计 #6）。
        """
        try:
            return fn()
        except (AuthRequiredError, AdapterError):
            raise
        except Exception as exc:  # noqa: BLE001
            from backend.app.adapters.icloud.login_errors import (
                KIND_AUTH_REQUIRED,
                classify_upstream_exception,
            )

            if classify_upstream_exception(exc) == KIND_AUTH_REQUIRED:
                raise AuthRequiredError(
                    "AUTH_REQUIRED",
                    f"{label} requires re-authentication ({type(exc).__name__})",
                ) from exc
            raise AdapterError("UPSTREAM_ERROR", f"{label} failed: {type(exc).__name__}") from exc

    def _probe_sms_numbers(self) -> list[dict[str, Any]]:
        """登录后探测可信手机号；空列表 = FIDO 分支信号（审计 §2，WebUI 无法替代）。"""
        try:
            return self._trusted_phone_numbers()
        except Exception:  # noqa: BLE001 —— 探测失败不阻断登录流
            logger.debug("trusted phone numbers probe failed; continuing")
            return []

    def _trusted_phone_numbers(self) -> list[dict[str, Any]]:
        service = self._require_service("trusted phone numbers")
        devices = self._map_upstream("trusted phone numbers", service.get_trusted_phone_numbers)
        return [
            {"id": int(d.id), "obfuscated_number": str(d.obfuscated_number)} for d in devices
        ]

    def list_trusted_phone_numbers(self) -> list[dict[str, Any]]:
        """可信号码列表（SMS 2FA 目标）。始终实时查询上游。"""
        numbers = self._trusted_phone_numbers()
        self._cached_sms_numbers = numbers
        return numbers

    def send_sms_code(self, device_id: int) -> bool:
        """请求 Apple 向指定可信号码发送验证码（send_2fa_code_sms）。"""
        service = self._require_service("sms code")
        return bool(self._map_upstream("send sms code", lambda: service.send_2fa_code_sms(device_id)))

    def submit_sms_code(self, device_id: int, code: str) -> str:
        """提交短信验证码（validate_2fa_code_sms）。成功 → AUTHENTICATED。"""
        service = self._require_service("sms code validation")
        ok = bool(
            self._map_upstream(
                "validate sms code", lambda: service.validate_2fa_code_sms(device_id, code)
            )
        )
        if ok:
            self._state = AuthState.AUTHENTICATED.value
            self._mark_authenticated()
            self._pcs_consent_async()
            return self._state
        raise AuthRequiredError("AUTH_EXPIRED", "sms 2fa code rejected by Apple")

    def list_2sa_devices(self) -> list[dict[str, Any]]:
        """旧版两步验证（2SA）的可信设备列表（trusted_devices）。"""
        service = self._require_service("2sa devices")
        devices = self._map_upstream("list 2sa devices", lambda: list(service.trusted_devices))
        return [dict(d) for d in devices]

    def send_2sa_code(self, device: dict[str, Any]) -> bool:
        """向 2SA 可信设备发送验证码（send_verification_code）。"""
        service = self._require_service("2sa code")
        return bool(
            self._map_upstream("send 2sa code", lambda: service.send_verification_code(dict(device)))
        )

    def submit_2sa(self, device: dict[str, Any], code: str) -> str:
        """提交 2SA 验证码（validate_verification_code）。成功 → AUTHENTICATED。"""
        service = self._require_service("2sa code validation")
        ok = bool(
            self._map_upstream(
                "validate 2sa code", lambda: service.validate_verification_code(dict(device), code)
            )
        )
        if ok:
            self._state = AuthState.AUTHENTICATED.value
            self._mark_authenticated()
            self._pcs_consent_async()
            return self._state
        raise AuthRequiredError("AUTH_EXPIRED", "2sa code rejected by Apple")

    def ensure_authenticated(self) -> None:
        if self._service is None or self._state != AuthState.AUTHENTICATED.value:
            raise AuthRequiredError("AUTH_REQUIRED", "adapter not authenticated")
        # 会话过期探测：真实行为未经专项验收
        if bool(getattr(self._service, "requires_2fa", False)):
            self._state = AuthState.EXPIRED.value
            # 会话失效 → 主动提醒（边沿触发：整个失效周期只发一条）
            self._notify_auth_event()
            raise AuthRequiredError("AUTH_EXPIRED", "session requires re-authentication")

    # ---------- 枚举 ----------

    def list_library_scopes(self) -> list[LibraryScopeDTO]:
        self.ensure_authenticated()
        # 索引未就绪等异常统一映射（审计 M6），不在 API 线程裸抛上游异常
        photos = self._map_upstream("photos service", lambda: self._service.photos)
        scopes = [
            LibraryScopeDTO(
                external_library_id="primary",
                scope="personal",
                supported=True,
                support_status="supported",
            )
        ]
        # 共享/隐藏/最近删除：上游有实现，真实覆盖未验证 → unknown（审计 §7）
        scopes.append(
            LibraryScopeDTO(
                external_library_id="shared-libraries",
                scope="shared_library",
                supported=False,
                support_status="unknown",
            )
        )
        _ = photos
        return scopes

    def list_scope_options(self) -> list[dict]:
        """备份范围菜单（真实枚举，可能有网络副作用；失败项诚实降级为 unsupported）。

        共享相簿：vendored pyicloud_ipd 无实现 → 显式 unsupported（绝不假选项）。
        """
        self.ensure_authenticated()
        options: list[dict] = [
            {
                "route": "library",
                "label": "个人图库（全部照片）",
                "scope": "personal",
                "supported": True,
            }
        ]
        # 相簿枚举（含智能文件夹与文件夹内相簿；路径即 vendor albums 的 key）
        try:
            albums = self._map_upstream("albums", lambda: self._photos_service().albums)
            for path in sorted(albums):
                options.append(
                    {
                        "route": f"album:{path}",
                        "label": path,
                        "scope": "personal",
                        "supported": True,
                    }
                )
        except Exception as exc:  # noqa: BLE001 —— 枚举失败降级为 unsupported，不炸整个菜单
            logger.warning("album enumeration failed: %s", type(exc).__name__)
            options.append(
                {
                    "route": "albums",
                    "label": "相簿",
                    "scope": "personal",
                    "supported": False,
                    "detail": f"enumeration failed: {type(exc).__name__}",
                }
            )
        # 共享图库（vendored 有实现；真实账号覆盖未验证 → 失败时标 unknown）
        try:
            libraries = self._map_upstream(
                "shared libraries", lambda: self._photos_service().shared_libraries
            )
            self.shared_enum_ok = True
            # cn（云上贵州）服务器的 shared 端点实测返回空列表，但共享 zone
            # （SharedSync-*）出现在 private 端点的 zones/list 里；上游 icloudpd
            # 的 --list-libraries 是 private | shared 的并集（base.py:1551-1553），
            # 下载解析也是 private 优先。这里对齐：并集去重后列出。
            private_names: list = []
            try:
                private_names = list(self._photos_service().private_libraries.keys())
            except Exception:  # noqa: BLE001 —— private 枚举失败不阻断 shared 列表
                logger.warning("private library enumeration failed", exc_info=True)
            merged = dict.fromkeys([*libraries.keys(), *(n for n in private_names if str(n).startswith("SharedSync-"))])
            if not merged:
                # 枚举成功但账号没有共享图库：明确标 empty，UI 不再显示成"未枚举到"
                options.append(
                    {
                        "route": "shared-libraries",
                        "label": "共享图库",
                        "scope": "shared_library",
                        "supported": False,
                        "support_status": "empty",
                        "detail": "no shared library zones on this account",
                    }
                )
            for name in merged:
                options.append(
                    {
                        "route": f"shared-lib:{name}",
                        "label": f"共享图库 {name}",
                        "scope": "shared_library",
                        "supported": True,
                    }
                )
        except Exception as exc:  # noqa: BLE001
            self.shared_enum_ok = False
            logger.warning("shared library enumeration failed: %s", type(exc).__name__)
            options.append(
                {
                    "route": "shared-libraries",
                    "label": "共享图库",
                    "scope": "shared_library",
                    "supported": False,
                    "support_status": "unknown",
                    "detail": f"enumeration failed: {type(exc).__name__}",
                }
            )
        # 共享相簿：vendor 无实现，诚实标注不可用
        options.append(
            {
                "route": "shared-albums",
                "label": "共享相簿",
                "scope": "shared_album",
                "supported": False,
                "support_status": "unsupported",
                "detail": "vendored pyicloud_ipd has no shared album implementation",
            }
        )
        return options

    def zone_checkpoint(self, route):
        self.ensure_authenticated()
        return vendor_gateway.zone_checkpoint(self._photos_service(), route)

    def zone_changes(self, route, zone, token):
        photos, removed, end, pages = vendor_gateway.changed_photos(
            self._photos_service(), route, zone, token
        )
        sizes = self._config_sizes()
        assets = [self._convert_photo_asset(photo, sizes) for photo in photos]
        for asset in assets:
            roles = {r.role.value for r in asset.resources}
            if (
                not roles.intersection({"original_image", "original_video"})
                or not set(asset.expected_resource_roles) <= roles
            ):
                raise vendor_gateway.RebuildRequired
        return assets, removed, end, pages

    def fetch_page(self, library_id: str, cursor: str | None, page_size: int) -> ScanPageDTO:
        """offset 语义：cursor 即 offset 字符串（ADR-0001）。

        library_id 即备份范围路由：
        - "library"：个人图库全部照片（默认，向后兼容）
        - "album:<path>"：个人图库内指定相簿
        - "shared-lib:<name>"：共享图库
        每路由独立分页协议（游标/页号均为路由局部）；路由切换时重建枚举器。

        M5 修复：跨 fetch_page 复用 vendor PhotoAlbum 的生成器（其内部按
        startRank=offset 每页一次请求，生成器位置即隐式游标）。仅在 cursor 与
        当前生成器位置不衔接时（断点恢复/重放）重建 album 并快进。
        """
        self.ensure_authenticated()
        try:
            offset = int(cursor) if cursor else 0
        except ValueError as exc:
            raise PaginationProtocolError("PAGINATION_INCOMPLETE", f"bad cursor {cursor!r}") from exc

        route_changed = self._route != library_id
        if self._photos_gen is None or offset != self._gen_pos or route_changed:
            # 新扫描（cursor=None→0 且无状态）、路由切换或位置不衔接：重建并快进
            if offset != self._gen_pos:
                logger.info("fetch_page fast-forward from %s to %s", self._gen_pos, offset)
            self._reset_pagination()
            self._route = library_id
            gen = self._route_album(library_id).photos
            for _ in range(offset):
                try:
                    next(gen)
                except StopIteration:
                    break
                self._gen_pos += 1
            self._photos_gen = gen

        assets: list[AssetDTO] = []
        duplicates = 0
        seen_in_page: set[str] = set()
        # photo_size 配置每扫描页解析一次（DB 主键查询），整页资产复用；
        # 逐资产解析会让每页多出 page_size 次查询（全量扫描纯开销）
        page_config_sizes = self._config_sizes()
        for _ in range(page_size):
            try:
                photo_asset = next(self._photos_gen)
            except StopIteration:
                break
            self._gen_pos += 1
            asset = self._convert_photo_asset(photo_asset, config_sizes=page_config_sizes)
            if asset.external_asset_id in seen_in_page:
                duplicates += 1
            seen_in_page.add(asset.external_asset_id)
            assets.append(asset)

        terminal = len(assets) < page_size
        # 云端计数按路由独立缓存：路由切换后不得读到其他路由的总数；
        # terminal 时清当前路由条目，下次扫描重新获取（保留 COUNT_CHANGED 探测）。
        # 计数必须在清空相册之前读取：一页就枚举完的小图库此前拿不到云端计数。
        expected_total = self._expected_total_cache.get(self._route)
        if expected_total is None:
            expected_total = self._expected_count(self._album)
        if terminal:
            self._reset_pagination(keep_expected=False)
        else:
            self._expected_total_cache[self._route] = expected_total
        return ScanPageDTO(
            page_no=offset // page_size,
            assets=tuple(assets),
            next_cursor=None if terminal else str(offset + page_size),
            terminal=terminal,
            expected_total=expected_total,
            duplicate_ids_in_page=duplicates,
        )

    def _reset_pagination(self, keep_expected: bool = True) -> None:
        self._album = None
        self._photos_gen = None
        self._gen_pos = 0
        if not keep_expected:
            self._expected_total_cache.pop(self._route, None)

    def _photos_service(self) -> Any:
        """photos 服务（首次访问会做 CheckIndexingState 轮询，最长 ~60s；
        未就绪抛 PyiCloudServiceNotActivatedException → 统一映射为带码错误，审计 M6）。"""
        return self._map_upstream("photos service", lambda: self._service.photos)

    def _route_album(self, route: str) -> Any:
        """备份范围路由 → vendor PhotoAlbum（范围选择菜单与 fetch_page 共用解析）。

        全分支统一赋值 self._album：fetch_page 的计数校验（_expected_count）依赖它，
        非主库路由漏赋值会让 expected_total 静默退化为 None（审计 #4）。
        """
        if route in ("library", "primary-library"):
            return self._get_primary_album()
        photos = self._photos_service()
        if route.startswith("album:"):
            path = route.split(":", 1)[1]
            albums = self._map_upstream("albums", lambda: photos.albums)
            if path not in albums:
                raise PaginationProtocolError(
                    "PAGINATION_INCOMPLETE", f"album not found: {path}"
                )
            self._album = albums[path]
            return self._album
        if route.startswith("shared-lib:"):
            name = route.split(":", 1)[1]
            libraries = self._map_upstream("shared libraries", lambda: photos.shared_libraries)
            # cn 服务器把共享 zone 放在 private 列表里：shared 端点查不到时回退
            library = libraries.get(name)
            if library is None:
                try:
                    library = photos.private_libraries.get(name)
                except Exception:  # noqa: BLE001 —— 回退失败保持原 NOT_FOUND 路径
                    library = None
            if library is None:
                raise PaginationProtocolError(
                    "PAGINATION_INCOMPLETE", f"shared library not found: {name}"
                )
            # PhotoLibrary.all 是 @property（vendor 约定，误加括号会 TypeError）
            album = self._map_upstream(f"shared library {name} album", lambda: library.all)
            self._album = album
            return album
        raise PaginationProtocolError("PAGINATION_INCOMPLETE", f"unknown route: {route}")

    def _get_primary_album(self) -> Any:
        # 按分区名选个人库，不取列表第一项：zones/list 的顺序不稳定，开了共享图库的
        # 账号上 SharedSync 分区可能排在前面，取第一项会把共享图库当成个人库来枚举。
        album = self._map_upstream(
            "primary album", lambda: vendor_gateway.primary_library(self._photos_service()).all
        )
        # vendor 的 PhotoLibrary.all 是 @property（返回 PhotoAlbum），不是方法 ——
        # 误加调用括号会抛 TypeError('PhotoAlbum' object is not callable)，
        # 扫描永远 FAILED（真实部署 .dev 日志中的 4 次崩溃即此根因）
        self._album = album
        return album

    def _expected_count(self, album: Any) -> int | None:
        try:
            return int(len(album))
        except Exception as exc:  # noqa: BLE001 —— count 接口可能失败，保持 None（未知）
            logger.warning("expected asset count unavailable: %s", type(exc).__name__)
            _ = exc
            return None

    def _convert_photo_asset(
        self, photo_asset: Any, config_sizes: Any = _UNSET_CONFIG_SIZES
    ) -> AssetDTO:
        """vendor PhotoAsset → AssetDTO。

        审计修正（登录后链路审计 C1/C2/M1/M2/M3）：
        - asset 身份用 CPLAsset 的 recordName（photo_asset.id 是 master id，
          共享 Master 的照片会被错误合并 → COUNT_MISMATCH fatal）
        - 版本字段 vendor `versions()` 已实现 asset 记录优先 / master 兜底
        - 下载 URL 即用即取（Apple 临时 URL），同时登记进内存注册表供
          build_download 取用；持久化由 upsert_cloud_resource 落 metadata_json
        - item_type 用 vendor 的 MIME 映射（itemType.value 是 MIME 字符串，
          不是整数 2）
        - 版本/私有记录/期望组件一律经 vendor_gateway（存在性断言：结构漂移
          显式报 VENDOR_INCOMPATIBLE；vendor 解析单条记录的数据级异常仍按
          既有语义告警跳过 —— 数据问题 ≠ 结构漂移）
        """
        ensure_vendor_on_path()
        from pyicloud_ipd.services.photos import AssetItemType

        # ---- asset 身份：CPLAsset recordName（master id 会合并共享 Master 的照片）----
        asset_record = vendor_gateway.asset_record_of(photo_asset)
        asset_id = asset_record.get("recordName") or photo_asset.id

        # ---- 媒体类型：vendor MIME 映射（photos.py ITEM_TYPES）----
        try:
            item_type = photo_asset.item_type
        except Exception:  # noqa: BLE001 —— itemType 缺失等异常按图片处理
            logger.warning("item_type failed for %s (treating as image)", asset_id, exc_info=True)
            item_type = None
        is_video = item_type == AssetItemType.MOVIE
        media_type = MediaType.VIDEO if is_video else MediaType.IMAGE

        # ---- 文件名：vendor 解密 filenameEnc（fallback 由 vendor 策略兜底）----
        try:
            filename = photo_asset.filename
        except Exception:  # noqa: BLE001 —— 文件名解密失败不阻断资源登记
            logger.warning("filename decrypt failed for %s (fallback naming)", asset_id, exc_info=True)
            filename = None

        # ---- 拍摄时间：vendor assetDate（UTC）；缺失时 vendor 回退 1970，
        # has_asset_date=False → 不写入 metadata（诚实缺失，目录结构按平铺落盘）----
        asset_date: Any = None
        try:
            if getattr(photo_asset, "has_asset_date", False):
                asset_date = getattr(photo_asset, "asset_date", None)
        except Exception:  # noqa: BLE001 —— 拍摄时间读取失败不阻断资源登记
            logger.warning("asset_date failed for %s (flat layout)", asset_id, exc_info=True)
            asset_date = None
        from backend.app.domain.storage_layout import asset_metadata_with_date

        asset_fields = asset_record.get("fields") or {}

        # ---- 版本与下载 URL ----
        # versions 收口在 vendor_gateway.backup_versions：@property dict 契约断言
        # （误当方法调用曾致零资源纳管 → 假"已验证备份"，2026-12 修复）+ size→role
        # 单一映射（与下载刷新共用）；角色口径与 refresh_download_url 由构造一致
        resources: list[ResourceDTO] = []
        # config_sizes 由调用方（fetch_page 每页解析一次）显式传入，避免逐资产
        # DB 查询；未传入时（既有单测/外部调用）按当前扫描账号即时解析
        if config_sizes is _UNSET_CONFIG_SIZES:
            config_sizes = self._config_sizes()
        try:
            versions = vendor_gateway.backup_versions(photo_asset, is_video=is_video, config_sizes=config_sizes)
        except vendor_gateway.VendorCompatibilityError:
            raise
        except Exception as exc:  # noqa: BLE001 —— vendor 解析记录的数据级失败，告警跳过
            logger.warning("asset %s versions failed: %s", asset_id, type(exc).__name__)
            versions = []
        for version in versions:
            role = version.role
            # 按版本修正落盘文件名（对齐上游 icloudpd 语义）：
            # - live_motion 是视频内容，必须用 .MOV 扩展名（误用照片的 .HEIC 名
            #   会让 macOS 预览打不开 → 用户侧表现为「文件损坏」）；
            # - Apple 对 HEVC/HEIF 系照片的 filenameEnc 原生命名是 .HIF，统一
            #   归一为 .HEIC（同一容器格式，用户期望的扩展名）；
            # - edited 系版本（alternative/adjusted）与 original 同名（Apple 都给
            #   IMG_x.HEIC）→ 加后缀防同路径互覆（DB 对 (storage_root_id,
            #   relative_path) 有唯一约束）：alternative 用 -edited（上游语义），
            #   adjusted 用 -adjusted（对齐 icloudpd PHOTO_SIZE=adjusted 命名）。
            version_filename = filename
            if role is ResourceRole.LIVE_MOTION and version_filename:
                version_filename = f"{Path(version_filename).stem}.MOV"
            elif version_filename and version_filename.lower().endswith(".hif"):
                # Apple 对 HEVC/HEIF 系照片（含替代格式）的 filenameEnc 原生命名
                # 是 .HIF；同一容器格式，统一归一为 .HEIC（用户期望的扩展名）
                version_filename = version_filename[:-4] + ".HEIC"
            if version_filename and role in (ResourceRole.MEDIUM_IMAGE, ResourceRole.THUMB_IMAGE):
                suffix = "-medium" if role is ResourceRole.MEDIUM_IMAGE else "-thumb"
                stem, dot, ext = version_filename.rpartition(".")
                version_filename = f"{stem}{suffix}.{ext}" if dot else f"{version_filename}{suffix}"
            elif role in (ResourceRole.EDITED_IMAGE, ResourceRole.EDITED_VIDEO) and version_filename:
                suffix = "-adjusted" if version.size_key == "adjusted" else "-edited"
                stem, dot, ext = version_filename.rpartition(".")
                version_filename = f"{stem}{suffix}.{ext}" if dot else f"{version_filename}{suffix}"
            checksum = None
            if version.checksum_b64:
                try:
                    checksum = CloudChecksum(
                        algorithm="fileChecksum(hex-of-base64)",
                        value=cpl_checksum_to_hex(version.checksum_b64),
                    )
                except AdapterError:
                    checksum = None
            resource_key = vendor_gateway.resource_identity(photo_asset.id, asset_id, version)
            version_key = str(version.size) if version.size is not None else "unknown-size"
            if version.size_key == "adjusted":
                from backend.app.domain.identity import inferred_version_key

                prefix = "resVidFull" if is_video else "resJPEGFull"
                uti = (asset_fields.get(prefix + "FileType") or {}).get("value")
                ext = {
                    "public.heic": "HEIC",
                    "public.jpeg": "JPG",
                    "com.apple.quicktime-movie": "MOV",
                    "public.mpeg-4": "MP4",
                }.get(uti)
                if ext and version_filename:
                    version_filename = str(Path(version_filename).with_suffix("." + ext))
                version_key = inferred_version_key(
                    size=version.size,
                    role=role.value,
                    filename=version_filename,
                    checksum=checksum.value if checksum else asset_record.get("recordChangeTag"),
                ).value

            # 登记下载 URL（即用即取；build_download 由此取用，过期前自动刷新）
            with self._url_registry_lock:
                self._url_registry[self._cache_key(resource_key,version_key)] = (version.url, time.time())
            resources.append(
                ResourceDTO(
                    external_resource_key=resource_key,
                    version_key=version_key,
                    version_inferred=True,
                    role=role,
                    original_filename=version_filename,
                    expected_size=version.size,
                    checksum=checksum,
                    media_type=media_type,
                    metadata=asset_metadata_with_date(
                        {"download_prefix": version.download_prefix, "download_url": version.url},
                        asset_date,
                    ),
                )
            )

        expected_roles = vendor_gateway.expected_roles(
            vendor_gateway.master_record_of(photo_asset),
            is_video,
            include_live=config_sizes is None or "live_motion_original" in config_sizes,
        )
        return AssetDTO(
            external_asset_id=asset_id,
            media_type=media_type,
            resources=tuple(resources),
            expected_resource_roles=expected_roles,
            confirmed_unedited=(
                (asset_fields.get("adjustmentRenderType") or {}).get("value") == 0
                and ("resVidFullRes" if is_video else "resJPEGFullRes") not in asset_fields
                and bool(resources)
            ),
        )

    # ---------- 下载 ----------

    @staticmethod
    def _cache_key(key, version):
        return f"{key}/{version}" if key.endswith(":adjusted") else key

    def refresh_download_url(self, resource_key: str, version_key: str) -> str | None:
        """410 URL 过期时按 master recordName 单查 CPLMaster，取最新下载 URL。

        背景：Apple 下载 URL 时效很短（共享图库 URL 实测 <20 分钟即 410 Gone），
        扫描时缓存的 registry/metadata URL 到下载时常常已过期。vendor 没有
        单资产 API，records/lookup 本地补丁已整体收口至
        vendor_gateway.lookup_master_versions（zone 结构存在性断言 + 与扫描
        共用的版本/角色映射），本方法只做 URL 登记与返回。

        resource_key 形如 '<masterRecordName>:<role>:<versionName>'。
        """
        master_name = resource_key.split(":", 1)[0]
        photos = self._photos_service()
        if resource_key.endswith(":adjusted"):
            if "@" not in master_name:
                return None
            mid, aid = master_name.split("@", 1)
            for library in [*photos.private_libraries.values(), *photos.shared_libraries.values()]:
                try:
                    asset, master = vendor_gateway._cleanup_pair(library, aid, mid)
                except (AdapterError, KeyError, ValueError):
                    continue
                current = self._convert_photo_asset(
                    vendor_gateway.new_photo_asset(master, asset), self._config_sizes_all()
                )
                for r in current.resources:
                    if r.external_resource_key == resource_key and r.version_key == version_key:
                        return r.metadata["download_url"]
            return None
        versions = vendor_gateway.lookup_master_versions(photos, master_name, config_sizes=self._config_sizes_all())
        target_url: str | None = None
        if versions:
            with self._url_registry_lock:
                for version in versions:
                    rkey = f"{master_name}:{version.role.value}:{version.size_key}"
                    self._url_registry[rkey] = (version.url, time.time())
                    if rkey == resource_key:
                        target_url = version.url
        if target_url is not None:
            logger.info("download url refreshed for %s", master_name)
        return target_url

    def build_download(self, resource_key: str, version_key: str) -> DownloadInstruction:
        """解析下载 URL（审计 C1/C2 修复）。

        URL 来源优先级：
        1. 本进程扫描时登记的注册表（最新鲜，即用即取）——超过时效先刷新再取；
        2. 容器注入的持久化元数据回调（扫描时落库 metadata_json，重启后可用）。
        URL 均 process 内解析，绝不入日志。URL 过期由 stream_download 的
        401/403/421 映射为 DownloadURLExpiredError，经重试/重扫路径恢复。
        """
        self.ensure_authenticated()
        # 缓存 URL 超过时效（共享图库 URL 实测 <20 分钟即 410）先刷新，
        # 避免每任务都「410 → 刷新 → 重试」白打一轮
        url_max_age_s = int(os.environ.get("DOWNLOAD_URL_MAX_AGE_S", "300"))
        with self._url_registry_lock:
            entry = self._url_registry.get(self._cache_key(resource_key,version_key))
        stale = entry is not None and (time.time() - entry[1]) > url_max_age_s
        if stale:
            refresh = getattr(self, "refresh_download_url", None)
            if callable(refresh):
                try:
                    if refresh(resource_key, version_key) is not None:
                        with self._url_registry_lock:
                            entry = self._url_registry.get(self._cache_key(resource_key,version_key))
                except Exception:  # noqa: BLE001 —— 预刷新失败走原有过期重试路径
                    logger.warning("pre-download url refresh failed for %s", resource_key, exc_info=True)
        url: str | None = None
        with self._url_registry_lock:
            url = entry[0] if entry is not None else None
        if not url and self._metadata_provider is not None:
            try:
                metadata = self._metadata_provider(resource_key, version_key)
            except Exception:  # noqa: BLE001 —— 兜底回调失败不阻断主路径
                logger.warning("metadata provider failed for %s (url may 404)", resource_key, exc_info=True)
                metadata = None
            if metadata:
                url = metadata.get("download_url")
        if not url:
            raise AdapterError(
                "RESOURCE_NOT_FOUND",
                "download url not resolved; run a scan to refresh download urls",
            )
        resource = ResourceDTO(
            external_resource_key=resource_key,
            version_key=version_key,
            version_inferred=True,
            role=ResourceRole.UNKNOWN,
            original_filename=None,
            expected_size=None,
            checksum=None,
            media_type=MediaType.UNKNOWN,
        )
        return DownloadInstruction(
            resource=resource, download_url=url, range_resume_supported=False
        )

    def cleanup_camera(self, route, asset_id, key):
        self.ensure_authenticated()
        return vendor_gateway.cleanup_camera(self._photos_service(), route, asset_id, key)

    def legacy_edit_preview(self, route, asset_id, key, size, algorithm, checksum):
        self.ensure_authenticated()
        photos = self._require_service("download").photos
        library = vendor_gateway._cleanup_library(photos, route)
        asset, _ = vendor_gateway._cleanup_pair(library, asset_id, key.split(":", 1)[0])
        fields = asset["fields"]
        data = fields["resJPEGFullRes"]["value"]
        url = data["downloadURL"]
        if (
            algorithm != "fileChecksum(hex-of-base64)"
            or not checksum
            or cpl_checksum_to_hex(data["fileChecksum"]) != checksum
            or data["size"] != size
            or not url.startswith("https://")
        ):
            raise AdapterError("PREVIEW_FAILED", "Legacy edit does not match snapshot")
        mime = {"public.heic": "image/heic", "public.jpeg": "image/jpeg"}[
            fields["resJPEGFullFileType"]["value"]
        ]
        return mime, self._preview_fetcher(url)

    def preview_version(self, route, asset_id, resource_key, video, *, thumbnail=False):
        self.ensure_authenticated()
        service = self._require_service("download")
        version = vendor_gateway.preview_version(service.photos, route, asset_id, resource_key, video, thumbnail=thumbnail)
        if not version:
            return None
        url, size, mime = version
        return size, mime, self._preview_fetcher(url)

    def _preview_fetcher(self, url):
        service = self._require_service("download")

        def fetch(start, end):
            headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
            return service.session.get(url, headers=headers, stream=True, timeout=30)

        return fetch

    def open_preview(self, key: str, version: str, start: int, end: int):
        instruction = self.build_download(key, version)
        session = self._require_service("download").session
        headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}

        def fetch(url):
            return session.get(url, headers=headers, stream=True, timeout=30)

        try:
            response = fetch(instruction.download_url)
        except Exception as exc:
            if str(getattr(exc, "code", "")) != "410":
                raise
        else:
            if response.status_code != 410:
                return response
            response.close()
        fresh = self.refresh_download_url(key, version)
        if not fresh:
            raise AdapterError("URL_EXPIRED", "Preview URL expired")
        return fetch(fresh)

    def stream_download(self, instruction: Any, write_chunk: Callable[[bytes], None]) -> DownloadOutcome:
        """流式下载：经 vendor download_asset 走已认证会话；v0.1 不续传（ADR-0003）。"""
        ensure_vendor_on_path()
        from pyicloud_ipd.services.photos import download_asset

        service = self._require_service("download")
        url = instruction.download_url
        try:
            response = download_asset(service.session, url, start=0)
        except Exception as exc:  # noqa: BLE001 —— 会话/网络异常统一转 AdapterError
            # 410 Gone = 签名 URL 已过期（Apple 时效极短，共享图库尤甚），
            # 必须走「刷新 URL 重试」路径，而不是普通传输失败退避
            if str(getattr(exc, "code", "") or "") == "410":
                raise DownloadURLExpiredError("URL_EXPIRED", "download URL gone (410); refresh required") from exc
            raise AdapterError("TRANSFER_FAILED", f"{type(exc).__name__}: download request failed") from exc
        try:
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                raise RateLimitedError(int(retry_after) if retry_after and retry_after.isdigit() else None)
            if response.status_code in (401, 403, 421):
                # Apple 临时 URL 过期或会话失效：重扫可刷新 URL
                raise DownloadURLExpiredError("AUTH_EXPIRED", f"download rejected: HTTP {response.status_code}")
            if response.status_code >= 400:
                raise AdapterError("HTTP_ERROR", f"HTTP {response.status_code}")

            content_type = response.headers.get("Content-Type", "")
            if content_type.startswith(("text/html", "application/json")):
                return DownloadOutcome(
                    bytes_written=0,
                    http_status=response.status_code,
                    content_type=content_type,
                    complete_transfer=False,
                    error_code="NON_MEDIA_RESPONSE",
                )

            total = 0
            for chunk in response.iter_content(chunk_size=1 << 20):
                write_chunk(chunk)
                total += len(chunk)
            return DownloadOutcome(
                bytes_written=total,
                http_status=response.status_code,
                content_type=content_type,
                complete_transfer=True,
            )
        finally:
            response.close()

    def move_to_recently_deleted(
        self,
        library_id: str,
        asset_id: str,
        resources: dict[str, tuple[int, str]],
        *,
        account_key: str,
        before_write: Callable[[], None],
    ) -> None:
        self.ensure_authenticated()
        service = self._service

        def check_session() -> None:
            self.ensure_authenticated()
            if self._service is not service:
                raise AdapterError("CLEANUP_REJECTED", "cloud session changed")

        def revalidate() -> None:
            check_session()
            before_write()
            check_session()

        vendor_gateway.move_to_recently_deleted(
            service, library_id, asset_id, resources, account_key=account_key, before_write=revalidate
        )
