"""真实 iCloud Adapter —— vendored pyicloud_ipd (v1.35.0) 的窄接口封装。

审计依据：docs/upstream-audit.md。
- 认证：程序化驱动 PyiCloudService（非 TTY），密码经 provider 回调从
  受限 /config 文件读取；2FA 走 validate_2fa_code（源码确认路径，真实行为待验收）。
- 枚举：offset 分页 + 空 CPLAsset 页终止（ADR-0001）。
- 下载：即用即取临时 URL；v0.1 不做 Range 续传（ADR-0003）。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from backend.app.adapters.base import (
    AdapterError,
    AuthRequiredError,
    DownloadURLExpiredError,
    PaginationProtocolError,
    RateLimitedError,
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

logger = logging.getLogger(__name__)


def ensure_vendor_on_path() -> None:
    """将 backend/vendor 加入 sys.path。

    pyicloud_ipd 以 vendored 源码随仓库分发（backend/vendor/pyicloud_ipd，
    见 PROVENANCE.md），不是 pip 依赖；Docker 镜像与源码运行均需此路径。
    """
    vendor_dir = Path(__file__).resolve().parents[3] / "vendor"
    if vendor_dir.is_dir() and str(vendor_dir) not in sys.path:
        sys.path.insert(0, str(vendor_dir))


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
) -> tuple[list[AssetDTO], bool]:
    """将 /records/query 响应转换为 DTO。

    返回 (assets, terminal)。
    - 多 Asset 共享 Master：分别产出 Asset（逻辑照片数不丢失，T03）。
    - Master 缺失的 Asset：产出带 uncategorized_components 标记的 Asset，
      由扫描器记为问题 —— 上游是跳过+warning，我们绝不静默（审计 §6.4）。
    - 空 CPLAsset 页 = 正常终止（ADR-0001）。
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
            resources = _parse_master_versions(master)

        # itemType.value 是 MIME 字符串（vendor photos.py ITEM_TYPES），不是整数
        item_type = asset.get("fields", {}).get("itemType", {}).get("value", "")
        is_video = item_type == "com.apple.quicktime-movie"
        media_type = MediaType.VIDEO if is_video else MediaType.IMAGE
        expected_roles = _expected_roles(master, is_video)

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


def _parse_master_versions(master: dict[str, Any]) -> list[ResourceDTO]:
    fields = master.get("fields", {})
    resources: list[ResourceDTO] = []
    master_id = master.get("recordName", "")
    filename = None  # 文件名需解密逻辑，v0.1 以 asset id 命名（path_policy 兜底）
    for role_key, prefix in VERSION_FIELDS.items():
        if role_key not in DOWNLOADABLE_ROLES:
            continue  # medium/thumb 不纳入备份集合（spec §5 默认策略）
        entry = fields.get(f"{prefix}Res")  # 上游字段名为 {prefix}Res / {prefix}FileType
        if not entry or "value" not in entry:
            continue
        value = entry["value"]
        checksum = None
        if value.get("fileChecksum"):
            checksum = CloudChecksum(
                algorithm="fileChecksum(hex-of-base64)",
                value=cpl_checksum_to_hex(value["fileChecksum"]),
                verified_semantics=False,  # 语义未验证（审计 §4）—— 永远不冒充
            )
        if role_key == "original":
            role = ResourceRole.ORIGINAL_IMAGE
            media_type = MediaType.IMAGE
        elif role_key == "original_alt":
            role = ResourceRole.EDITED_IMAGE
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
    """上游期望组件（T04）：Live Photo（照片 + 伴随视频）。"""
    if master is None:
        return ()
    if is_video:
        return ("original_video",)
    fields = master.get("fields", {})
    has_companion = any(
        entry for key, entry in fields.items() if key.startswith("resOriginalVidCompl")
    )
    if has_companion:
        return ("original_image", "live_motion")
    return ("original_image",)


class RealICloudAdapter:
    """ICloudAdapter 的真实实现。service_factory 可注入（测试用 mock）。"""

    kind = "real"  # 适配器种类标识（service 容器据此向 API 披露，诚实原则）

    # 会话恢复自动重试：覆盖新 2FA token 在 Apple 服务端的生效延迟窗口
    RESUME_RETRY_ATTEMPTS = 5
    RESUME_RETRY_DELAY_SECONDS = 90.0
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
        self._expected_total_cache: int | None = None
        # 下载 URL 持久化兜底：容器注入回调 (resource_key, version_key) -> dict | None
        # （扫描时 URL 落库 metadata_json；重启后注册表为空，由此恢复）
        self._metadata_provider: Callable[[str, str], dict[str, Any] | None] | None = None
        # 进程重启后静默恢复登录态（复用落盘 session token，见方法 docstring）
        self._try_resume_session()

    def set_metadata_provider(
        self, provider: Callable[[str, str], dict[str, Any] | None]
    ) -> None:
        """注入持久化元数据回调（容器装配时调用，见 ServiceContainer）。"""
        self._metadata_provider = provider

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
            """单次恢复尝试；成功置 AUTHENTICATED，失败回 NOT_CONFIGURED。"""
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
                self._pcs_consent_async()
                logger.info("icloud session resumed silently (%s)", username)
            except Exception as exc:  # noqa: BLE001 —— 恢复失败静默回退，不打扰用户
                logger.info("icloud session resume not possible: %s", type(exc).__name__)
                with self._lock:
                    if self._resuming:
                        self._state = AuthState.NOT_CONFIGURED.value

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
                time.sleep(self.RESUME_RETRY_DELAY_SECONDS)
                logger.info(
                    "icloud session resume retry %d/%d", attempt, self.RESUME_RETRY_ATTEMPTS
                )
                _resume_once()
                if self._state == AuthState.AUTHENTICATED.value:
                    return
            # 全部重试用尽：token 确认不可恢复 → 自动重登兜底
            self._auto_relogin_with_stored_password(username, domain)

        threading.Thread(target=_resume_with_retry, name="icloud-resume", daemon=True).start()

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
        # 延迟 import：仅在真实适配器使用时加载（测试/无账号环境不触碰网络栈）
        ensure_vendor_on_path()
        from pyicloud_ipd.base import PyiCloudService

        # domain: "com"（国际）| "cn"（云上贵州运营的中国区）；上游仅支持这两个值
        return PyiCloudService(
            domain,
            username,
            password_provider,
            None,
            cookie_directory=cookie_directory,
        )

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
        """上游调用包装：异常转 AdapterError（只记录异常类型，不透传可能含敏感信息的消息）。"""
        try:
            return fn()
        except (AuthRequiredError, AdapterError):
            raise
        except Exception as exc:  # noqa: BLE001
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
            self._pcs_consent_async()
            return self._state
        raise AuthRequiredError("AUTH_EXPIRED", "2sa code rejected by Apple")

    def ensure_authenticated(self) -> None:
        if self._service is None or self._state != AuthState.AUTHENTICATED.value:
            raise AuthRequiredError("AUTH_REQUIRED", "adapter not authenticated")
        # 会话过期探测：真实行为未经专项验收
        if bool(getattr(self._service, "requires_2fa", False)):
            self._state = AuthState.EXPIRED.value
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
        for _ in range(page_size):
            try:
                photo_asset = next(self._photos_gen)
            except StopIteration:
                break
            self._gen_pos += 1
            asset = self._convert_photo_asset(photo_asset)
            if asset.external_asset_id in seen_in_page:
                duplicates += 1
            seen_in_page.add(asset.external_asset_id)
            assets.append(asset)

        terminal = len(assets) < page_size
        if terminal:
            self._reset_pagination(keep_expected=False)
        if self._expected_total_cache is None:
            self._expected_total_cache = self._expected_count(self._album)
        expected_total = self._expected_total_cache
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
            self._expected_total_cache = None

    def _photos_service(self) -> Any:
        """photos 服务（首次访问会做 CheckIndexingState 轮询，最长 ~60s；
        未就绪抛 PyiCloudServiceNotActivatedException → 统一映射为带码错误，审计 M6）。"""
        return self._map_upstream("photos service", lambda: self._service.photos)

    def _route_album(self, route: str) -> Any:
        """备份范围路由 → vendor PhotoAlbum（范围选择菜单与 fetch_page 共用解析）。"""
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
            return albums[path]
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
            return self._map_upstream(f"shared library {name} album", lambda: library.all)
        raise PaginationProtocolError("PAGINATION_INCOMPLETE", f"unknown route: {route}")

    def _get_primary_album(self) -> Any:
        libraries = self._map_upstream("private libraries", lambda: self._photos_service().private_libraries)
        if not libraries:
            raise PaginationProtocolError("PAGINATION_INCOMPLETE", "no private library found")
        # vendor 的 PhotoLibrary.all 是 @property（返回 PhotoAlbum），不是方法 ——
        # 误加调用括号会抛 TypeError('PhotoAlbum' object is not callable)，
        # 扫描永远 FAILED（真实部署 .dev 日志中的 4 次崩溃即此根因）
        album = self._map_upstream("primary album", lambda: next(iter(libraries.values())).all)
        self._album = album
        return album

    def _expected_count(self, album: Any) -> int | None:
        try:
            return int(len(album))
        except Exception as exc:  # noqa: BLE001 —— count 接口可能失败，保持 None（未知）
            logger.warning("expected asset count unavailable: %s", type(exc).__name__)
            _ = exc
            return None

    def _convert_photo_asset(self, photo_asset: Any) -> AssetDTO:
        """vendor PhotoAsset → AssetDTO。

        审计修正（登录后链路审计 C1/C2/M1/M2/M3）：
        - asset 身份用 CPLAsset 的 recordName（photo_asset.id 是 master id，
          共享 Master 的照片会被错误合并 → COUNT_MISMATCH fatal）
        - 版本字段 vendor `versions()` 已实现 asset 记录优先 / master 兜底
        - 下载 URL 即用即取（Apple 临时 URL），同时登记进内存注册表供
          build_download 取用；持久化由 upsert_cloud_resource 落 metadata_json
        - item_type 用 vendor 的 MIME 映射（itemType.value 是 MIME 字符串，
          不是整数 2）
        """
        ensure_vendor_on_path()
        from pyicloud_ipd.services.photos import AssetItemType
        from pyicloud_ipd.version_size import AssetVersionSize, LivePhotoVersionSize

        # ---- asset 身份：CPLAsset recordName（master id 会合并共享 Master 的照片）----
        asset_record = getattr(photo_asset, "_asset_record", {}) or {}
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

        # ---- 版本与下载 URL ----
        # 注意：vendored pyicloud_ipd 的 versions 是 @property（返回 dict），不是方法；
        # 误加调用括号会对 dict 再次调用 → 每个资产都 TypeError → 零资源纳管 →
        # 分母为 0 曾导致假"已验证备份"（诚实原则事故，2026-12 修复）
        resources: list[ResourceDTO] = []
        try:
            versions = dict(photo_asset.versions)
        except Exception as exc:  # noqa: BLE001
            logger.warning("asset %s versions failed: %s", asset_id, type(exc).__name__)
            versions = {}
        for size_key, version in versions.items():
            url = getattr(version, "url", None)
            if not url:
                continue
            if size_key == AssetVersionSize.ORIGINAL:
                role = ResourceRole.ORIGINAL_VIDEO if is_video else ResourceRole.ORIGINAL_IMAGE
            elif size_key == AssetVersionSize.ALTERNATIVE:
                role = ResourceRole.EDITED_VIDEO if is_video else ResourceRole.EDITED_IMAGE
            elif size_key == LivePhotoVersionSize.ORIGINAL:
                role = ResourceRole.LIVE_MOTION
            else:
                continue  # medium/thumb/adjusted 不纳入备份集合（spec §5 默认策略）
            # 按版本修正落盘文件名（对齐上游 icloudpd 语义）：
            # - live_motion 是视频内容，必须用 .MOV 扩展名（误用照片的 .HEIC 名
            #   会让 macOS 预览打不开 → 用户侧表现为「文件损坏」）；
            # - edited 版本与 original 同名（Apple 都给 IMG_x.HEIC）→ 加 -edited
            #   后缀防同路径互覆（DB 对 (storage_root_id, relative_path) 有唯一约束）。
            version_filename = filename
            if role is ResourceRole.LIVE_MOTION and version_filename:
                version_filename = f"{Path(version_filename).stem}.MOV"
            elif role in (ResourceRole.EDITED_IMAGE, ResourceRole.EDITED_VIDEO) and version_filename:
                stem, dot, ext = version_filename.rpartition(".")
                version_filename = f"{stem}-edited.{ext}" if dot else f"{version_filename}-edited"
            version_name = getattr(size_key, "value", str(size_key))
            checksum = None
            raw_checksum = getattr(version, "checksum", None)
            if raw_checksum:
                try:
                    checksum = CloudChecksum(
                        algorithm="fileChecksum(hex-of-base64)",
                        value=cpl_checksum_to_hex(raw_checksum),
                        verified_semantics=False,  # 语义未验证（审计 §4）—— 永远不冒充
                    )
                except AdapterError:
                    checksum = None
            resource_key = f"{photo_asset.id}:{role.value}:{version_name}"
            # 登记下载 URL（即用即取；build_download 由此取用，过期前自动刷新）
            with self._url_registry_lock:
                self._url_registry[resource_key] = (url, time.time())
            resources.append(
                ResourceDTO(
                    external_resource_key=resource_key,
                    version_key=str(getattr(version, "size", "unknown-size")),
                    version_inferred=True,
                    role=role,
                    original_filename=version_filename,
                    expected_size=getattr(version, "size", None),
                    checksum=checksum,
                    media_type=media_type,
                    metadata=asset_metadata_with_date(
                        {"download_prefix": str(size_key), "download_url": url}, asset_date
                    ),
                )
            )

        expected_roles = self._expected_roles_for(photo_asset, is_video)
        return AssetDTO(
            external_asset_id=asset_id,
            media_type=media_type,
            resources=tuple(resources),
            expected_resource_roles=expected_roles,
        )

    def _expected_roles_for(self, photo_asset: Any, is_video: bool) -> tuple[str, ...]:
        """上游期望组件（T04）：视频 → original_video；Live Photo → 照片 + 伴随视频。"""
        if is_video:
            return ("original_video",)
        master = getattr(photo_asset, "_master_record", {}) or {}
        fields = master.get("fields", {})
        has_companion = any(
            entry for key, entry in fields.items() if key.startswith("resOriginalVidCompl")
        )
        if has_companion:
            return ("original_image", "live_motion")
        return ("original_image",)

    # ---------- 下载 ----------

    def refresh_download_url(self, resource_key: str, version_key: str) -> str | None:
        """410 URL 过期时按 master recordName 单查 CPLMaster，取最新下载 URL。

        背景：Apple 下载 URL 时效很短（共享图库 URL 实测 <20 分钟即 410 Gone），
        扫描时缓存的 registry/metadata URL 到下载时常常已过期。vendor 没有
        单资产 API，这里用 records/lookup 本地补丁：逐 zone 查 CPLMaster，
        从 master 字段解析各 version 的新鲜 URL（asset_record 留空走 master 兜底），
        全部登记进 registry，返回请求资源的那条；所有 zone 都查不到返回 None。

        resource_key 形如 '<masterRecordName>:<role>:<versionName>'。
        """
        ensure_vendor_on_path()
        from pyicloud_ipd.services.photos import AssetItemType, PhotoAsset
        from pyicloud_ipd.version_size import AssetVersionSize, LivePhotoVersionSize

        master_name = resource_key.split(":", 1)[0]
        photos = self._photos_service()
        candidates: list[Any] = [photos]
        candidates.extend(getattr(photos, "private_libraries", {}).values())
        candidates.extend(getattr(photos, "shared_libraries", {}).values())

        target_url: str | None = None
        seen_zones: set[str] = set()
        for lib in candidates:
            endpoint = getattr(lib, "service_endpoint", None)
            params = getattr(lib, "params", None)
            zone_id = getattr(lib, "zone_id", None)
            session = getattr(lib, "session", None)
            if not (endpoint and params and zone_id and session):
                continue
            zone_key = json.dumps(zone_id, sort_keys=True, default=str)
            if zone_key in seen_zones:
                continue
            seen_zones.add(zone_key)
            try:
                url = f"{endpoint}/records/lookup?{urlencode(params)}"
                body = {
                    "records": [{"recordName": master_name, "recordType": "CPLMaster"}],
                    "zoneID": zone_id,
                }
                resp = session.post(url, data=json.dumps(body), headers={"Content-type": "text/plain"})
                records = resp.json().get("records", [])
                if not records:
                    continue
                # asset_record 留空 fields：versions 从 master 字段兜底解析
                pa = PhotoAsset(records[0], {"fields": {}})
                is_video = pa.item_type == AssetItemType.MOVIE
                with self._url_registry_lock:
                    for size_key, v in dict(pa.versions).items():
                        u = getattr(v, "url", None)
                        if not u:
                            continue
                        version_name = getattr(size_key, "value", str(size_key))
                        if size_key == AssetVersionSize.ORIGINAL:
                            role = ResourceRole.ORIGINAL_VIDEO if is_video else ResourceRole.ORIGINAL_IMAGE
                        elif size_key == AssetVersionSize.ALTERNATIVE:
                            role = ResourceRole.EDITED_VIDEO if is_video else ResourceRole.EDITED_IMAGE
                        elif size_key == LivePhotoVersionSize.ORIGINAL:
                            role = ResourceRole.LIVE_MOTION
                        else:
                            continue  # medium/thumb/adjusted 不纳入备份集合（与扫描口径一致）
                        rkey = f"{master_name}:{role.value}:{version_name}"
                        self._url_registry[rkey] = (u, time.time())
                        if rkey == resource_key:
                            target_url = u
            except Exception:  # noqa: BLE001 —— 单 zone 失败换下一个；全部失败返回 None
                logger.debug("download url refresh lookup failed in one zone", exc_info=True)
                continue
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
            entry = self._url_registry.get(resource_key)
        stale = entry is not None and (time.time() - entry[1]) > url_max_age_s
        if stale:
            refresh = getattr(self, "refresh_download_url", None)
            if callable(refresh):
                try:
                    if refresh(resource_key, version_key) is not None:
                        with self._url_registry_lock:
                            entry = self._url_registry.get(resource_key)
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
