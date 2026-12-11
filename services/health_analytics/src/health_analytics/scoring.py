"""Score, panel status and reason (spec 7.4). panel_status mirrors frontend fleet_status.db_status."""

from __future__ import annotations

from typing import Literal

from health_analytics.checks import CHECK_ORDER
from health_analytics.model import CheckResult

_SUB = {"ok": 100, "warning": 65, "critical": 25}
_SEVERITY = {"critical": 0, "warning": 1}


def score(checks: list[CheckResult]) -> int:
    return min((_SUB[c.level] for c in checks if c.level in _SUB), default=100)


def panel_status(score: int, days_to_full: int | None, open_alarms: int) -> Literal["OK", "WARNING", "CRITICAL"]:
    if score < 50 or (days_to_full is not None and days_to_full <= 14):
        return "CRITICAL"
    if score < 80 or (days_to_full is not None and days_to_full <= 30) or open_alarms > 0:
        return "WARNING"
    return "OK"


def reason(checks: list[CheckResult], status: str, days_to_full: int | None = None,
           open_alarms: int = 0) -> str | None:
    """None only when OK. Worst check's evidence first; else the cause in the frontend's order."""
    if status == "OK":
        return None
    bad = [c for c in checks if c.level in _SEVERITY]
    if bad:
        worst = min(bad, key=lambda c: (_SEVERITY[c.level],
                                        CHECK_ORDER.index(c.name) if c.name in CHECK_ORDER else 99))
        return worst.evidence or worst.name
    if days_to_full is not None and days_to_full <= 30:
        if days_to_full <= 0:
            return "Storage full"
        return f"Storage full in {days_to_full} day{'' if days_to_full == 1 else 's'}"
    if open_alarms > 0:
        return f"{open_alarms} alarm{'' if open_alarms == 1 else 's'} open"
    return f"Score {score(checks)}"


def rescore_row(row_payload: dict, checks: list[CheckResult], open_alarms: int) -> dict:
    days = (row_payload.get("storage") or {}).get("days_to_full")
    s = score(checks)
    status = panel_status(s, days, open_alarms)
    return {**row_payload, "health_score": s, "status": status, "reason": reason(checks, status, days, open_alarms),
            "open_alarms": open_alarms}
