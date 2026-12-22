"""扫描日志 seq 跨重启单调性：前端按 seq 去重，重启归零会让开着页面的
用户把重启后的新日志全部判为旧序号丢弃（部署后日志只剩刷新可见）。"""

from __future__ import annotations

import pytest

from backend.app.persistence.models import Setting
from backend.app.service.core import ServiceContainer


@pytest.fixture()
def make_container(tmp_path):
    """同一 DB 文件反复构造容器 = 模拟重启（KV 持久化语义）。"""
    def make():
        return ServiceContainer(
            db_url=f"sqlite+pysqlite:///{tmp_path/'s.db'}",
            storage_root_path=str(tmp_path),
        )

    return make


def test_seq_restored_and_monotonic_across_restart(make_container):
    """重启前 seq 推进并落 KV；重启后从持久值继续（对老客户端 ≥ 旧值）。"""
    c1 = make_container()
    assert c1._scan_log_seq == 0
    c1._scan_log_seq = 42
    c1._persist_scan_log_seq()

    c2 = make_container()
    assert c2._scan_log_seq == 42
    c2._scan_log_seq += 1
    c2._persist_scan_log_seq()

    c3 = make_container()
    assert c3._scan_log_seq == 43


def test_corrupt_seq_value_falls_back_to_zero(make_container):
    c = make_container()
    c._scan_log_seq = 7
    c._persist_scan_log_seq()
    # 篡改为非法值 → 重启按 0 起（宁可重复不可丢序号）
    with c.session_factory() as s, s.begin():
        row = s.get(Setting, "scan.log_seq")
        row.value = "not-a-number"
    c2 = make_container()
    assert c2._scan_log_seq == 0
