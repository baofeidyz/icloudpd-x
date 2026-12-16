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
    adapter = FakeAdapter(make_assets(10), FakeFaults(page_error_on={1: "raise"}), page_size=5)
    adapter._auth = "AUTHENTICATED"
    with pytest.raises(PaginationProtocolError):
        adapter.fetch_page(adapter.library_id, "1", 5)


def test_unexpected_empty_page_is_not_terminal():
    adapter = FakeAdapter(make_assets(10), FakeFaults(page_error_on={1: "empty_unexpected"}), page_size=5)
    adapter._auth = "AUTHENTICATED"
    page = adapter.fetch_page(adapter.library_id, "1", 5)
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
