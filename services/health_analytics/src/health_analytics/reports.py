"""The fleet-health report, built from `health_current` (spec 9.4). Stored through `dbops_core.reports`."""

from __future__ import annotations

import csv
import io

import sqlalchemy as sa
from dbops_core.db import iso

from health_analytics import rows

_STATUS_RANK = {"CRITICAL": 0, "WARNING": 1, "OK": 2}
_SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}
COLUMNS = ["region", "kind", "identifier", "engine", "env", "status", "health_score", "reason", "free_gb",
           "trend_gb_per_day", "days_to_full", "days_to_90_pct", "used_pct", "open_alarms", "data_incomplete",
           "recommendations"]


def title(env: str | None) -> str:
    return f"Fleet health ({env})" if env else "Fleet health (all envs)"


def sort_recommendations(recs: list[dict]) -> list[dict]:
    """Most severe first; ties keep their stored order."""
    return sorted(recs, key=lambda r: _SEVERITY_RANK.get(r.get("severity"), 99))


def _cell(value) -> str:
    return "" if value is None else str(value)


def _md(value) -> str:
    return _cell(value).replace("|", "\\|").replace("\n", " ")


def build_fleet_report(conn: sa.Connection, env: str | None) -> dict[str, str]:
    """md and csv: one row per fleet database, worst first, with each one's recommendations."""
    entries = [(p, sort_recommendations(recs)) for p, recs in rows.fleet_details(conn)
               if env is None or p.get("env") == env]
    entries.sort(key=lambda e: (_STATUS_RANK.get(e[0].get("status"), 99), e[0].get("health_score", 0),
                                e[0].get("identifier", ""), e[0].get("region", "")))
    table = []
    for p, recs in entries:
        storage = p.get("storage") or {}
        table.append({
            **{k: p.get(k) for k in ("region", "kind", "identifier", "engine", "env", "status", "health_score",
                                     "reason", "open_alarms", "data_incomplete")},
            **{k: storage.get(k) for k in ("free_gb", "trend_gb_per_day", "days_to_full", "days_to_90_pct",
                                           "used_pct")},
            "recommendations": "; ".join(f"{r['severity']}: {r['title']}" for r in recs),
        })

    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows({k: _cell(v) for k, v in row.items()} for row in table)

    poll = rows.latest_ok_poll(conn)
    as_of = f"As of {iso(poll.ended_at or poll.started_at)}" if poll else "No data: no successful poll yet"
    shown = ["identifier", "region", "status", "health_score", "reason", "free_gb", "days_to_full", "used_pct",
             "open_alarms"]
    md = [f"# {title(env)}", "", as_of, "", "| " + " | ".join(shown) + " |", "|" + "---|" * len(shown)]
    md += ["| " + " | ".join(_md(row[k]) for k in shown) + " |" for row in table]
    md += ["", "# Recommendations"]
    if not any(recs for _, recs in entries):
        md += ["", "None."]
    for p, recs in entries:
        if not recs:
            continue
        md += ["", f"## {p.get('identifier')} ({p.get('region')})", ""]
        for r in recs:
            md.append(f"- **{r['severity']}** {r['title']}: {r.get('suggested_action', '')}")
            md += [f"  - {e}" for e in r.get("evidence", [])]
    return {"md": "\n".join(md) + "\n", "csv": out.getvalue()}
