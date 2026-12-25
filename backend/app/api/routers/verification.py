"""Admin-only verification history and exports."""

import csv
import io
from typing import Literal

from fastapi import Query, Request, Response
from sqlalchemy import select

from backend.app.api.common import ApiError
from backend.app.downloads.reports import summary
from backend.app.persistence.models import (
    SyncTask,
)
from backend.app.persistence.models import (
    VerificationFinding as Finding,
)
from backend.app.persistence.models import (
    VerificationRun as Run,
)


def csv_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def register_reports(router, ctx):
    factory = ctx.container.session_factory

    def get(s, run_id):
        row = s.get(Run, run_id)
        if not row:
            raise ApiError(404, "RUN_NOT_FOUND", "Verification run not found")
        return summary(row)

    def rows(s, run_id, kind=None, account_id=None, offset=0, limit=None):
        query = (
            select(Finding, SyncTask.state)
            .outerjoin(SyncTask, SyncTask.id == Finding.task_id)
            .where(Finding.run_id == run_id)
        )
        if kind:
            query = query.where(Finding.kind == kind)
        if account_id is not None:
            query = query.where(Finding.account_id == account_id)
        return [
            dict(
                id=f.id,
                account_id=f.account_id,
                kind=f.kind,
                path=f.relative_path,
                quarantine=f.quarantine,
                task_id=f.task_id,
                repair_state=state,
            )
            for f, state in s.execute(query.order_by(Finding.id).offset(offset).limit(limit))
        ]

    @router.get("/api/v1/verifications/history")
    def history(
        request: Request, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100)
    ):
        ctx.require_admin(request)
        with factory() as s:
            return [
                summary(r)
                for r in s.scalars(select(Run).order_by(Run.id.desc()).offset(offset).limit(limit))
            ]

    @router.get("/api/v1/verifications/{run_id}")
    def detail(request: Request, run_id: int):
        ctx.require_admin(request)
        with factory() as s:
            return get(s, run_id)

    @router.get("/api/v1/verifications/{run_id}/findings")
    def findings(
        request: Request,
        run_id: int,
        kind: str | None = None,
        account_id: int | None = None,
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
    ):
        ctx.require_admin(request)
        with factory() as s:
            get(s, run_id)
            return rows(s, run_id, kind, account_id, offset, limit)

    @router.get("/api/v1/verifications/{run_id}/export")
    def export(
        request: Request,
        run_id: int,
        format: Literal["json", "csv"] = "json",
        account_id: int | None = None,
        kind: Literal["missing", "corrupt", "offline", "changed", "read_error", "quarantine_failed"]
        | None = None,
    ):
        ctx.require_admin(request)
        with factory() as s:
            report = get(s, run_id)
            items = rows(s, run_id, kind, account_id)
            if account_id is not None or kind:
                report.update(
                    findings_account_id=account_id, findings_kind=kind, exported_findings=len(items)
                )
        headers = {
            "Content-Disposition": f'attachment; filename="verification-{run_id}.{format}"',
            "Cache-Control": "no-store",
        }
        if format == "json":
            from fastapi.responses import JSONResponse

            return JSONResponse({"report": report, "findings": items}, headers=headers)
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(report.keys())
        writer.writerow(report.values())
        writer.writerow([])
        writer.writerow(
            ["id", "account_id", "kind", "path", "quarantine", "task_id", "repair_state"]
        )
        for item in items:
            writer.writerow([csv_cell(v) for v in item.values()])
        return Response(out.getvalue().encode("utf-8-sig"), media_type="text/csv", headers=headers)
