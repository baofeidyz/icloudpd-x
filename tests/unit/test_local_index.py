"""本地索引测试：扫描期把备份目录已有文件按（名+大小）匹配为 SIZE_MATCH 行。

守护关键不变量：
- mtime_ns 必须为 None（否则 scrub 快速筛查永久放行，无法定基线升级）
- 已核验行（≥ TRANSFER_VERIFIED）不降级
- 同名同大小多候选不猜（T09）
- 幂等：重跑不产生重复行
"""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.inventory.local_indexer import (
    DiskTotals,
    LocalIndexCounts,
    build_resource_index,
    index_storage_root,
)
from backend.app.persistence.db import _set_sqlite_pragmas
from backend.app.persistence.models import (
    Account,
    Base,
    CloudAsset,
    CloudResource,
    Library,
    LocalFile,
    ScanAsset,
    ScanAssetResource,
    ScanRun,
    StorageRoot,
)


@pytest.fixture()
def env(tmp_path):
    eng = create_engine(f"sqlite+pysqlite:///{tmp_path/'s.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    storage = tmp_path / "photos"
    storage.mkdir()
    with Session(eng) as s, s.begin():
        s.add(Account(id=1, opaque_account_key="t"))
        s.add(Library(id=1, account_id=1, external_library_id="l"))
        s.add(StorageRoot(id=1, label="photos", root_path=str(storage)))
        s.add(ScanRun(id=1, library_id=1, policy_version="test", state="COMPLETE"))
    sf = sessionmaker(bind=eng, expire_on_commit=False)
    return {"engine": eng, "session_factory": sf, "storage": storage}


def _add_run_resource(eng, rid, filename, size, asset_id=None, required=True):
    with Session(eng) as s, s.begin():
        aid = asset_id or (100 + rid)
        s.add(
            CloudAsset(
                id=aid, library_id=1, external_asset_id=f"asset-{aid}",
                media_type="image", expected_roles_json='["original_image"]',
            )
        )
        s.add(
            CloudResource(
                id=rid, library_id=1, external_resource_key=f"res-{rid}",
                version_key=f"v-{rid}", role="original_image",
                original_filename=filename, expected_size=size,
            )
        )
        s.add(ScanAsset(scan_id=1, asset_id=aid))
        s.add(ScanAssetResource(scan_id=1, asset_id=aid, resource_id=rid, required=required))


def _rows(eng):
    with Session(eng) as s:
        return list(
            s.execute(
                select(LocalFile).order_by(LocalFile.relative_path)
            ).scalars().all()
        )


def test_clean_match_creates_size_match_row(env):
    _add_run_resource(env["engine"], 401, "IMG_0001.jpg", 3)
    (env["storage"] / "IMG_0001.jpg").write_bytes(b"abc")
    counts = index_storage_root(
        env["session_factory"], storage_root_id=1,
        resource_index=build_resource_index(Session(env["engine"]), 1),
    )
    assert (counts.scanned_files, counts.indexed, counts.unmatched) == (1, 1, 0)
    rows = _rows(env["engine"])
    assert len(rows) == 1
    row = rows[0]
    assert row.resource_id == 401
    assert row.verify_level == "SIZE_MATCH"
    assert row.sha256 is None
    assert row.mtime_ns is None  # 关键不变量：放行 scrub 快速筛查
    assert row.verified_at is None
    assert row.state == "ACTIVE"


def test_case_insensitive_and_nested_dirs_match(env):
    _add_run_resource(env["engine"], 401, "IMG_0002.jpg", 3)
    nested = env["storage"] / "2024" / "06"
    nested.mkdir(parents=True)
    (nested / "img_0002.JPG").write_bytes(b"xyz")  # 大小写不敏感
    counts = index_storage_root(
        env["session_factory"], storage_root_id=1,
        resource_index=build_resource_index(Session(env["engine"]), 1),
    )
    assert counts.indexed == 1
    rows = _rows(env["engine"])
    assert rows[0].relative_path == "2024/06/img_0002.JPG"


def test_dedup_suffix_file_matches_original_resource(env):
    _add_run_resource(env["engine"], 401, "IMG_0003.jpg", 3)
    deduped = env["storage"] / "IMG_0003-1a2b3c4d.jpg"  # 下载器 -<hash8> 约定
    deduped.write_bytes(b"abc")
    counts = index_storage_root(
        env["session_factory"], storage_root_id=1,
        resource_index=build_resource_index(Session(env["engine"]), 1),
    )
    assert counts.indexed == 1
    assert _rows(env["engine"])[0].resource_id == 401


def test_size_mismatch_is_unmatched(env):
    _add_run_resource(env["engine"], 401, "IMG_0004.jpg", 10)
    (env["storage"] / "IMG_0004.jpg").write_bytes(b"abc")  # 大小不符
    counts = index_storage_root(
        env["session_factory"], storage_root_id=1,
        resource_index=build_resource_index(Session(env["engine"]), 1),
    )
    assert counts.unmatched == 1
    assert counts.indexed == 0


def test_ambiguous_same_name_size_not_indexed(env):
    _add_run_resource(env["engine"], 401, "burst.jpg", 3, asset_id=100)
    _add_run_resource(env["engine"], 402, "burst.jpg", 3, asset_id=101)
    (env["storage"] / "burst.jpg").write_bytes(b"abc")
    counts = index_storage_root(
        env["session_factory"], storage_root_id=1,
        resource_index=build_resource_index(Session(env["engine"]), 1),
    )
    assert counts.ambiguous == 1
    assert counts.indexed == 0
    assert _rows(env["engine"]) == []


def test_rerun_is_idempotent(env):
    _add_run_resource(env["engine"], 401, "IMG_0005.jpg", 3)
    (env["storage"] / "IMG_0005.jpg").write_bytes(b"abc")
    idx = build_resource_index(Session(env["engine"]), 1)
    index_storage_root(env["session_factory"], storage_root_id=1, resource_index=idx)
    counts2 = index_storage_root(env["session_factory"], storage_root_id=1, resource_index=idx)
    assert counts2.indexed == 1  # 更新而非重复插入
    assert len(_rows(env["engine"])) == 1


def test_verified_row_not_downgraded(env):
    _add_run_resource(env["engine"], 401, "IMG_0006.jpg", 3)
    content = b"abc"
    (env["storage"] / "IMG_0006.jpg").write_bytes(content)
    with Session(env["engine"]) as s, s.begin():
        s.add(
            LocalFile(
                resource_id=401, storage_root_id=1, relative_path="IMG_0006.jpg",
                size_bytes=3, sha256=hashlib.sha256(content).hexdigest(),
                verify_level="TRANSFER_VERIFIED", state="ACTIVE",
            )
        )
    counts = index_storage_root(
        env["session_factory"], storage_root_id=1,
        resource_index=build_resource_index(Session(env["engine"]), 1),
    )
    assert counts.already_tracked == 1
    assert counts.indexed == 0
    row = _rows(env["engine"])[0]
    assert row.verify_level == "TRANSFER_VERIFIED"
    assert row.sha256 is not None


def test_out_of_run_resource_not_indexed(env):
    # 资源存在但不属于本 run 的成员集合（无 ScanAssetResource 行）
    _add_run_resource(env["engine"], 401, "IMG_0007.jpg", 3)
    with Session(env["engine"]) as s, s.begin():
        s.add(
            CloudResource(
                id=402, library_id=1, external_resource_key="res-402",
                version_key="v-402", role="original_image",
                original_filename="other.jpg", expected_size=3,
            )
        )
    (env["storage"] / "other.jpg").write_bytes(b"abc")
    (env["storage"] / "IMG_0007.jpg").write_bytes(b"abc")
    index_storage_root(
        env["session_factory"], storage_root_id=1,
        resource_index=build_resource_index(Session(env["engine"]), 1),
    )
    rows = _rows(env["engine"])
    assert len(rows) == 1
    assert rows[0].resource_id == 401


def test_part_and_corrupt_files_skipped(env):
    _add_run_resource(env["engine"], 401, "IMG_0008.jpg", 3)
    (env["storage"] / ".part-tmp").write_bytes(b"abc")
    (env["storage"] / ".corrupt-x.jpg").write_bytes(b"abc")
    (env["storage"] / ".DS_Store").write_bytes(b"junk")
    (env["storage"] / "IMG_0008.jpg").write_bytes(b"abc")
    counts = index_storage_root(
        env["session_factory"], storage_root_id=1,
        resource_index=build_resource_index(Session(env["engine"]), 1),
    )
    assert counts.scanned_files == 1  # 临时/隔离/系统文件不计入
    assert counts.indexed == 1


def test_empty_index_indexes_nothing(env):
    (env["storage"] / "anything.jpg").write_bytes(b"abc")
    counts = index_storage_root(
        env["session_factory"], storage_root_id=1,
        resource_index=build_resource_index(Session(env["engine"]), 1),
    )
    # 索引为空 → 遍历照常但无候选可匹配（service 层会先短路跳过 walk）
    assert counts.indexed == 0
    assert counts.unmatched == 1


def test_missing_storage_root_returns_zero_counts(env):
    with Session(env["engine"]) as s, s.begin():
        s.add(StorageRoot(id=99, label="gone", root_path="/nonexistent/xyz"))
    counts = index_storage_root(env["session_factory"], storage_root_id=99, resource_index={})
    assert counts == LocalIndexCounts()


# ---------- 目录占用快照（DiskTotals） ----------


def _write(storage, rel: str, size: int) -> None:
    path = storage / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def test_disk_totals_split_library_and_outside_files(env):
    """目录占用 = 图库内（匹配本次目标集）+ 图库外；临时文件/系统文件不计入。"""
    storage = env["storage"]
    _add_run_resource(env["engine"], 501, "IMG_0001.jpg", 300)
    _add_run_resource(env["engine"], 502, "IMG_0002.jpg", 400)
    _write(storage, "2024/03/IMG_0001.jpg", 300)  # 图库内：新建 SIZE_MATCH 行
    _write(storage, "2024/03/IMG_0002.jpg", 400)  # 图库内
    _write(storage, "2024/03/other.jpg", 5000)  # 图库外：不属于当前图库
    _write(storage, "notes/readme.txt", 100)  # 图库外
    _write(storage, "2024/03/.part-abc-IMG_0009.jpg", 90000)  # 下载临时文件：不计入
    _write(storage, ".DS_Store", 4096)  # 系统文件：不计入

    with Session(env["engine"]) as session:
        idx = build_resource_index(session, 1)
    disk = DiskTotals()
    index_storage_root(env["session_factory"], storage_root_id=1, resource_index=idx, disk=disk)

    assert (disk.files, disk.bytes) == (4, 300 + 400 + 5000 + 100)
    assert disk.in_scope_files == 2 and disk.in_scope_bytes == 700
    outside = disk.snapshot()
    assert outside["outside_files"] == 2 and outside["outside_bytes"] == 5100
    assert outside["in_scope_files"] == 2 and outside["in_scope_bytes"] == 700


def test_disk_totals_count_verified_rows_as_in_scope(env):
    """已核验的已有文件（不降级）同样算图库内。"""
    storage = env["storage"]
    _add_run_resource(env["engine"], 601, "IMG_0007.jpg", 300)
    _write(storage, "IMG_0007.jpg", 300)
    _write(storage, "stray.jpg", 999)
    with Session(env["engine"]) as s, s.begin():
        s.add(
            LocalFile(
                resource_id=601, storage_root_id=1, relative_path="IMG_0007.jpg", size_bytes=300,
                sha256="0" * 64, verify_level="TRANSFER_VERIFIED", state="ACTIVE",
            )
        )
    with Session(env["engine"]) as session:
        idx = build_resource_index(session, 1)
    disk = DiskTotals()
    counts = index_storage_root(env["session_factory"], storage_root_id=1, resource_index=idx, disk=disk)

    assert counts.already_tracked == 1
    assert disk.walked and disk.in_scope_files == 1 and disk.snapshot()["outside_files"] == 1


def test_disk_totals_merge_targets_sharing_one_root(env):
    """personal/shared 指向同一目录时，该目录被遍历两遍：总量不翻倍，图库内取并集。"""
    storage = env["storage"]
    _add_run_resource(env["engine"], 701, "IMG_0001.jpg", 300)
    _add_run_resource(env["engine"], 702, "IMG_0002.jpg", 400)
    _add_run_resource(env["engine"], 703, "IMG_0003.jpg", 500)
    _write(storage, "IMG_0001.jpg", 300)
    _write(storage, "IMG_0002.jpg", 400)
    _write(storage, "IMG_0003.jpg", 500)
    _write(storage, "extra.jpg", 600)
    with Session(env["engine"]) as session:
        full = build_resource_index(session, 1)
    only_first = {k: v for k, v in full.items() if v == [701]}
    only_second = {k: v for k, v in full.items() if v == [702]}

    disk = DiskTotals()
    index_storage_root(env["session_factory"], storage_root_id=1, resource_index=only_first, disk=disk)
    index_storage_root(env["session_factory"], storage_root_id=1, resource_index=only_second, disk=disk)

    assert (disk.files, disk.bytes) == (4, 1800)  # 以最后一次遍历为准，不累加
    assert disk.in_scope_files == 2 and disk.in_scope_bytes == 700  # 两个目标的并集
    assert disk.snapshot()["outside_files"] == 2  # IMG_0003（不在任一目标）+ extra


def test_disk_totals_untouched_without_disk_argument(env):
    """不传 disk：原有行为不变（不产生占用数据）。"""
    disk = DiskTotals()
    assert disk.walked is False
    assert disk.snapshot() == {
        "files": 0, "bytes": 0, "in_scope_files": 0, "in_scope_bytes": 0,
        "outside_files": 0, "outside_bytes": 0,
    }
