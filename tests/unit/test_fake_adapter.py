"""Fake Adapter 行为测试：分页、故障注入、确定性内容。"""

from __future__ import annotations

import hashlib

import pytest

from backend.app.adapters.base import (
    AuthRequiredError,
    DownloadURLExpiredError,
    PaginationProtocolError,
    RateLimitedError,
)
from backend.app.adapters.fake.adapter import (
    FakeAdapter,
    FakeAssetSpec,
    FakeFaults,
    FakeResourceSpec,
    fake_content,
    fake_sha256,
)
from backend.app.domain.enums import MediaType, ResourceRole


def make_assets(n: int) -> list[FakeAssetSpec]:
    return [
        FakeAssetSpec(
            asset_id=f"asset-{i:05d}",
            media_type=MediaType.IMAGE,
            resources=[FakeResourceSpec(key=f"res-{i:05d}", version="v1", size=2048)],
        )
        for i in range(n)
    ]


def test_fake_content_deterministic_and_size_exact():
    a1 = fake_content("k", "v1", 5000)
    a2 = fake_content("k", "v1", 5000)
    b = fake_content("k", "v2", 5000)
    c = fake_content("k", "v1", 5001)
    assert a1 == a2
    assert len(a1) == 5000
    assert a1 != b and a1 != c
    assert hashlib.sha256(a1).hexdigest() == fake_sha256("k", "v1", 5000)


def test_pagination_walks_all_pages_and_terminates():
    assets = make_assets(450)
    adapter = FakeAdapter(assets, page_size=200)
    adapter._auth = "AUTHENTICATED"
    seen: list[str] = []
    cursor = None
    terminal_seen = False
    for _ in range(10):
        page = adapter.fetch_page(adapter.library_id, cursor, adapter.page_size)
        seen.extend(a.external_asset_id for a in page.assets)
        if page.terminal:
            terminal_seen = True
            assert page.next_cursor is None
            break
        cursor = page.next_cursor
    assert terminal_seen
    assert seen == [a.asset_id for a in assets]


def test_pagination_protocol_error_injection():
    # offset 语义（ADR-0001）：cursor "5" = 已取 5 条 → page_no 1
    adapter = FakeAdapter(make_assets(10), FakeFaults(page_error_on={1: "raise"}), page_size=5)
    adapter._auth = "AUTHENTICATED"
    with pytest.raises(PaginationProtocolError):
        adapter.fetch_page(adapter.library_id, "5", 5)


def test_unexpected_empty_page_is_not_terminal():
    adapter = FakeAdapter(make_assets(10), FakeFaults(page_error_on={1: "empty_unexpected"}), page_size=5)
    adapter._auth = "AUTHENTICATED"
    page = adapter.fetch_page(adapter.library_id, "5", 5)  # offset 语义：第 2 页
    assert len(page.assets) == 0
    assert not page.terminal  # 扫描器必须据此判定协议异常


def test_shared_master_duplicate_records():
    assets = make_assets(2)
    assets[0].asset_id = "shared"
    adapter = FakeAdapter(assets, FakeFaults(shared_master_asset_ids={"shared"}), page_size=10)
    adapter._auth = "AUTHENTICATED"
    page = adapter.fetch_page(adapter.library_id, None, 10)
    ids = [a.external_asset_id for a in page.assets]
    # 同一 Master 出现两条 Asset 记录 + 计数独立正确（T03 基础）
    assert ids.count("shared") == 2
    assert ids == ["shared", "shared", "asset-00001"]
    assert page.duplicate_ids_in_page == 1


def test_auth_flow_requires_mfa_then_authenticates():
    adapter = FakeAdapter(make_assets(1), FakeFaults(require_mfa=True))
    assert adapter.auth_state() == "NOT_CONFIGURED"
    assert adapter.begin_login("user@example.com") == "mfa_required"
    assert adapter.auth_state() == "PENDING_MFA"
    with pytest.raises(AuthRequiredError):
        adapter.ensure_authenticated()
    assert adapter.submit_mfa("123456") == "authenticated"
    assert adapter.observed_mfa_codes == ["123456"]
    adapter.ensure_authenticated()


def test_download_fault_injections():
    spec = FakeResourceSpec(key="r", version="v1", size=1000)
    adapter = FakeAdapter(
        [FakeAssetSpec(asset_id="a", resources=[spec])],
        FakeFaults(fail_download_calls={1: "429", 2: "url_expired", 3: "html", 4: "transfer_error", 5: "truncate"}),
        page_size=10,
    )
    adapter._auth = "AUTHENTICATED"
    instr = adapter.build_download("r", "v1")

    with pytest.raises(RateLimitedError) as e1:
        adapter.stream_download(instr, lambda _: None)
    assert e1.value.retry_after_seconds == 30

    with pytest.raises(DownloadURLExpiredError):
        adapter.stream_download(instr, lambda _: None)

    chunks: list[bytes] = []
    outcome = adapter.stream_download(instr, chunks.append)
    assert outcome.error_code == "NON_MEDIA_RESPONSE"
    assert not outcome.complete_transfer

    with pytest.raises(Exception) as exc:
        adapter.stream_download(instr, chunks.append)
    assert exc.value.code == "TRANSFER_FAILED"

    chunks2: list[bytes] = []
    outcome = adapter.stream_download(instr, chunks2.append)
    joined = b"".join(chunks2)
    assert len(joined) < spec.size  # 截断可被大小校验抓出


def test_live_photo_asset_has_two_resources():
    spec = FakeAssetSpec(
        asset_id="live-1",
        media_type=MediaType.IMAGE,
        resources=[
            FakeResourceSpec(key="live-1-img", version="v1", role=ResourceRole.ORIGINAL_IMAGE),
            FakeResourceSpec(key="live-1-mov", version="v1", role=ResourceRole.LIVE_MOTION),
        ],
    )
    adapter = FakeAdapter([spec], page_size=10)
    adapter._auth = "AUTHENTICATED"
    page = adapter.fetch_page(adapter.library_id, None, 10)
    assert len(page.assets[0].resources) == 2


# ---------- fake/real 对齐（vendor-gateway-hardening） ----------


def test_protocol_conformance_isinstance_guard():
    """协议漂移防线：fake 实现完整公开面，runtime_checkable isinstance 必须通过。"""
    from backend.app.adapters.base import ICloudAdapter

    fake = FakeAdapter(make_assets(1))
    assert isinstance(fake, ICloudAdapter)

    import tempfile

    from backend.app.adapters.icloud.real import RealICloudAdapter

    with tempfile.TemporaryDirectory() as cfg:
        assert isinstance(RealICloudAdapter(config_dir=cfg), ICloudAdapter)


def test_cursor_is_offset_semantics():
    """cursor = 已取条数（ADR-0001，与 real 一致）；page_no = offset // page_size。"""
    adapter = FakeAdapter(make_assets(7), page_size=3)
    adapter._auth = "AUTHENTICATED"
    page1 = adapter.fetch_page(adapter.library_id, None, 3)
    assert page1.page_no == 0
    assert len(page1.assets) == 3
    assert page1.next_cursor == "3"
    page2 = adapter.fetch_page(adapter.library_id, page1.next_cursor, 3)
    assert page2.page_no == 1
    assert [a.external_asset_id for a in page2.assets] == ["asset-00003", "asset-00004", "asset-00005"]
    assert page2.next_cursor == "6"
    page3 = adapter.fetch_page(adapter.library_id, page2.next_cursor, 3)
    assert page3.terminal is True
    assert page3.next_cursor is None
    assert page3.page_no == 2
    assert len(page3.assets) == 1


def test_connecting_state_and_resolve():
    """CONNECTING 态：begin_login 停在 CONNECTING，auth_next 引导 connecting，resolve 确定性推进。"""
    adapter = FakeAdapter(make_assets(1), FakeFaults(login_stays_connecting=True, require_mfa=True))
    assert adapter.begin_login("user@example.com") == "connecting"
    assert adapter.auth_state() == "CONNECTING"
    assert adapter.auth_next() == "connecting"
    assert adapter.resolve_login() == "mfa_required"
    assert adapter.auth_state() == "PENDING_MFA"
    assert adapter.auth_next() == "mfa_required"


def test_login_failure_reports_code():
    """登录失败注入：ERROR 态 + auth_next → login_failed + login_error_code。"""
    adapter = FakeAdapter(make_assets(1), FakeFaults(login_error_code="INVALID_CREDENTIALS"))
    assert adapter.begin_login("user@example.com") == "connecting"
    assert adapter.auth_state() == "ERROR"
    assert adapter.auth_next() == "login_failed"
    assert adapter.login_error_code() == "INVALID_CREDENTIALS"
    assert adapter.login_error() is not None


def test_sms_flow_with_numbers_available():
    """SMS 2FA 流：mfa_via_sms → mfa_sms_available 引导；确定性验证码走通。"""
    faults = FakeFaults(require_mfa=True, mfa_via_sms=True)
    adapter = FakeAdapter(make_assets(1), faults)
    adapter.begin_login("user@example.com")
    assert adapter.auth_next() == "mfa_sms_available"
    numbers = adapter.list_trusted_phone_numbers()
    assert numbers and "id" in numbers[0] and "obfuscated_number" in numbers[0]
    assert adapter.send_sms_code(numbers[0]["id"]) is True
    assert adapter.observed_sms_code_requests == [numbers[0]["id"]]
    with pytest.raises(AuthRequiredError):
        adapter.submit_sms_code(numbers[0]["id"], "000000")
    assert adapter.submit_sms_code(numbers[0]["id"], adapter.mfa_code) == "AUTHENTICATED"
    adapter.ensure_authenticated()


def test_2sa_flow_mapping():
    """2SA 流：use_2sa → 2sa_required 引导；trusted_devices + 确定性验证码。"""
    adapter = FakeAdapter(make_assets(1), FakeFaults(use_2sa=True))
    assert adapter.begin_login("user@example.com") == "2sa_required"
    assert adapter.auth_next() == "2sa_required"
    devices = adapter.list_2sa_devices()
    assert devices == adapter.trusted_devices
    assert adapter.send_2sa_code(devices[0]) is True
    assert adapter.observed_2sa_code_requests == [devices[0]]
    with pytest.raises(AuthRequiredError):
        adapter.submit_2sa(devices[0], "999999")
    assert adapter.submit_2sa(devices[0], adapter.mfa_code) == "AUTHENTICATED"


def test_sms_methods_require_session():
    """未发起登录时 SMS/2SA 方法拒绝（与真实实现 _require_service 语义对齐）。"""
    adapter = FakeAdapter(make_assets(1))
    with pytest.raises(AuthRequiredError):
        adapter.list_trusted_phone_numbers()
    with pytest.raises(AuthRequiredError):
        adapter.send_sms_code(1)
    with pytest.raises(AuthRequiredError):
        adapter.list_2sa_devices()


def test_expected_roles_and_uncategorized_components():
    """AssetDTO 契约对齐：expected 缺省从资源角色派生；显式 uncategorized 透传。"""
    specs = [
        FakeAssetSpec(
            asset_id="orphan",
            resources=[FakeResourceSpec(key="o", version="v1")],
            uncategorized_components=("master-x-missing",),
        ),
        FakeAssetSpec(
            asset_id="explicit",
            resources=[FakeResourceSpec(key="e", version="v1")],
            expected_resource_roles=("original_image", "live_motion"),
        ),
    ]
    adapter = FakeAdapter(specs, page_size=10)
    adapter._auth = "AUTHENTICATED"
    page = adapter.fetch_page(adapter.library_id, None, 10)
    orphan, explicit = page.assets
    assert orphan.uncategorized_components == ("master-x-missing",)
    assert orphan.expected_resource_roles == ("original_image",)
    assert explicit.uncategorized_components == ()
    assert explicit.expected_resource_roles == ("original_image", "live_motion")


def test_refresh_download_url_is_honest_none():
    """fake URL 恒不过期：refresh 诚实返回 None（调用方走既有重试路径）。"""
    adapter = FakeAdapter(make_assets(1))
    adapter._auth = "AUTHENTICATED"
    assert adapter.refresh_download_url("k", "v1") is None
