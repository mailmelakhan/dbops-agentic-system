"""Report rows and their rendered files. Callers own the transaction."""

import uuid
from datetime import datetime

import sqlalchemy as sa

from dbops_core.db import iso
from dbops_core.errors import ApiProblem
from dbops_core.schema import report_files, reports


def _public(row) -> dict:
    return {"id": row.id, "kind": row.kind, "title": row.title, "status": row.status, "error": row.error,
            "created_at": iso(row.created_at), "created_by": row.created_by, "formats": list(row.formats)}


def create_report(conn: sa.Connection, *, kind: str, title: str, created_by: str, now: datetime) -> str:
    report_id = f"rep-{uuid.uuid4().hex[:8]}"
    conn.execute(sa.insert(reports).values(id=report_id, kind=kind, title=title, status="generating", error=None,
                                           created_at=now, created_by=created_by, formats=[]))
    return report_id


def finish_report(conn: sa.Connection, report_id: str, files: dict[str, str]) -> None:
    conn.execute(sa.delete(report_files).where(report_files.c.report_id == report_id))
    for fmt, content in files.items():
        conn.execute(sa.insert(report_files).values(report_id=report_id, format=fmt, content=content))
    conn.execute(sa.update(reports).where(reports.c.id == report_id).values(status="ready", formats=sorted(files)))


def fail_report(conn: sa.Connection, report_id: str, error: str) -> None:
    conn.execute(sa.update(reports).where(reports.c.id == report_id).values(status="failed", error=error))


def fail_generating(conn: sa.Connection, kind: str, error: str) -> int:
    """Mark every `generating` report of `kind` failed: on startup, the thread that was building it is gone."""
    return conn.execute(sa.update(reports).where(reports.c.kind == kind, reports.c.status == "generating")
                        .values(status="failed", error=error)).rowcount


def get_report(conn: sa.Connection, report_id: str) -> dict | None:
    row = conn.execute(sa.select(reports).where(reports.c.id == report_id)).first()
    return _public(row) if row else None


def list_reports(conn: sa.Connection) -> list[dict]:
    rows = conn.execute(sa.select(reports).order_by(reports.c.created_at.desc(), reports.c.id.desc()))
    return [_public(r) for r in rows]


def report_file(conn: sa.Connection, report_id: str, fmt: str) -> str:
    report = get_report(conn, report_id)
    if report is None:
        raise ApiProblem(404, "not_found", f"No report {report_id}")
    if report["status"] != "ready":
        raise ApiProblem(409, "not_ready", f"Report {report_id} is {report['status']}")
    content = conn.execute(sa.select(report_files.c.content).where(
        report_files.c.report_id == report_id, report_files.c.format == fmt)).scalar()
    if content is None:
        raise ApiProblem(404, "not_found", f"Report {report_id} has no {fmt} format")
    return content
