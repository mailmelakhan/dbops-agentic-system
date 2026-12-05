"""Audit rows for chat activity, written straight to Postgres. An audit failure never breaks a run."""

import logging

from dbops_core.audit import write_audit
from dbops_core.db import now

log = logging.getLogger(__name__)


class AuditSink:
    def __init__(self, engine):
        self._engine = engine

    def __call__(self, row: dict) -> None:
        try:
            with self._engine.begin() as conn:
                write_audit(conn, ts=now(), user=row["user"], action=row["action"], result=row.get("result", "ok"),
                            tool=row.get("tool"), database=row.get("database"),
                            change_request_id=row.get("change_request_id"), detail=row.get("detail", ""))
        except Exception:
            log.warning("audit write failed", exc_info=True)
