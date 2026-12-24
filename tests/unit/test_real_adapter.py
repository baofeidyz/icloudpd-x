"""真实 Adapter 测试：DTO 转换用 fixture（无网络）；认证编排用 mock service factory。

真实账户 smoke test 单独标记（见 tests/integration/test_real_icloud_smoke.py）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.app.adapters.base import AuthRequiredError, PaginationProtocolError
from backend.app.adapters.icloud.real import RealICloudAdapter, parse_cpl_page
from backend.app.domain.enums import ResourceRole

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.fixture()
def page_response():
    return json.loads((FIXTURES / "photos_page.json").read_text())


def test_parse_cpl_page_t03_shared_master(page_response):
    """共享 Master 场景：两个 Asset 分别产出，逻辑照片数不丢失。"""
    assets, terminal = parse_cpl_page(page_response)
    assert terminal is False
    assert len(assets) == 3  # ASSET-1, ASSET-2（共享 Master-1）+ ASSET-3（Master 缺失）
    ids = [a.external_asset_id for a in assets]
    assert len(set(ids)) == 3


def test_parse_cpl_page_versions(page_response):
    assets, _ = parse_cpl_page(page_response)
    a1 = next(a for a in assets if a.external_asset_id == "ASSET-UUID-1")
    roles = {r.role for r in a1.resources}
    assert ResourceRole.ORIGINAL_IMAGE in roles
    assert ResourceRole.LIVE_MOTION in roles
    # Apple's checksum is kept as a record only; nothing compares it with the bytes.
    assert any(r.checksum and r.checksum.value for r in a1.resources)
    assert all(not hasattr(r.checksum, "verified_semantics") for r in a1.resources if r.checksum)
    # Live Photo 期望组件（T04）
    assert set(a1.expected_resource_roles) == {"original_image", "live_motion"}


def test_parse_cpl_page_missing_master_flagged_not_silent(page_response):
    """Master 缺失：上游跳过+warning，我们保留标记交扫描器记录问题。"""
    assets, _ = parse_cpl_page(page_response)
    a3 = next(a for a in assets if a.external_asset_id == "ASSET-UUID-3")
    assert any("missing" in c.lower() for c in a3.uncategorized_components)


def test_empty_page_is_terminal(page_response):
    assets, terminal = parse_cpl_page({"records": []})
    assert terminal is True and assets == []


def test_auth_flow_with_mock_service(tmp_path):
    """程序化认证编排：构造 → PENDING_MFA → submit_mfa → AUTHENTICATED。全程无 TTY。"""
    events: list[str] = []

    class MockService:
        requires_2fa = True

        def __init__(self, *args, **kwargs):
            events.append("constructed")

        def trigger_push_notification(self):
            events.append("push")
            return True

        def validate_2fa_code(self, code):
            events.append(f"validate:{code}")
            if code == "123456":
                self.requires_2fa = False  # 验证成功后会话转为受信
                return True
            return False

    adapter = RealICloudAdapter(
        config_dir=str(tmp_path / "config"),
        service_factory=lambda u, p, c: MockService(),
    )
    adapter.store_password("apple-id-password-value")
    assert adapter.begin_login("user@icloud.com") == "connecting"
    import time

    deadline = time.monotonic() + 5
    while adapter.auth_state() == "CONNECTING" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert adapter.auth_state() == "PENDING_MFA"
    assert "push" in events

    with pytest.raises(AuthRequiredError):
        adapter.submit_mfa("000000")
    assert adapter.submit_mfa("123456") == "AUTHENTICATED"
    adapter.ensure_authenticated()

    # 密码 provider 从加密库读取；明文文件已删除，密文不含明文（2026-12）
    assert adapter._password_provider() == "apple-id-password-value"
    assert not (tmp_path / "config" / "apple-id-password").exists()
    secrets_raw = (tmp_path / "config" / "secrets.json").read_text()
    assert "apple-id-password-value" not in secrets_raw


def test_ensure_authenticated_requires_login(tmp_path):
    adapter = RealICloudAdapter(config_dir=str(tmp_path / "config"))
    with pytest.raises(AuthRequiredError):
        adapter.ensure_authenticated()


def test_begin_login_requires_password(tmp_path):
    """未提供 Apple ID 密码时明确报 PASSWORD_REQUIRED，绝不静默发起注定失败的认证。"""
    from backend.app.adapters.base import AdapterError

    adapter = RealICloudAdapter(config_dir=str(tmp_path / "config"))
    with pytest.raises(AdapterError) as ei:
        adapter.begin_login("user@icloud.com")
    assert ei.value.code == "PASSWORD_REQUIRED"


def test_checksum_conversion():
    from backend.app.adapters.icloud.real import cpl_checksum_to_hex

    # fixture 中的 Q0hFQ0tTVU0= → b"CHECKSUM1"
    assert cpl_checksum_to_hex("Q0hFQ0tTVU0=") == b"CHECKSUM".hex()


def _wait_state(adapter, deadline_sec: float = 5.0) -> str:
    import time

    deadline = time.monotonic() + deadline_sec
    while adapter.auth_state() == "CONNECTING" and time.monotonic() < deadline:
        time.sleep(0.01)
    return adapter.auth_state()


def test_session_resume_with_valid_token(tmp_path):
    """进程重启后：落盘 session token 有效 → 静默恢复 AUTHENTICATED（无需密码/2FA）。"""

    class MockService:
        requires_2fa = False

    adapter = RealICloudAdapter(
        config_dir=str(tmp_path / "config"),
        service_factory=lambda u, p, c: MockService(),
    )
    # 模拟上次成功登录留下的账号记录
    (tmp_path / "config" / "icloud-account").write_text("user@icloud.com:com")
    adapter._try_resume_session()
    assert _wait_state(adapter) == "AUTHENTICATED"
    assert adapter.login_error() is None  # 恢复失败也不该显示报错


def test_session_resume_invalid_token_falls_back_silently(tmp_path):
    """token 失效 → 回 NOT_CONFIGURED，不设 login_error（用户还没做任何操作）。"""

    def failing_factory(u, p, c):
        raise RuntimeError("no valid session")

    adapter = RealICloudAdapter(
        config_dir=str(tmp_path / "config"),
        service_factory=failing_factory,
    )
    (tmp_path / "config" / "icloud-account").write_text("user@icloud.com:cn")
    adapter._try_resume_session()
    assert _wait_state(adapter) == "NOT_CONFIGURED"
    assert adapter.login_error() is None


def test_begin_login_persists_account_for_resume(tmp_path):
    """begin_login 落盘 username:domain，供下次进程启动恢复。"""

    class MockService:
        requires_2fa = True

        def trigger_push_notification(self):
            return True

        def validate_2fa_code(self, code):
            return code == "123456"

    adapter = RealICloudAdapter(
        config_dir=str(tmp_path / "config"),
        service_factory=lambda u, p, c, d: MockService(),
    )
    adapter.store_password("pw")
    adapter.begin_login("user@icloud.com", domain="cn")
    assert (tmp_path / "config" / "icloud-account").read_text() == "user@icloud.com:cn"


# ---------- 恢复重试用尽后的自动重登（重启后无需重输凭据） ----------


def _wait_final_state(adapter, state: str, deadline_sec: float = 5.0) -> None:
    import time

    deadline = time.monotonic() + deadline_sec
    while adapter.auth_state() != state and time.monotonic() < deadline:
        time.sleep(0.01)
    assert adapter.auth_state() == state


def test_resume_exhausted_triggers_auto_relogin_with_stored_password(tmp_path, monkeypatch):
    """恢复重试全部用尽 → 用落盘密码自动 begin_login（用户无需重输凭据）。

    factory 以 password provider 的返回值区分两种调用：
    - resume 路径传 lambda: None（None → 模拟 token 未过恢复拒绝窗口，抛错）；
    - 自动重登路径（begin_login → _password_provider）返回落盘密码。
    """
    monkeypatch.setattr(RealICloudAdapter, "RESUME_RETRY_ATTEMPTS", 2)
    monkeypatch.setattr(RealICloudAdapter, "RESUME_RETRY_DELAY_SECONDS", 0.0)

    calls: list[tuple[str, str | None]] = []

    class MockService:
        requires_2fa = False
        requires_2sa = False

    def factory(u, p, c):
        pw = p()
        calls.append((u, pw))
        if pw is None:
            raise RuntimeError("token not accepted yet")
        return MockService()

    cfg = tmp_path / "config"
    adapter = RealICloudAdapter(config_dir=str(cfg), service_factory=factory)
    adapter.store_password("stored-pw")
    (cfg / "icloud-account").write_text("user@icloud.com:com")
    adapter._try_resume_session()

    _wait_final_state(adapter, "AUTHENTICATED")
    # 前几次调用是 resume（密码为 None），最后一次是自动重登（落盘密码）
    assert calls[0] == ("user@icloud.com", None)
    assert calls[-1] == ("user@icloud.com", "stored-pw")
    assert adapter._resuming is False  # 自动重登接管后恢复标记已复位
    assert adapter.login_error() is None


@pytest.mark.parametrize("password_setup", ["missing", "empty"])
def test_resume_exhausted_without_stored_password_stays_not_configured(
    tmp_path, monkeypatch, password_setup
):
    """密码文件缺失/为空 → 不触发自动重登，状态干净（NOT_CONFIGURED、_resuming 复位）。"""
    import time

    monkeypatch.setattr(RealICloudAdapter, "RESUME_RETRY_ATTEMPTS", 1)
    monkeypatch.setattr(RealICloudAdapter, "RESUME_RETRY_DELAY_SECONDS", 0.0)

    calls: list[str | None] = []

    def factory(u, p, c):
        calls.append(p())
        raise RuntimeError("no session")

    cfg = tmp_path / "config"
    adapter = RealICloudAdapter(config_dir=str(cfg), service_factory=factory)
    if password_setup == "empty":
        adapter.store_password("\n")  # provider 剥离换行后为空 → 视同缺失
    (cfg / "icloud-account").write_text("user@icloud.com:com")
    adapter._try_resume_session()

    # 首次尝试 + RESUME_RETRY_ATTEMPTS 次重试后调用次数稳定
    deadline = time.monotonic() + 5
    while len(calls) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)  # 留给自动重登判定（应被跳过）
    assert adapter.auth_state() == "NOT_CONFIGURED"
    assert adapter._resuming is False
    assert calls and all(pw is None for pw in calls)  # 从未用密码发起登录


def test_auto_relogin_yields_to_manual_login(tmp_path):
    """互斥：手动登录已接管（_resuming 被清）→ 自动重登直接退出，不再发起登录。"""
    import time

    class MockService:
        requires_2fa = False

    factory_calls: list[str] = []

    def factory(u, p, c):
        factory_calls.append(u)
        return MockService()

    cfg = tmp_path / "config"
    adapter = RealICloudAdapter(config_dir=str(cfg), service_factory=factory)
    adapter.store_password("pw")
    (cfg / "icloud-account").write_text("user@icloud.com:com")
    # 模拟用户已手动 begin_login：恢复标记被清、状态机归手动所有
    adapter._resuming = False
    adapter._state = "AUTHENTICATED"
    time.sleep(0.05)  # 无论如何不会有后台线程残留（此处直接调私有方法）
    adapter._auto_relogin_with_stored_password("user@icloud.com", "com")
    assert factory_calls == []  # 未发起任何登录
    assert adapter.auth_state() == "AUTHENTICATED"


def test_auto_relogin_survives_password_read_failure(tmp_path, monkeypatch):
    """密码文件读取失败 → 跳过自动重登、保持 NOT_CONFIGURED，绝不抛未捕获异常。"""

    class MockService:
        requires_2fa = False

    factory_calls: list[str] = []

    def factory(u, p, c):
        factory_calls.append(u)
        return MockService()

    cfg = tmp_path / "config"
    adapter = RealICloudAdapter(config_dir=str(cfg), service_factory=factory)
    adapter.store_password("pw")

    def broken_provider():
        raise PermissionError("password file locked")

    monkeypatch.setattr(adapter, "_password_provider", broken_provider)
    adapter._resuming = True
    adapter._state = "NOT_CONFIGURED"

    adapter._auto_relogin_with_stored_password("user@icloud.com", "com")  # 不应抛
    assert factory_calls == []
    assert adapter.auth_state() == "NOT_CONFIGURED"
    assert adapter._resuming is False


# ---------- 登录后链路修复回归（审计 C1/C2/C3/M1/M2/M3/M5） ----------


class FakeAssetVersion:
    def __init__(self, size, url, type_="public.jpeg", checksum="Q0hFQ0tTVU0="):
        self.size = size
        self.url = url
        self.type = type_
        self.checksum = checksum


class FakePhotoAsset:
    """最小 vendor PhotoAsset 形状（photos.py 接口）。"""

    def __init__(self, master_record, asset_record, versions, item_type="IMAGE", filename="a.jpg"):
        self._master_record = master_record
        self._asset_record = asset_record
        self._versions = versions
        self._item_type = item_type
        self.filename = filename

    @property
    def id(self):
        return self._master_record["recordName"]

    @property
    def item_type(self):
        return self._item_type

    @property
    def versions(self):
        # 与 vendored pyicloud_ipd 一致：versions 是 @property（曾误当方法调用，
        # 导致全量资产版本解析 TypeError 的真 bug——测试必须按上游形状模拟）
        return dict(self._versions)


def _authenticated_adapter(tmp_path):
    from backend.app.adapters.icloud.real import ensure_vendor_on_path

    ensure_vendor_on_path()
    from pyicloud_ipd.services.photos import AssetItemType

    class MockService:
        requires_2fa = False
        requires_2sa = False
        session = object()

    adapter = RealICloudAdapter(
        config_dir=str(tmp_path / "config"),
        service_factory=lambda u, p, c: MockService(),
    )
    adapter.store_password("pw")
    adapter.begin_login("user@icloud.com")
    deadline = __import__("time").monotonic() + 5
    while adapter.auth_state() == "CONNECTING" and __import__("time").monotonic() < deadline:
        __import__("time").sleep(0.01)
    return adapter, AssetItemType


def test_convert_photo_asset_identity_url_roles(tmp_path):
    """M1: asset 身份用 CPLAsset recordName；C2: 采集 downloadURL；M2/M3: vendor 版本语义。"""
    from backend.app.adapters.icloud.real import ensure_vendor_on_path
    from backend.app.domain.enums import MediaType

    ensure_vendor_on_path()
    adapter, AssetItemType = _authenticated_adapter(tmp_path)
    master = {"recordName": "MASTER-1", "fields": {"itemType": {"value": "public.heic"}, "resOriginalVidComplRes": {"value": {"size": 200}}}}
    asset = {"recordName": "ASSET-1", "fields": {}}
    from pyicloud_ipd.version_size import AssetVersionSize, LivePhotoVersionSize

    pa = FakePhotoAsset(
        master,
        asset,
        {
            AssetVersionSize.ORIGINAL: FakeAssetVersion(100, "https://apple/original"),
            LivePhotoVersionSize.ORIGINAL: FakeAssetVersion(
                200, "https://apple/motion", "com.apple.quicktime-movie"
            ),
        },
        item_type=AssetItemType.IMAGE,
        filename="IMG_0001.HEIC",
    )
    dto = adapter._convert_photo_asset(pa)
    assert dto.external_asset_id == "ASSET-1"  # 不是 MASTER-1
    assert dto.media_type == MediaType.IMAGE
    assert sorted(dto.expected_resource_roles) == ["live_motion", "original_image"]
    keys = {r.external_resource_key: r for r in dto.resources}
    assert set(keys) == {"MASTER-1:original_image:original", "MASTER-1:live_motion:original"}
    orig = keys["MASTER-1:original_image:original"]
    assert orig.metadata["download_url"] == "https://apple/original"
    assert orig.original_filename == "IMG_0001.HEIC"
    assert orig.expected_size == 100
    # Live Photo 伴随视频是 MOV 内容：扩展名必须换成 .MOV（2026-12 修复——
    # 误用照片的 .HEIC 名会让 macOS 预览打不开，用户侧表现为「文件损坏」）
    motion = keys["MASTER-1:live_motion:original"]
    assert motion.original_filename == "IMG_0001.MOV"
    # URL 已登记进注册表，build_download 可直接取用（C1）
    instruction = adapter.build_download("MASTER-1:original_image:original", "100")
    assert instruction.download_url == "https://apple/original"


def test_convert_photo_asset_edited_suffix(tmp_path):
    """edited（original_alt）版本与 original 同名 → 加 -edited 后缀防同路径互覆。"""
    adapter, AssetItemType = _authenticated_adapter(tmp_path)
    from pyicloud_ipd.version_size import AssetVersionSize

    master = {"recordName": "M", "fields": {}}
    asset = {"recordName": "A", "fields": {}}
    pa = FakePhotoAsset(
        master,
        asset,
        {
            AssetVersionSize.ORIGINAL: FakeAssetVersion(100, "https://apple/original"),
            AssetVersionSize.ALTERNATIVE: FakeAssetVersion(90, "https://apple/edited"),
        },
        item_type=AssetItemType.IMAGE,
        filename="IMG_0002.HEIC",
    )
    dto = adapter._convert_photo_asset(pa)
    names = {r.role.value: r.original_filename for r in dto.resources}
    assert names["original_image"] == "IMG_0002.HEIC"
    assert names["edited_image"] == "IMG_0002-edited.HEIC"


def test_convert_photo_asset_video(tmp_path):
    """M2: 视频判定走 vendor MIME 映射，original 角色为 original_video。"""
    adapter, AssetItemType = _authenticated_adapter(tmp_path)
    from pyicloud_ipd.version_size import AssetVersionSize

    master = {"recordName": "M", "fields": {}}
    asset = {"recordName": "A", "fields": {}}
    pa = FakePhotoAsset(
        master,
        asset,
        {AssetVersionSize.ORIGINAL: FakeAssetVersion(5000, "https://apple/vid", "com.apple.quicktime-movie")},
        item_type=AssetItemType.MOVIE,
        filename="clip.mov",
    )
    dto = adapter._convert_photo_asset(pa)
    assert dto.media_type.value == "video"
    assert dto.expected_resource_roles == ("original_video",)
    (res,) = dto.resources
    assert res.role == ResourceRole.ORIGINAL_VIDEO


def test_fetch_page_resolves_config_sizes_once_per_page(tmp_path, monkeypatch):
    """photo_size 配置每扫描页解析一次（不再逐资产查 DB，全量扫描纯开销）。"""
    from pyicloud_ipd.version_size import AssetVersionSize

    adapter, AssetItemType = _authenticated_adapter(tmp_path)
    master = {"recordName": "M", "fields": {}}
    assets = [
        FakePhotoAsset(
            master,
            {"recordName": f"A{i}", "fields": {}},
            {AssetVersionSize.ORIGINAL: FakeAssetVersion(100, f"https://apple/{i}")},
            item_type=AssetItemType.IMAGE,
            filename=f"IMG_{i}.HEIC",
        )
        for i in range(3)
    ]

    class FakeAlbum:
        photos = iter(assets)

    monkeypatch.setattr(adapter, "_route_album", lambda route: FakeAlbum())
    monkeypatch.setattr(adapter, "_expected_count", lambda album: len(assets))
    calls: list[int] = []
    orig = adapter._config_sizes

    def _spy():
        calls.append(1)
        return orig()

    monkeypatch.setattr(adapter, "_config_sizes", _spy)
    page = adapter.fetch_page("library", None, 10)
    assert len(page.assets) == 3
    assert len(calls) == 1  # 修复前逐资产解析 → 每页 3 次
    # 显式传入的 config_sizes 生效：资产转换与期望组件同口径
    assert all(r.role == ResourceRole.ORIGINAL_IMAGE for a in page.assets for r in a.resources)


def test_build_download_metadata_provider_fallback(tmp_path):
    """C2: 进程重启后注册表为空 → 经持久化 metadata 恢复 URL。"""
    adapter, _ = _authenticated_adapter(tmp_path)
    adapter.set_metadata_provider(
        lambda key, version: {"download_url": "https://apple/restored"} if key == "k:original_image:original" else None
    )
    instruction = adapter.build_download("k:original_image:original", "100")
    assert instruction.download_url == "https://apple/restored"


def test_build_download_unresolved_resource(tmp_path):
    adapter, _ = _authenticated_adapter(tmp_path)
    from backend.app.adapters.base import AdapterError

    with pytest.raises(AdapterError) as ei:
        adapter.build_download("missing", "1")
    assert ei.value.code == "RESOURCE_NOT_FOUND"


def test_fetch_page_reuses_generator(tmp_path):
    """M5: 连续 fetch_page 复用 album 生成器，每页恰好一次云端请求。"""
    adapter, _ = _authenticated_adapter(tmp_path)

    class FakeAlbum:
        def __init__(self, assets):
            self.assets = assets
            self.requests = 0

        @property
        def photos(self):
            # 每次访问 photos 生成器 = 一条从头拉取的流；
            # 复用生成器意味着本属性只被访问一次
            self.requests += 1
            yield from self.assets

        def __len__(self):
            return len(self.assets)

    fake_pa = FakePhotoAsset(
        {"recordName": "M", "fields": {}},
        {"recordName": "A", "fields": {}},
        {},
        filename="x.jpg",
    )
    album = FakeAlbum([fake_pa] * 10)

    class Lib:
        # vendor 的 PhotoLibrary.all 是 @property：属性访问直接返回 album
        @property
        def all(self):
            return album

    class Photos:
        private_libraries = {"lib": Lib()}

    adapter._service.photos = Photos()
    page1 = adapter.fetch_page("library", None, 4)
    page2 = adapter.fetch_page("library", "4", 4)
    page3 = adapter.fetch_page("library", "8", 4)
    assert len(page1.assets) == 4 and len(page2.assets) == 4 and len(page3.assets) == 2
    assert page3.terminal is True
    assert album.requests == 1  # 未重放
    assert page1.expected_total == 10


def _fake_album(assets):
    class FakeAlbum:
        def __init__(self):
            self._assets = assets

        @property
        def photos(self):
            yield from self._assets

        def __len__(self):
            return len(self._assets)

    return FakeAlbum()


def test_expected_total_resolved_for_album_route(tmp_path):
    """审计 #4：非主库路由（album:）此前 _album 未赋值 → expected_total 静默 None。
    修复后相簿路由也返回真实云端计数。"""
    adapter, _ = _authenticated_adapter(tmp_path)
    fake_pa = FakePhotoAsset(
        {"recordName": "M", "fields": {}}, {"recordName": "A", "fields": {}}, {}, filename="x.jpg"
    )
    album = _fake_album([fake_pa] * 7)

    class Photos:
        albums = {"旅行": album}

    adapter._service.photos = Photos()
    page = adapter.fetch_page("album:旅行", None, 4)
    assert len(page.assets) == 4
    assert page.expected_total == 7  # 相簿自己的计数，而非 None


def test_expected_total_resolved_for_shared_lib_route(tmp_path):
    """shared-lib: 路由同样统一赋值 _album，计数校验生效。"""
    adapter, _ = _authenticated_adapter(tmp_path)
    fake_pa = FakePhotoAsset(
        {"recordName": "M", "fields": {}}, {"recordName": "A", "fields": {}}, {}, filename="x.jpg"
    )
    shared_album = _fake_album([fake_pa] * 3)

    class Lib:
        @property
        def all(self):
            return shared_album

    class Photos:
        shared_libraries = {"SharedSync-AB": Lib()}
        private_libraries = {}

    adapter._service.photos = Photos()
    page = adapter.fetch_page("shared-lib:SharedSync-AB", None, 2)
    assert page.expected_total == 3


def test_expected_total_cache_isolated_per_route(tmp_path):
    """审计 #4：计数缓存按路由键控——路由切换不得读到其他路由的总数。"""
    adapter, _ = _authenticated_adapter(tmp_path)
    fake_pa = FakePhotoAsset(
        {"recordName": "M", "fields": {}}, {"recordName": "A", "fields": {}}, {}, filename="x.jpg"
    )
    primary = _fake_album([fake_pa] * 10)
    album = _fake_album([fake_pa] * 4)

    class Lib:
        @property
        def all(self):
            return primary

    class Photos:
        private_libraries = {"lib": Lib()}
        albums = {"X": album}

    adapter._service.photos = Photos()
    page_lib = adapter.fetch_page("library", None, 4)  # 非终端页 → 缓存 library=10
    page_album = adapter.fetch_page("album:X", None, 4)
    assert page_lib.expected_total == 10
    assert page_album.expected_total == 4  # 不串 library 的缓存值


def test_resume_attempt_does_not_override_manual_login(tmp_path):
    """审计 #5：手动登录接管（_resuming=False）后，在途恢复尝试直接放弃，
    不触碰 _service/_state。"""
    calls = {"built": 0}

    class MockService:
        requires_2fa = False

    def factory(u, p, c):
        calls["built"] += 1
        return MockService()

    adapter = RealICloudAdapter(
        config_dir=str(tmp_path / "config"), service_factory=factory
    )
    # 模拟手动登录已接管：状态为认证态、_resuming 被清
    adapter._resuming = False
    adapter._state = "AUTHENTICATED"
    adapter._service = MockService()
    adapter._domain = "com"

    adapter._resume_attempt("user@icloud.com", "com")
    assert calls["built"] == 0  # service factory 未被调用（未触碰恢复流程）
    assert adapter.auth_state() == "AUTHENTICATED"


def test_adjusted_video_uses_asset_video_not_jpeg_and_versions_cache(tmp_path):
    adapter, item_type = _authenticated_adapter(tmp_path)
    from pyicloud_ipd.version_size import AssetVersionSize

    def convert(checksum, asset_id="asset"):
        fields = {
            "resJPEGFullRes": {"value": {"downloadURL": "https://apple/poster", "size": 77}},
            "resVidFullRes": {
                "value": {
                    "downloadURL": "https://apple/" + checksum,
                    "size": 500,
                    "fileChecksum": checksum,
                }
            },
            "adjustmentRenderType": {"value": 16384},
        }
        photo = FakePhotoAsset(
            {"recordName": "master", "fields": {}},
            {"recordName": asset_id, "fields": fields},
            {AssetVersionSize.ORIGINAL: FakeAssetVersion(700, "https://apple/orig")},
            item_type=item_type.MOVIE,
            filename="movie.mov",
        )
        dto = adapter._convert_photo_asset(photo, frozenset({"original", "adjusted"}))
        original, edit = dto.resources
        assert edit.role == ResourceRole.EDITED_VIDEO
        assert edit.metadata["download_url"] == "https://apple/" + checksum
        return edit

    before = convert("QUFB")
    after = convert("QkJC")
    assert before.version_key != after.version_key
    assert convert("QUFB", "duplicate").external_resource_key != before.external_resource_key
    assert (
        adapter.build_download(before.external_resource_key, before.version_key).download_url
        == "https://apple/QUFB"
    )


def _photos_with_zones(personal_count, zones, service_zone="PrimarySync"):
    """A photos service whose private zone list comes back in the given order."""

    class Library:
        def __init__(self, count):
            self._album = _fake_album([FakePhotoAsset({"recordName": "M"}, {"recordName": "A"}, {})] * count)

        @property
        def all(self):
            return self._album

    class Photos:
        zone_id = {"zoneName": service_zone, "ownerRecordName": "owner"}
        # As on the cn service: the shared zone is listed under private, not under shared.
        shared_libraries = {}

        def __init__(self):
            self.private_libraries = {}
            for name in zones:
                self.private_libraries[name] = self if name == service_zone else Library(3)
            self._personal = _fake_album([FakePhotoAsset({"recordName": "M"}, {"recordName": "A"}, {})] * personal_count)

        @property
        def all(self):
            return self._personal

    return Photos()


def test_personal_route_follows_the_zone_name_not_the_list_order(tmp_path):
    """zones/list returned the shared library first on a real account (2026-12).
    The personal route must still enumerate the personal library."""
    adapter, _ = _authenticated_adapter(tmp_path)
    shared = "SharedSync-" + "1" * 8
    for order in ([shared, "PrimarySync"], ["PrimarySync", shared]):
        adapter._reset_pagination()
        adapter._service.photos = _photos_with_zones(10, order)
        page = adapter.fetch_page("library", None, 4)
        assert page.expected_total == 10, order
        adapter._reset_pagination()
        assert adapter.fetch_page(f"shared-lib:{shared}", None, 4).expected_total == 3


def test_personal_route_refuses_to_guess_when_no_personal_zone_is_listed(tmp_path):
    adapter, _ = _authenticated_adapter(tmp_path)
    adapter._service.photos = _photos_with_zones(10, ["SharedSync-" + "1" * 8, "SharedSync-" + "2" * 8])
    with pytest.raises(PaginationProtocolError, match="missing or ambiguous"):
        adapter.fetch_page("library", None, 4)


def test_personal_route_follows_a_relocated_primary_zone(tmp_path):
    """Some accounts lost the plain PrimarySync zone; the service tracks where it went."""
    adapter, _ = _authenticated_adapter(tmp_path)
    adapter._service.photos = _photos_with_zones(10, ["SharedSync-" + "1" * 8, "PrimarySync1"], "PrimarySync1")
    assert adapter.fetch_page("library", None, 4).expected_total == 10
