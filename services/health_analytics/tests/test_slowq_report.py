# ruff: noqa: F401, F811  (fixtures imported from test_slowq_routes)
"""The slow-query report (spec 9.3): built over the same seeded windows as the route tests."""

import csv
import io
import sys
from datetime import timedelta
from pathlib import Path

import sqlalchemy as sa
from dbops_core.schema import report_files, reports
from health_analytics import slowq_report

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_routes import NOW
from test_slowq_routes import _s, _window, app, client, seeded


def _build(engine, **kw):
    args = {"identifier": None, "region": None, "kind": None, "env": None, "window": "24h", "now": NOW,
            "min_calls": 120, **kw}
    with engine.connect() as conn:
        return slowq_report.build_slow_report(conn, **args)


def test_report_requires_identifier_or_env(client, seeded):
    r = client.post("/reports/slow-queries", json={"window": "24h"})
    assert r.status_code == 400 and "bad_request" in r.text
    assert client.post("/reports/slow-queries", json={"identifier": "nope", "window": "24h"}).status_code == 404
    assert client.post("/reports/slow-queries", json={"env": "prod", "window": "1h"}).status_code == 400


def test_report_instance_md_has_header_and_statements(seeded):
    md = _build(seeded, identifier="orders-db")["md"]
    assert md.startswith("# Slow queries: orders-db (24h)\n")
    assert "As of 2026-12-08T11:58:00.000Z" in md
    assert "Window: 2026-12-07T12:00:00.000Z to 2026-12-08T12:00:00.000Z (24h)" in md
    assert slowq_report.NOTE in md
    assert "## orders-db (us-east-1, instance, postgres, env prod)" in md
    assert md.index("SELECT o-slow") < md.index("SELECT o-old") < md.index("SELECT o-fast")
    assert "SELECT o-rare" not in md  # 3 calls per hour: under the default min_calls
    assert "Ran on" not in md


def test_report_marks_shortened_text(seeded):
    md = _build(seeded, identifier="billing")["md"]
    assert "(text shortened by Performance Insights)" in md
    assert "(text shortened" not in _build(seeded, identifier="orders-db")["md"]


def test_report_cluster_merges_members(engine, seeded):
    with engine.begin() as conn:
        for ident, rid, sid in (("prod-users-1", "db-PU1", "a"), ("prod-users-2", "db-PU2", "b")):
            _window(conn, ident, rid, NOW - timedelta(minutes=10), [_s(sid, 600, 100.0, 0.1, text="SELECT shared ?")],
                    engine="aurora-postgresql", cluster="prod-users")
    files = _build(seeded, identifier="prod-users")
    assert files["md"].count("SELECT shared ?") == 1
    assert "Ran on: prod-users-1, prod-users-2" in files["md"]
    row = [r for r in csv.DictReader(io.StringIO(files["csv"])) if r["text"] == "SELECT shared ?"]
    assert len(row) == 1 and row[0]["ran_on"] == "prod-users-1; prod-users-2" and row[0]["cluster"] == "prod-users"


def test_report_env_merges_per_cluster(seeded):
    md = _build(seeded, env="prod")["md"]
    heads = [ln for ln in md.splitlines() if ln.startswith("## ")]
    assert heads[0].startswith("## orders-db") and any(h.startswith("## prod-users (") for h in heads)
    assert "prod-users-1 (" not in md and "billing" not in md.split("## No statement data")[0]
    assert "nopi-db (us-east-1): Performance Insights is off" in md


def test_report_csv_one_row_per_statement(seeded):
    rows = list(csv.DictReader(io.StringIO(_build(seeded, identifier="orders-db")["csv"])))
    assert [r["statement_id"] for r in rows] == ["o-slow", "o-old", "o-fast"]
    assert [r["rank"] for r in rows] == ["1", "2", "3"]
    assert rows[0]["database"] == "orders-db" and rows[0]["shortened"] == "false" and rows[0]["ran_on"] == ""
    assert float(rows[0]["avg_ms_per_call"]) == 2000.0


def test_report_fences_hostile_text(engine, seeded):
    hostile = "SELECT 1 /* ``` | ```` */\n# not a heading"
    with engine.begin() as conn:
        _window(conn, "billing", "db-BILL", NOW - timedelta(minutes=5), [_s("h", 5000, 9999.0, 0.1, text=hostile)],
                engine="mysql")
    md = _build(seeded, identifier="billing")["md"]
    lines = md.splitlines()
    open_i = next(i for i, ln in enumerate(lines) if ln.startswith("`````sql"))
    close_i = lines.index("`````", open_i)
    assert "\n".join(lines[open_i + 1:close_i]) == hostile


def test_report_stored_with_kind_and_creator(client, seeded, app):
    r = client.post("/reports/slow-queries", json={"identifier": "orders-db", "window": "24h"})
    assert r.status_code == 202
    for t in app.state.report_threads:
        t.join(timeout=10)
    with seeded.connect() as conn:
        row = conn.execute(sa.select(reports).where(reports.c.id == r.json()["report_id"])).one()
        files = dict(conn.execute(sa.select(report_files.c.format, report_files.c.content)).all())
    assert (row.kind, row.status, row.created_by, row.title) == ("slow_queries", "ready", "amit",
                                                                 "Slow queries: orders-db (24h)")
    assert "SELECT o-slow" in files["md"]

