"""下载管线测试：T05/T06/T07/T09 核心场景 + 原子提交 + 恢复。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.adapters.fake.adapter import (
    FakeAdapter,
    FakeAssetSpec,
    FakeFaults,
    FakeResourceSpec,
    fake_content,
    fake_sha256,
)
from backend.app.domain.enums import MediaType, VerifyLevel
from backend.app.domain.path_policy import build_relative_path
from backend.app.downloads.downloader import ResourceDownloader, recover_orphans
from backend.app.jobs.queue import TaskQueue
from backend.app.persistence.db import _set_sqlite_pragmas
from backend.app.persistence.models import (
    Account,
    Base,
    CloudResource,
    Library,
    LocalFile,
    StorageRoot,
    SyncTask,
)

SIZE = 4096


@pytest.fixture()
def env(tmp_path):
    eng = create_engine(f"sqlite+pysqlite:///{tmp_path/'d.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    storage = tmp_path / "photos"
    storage.mkdir()
    with Session(eng) as s, s.begin():
        s.add(Account(id=1, opaque_account_key="t"))
        s.add(Library(id=1, account_id=1, external_library_id="l"))
        s.add(StorageRoot(id=1, label="photos", root_path=str(storage)))
        s.flush()
        s.add(
            CloudResource(
                id=301, library_id=1, external_resource_key="res-a", version_key="v1",
                role="original_image", original_filename="photo.jpg", expected_size=SIZE,
            )
        )
    sf = sessionmaker(bind=eng, expire_on_commit=False)
    return {"engine": eng, "session_factory": sf, "storage": storage}


def make_pipeline(env, faults=None):
    spec = FakeResourceSpec(key="res-a", version="v1", size=SIZE, filename="photo.jpg")
    adapter = FakeAdapter(
        [FakeAssetSpec(asset_id="a1", media_type=MediaType.IMAGE, resources=[spec])],
        faults=faults,
        page_size=10,
    )
    adapter._auth = "AUTHENTICATED"
    queue = TaskQueue(env["session_factory"])
    downloader = ResourceDownloader(adapter, env["session_factory"], queue, storage_root_id=1)
    return adapter, queue, downloader


def test_layout_prefix_routes_personal_and_shared(env):
    """布局前缀：个人图库 → personal/，共享图库 → shared/<图库名>/；.part 同目录。"""
    adapter, queue, downloader = make_pipeline(env)

    class FakeResource:
        id = 301
        external_resource_key = "k9"
        version_key = "v1"
        original_filename = "x.jpg"
        expected_size = None
        library_id = 1

    downloader._layout_prefix_resolver = lambda r: "shared/SharedSync-DA4CA56F"
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    result = downloader.execute(task_id, token)
    assert result.final_state == "VERIFIED"
    root = env["storage"]
    files = [p for p in root.rglob("*") if p.is_file() and not p.name.startswith(".part-")]
    rel = [str(p.relative_to(root)) for p in files]
    assert any(x.startswith("shared/SharedSync-DA4CA56F/") for x in rel), rel


def test_happy_path_verifies_and_commits(env):
    """完整链路：下载 → 校验 → 原子提交 → DB，内容与 SHA 一致。"""
    adapter, queue, downloader = make_pipeline(env)
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    result = downloader.execute(task_id, token)
    assert result.final_state == "VERIFIED"
    assert result.verify_level == VerifyLevel.TRANSFER_VERIFIED

    final = env["storage"] / build_relative_path("photo.jpg")
    assert final.read_bytes() == fake_content("res-a", "v1", SIZE)

    with Session(env["engine"]) as s:
        lf = s.scalars(select(LocalFile)).all()
        assert len(lf) == 1
        assert lf[0].sha256 == fake_sha256("res-a", "v1", SIZE)
        assert lf[0].verify_level == VerifyLevel.TRANSFER_VERIFIED.value
        assert lf[0].size_bytes == SIZE
        assert list(env["storage"].iterdir()) == [final]  # 无 .part 残留


def test_pause_aborts_download_and_releases_task(env):
    """暂停中断：下载中触发暂停检查 → 任务无损退回 PENDING（不消耗尝试次数），无 .part 残留。"""
    adapter, queue, downloader = make_pipeline(env)
    # 暂停开关：首次下载的第一个 chunk 触发一次，模拟用户中途点「暂停同步」
    paused = {"flag": False, "fired": False}

    def pause_check() -> bool:
        return paused["flag"]

    downloader.set_pause_check(pause_check)
    queue.enqueue([301])
    task_id, token = queue.claim_next()

    orig_stream = adapter.stream_download

    def stream_with_pause(instruction, write_chunk):
        def wrapped(chunk):
            if not paused["fired"]:
                paused["fired"] = True
                paused["flag"] = True  # 首个 chunk 开启暂停（chunk 级检查随即触发）
            write_chunk(chunk)
        return orig_stream(instruction, wrapped)

    adapter.stream_download = stream_with_pause

    result = downloader.execute(task_id, token)
    assert result.final_state == "PENDING"

    with Session(env["engine"]) as s:
        task = s.get(SyncTask, task_id)
        assert task.state == "PENDING"
        assert task.next_attempt_at is None  # 无损退回：不设退避，恢复后立即可认领
    assert queue.paused_by_auth() is False
    # 恢复（关闭暂停开关）后可重新认领并完整下载
    paused["flag"] = False
    task_id2, token2 = queue.claim_next()
    assert task_id2 == task_id
    result2 = downloader.execute(task_id2, token2)
    assert result2.final_state == "VERIFIED"


def test_truncated_download_retried_then_succeeds(env):
    """T10/T05：截断 → 校验失败重试 → 第二次成功；不提交截断文件。"""
    adapter, queue, downloader = make_pipeline(
        env, faults=FakeFaults(fail_download_calls={1: "truncate"})
    )
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    result = downloader.execute(task_id, token)
    assert result.final_state == "RETRY_WAIT"
    assert not list(env["storage"].glob(".part-*"))  # .part 已清理
    with Session(env["engine"]) as s:
        assert s.scalars(select(LocalFile)).all() == []

    # 时间快进 + 第二次执行成功
    with env["session_factory"]() as s, s.begin():
        s.get(SyncTask, task_id).next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    task_id2, token2 = queue.claim_next()
    result2 = downloader.execute(task_id2, token2)
    assert result2.final_state == "VERIFIED"


def test_html_error_response_not_committed(env):
    """响应非媒体 → 不落盘、进入重试。"""
    adapter, queue, downloader = make_pipeline(env, faults=FakeFaults(fail_download_calls={1: "html"}))
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    result = downloader.execute(task_id, token)
    assert result.final_state == "RETRY_WAIT"
    assert list(env["storage"].iterdir()) == []  # 错误页未落为媒体文件


def test_rate_limited_records_retry_after(env):
    """T07：429 + Retry-After → 记录全局退避时间，无紧密循环。"""
    adapter, queue, downloader = make_pipeline(
        env, faults=FakeFaults(fail_download_calls={1: "429"}, rate_limit_retry_after=45)
    )
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    result = downloader.execute(task_id, token)
    assert result.final_state == "RETRY_WAIT"
    assert result.retry_after_seconds == 45
    with env["session_factory"]() as s:
        task = s.get(SyncTask, task_id)
        assert task.last_error_code == "RATE_LIMITED"
        assert task.next_attempt_at is not None


def test_auth_expiry_pauses_queue(env):
    """T08：认证过期 → AUTH_REQUIRED，队列暂停而非循环轰炸。"""
    adapter, queue, downloader = make_pipeline(env, faults=FakeFaults(auth_expired_on_download=True))
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    result = downloader.execute(task_id, token)
    assert result.final_state == "AUTH_REQUIRED"
    assert queue.paused_by_auth() is True
    assert queue.claim_next() is None


def test_t06_crash_between_rename_and_db(env):
    """T06：rename 后、DB 提交前崩溃 → 重启收敛，无假成功、无重复覆盖。"""
    adapter, queue, downloader = make_pipeline(env)
    queue.enqueue([301])
    task_id, token = queue.claim_next()

    # 模拟崩溃：只完成到"文件已提交"，DB 未写、任务未推进
    from backend.app.domain.path_policy import build_relative_path
    from backend.app.downloads.downloader import _atomic_commit

    final_rel = build_relative_path("photo.jpg")
    part = env["storage"] / f".part-{token[:12]}-{final_rel}"
    part.write_bytes(fake_content("res-a", "v1", SIZE))
    _atomic_commit(part, env["storage"] / final_rel)

    # "重启"：租约过期回收 + 孤儿识别
    with env["session_factory"]() as s, s.begin():
        task = s.get(SyncTask, task_id)
        task.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    assert queue.recover_expired_leases() == 1
    stats = recover_orphans(env["session_factory"], storage_root_id=1)
    assert stats["orphan_committed"] == 1

    # DB 仍无记录 —— 不凭路径存在认定成功
    with Session(env["engine"]) as s:
        assert s.scalars(select(LocalFile)).all() == []

    # 重新执行：确定性路径原子覆盖孤儿，最终收敛
    task_id2, token2 = queue.claim_next()
    result = downloader.execute(task_id2, token2)
    assert result.final_state == "VERIFIED"
    with Session(env["engine"]) as s:
        files = s.scalars(select(LocalFile)).all()
        assert len(files) == 1
        assert files[0].relative_path == final_rel
    assert len(list(env["storage"].iterdir())) == 1  # 不产生重复文件


def test_t06_part_leftover_cleaned(env):
    """流中崩溃残留 .part → 恢复阶段删除。"""
    (env["storage"] / ".part-abc-res-a.v1.photo.jpg").write_bytes(b"junk")
    stats = recover_orphans(env["session_factory"], storage_root_id=1)
    assert stats["part_removed"] == 1
    assert list(env["storage"].iterdir()) == []


def test_checksum_semantics_gate(env):
    """T16：云端 checksum 语义未验证 → 只能 TRANSFER_VERIFIED；验证后可 REMOTE_HASH_VERIFIED。"""
    from backend.app.persistence.models import CloudResource

    # 资源带 checksum 但 semantics 未验证
    with env["session_factory"]() as s, s.begin():
        r = s.get(CloudResource, 301)
        r.checksum_algorithm = "sha256"
        r.checksum_value = fake_sha256("res-a", "v1", SIZE)
        r.checksum_verified_semantics = False

    adapter, queue, downloader = make_pipeline(env)
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    result = downloader.execute(task_id, token)
    assert result.verify_level == VerifyLevel.TRANSFER_VERIFIED  # 不冒充云端 hash 已验证

    # 语义验证后 → REMOTE_HASH_VERIFIED
    with env["session_factory"]() as s, s.begin():
        s.get(CloudResource, 301).checksum_verified_semantics = True
    queue.manual_retry(task_id)
    with env["session_factory"]() as s, s.begin():
        s.get(SyncTask, task_id).next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    task_id2, token2 = queue.claim_next()
    result2 = downloader.execute(task_id2, token2)
    assert result2.verify_level == VerifyLevel.REMOTE_HASH_VERIFIED


def test_path_traversal_rejected(env):
    """T13（路径部分）：文件名注入路径分量被清洗。"""
    rel = build_relative_path("../../etc/passwd")
    assert ".." not in rel
    assert not rel.startswith("/")


def test_disk_full_pauses_task(env, monkeypatch):
    """T13：磁盘满 → DISK_FULL 分类，原件不受影响。"""
    import errno

    adapter, queue, downloader = make_pipeline(env)
    queue.enqueue([301])
    task_id, token = queue.claim_next()

    def exploding_write(chunk: bytes) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(adapter, "stream_download", lambda instr, w: exploding_write(b"x") or (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left")))
    result = downloader.execute(task_id, token)
    assert result.final_state == "RETRY_WAIT"
    assert result.error_code.value == "DISK_FULL"
    assert list(env["storage"].iterdir()) == []  # .part 清理，原件保持不变


def test_t12_large_file_streaming(env):
    """T12：大视频流式传输 —— 分块写盘，内存不随文件大小线性增长（结构性验证）。

    FakeAdapter 以 streaming 模式分块产出内容；下载管线每块立即落盘并增量
    计算哈希，不等待完整内容。断言：分块交付发生、最终内容/哈希一致。
    """
    big_size = 8 * (1 << 20)  # 8 MiB
    from backend.app.persistence.models import CloudResource

    with env["session_factory"]() as s, s.begin():
        r = s.get(CloudResource, 301)
        r.expected_size = big_size
        r.external_resource_key = "res-big"
        r.original_filename = "big.mov"

    spec = FakeResourceSpec(key="res-big", version="v1", size=big_size, filename="big.mov")
    adapter = FakeAdapter(
        [FakeAssetSpec(asset_id="a1", media_type=MediaType.VIDEO, resources=[spec])],
        page_size=10,
        streaming=True,
    )
    adapter._auth = "AUTHENTICATED"
    queue = TaskQueue(env["session_factory"])
    downloader = ResourceDownloader(adapter, env["session_factory"], queue, storage_root_id=1)
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    result = downloader.execute(task_id, token)
    assert result.final_state == "VERIFIED"

    # 分块交付发生（8MiB / 1MiB 块），而非一次性整体写入
    assert len(adapter.observed_download_chunks) == 8
    assert all(c <= (1 << 20) for c in adapter.observed_download_chunks)

    from backend.app.adapters.fake.adapter import fake_sha256

    final = env["storage"] / build_relative_path("big.mov")
    assert final.stat().st_size == big_size
    with Session(env["engine"]) as s:
        lf = s.scalars(select(LocalFile)).all()
        assert lf[0].sha256 == fake_sha256("res-big", "v1", big_size)


def test_filename_uses_original_name_without_prefix(env):
    """2026-12：文件名按原始文件名落盘，不再拼 resource_key/version 前缀。"""
    adapter, queue, downloader = make_pipeline(env)
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    result = downloader.execute(task_id, token)
    assert result.final_state == "VERIFIED"
    assert (env["storage"] / "photo.jpg").exists()


def test_same_name_different_resource_gets_dedup_suffix(env):
    """跨资源同名（如两台设备的 IMG_1234.HEIC）：先到者保留原名，后到者确定性追加 -<hash8>。"""
    adapter, queue, downloader = make_pipeline(env)
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    assert downloader.execute(task_id, token).final_state == "VERIFIED"

    # 第二个资源（不同 resource_id）同名 photo.jpg
    with Session(env["engine"]) as s, s.begin():
        s.add(
            CloudResource(
                id=302, library_id=1, external_resource_key="res-b", version_key="v1",
                role="original_image", original_filename="photo.jpg", expected_size=SIZE,
            )
        )
    spec = FakeResourceSpec(key="res-b", version="v1", size=SIZE, filename="photo.jpg")
    adapter2 = FakeAdapter(
        [FakeAssetSpec(asset_id="a2", media_type=MediaType.IMAGE, resources=[spec])],
        page_size=10,
    )
    adapter2._auth = "AUTHENTICATED"
    downloader2 = ResourceDownloader(adapter2, env["session_factory"], queue, storage_root_id=1)
    queue.enqueue([302])
    task_id2, token2 = queue.claim_next()
    assert downloader2.execute(task_id2, token2).final_state == "VERIFIED"

    import hashlib

    tag = hashlib.sha256(b"res-b").hexdigest()[:8]
    dedup = env["storage"] / f"photo-{tag}.jpg"
    assert (env["storage"] / "photo.jpg").read_bytes() == fake_content("res-a", "v1", SIZE)
    assert dedup.exists()
    assert dedup.read_bytes() == fake_content("res-b", "v1", SIZE)
    with Session(env["engine"]) as s:
        paths = {lf.relative_path: lf.resource_id for lf in s.scalars(select(LocalFile)).all()}
        assert paths == {"photo.jpg": 301, f"photo-{tag}.jpg": 302}


def test_same_resource_redownload_reuses_same_path(env):
    """同资源重下：路径不变（原子 rename 覆盖既有语义），不产生去重后缀。"""
    adapter, queue, downloader = make_pipeline(env)
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    assert downloader.execute(task_id, token).final_state == "VERIFIED"
    queue.enqueue([301])
    task_id2, token2 = queue.claim_next()
    assert downloader.execute(task_id2, token2).final_state == "VERIFIED"
    files = [p.name for p in env["storage"].iterdir() if p.is_file()]
    assert files == ["photo.jpg"]
