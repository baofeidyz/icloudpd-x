"""全局状态 / 扫描 / 资源与任务 / 同步控制 / 周期校验。"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from backend.app.api.common import (
    ApiContext,
    ApiError,
)
from backend.app.api.routers.dashboard import activity, register_history


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    container = ctx.container
    completion_cache = ctx.completion_cache
    require_admin = ctx.require_admin

    router = APIRouter()
    register_history(router, ctx)

    @router.get("/api/v1/status")
    def global_status(request: Request) -> dict:
        require_admin(request)
        completion, account_progress = completion_cache.get()
        # 活跃同步任务计数（非终态）：让 UI 诚实区分"运行中"与"空闲/待命"
        from sqlalchemy import func, select

        from backend.app.domain.state_machines import ACTIVE_TASK_STATES
        from backend.app.persistence.models import CloudResource, SyncTask

        with container.session_factory() as session:
            overview = activity(session, container, ctx.scheduler)
            active_tasks = int(
                session.execute(
                    select(func.count())
                    .select_from(SyncTask)
                    .where(SyncTask.state.in_([s.value for s in ACTIVE_TASK_STATES]))
                ).scalar()
                or 0
            )
            # 队列画像：待下载 / 退避重试中（WebUI 同步卡片展示，让"在排队"可见）
            queue_counts = dict(
                session.execute(
                    select(SyncTask.state, func.count())
                    .where(SyncTask.state.in_(["PENDING", "RETRY_WAIT"]))
                    .group_by(SyncTask.state)
                ).all()
            )
            failed_tasks = int(
                session.execute(
                    select(func.count())
                    .select_from(SyncTask)
                    .where(SyncTask.state == "FAILED")
                ).scalar()
                or 0
            )
            # 最近失败（FAILED/RETRY_WAIT 各取最新几条）：文件名 + 失败原因，WebUI 通知面板数据源
            recent_failures = []
            failure_rows = session.execute(
                select(SyncTask, CloudResource.original_filename)
                .join(CloudResource, CloudResource.id == SyncTask.resource_id)
                .where(SyncTask.state.in_(["FAILED", "RETRY_WAIT"]))
                .order_by(SyncTask.updated_at.desc())
                .limit(6)
            ).all()
            for task, fname in failure_rows:
                recent_failures.append(
                    {
                        "task_id": task.id,
                        "file_name": fname or "unknown",
                        "state": task.state,
                        "error_code": task.last_error_code,
                        "error_message": (task.last_error_message or "")[:120],
                    }
                )
        return {
            "completion": completion,
            **overview,
            "adapter": container.adapter_kind,
            "sync_paused": container.sync_control.is_paused(),
            # 同步是否至少成功启动过一次（前端区分「暂停中→恢复同步」与「从未启动→开始同步」）
            "sync_ever_started": container.sync_control.ever_started,
            # 本地索引文件的默认后台哈希核验：是否在跑 + 剩余待核验数
            "verify_running": container.verification_running(),
            "verify_pending": container.pending_verification_count(),
            "library_checkpoints": container.checkpoint_status(),
            "pending_archive": container.edit_preview(archive_only=True)["archive"],
            "scan_in_progress": container.scan_in_progress(),
            "active_tasks": active_tasks,
            "queue": {
                "pending": int(queue_counts.get("PENDING", 0)),
                "retry_wait": int(queue_counts.get("RETRY_WAIT", 0)),
            },
            "failed_tasks": failed_tasks,
            "recent_failures": recent_failures,
            # 实时下载画像（文件名 + 字节进度），WebUI 进度面板数据源
            "active_downloads": container.active_downloads(),
            "recent_downloads": container.recent_downloads(),
            # 批次节流画像（本批 X/Y · 批间休息），WebUI 展示
            "download_pacing": container.download_pacing(),
            # 备份目录实际占用快照（上次扫描本地索引时：总量 / 属于当前图库的部分）
            "disk_usage": container.disk_usage_snapshot(),
            # 范围内库的最新扫描（而非写死主库指针）：范围外的旧失败不打扰仪表盘
            "last_scan_run_id": container.last_scoped_scan_run_id(),
            "confirmation_run_id": container.confirmation_run_id,
            # 多账号：逐账号完成判定（聚合结论见 completion）
            "accounts": account_progress,
            # 扫描实时进度（含最近终态摘要；供仪表盘/扫描页进度面板）
            "scan_progress": container.scan_progress_snapshot(),
        }

    @router.post("/api/v1/scans", status_code=202)
    def create_scan(request: Request, body: dict | None = None) -> dict:
        require_admin(request)
        confirmation = bool(body.get("confirmation", False)) if body else False
        account_id = body.get("account_id") if body else None
        from backend.app.service.scanning import BaselineRequired

        mode = (body or {}).get("mode", "full")
        if mode not in ("full", "auto", "incremental"):
            raise ApiError(400, "INVALID_MODE", "Invalid scan mode")
        try:
            results = container.start_scan(
                confirmation=confirmation, account_id=account_id, mode=mode
            )
        except BaselineRequired:
            raise ApiError(
                409, "BASELINE_REQUIRED", "Incremental scan unavailable. Retry or run a full scan."
            ) from None
        if results is None:
            raise ApiError(409, "SCAN_IN_PROGRESS", "another scan is running")
        # 兼容形态：单账号（或指定账号）返回 scan_run_id；多账号另附 scan_runs 映射
        run_id = next(iter(results.values())) if results else None
        return {
            "scan_run_id": run_id,
            "scan_runs": {str(aid): rid for aid, rid in results.items()},
            "confirmation": confirmation,
        }

    @router.get("/api/v1/scans/logs")
    def scan_log_entries(
        request: Request,
        after_seq: int = Query(0, ge=0),
        limit: int = Query(200, ge=1, le=500),
    ) -> dict:
        """扫描实时日志（环形缓冲，增量拉取）。必须注册在 /scans/{scan_id} 之前。"""
        require_admin(request)
        return container.scan_logs(after_seq=after_seq, limit=limit)

    @router.get("/api/v1/scans/{scan_id}")
    def get_scan(request: Request, scan_id: int) -> dict:
        require_admin(request)
        from backend.app.persistence.models import ScanRun

        with container.session_factory() as session:
            run = session.get(ScanRun, scan_id)
            if run is None:
                raise ApiError(404, "NOT_FOUND", "scan not found")
            return {
                "id": run.id,
                "state": run.state,
                "coverage_state": run.coverage_state,
                "page_count": run.page_count,
                "observed_unique_count": run.observed_unique_count,
                "duplicate_count": run.duplicate_count,
                "terminal_observed": run.terminal_observed,
                "expected_asset_count": run.expected_asset_count,
                "manifest_digest": run.manifest_digest,
                "error_code": run.error_code,
                "error_detail": run.error_detail,
                "started_at": run.started_at.isoformat() if run.started_at else None,
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            }

    @router.get("/api/v1/resources")
    def list_resources(
        request: Request,
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        verify_state: str | None = None,
        account_id: int | None = None,
    ) -> dict:
        require_admin(request)
        from backend.app.persistence.models import CloudResource, Library, LocalFile

        with container.session_factory() as session:
            from sqlalchemy import func, select

            # 多账号过滤：经 library 归属账号（many-to-one 链，无行膨胀）
            base = (
                select(LocalFile)
                .join(CloudResource, CloudResource.id == LocalFile.resource_id)
                .join(Library, Library.id == CloudResource.library_id)
            )
            if verify_state:
                base = base.where(LocalFile.verify_level == verify_state)
            if account_id is not None:
                base = base.where(Library.account_id == account_id)
            total = session.scalar(
                select(func.count()).select_from(base.subquery())
            )
            rows = session.scalars(base.order_by(LocalFile.id).offset(offset).limit(limit)).all()
            return {
                "total": total,
                "items": [
                    {
                        "id": lf.id,
                        "resource_id": lf.resource_id,
                        "relative_path": lf.relative_path,
                        "size_bytes": lf.size_bytes,
                        "verify_level": lf.verify_level,
                        "state": lf.state,
                    }
                    for lf in rows
                ],
            }

    @router.get("/api/v1/tasks")
    def list_tasks(
        request: Request,
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        state: str | None = None,
        account_id: int | None = None,
    ) -> dict:
        require_admin(request)
        from backend.app.persistence.models import CloudResource, Library, SyncTask

        with container.session_factory() as session:
            from sqlalchemy import func, select

            # 多账号过滤：经 resource → library 归属账号（many-to-one 链，无行膨胀）
            query = (
                select(SyncTask)
                .join(CloudResource, CloudResource.id == SyncTask.resource_id)
                .join(Library, Library.id == CloudResource.library_id)
            )
            if state:
                query = query.where(SyncTask.state == state)
            if account_id is not None:
                query = query.where(Library.account_id == account_id)
            total = session.scalar(select(func.count()).select_from(query.subquery()))
            rows = session.scalars(query.order_by(SyncTask.id).offset(offset).limit(limit)).all()
            return {
                "total": total,
                "items": [
                    {
                        "id": t.id,
                        "resource_id": t.resource_id,
                        "state": t.state,
                        "attempt_count": t.attempt_count,
                        "next_attempt_at": t.next_attempt_at.isoformat() if t.next_attempt_at else None,
                        "last_error_code": t.last_error_code,
                        "last_error_message": t.last_error_message,
                        "bytes_downloaded": t.bytes_downloaded,
                    }
                    for t in rows
                ],
            }

    @router.post("/api/v1/tasks/{task_id}/retry", status_code=202)
    def retry_task(request: Request, task_id: int) -> dict:
        require_admin(request)
        if not container.queue.manual_retry(task_id):
            raise ApiError(409, "NOT_RETRYABLE", "task not in retryable state")
        return {"status": "requeued", "task_id": task_id}

    @router.post("/api/v1/tasks/retry-failed", status_code=202)
    def retry_failed(request: Request) -> dict:
        require_admin(request)
        count = container.queue.retry_all_failed()
        return {"status": "requeued", "count": count}

    @router.get("/api/v1/sync/preview")
    def preview_sync(request: Request, account_id: int | None = None):
        require_admin(request)
        return container.edit_preview(account_id, estimate=True)

    @router.post("/api/v1/sync/start", status_code=202)
    def sync_start(request: Request, body: dict) -> dict:
        """手动备份（路径沿用 sync）：以各库最近一次成功扫描为输入生成差异计划并入队。

        与扫描彻底解耦：扫描绝不自动触发下载。account_id 缺省 → 全部账号。
        全部库都没有可同步的成功扫描时返回 409（引导先扫描）。
        """
        require_admin(request)
        from backend.app.service.syncing import ESTIMATE_FIELDS

        # Free space and history size move by themselves; only the plan itself must match.
        shown = {k: v for k, v in (body.get("preview") or {}).items() if k not in ESTIMATE_FIELDS}
        if "preview" in body and shown != container.edit_preview(body.get("account_id")):
            raise ApiError(409, "STALE_PLAN", "Backup plan changed. Refresh the preview.")
        # 显式开始同步 = 明确的下载意图：自动解除暂停（备份设置保存后自动暂停，
        # 若不在这里恢复，用户点「开始备份」会因队列暂停而毫无反应）
        container.sync_control.set_paused(False)
        results, planned_counts = container.start_sync(account_id=(body or {}).get("account_id"))
        planned = {k: v for k, v in results.items() if v >= 0}
        skipped = {k: v for k, v in results.items() if v < 0}
        if not planned:
            raise ApiError(409, "NO_SUCCESSFUL_SCAN", "no successful scan to sync; run a scan first")
        # 计划生成成功 = 同步真正启动过一次：持久化 ever_started（409 路径不置位）
        container.mark_sync_started()
        # planned_tasks：每库计划涉及的文件数（含已在队列中的）。全为 0 = 清单已全部在本机，
        # WebUI 据此提示「没有需要备份的新文件」而不是谎报计划已生成。
        return {
            "planned": planned,
            "skipped": skipped,
            "planned_tasks": {k: planned_counts.get(k, 0) for k in planned},
        }

    @router.post("/api/v1/sync/pause")
    def sync_pause(request: Request) -> dict:
        require_admin(request)
        container.sync_control.set_paused(True)
        return {"paused": True}

    @router.post("/api/v1/sync/resume")
    def sync_resume(request: Request) -> dict:
        require_admin(request)
        container.sync_control.set_paused(False)
        return {"paused": False}

    # ---------- 校验 ----------

    @router.get("/api/v1/verifications")
    def get_verification_status(request: Request) -> dict:
        """校验执行状态 + 最近一次结果（跨页面/切 tab 后数据源）。"""
        require_admin(request)
        return container.scrub_status()

    @router.post("/api/v1/verifications", status_code=202)
    def create_verification(request: Request, body: dict | None = None) -> dict:
        """触发完整性校验：后台执行（结果经 GET 轮询读取，不阻塞请求）。"""
        require_admin(request)
        body = body or {}
        mode = body.get("mode", "full")
        account_id = body.get("account_id")
        if mode not in ("full", "fast") or (
            account_id is not None
            and (type(account_id) is not int or account_id not in container.account_runtimes)
        ):
            raise ApiError(400, "INVALID_VERIFICATION", "Invalid mode or account")
        return container.trigger_scrub_background(mode, account_id)

    from backend.app.api.routers.verification import register_reports

    register_reports(router, ctx)
    app.include_router(router)
