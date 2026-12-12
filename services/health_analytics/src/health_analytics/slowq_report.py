"""The slow-query report (spec 9.3): md and csv for one instance, one cluster or an env, to forward to the app team
that owns a slow statement. Sections are per fleet database (a cluster's members are merged by text), worst first."""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timedelta

import sqlalchemy as sa
from dbops_core.db import iso
from dbops_core.errors import ApiProblem

from health_analytics import rows, slowq_routes
from health_analytics.slowq_store import merge_by_text

MAX_STATEMENTS = 25
REPORT_WINDOWS = ("24h", "7d")
SHORTENED = "(text shortened by Performance Insights)"
NOTE = "Averages over the window from Performance Insights; text has literal values replaced by ?."
COLUMNS = ["database", "region", "cluster", "engine", "env", "rank", "statement_id", "avg_ms_per_call", "calls",
           "calls_per_sec", "rows_per_call", "load_share", "shortened", "ran_on", "text"]


def title(identifier: str | None, env: str | None, window: str) -> str:
    return f"Slow queries: {identifier} ({window})" if identifier else f"Slow queries: env {env} ({window})"


def check_window(window: str) -> None:
    if window not in REPORT_WINDOWS:
        raise ApiProblem(400, "bad_request", f"window must be one of {', '.join(REPORT_WINDOWS)}, not {window!r}")


def fence(text: str) -> list[str]:
    """The text in a code fence one backtick longer than the longest run inside it (at least three)."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return [ticks + "sql", text, ticks]


def _cell(value) -> str:
    return "" if value is None else str(value)


def _md(value) -> str:
    return _cell(value).replace("|", "\\|").replace("\n", " ")


def _num(value: float | None, fmt: str) -> str:
    return "n/a" if value is None else format(value, fmt)


def _top(items: list[dict], key: str) -> str:
    return ", ".join(f"{_md(i[key])} {i['share']:.0%}" for i in items[:3])


def _sections(conn: sa.Connection, found, min_calls: int, hours: float) -> list[dict]:
    """Group per fleet database: a cluster's members together (merged by text), a standalone instance alone."""
    groups: dict[tuple[str, str, bool], dict] = {}
    for inst, rid, s in found:
        cluster = inst.cluster is not None
        g = groups.setdefault((inst.region, inst.cluster or inst.identifier, cluster), {
            "database": inst.cluster or inst.identifier, "region": inst.region, "cluster": inst.cluster,
            "engine": inst.engine, "env": inst.env, "stats": {}, "names": {}})
        g["stats"].setdefault(rid, []).append(s)
        g["names"][rid] = inst.identifier
    out = []
    for g in groups.values():
        merged = [(s, ran) for s, ran in merge_by_text(g["stats"], g["names"])
                  if slowq_routes.meets_min_calls(s, min_calls, hours)]
        merged.sort(key=lambda m: (m[0].avg_ms_per_call is None, -(m[0].avg_ms_per_call or 0.0), m[0].statement_id))
        if merged:
            out.append({**{k: g[k] for k in ("database", "region", "cluster", "engine", "env")},
                        "statements": merged[:MAX_STATEMENTS]})
    out.sort(key=lambda g: (-(g["statements"][0][0].avg_ms_per_call or 0.0), g["region"], g["database"]))
    return out


def build_slow_report(conn: sa.Connection, *, identifier: str | None, region: str | None, kind: str | None,
                      env: str | None, window: str, now: datetime, min_calls: int = 0) -> dict[str, str]:
    """`min_calls` leaves out statements with fewer calls in the window (merged call rate x the window, by
    `slowq_routes.meets_min_calls`); the route passes
    `default_min_calls(window)` so rare statements do not fill the report."""
    check_window(window)
    end = slowq_routes._utc(now)
    start = end - timedelta(hours=slowq_routes.window_hours(window))
    filters: dict = {}
    if identifier:
        filters["row"] = rows.resolve(conn, identifier, region=region, kind=kind)
    if env:
        filters["env"] = env
    found, unavailable = slowq_routes.select_stats(conn, start=start, end=end, filters=filters)
    sections = _sections(conn, found, min_calls, slowq_routes.window_hours(window))

    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    poll = rows.latest_ok_poll(conn)
    as_of = f"As of {iso(poll.ended_at or poll.started_at)}" if poll else "No data: no successful poll yet"
    md = [f"# {title(identifier, env, window)}", "", as_of,
          f"Window: {iso(start)} to {iso(end)} ({window})", "", NOTE]
    for sec in sections:
        kind_word = "cluster" if sec["cluster"] else "instance"
        where = f"{_md(sec['region'])}, {kind_word}, {_md(sec['engine'])}, env {_md(sec['env'])}"
        md += ["", f"## {_md(sec['database'])} ({where})"]
        for rank, (s, ran) in enumerate(sec["statements"], 1):
            share = None if s.load_share is None else s.load_share * 100
            md += ["", f"### {rank}. {_num(s.avg_ms_per_call, '.1f')} ms per call", ""]
            md.append(f"- Calls per second: {_num(s.calls_per_sec, '.2f')}; rows per call: "
                      f"{_num(s.rows_per_call, '.1f')}; share of DB load: {_num(share, '.1f')}%")
            if s.users:
                md.append(f"- Users: {_top(s.users, 'user')}")
            if s.waits:
                md.append(f"- Waits: {_top(s.waits, 'wait_event')}")
            if sec["cluster"]:
                md.append(f"- Ran on: {', '.join(_md(n) for n in ran)}")
            md += [""] + fence(s.text)
            if s.shortened:
                md += ["", SHORTENED]
            writer.writerow({
                "database": sec["database"], "region": sec["region"], "cluster": _cell(sec["cluster"]),
                "engine": sec["engine"], "env": sec["env"], "rank": rank, "statement_id": s.statement_id,
                "avg_ms_per_call": _cell(s.avg_ms_per_call), "calls": _cell(s.calls),
                "calls_per_sec": _cell(s.calls_per_sec), "rows_per_call": _cell(s.rows_per_call),
                "load_share": _cell(s.load_share), "shortened": str(s.shortened).lower(),
                "ran_on": "; ".join(ran) if sec["cluster"] else "", "text": s.text})
    if not sections:
        md += ["", "No slow statements in the window."]
    if unavailable:
        md += ["", "## No statement data", ""]
        md += [f"- {_md(u['identifier'])} ({_md(u['region'])}): {_md(u['reason'])}" for u in unavailable]
    return {"md": "\n".join(md) + "\n", "csv": out.getvalue()}
