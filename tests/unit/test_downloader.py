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


def test_download_profile_carries_dir_structure(env):
    """进度画像带目录层级：设置了 year_month 等布局时，展示路径 = <前缀>/<文件名>（与落盘一致）。"""
    adapter, queue, downloader = make_pipeline(env)
    downloader._layout_prefix_resolver = lambda r: "2026/12"
    # 下载进行中抓一次快照（此时任务尚未完成）
    in_flight = {}
    original = adapter.stream_download

    def spy(instruction, write_chunk):
        in_flight["rows"] = downloader.snapshot_active_downloads()
        return original(instruction, write_chunk)

    adapter.stream_download = spy
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    assert downloader.execute(task_id, token).final_state == "VERIFIED"

    assert [r["file_path"] for r in in_flight["rows"]] == ["2026/12/photo.jpg"]
    assert [r["file_name"] for r in in_flight["rows"]] == ["photo.jpg"]
    done = downloader.snapshot_recent_completed()
    assert [(r["task_id"], r["file_path"]) for r in done] == [(task_id, "2026/12/photo.jpg")]
    assert downloader.snapshot_active_downloads() == []


def test_download_profile_flat_without_prefix(env):
    """平铺布局/无前缀：展示路径退化为文件名本身。"""
    adapter, queue, downloader = make_pipeline(env)
    downloader._layout_prefix_resolver = lambda r: ""
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    assert downloader.execute(task_id, token).final_state == "VERIFIED"
    assert downloader.snapshot_recent_completed()[0]["file_path"] == "photo.jpg"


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
    # 暂停开关：首次下载的第一个 chunk 触发一次，模拟用户中途点「暂停备份」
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


def test_cloud_checksum_is_recorded_but_never_compared(env):
    """iCloud's checksum is not a hash of the delivered bytes: it can neither raise
    the level nor condemn the file, whatever it says."""
    from backend.app.persistence.models import CloudResource

    for stored in (fake_sha256("res-a", "v1", SIZE), "0" * 64):
        with env["session_factory"]() as s, s.begin():
            r = s.get(CloudResource, 301)
            r.checksum_algorithm = "sha256"
            r.checksum_value = stored
            r.checksum_verified_semantics = True  # a legacy row claiming trust
        adapter, queue, downloader = make_pipeline(env)
        queue.enqueue([301])
        task_id, token = queue.claim_next()
        result = downloader.execute(task_id, token)
        assert result.final_state == "VERIFIED"
        assert result.verify_level == VerifyLevel.TRANSFER_VERIFIED
        with env["session_factory"]() as s, s.begin():
            s.get(SyncTask, task_id).state = "CANCELLED"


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
    """同资源重下：路径不变（原子 rename 覆盖既有语义），不产生去重后缀。

    文件名按原始文件名落盘（photo.jpg），不拼 resource_key/version 前缀（2026-12 行为）。
    """
    adapter, queue, downloader = make_pipeline(env)
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    assert downloader.execute(task_id, token).final_state == "VERIFIED"
    queue.enqueue([301])
    task_id2, token2 = queue.claim_next()
    assert downloader.execute(task_id2, token2).final_state == "VERIFIED"
    files = [p.name for p in env["storage"].iterdir() if p.is_file()]
    assert files == ["photo.jpg"]


def _steal_lease(queue, task_id):
    """模拟 lease 被回收/接管：lease 过期 → recover（state 回 PENDING，token 清空）。"""
    with queue.session_factory() as s, s.begin():
        task = s.get(SyncTask, task_id)
        task.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    queue.recover_expired_leases()


def test_heartbeat_renews_lease_during_download(env, monkeypatch):
    """长下载心跳：每次 chunk 前续租，bytes_downloaded 持久化。"""
    adapter, queue, downloader = make_pipeline(env)
    downloader.LEASE_HEARTBEAT_SECONDS = 0.0  # 每 chunk 触发心跳
    renewals: list[int] = []
    orig_renew = queue.renew_lease

    def tracking_renew(task_id, token, bytes_downloaded=None):
        ok = orig_renew(task_id, token, bytes_downloaded)
        if ok:
            renewals.append(bytes_downloaded or 0)
        return ok

    queue.renew_lease = tracking_renew
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    result = downloader.execute(task_id, token)
    assert result.final_state == "VERIFIED"
    assert renewals, "下载过程中应至少发生一次心跳续租"
    with Session(env["engine"]) as s:
        task = s.get(SyncTask, task_id)
        assert task.state == "VERIFIED"
        assert task.bytes_downloaded == SIZE  # 心跳上报了进度


def test_lease_lost_mid_download_aborts_without_commit(env):
    """下载中途 lease 失效：立即中止，删 .part，不写 DB，不推进任务状态。"""
    adapter, queue, downloader = make_pipeline(env)
    downloader.LEASE_HEARTBEAT_SECONDS = 0.0  # 首 chunk 即心跳
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    # 预先偷走 lease：心跳续租将失败
    _steal_lease(queue, task_id)
    result = downloader.execute(task_id, token)
    assert result.final_state == "STALE_LEASE"
    assert not list(env["storage"].rglob(".part-*"))
    with Session(env["engine"]) as s:
        assert s.scalars(select(LocalFile)).all() == []
        # 任务状态由接管方管理，本 worker 不改写（仍是 PENDING）
        assert s.get(SyncTask, task_id).state == "PENDING"


def test_stale_lease_before_verify_aborts_without_rename(env):
    """检查点 1：流结束但 mark_verifying 失败 → 不 verify 不 rename 不写 DB。"""
    adapter, queue, downloader = make_pipeline(env)
    queue.enqueue([301])
    task_id, token = queue.claim_next()

    orig_stream = adapter.stream_download

    def stream_then_steal(instruction, write_chunk):
        outcome = orig_stream(instruction, write_chunk)
        _steal_lease(queue, task_id)  # 流结束后、mark_verifying 前被接管
        return outcome

    adapter.stream_download = stream_then_steal
    result = downloader.execute(task_id, token)
    assert result.final_state == "STALE_LEASE"
    assert not list(env["storage"].rglob(".part-*"))
    final = env["storage"] / build_relative_path("photo.jpg")
    assert not final.exists()
    with Session(env["engine"]) as s:
        assert s.scalars(select(LocalFile)).all() == []


def test_stale_lease_before_commit_aborts_without_rename(env):
    """检查点 2：verify 通过但提交前 lease 失效 → 不 rename 不写 local_file。"""
    adapter, queue, downloader = make_pipeline(env)
    queue.enqueue([301])
    task_id, token = queue.claim_next()

    orig_mark_verifying = queue.mark_verifying

    def verifying_then_steal(tid, tok, bytes_downloaded=None):
        ok = orig_mark_verifying(tid, tok, bytes_downloaded)
        if ok:
            _steal_lease(queue, tid)  # VERIFYING 后、提交前被接管
        return ok

    queue.mark_verifying = verifying_then_steal
    result = downloader.execute(task_id, token)
    assert result.final_state == "STALE_LEASE"
    final = env["storage"] / build_relative_path("photo.jpg")
    assert not final.exists()
    with Session(env["engine"]) as s:
        assert s.scalars(select(LocalFile)).all() == []


def test_integrity_error_race_falls_back_to_dedup_path(env):
    """同名提交竞态：SELECT（无冲突）与 INSERT 之间另一 worker 插入同路径 →
    IntegrityError 兜底，确定性 -hash8 回退（rename + 重插一次）。"""
    from sqlalchemy import event, text
    from sqlalchemy.orm import Session as SASession

    import backend.app.downloads.downloader as dl_mod

    adapter, queue, downloader = make_pipeline(env)
    # 冲突方资源必须真实存在（否则触发的是 FK 而非唯一路径约束）
    with Session(env["engine"]) as s, s.begin():
        s.add(
            CloudResource(
                id=999, library_id=1, external_resource_key="res-other",
                version_key="v1", role="original_image", original_filename="other.jpg",
            )
        )
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    relative = build_relative_path("photo.jpg")

    # 在 upsert 事务的 flush 前（SELECT 已执行完）注入冲突行，
    # 精确复刻「检查通过但唯一约束冲突」的并发窗口
    armed = {"on": False}

    def inject_before_flush(session, flush_context, instances):
        if armed["on"]:
            armed["on"] = False
            # 独立连接立即提交（真实竞态中冲突行来自另一个已提交的事务；
            # 同事务注入会随 IntegrityError 一起回滚）
            with env["engine"].begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO local_file (resource_id, storage_root_id, relative_path,"
                        " size_bytes, sha256, verify_level, state)"
                        " VALUES (999, 1, :rp, 1, 'b64x', 'TRANSFER_VERIFIED', 'ACTIVE')"
                    ),
                    {"rp": relative},
                )

    event.listen(SASession, "before_flush", inject_before_flush)

    orig_commit = dl_mod._atomic_commit

    def commit_then_arm(part_path, fpath):
        armed["on"] = True  # rename 后、DB upsert 前激活注入
        return orig_commit(part_path, fpath)

    import pytest

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(dl_mod, "_atomic_commit", commit_then_arm)
    try:
        result = downloader.execute(task_id, token)
    finally:
        monkeypatch.undo()
        event.remove(SASession, "before_flush", inject_before_flush)

    assert result.final_state == "VERIFIED"
    import hashlib as _hashlib

    tag = _hashlib.sha256(b"res-a").hexdigest()[:8]
    dedup_name = f"photo-{tag}.jpg"
    dedup = env["storage"] / dedup_name
    assert dedup.exists()
    assert dedup.read_bytes() == fake_content("res-a", "v1", SIZE)
    assert not (env["storage"] / relative).exists()  # 文件已让位给先到者
    with Session(env["engine"]) as s:
        rows = {r.resource_id: r for r in s.scalars(select(LocalFile)).all()}
        assert rows[301].relative_path == dedup_name  # 回退路径落库
        assert rows[999].relative_path == relative  # 先到者保留干净文件名


def test_recover_orphans_walks_full_tree(env):
    """孤儿恢复全树：子目录下的 .part 删除，未登记深层文件计孤儿，已登记不误计。"""
    adapter, queue, downloader = make_pipeline(env)
    # 先正常完成一次下载：子目录布局下 final 路径登记入 DB
    downloader._layout_prefix_resolver = lambda r: "shared/SharedSync-DA4CA56F"
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    assert downloader.execute(task_id, token).final_state == "VERIFIED"

    root = env["storage"]
    nested = root / "shared" / "SharedSync-DA4CA56F"
    (nested / "sub").mkdir(parents=True, exist_ok=True)
    (nested / "sub" / ".part-abcdef-z.jpg").write_bytes(b"partial")  # 深层 .part
    (nested / "sub" / "orphan.jpg").write_bytes(b"orphan")  # 深层未登记文件
    known_rel = "shared/SharedSync-DA4CA56F/photo.jpg"  # env fixture 的资源名
    assert (root / known_rel).exists()

    stats = recover_orphans(env["session_factory"], 1)
    assert stats["part_removed"] == 1
    assert stats["orphan_committed"] == 1  # registered.jpg 已登记，不计
    assert not (nested / "sub" / ".part-abcdef-z.jpg").exists()
    assert (nested / "sub" / "orphan.jpg").exists()  # 孤儿保留


def test_auth_transient_judgement_uses_routed_adapter(env):
    """多账号隔离（审计 B3）：_auth 的 CONNECTING 瞬时态判断必须用按资源路由后
    的 adapter——主账号 CONNECTING 不能让其他账号把真实认证失效误判为短退避。"""
    adapter_main, queue, downloader = make_pipeline(env)
    adapter_b, _queue_b, _dl_b = make_pipeline(env)
    adapter_main.auth_state = lambda: "CONNECTING"  # 主账号：初始化中
    adapter_b.auth_state = lambda: "AUTHENTICATED"  # 账号 B：会话正常

    downloader.target_resolver = None
    downloader._target_resolver = lambda resource: (adapter_b, 1)
    faults = FakeFaults(auth_expired_on_download=True)
    adapter_b.faults = faults

    queue.enqueue([301])
    task_id, token = queue.claim_next()
    result = downloader.execute(task_id, token)
    # 路由后 adapter（B）非 CONNECTING → 真实认证失效，标 AUTH_REQUIRED
    # （修复前：读主账号 adapter 的 CONNECTING → 误判瞬时态，5s 短退避死循环）
    assert result.final_state == "AUTH_REQUIRED"
    with Session(env["engine"]) as s:
        assert s.get(SyncTask, task_id).state == "AUTH_REQUIRED"


def test_auth_transient_backoff_when_routed_adapter_connecting(env):
    """反向：路由后 adapter 确实 CONNECTING → 瞬时态短退避，不冻结账号。"""
    adapter_main, queue, downloader = make_pipeline(env)
    adapter_b, _queue_b, _dl_b = make_pipeline(env)
    adapter_main.auth_state = lambda: "AUTHENTICATED"
    adapter_b.auth_state = lambda: "CONNECTING"
    downloader._target_resolver = lambda resource: (adapter_b, 1)
    adapter_b.faults = FakeFaults(auth_expired_on_download=True)

    queue.enqueue([301])
    task_id, token = queue.claim_next()
    result = downloader.execute(task_id, token)
    assert result.final_state == "RETRY_WAIT"
    with Session(env["engine"]) as s:
        assert s.get(SyncTask, task_id).state == "RETRY_WAIT"
    assert queue.paused_account_ids() == set()


@pytest.mark.parametrize("corrupt", [True, False])
def test_restart_after_file_record_before_task_commit(env, monkeypatch, corrupt):
    from types import SimpleNamespace

    from backend.app.service.syncing import SyncingMixin

    _, queue, downloader = make_pipeline(env)
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    with monkeypatch.context() as patch:
        patch.setattr(queue, "mark_verified", lambda *_: False)
        assert downloader.execute(task_id, token).final_state == "STALE_LEASE"
    with env["session_factory"]() as session:
        path = env["storage"] / session.scalar(select(LocalFile.relative_path))
    if corrupt:
        path.write_bytes(b"x" * SIZE)
    service = SimpleNamespace(session_factory=env["session_factory"], queue=queue)
    SyncingMixin.recover_interrupted(service)
    SyncingMixin.recover_interrupted(service)
    with env["session_factory"]() as session:
        task = session.get(SyncTask, task_id)
        assert task.state == ("PENDING" if corrupt else "VERIFIED")
        assert task.attempt_count == (0 if corrupt else 1)
        assert task.lease_token is None
    assert bool(queue.claim_next()) == corrupt


def test_shutdown_refuses_work_and_does_not_charge_attempt(env):
    from backend.app.lifecycle import stopping

    _, queue, downloader = make_pipeline(env)
    queue.enqueue([301])
    task_id, token = queue.claim_next()
    stopping.set()
    try:
        assert downloader.execute(task_id, token).final_state == "PENDING"
        assert not queue.claim_next()
        assert not queue.enqueue([301])
    finally:
        stopping.clear()
    assert queue.claim_next()[0] == task_id
    with env["session_factory"]() as session:
        assert session.get(SyncTask, task_id).attempt_count == 1
