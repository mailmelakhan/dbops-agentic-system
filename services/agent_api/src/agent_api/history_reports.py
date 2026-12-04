"""Change-history reports: built on a background thread from the audit table (generating -> ready | failed)."""

import csv
import io
import logging
import threading

import sqlalchemy as sa
from dbops_core import audit, reports
from dbops_core.db import now

log = logging.getLogger(__name__)
AUDIT_COLUMNS = ["ts", "user", "action", "tool", "database", "result", "change_request_id"]
FILTER_KEYS = ("user", "tool", "database", "from", "to")


def _csv(rows: list[dict]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(AUDIT_COLUMNS)
    for row in rows:
        writer.writerow(["" if row.get(c) is None else row.get(c) for c in AUDIT_COLUMNS])
    return out.getvalue()


def _md(rows: list[dict], intro: str) -> str:
    lines = ["# Change history", "", intro, "", "| " + " | ".join(AUDIT_COLUMNS) + " |",
             "|" + "---|" * len(AUDIT_COLUMNS)]
    for row in rows:
        cells = ["" if row.get(c) is None else str(row.get(c)).replace("|", "\\|") for c in AUDIT_COLUMNS]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def _query(conn: sa.Connection, filters: dict, **kwargs) -> dict:
    return audit.query_audit(conn, user=filters.get("user"), tool=filters.get("tool"),
                             database=filters.get("database"), from_=filters.get("from"), to=filters.get("to"),
                             **kwargs)


def build_files(engine: sa.Engine, filters: dict) -> dict[str, str]:
    rows: list[dict] = []
    cursor = None
    with engine.connect() as conn:
        while True:
            page = _query(conn, filters, limit=audit.MAX_LIMIT, cursor=cursor)
            rows += page["items"]
            cursor = page["next_cursor"]
            if cursor is None:
                break
    used = ", ".join(f"{k}={v}" for k, v in filters.items() if v) or "none"
    return {"csv": _csv(rows), "md": _md(rows, f"Filters: {used}")}


def _generate(engine: sa.Engine, report_id: str, filters: dict) -> None:
    try:
        files = build_files(engine, filters)
        with engine.begin() as conn:
            reports.finish_report(conn, report_id, files)
    except Exception as exc:  # a report must never stay `generating` forever
        log.exception("change-history report %s failed", report_id)
        try:
            with engine.begin() as conn:
                reports.fail_report(conn, report_id, f"Couldn't build the report ({type(exc).__name__})")
        except Exception:
            log.exception("could not record the failure of report %s", report_id)


def start_change_history(engine: sa.Engine, filters: dict, created_by: str) -> str:
    filters = {k: filters.get(k) for k in FILTER_KEYS}
    with engine.begin() as conn:
        _query(conn, filters, limit=1)  # a bad timestamp is a 422 now, not a failed report later
        report_id = reports.create_report(conn, kind="change_history", title="Change history",
                                          created_by=created_by, now=now())
    threading.Thread(target=_generate, args=(engine, report_id, filters), name=f"report-{report_id}",
                     daemon=True).start()
    return report_id
