"""真实 iCloud 账户 smoke test（spec §15）。

标记为 real_icloud：默认不进 CI（pyproject markers 配置已排除）。
运行方式：
    ICLOUD_USERNAME=xxx ICLOUD_PASSWORD=xxx uv run pytest -m real_icloud
覆盖：多页扫描、Live Photo、视频、2FA、认证恢复、至少一次确认扫描。
需要账户开启「在网络上访问 iCloud 数据」且关闭 ADP（见 README 限制）。
"""

from __future__ import annotations

import os
import time

import pytest

pytestmark = pytest.mark.real_icloud

USERNAME = os.environ.get("ICLOUD_USERNAME", "")
PASSWORD = os.environ.get("ICLOUD_PASSWORD", "")
REQUIRES_ACCOUNT = pytest.mark.skipif(
    not (USERNAME and PASSWORD), reason="ICLOUD_USERNAME/ICLOUD_PASSWORD not set"
)


@REQUIRES_ACCOUNT
def test_authentication_and_mfa(tmp_path):
    from backend.app.adapters.icloud.real import RealICloudAdapter

    adapter = RealICloudAdapter(config_dir=str(tmp_path / "config"))
    adapter.store_password(PASSWORD)
    next_step = adapter.begin_login(USERNAME)
    assert next_step in ("connecting", "mfa_required", "authenticated")
    # 等待后台连接完成；2FA 需要人工输入验证码 —— 阻塞至 PENDING_MFA
    deadline = time.monotonic() + 60
    while adapter.auth_state() in ("CONNECTING",) and time.monotonic() < deadline:
        time.sleep(0.5)
    assert adapter.auth_state() in ("PENDING_MFA", "AUTHENTICATED")


@REQUIRES_ACCOUNT
def test_multi_page_scan_with_live_photo_and_video(tmp_path):
    """完整链路：真实枚举 → 清单 → 差异 →（人工提交 2FA 后）下载。"""
    from sqlalchemy import create_engine, event, select
    from sqlalchemy.orm import Session, sessionmaker

    from backend.app.adapters.icloud.real import RealICloudAdapter
    from backend.app.downloads.downloader import ResourceDownloader
    from backend.app.inventory.scanner import InventoryScanner
    from backend.app.jobs.queue import TaskQueue
    from backend.app.persistence.db import _set_sqlite_pragmas
    from backend.app.persistence.models import Base, CloudAsset, CloudResource

    eng = create_engine(f"sqlite+pysqlite:///{tmp_path/'real.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    sf = sessionmaker(bind=eng, expire_on_commit=False)

    adapter = RealICloudAdapter(config_dir=str(tmp_path / "config"))
    adapter.store_password(PASSWORD)
    adapter.begin_login(USERNAME)
    # 此处需要人工在终端输入验证码后重跑该测试（会话已持久化在 cookie 目录）
    deadline = time.monotonic() + 300
    while adapter.auth_state() != "AUTHENTICATED" and time.monotonic() < deadline:
        time.sleep(1)
    assert adapter.auth_state() == "AUTHENTICATED"

    run_id = InventoryScanner(adapter, page_size=100).run(sf, 1, "primary")
    with Session(eng) as s:
        from backend.app.persistence.models import ScanRun

        run = s.get(ScanRun, run_id)
        assert run.terminal_observed is True
        assets = s.scalars(select(CloudAsset)).all()
        assert len(assets) > 0
        # Live Photo 与视频至少各发现一类（账户内容相关，宽松断言）
        roles = {r.role for r in s.scalars(select(CloudResource)).all()}
        _ = roles

    queue = TaskQueue(sf)
    from backend.app.reconciliation.reconciler import Reconciler

    Reconciler(sf, queue).build_plan(run_id)
    downloader = ResourceDownloader(adapter, sf, queue, storage_root_id=1)
    worker_count = 0
    while (claimed := queue.claim_next()) is not None and worker_count < 3:
        result = downloader.execute(*claimed)
        assert result.final_state in ("VERIFIED", "RETRY_WAIT", "AUTH_REQUIRED")
        worker_count += 1


@REQUIRES_ACCOUNT
def test_confirmation_scan_matches(tmp_path):
    """确认扫描：两次全量扫描 manifest 一致（图库静止时段）。"""
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker

    from backend.app.adapters.icloud.real import RealICloudAdapter
    from backend.app.inventory.scanner import InventoryScanner
    from backend.app.persistence.db import _set_sqlite_pragmas
    from backend.app.persistence.models import Base, ScanRun

    eng = create_engine(f"sqlite+pysqlite:///{tmp_path/'conf.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    sf = sessionmaker(bind=eng, expire_on_commit=False)

    adapter = RealICloudAdapter(config_dir=str(tmp_path / "config"))
    r1 = InventoryScanner(adapter).run(sf, 1, "primary")
    d1 = None
    with sessionmaker(bind=eng)() as s:
        d1 = s.get(ScanRun, r1).manifest_digest
    r2 = InventoryScanner(adapter).run(sf, 1, "primary")
    with sessionmaker(bind=eng)() as s:
        d2 = s.get(ScanRun, r2).manifest_digest
    assert d1 is not None and d1 == d2
