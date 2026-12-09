import csv
import io
import sys
from datetime import timedelta
from pathlib import Path

from health_analytics.reports import build_fleet_report
from health_analytics.rows import RowKey

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_routes import NOW, _storage, payload, poll, put, rec


def _seed(engine):
    with engine.begin() as conn:
        put(conn, RowKey("us-east-1", "instance", "orders-db"),
            payload("orders-db", score=25, status="CRITICAL", reason="CPU 91% | p95 (CloudWatch)", open_alarms=2,
                    storage=_storage(20.0, 2.0, 10, 5, 92.5)),
            recs=[rec("Investigate high CPU", "warning"), rec("Enable automated backups", "critical")])
        put(conn, RowKey("us-east-1", "cluster", "users"),
            payload("users", kind="cluster", env="dev", storage=_storage()))
        put(conn, RowKey("us-east-1", "instance", "gone"), payload("gone"), missing=2)
        poll(conn, ended=NOW - timedelta(minutes=3))


def test_report_has_one_row_per_fleet_database(engine):
    _seed(engine)
    with engine.connect() as conn:
        files = build_fleet_report(conn, None)
    assert sorted(files) == ["csv", "md"]
    table = list(csv.DictReader(io.StringIO(files["csv"])))
    assert [d["identifier"] for d in table] == ["orders-db", "users"]
    first = table[0]
    assert (first["status"], first["health_score"], first["open_alarms"], first["free_gb"], first["days_to_full"],
            first["used_pct"]) == ("CRITICAL", "25", "2", "20.0", "10", "92.5")
    assert first["recommendations"] == "critical: Enable automated backups; warning: Investigate high CPU"
    assert table[1]["free_gb"] == "" and table[1]["recommendations"] == ""

    md = files["md"]
    assert md.startswith("# Fleet health (all envs)\n")
    assert "As of 2026-12-08T11:57:00.000Z" in md
    assert "CPU 91% \\| p95 (CloudWatch)" in md  # a pipe in the reason doesn't break the table
    assert "## orders-db (us-east-1)" in md
    assert "- **critical** Enable automated backups" in md
    assert "gone" not in md


def test_report_env_filter_and_no_poll(engine):
    with engine.begin() as conn:
        put(conn, RowKey("us-east-1", "instance", "a"), payload("a", env="dev"))
        put(conn, RowKey("us-east-1", "instance", "b"), payload("b", env="prod"))
    with engine.connect() as conn:
        files = build_fleet_report(conn, "dev")
    assert [d["identifier"] for d in csv.DictReader(io.StringIO(files["csv"]))] == ["a"]
    assert files["md"].startswith("# Fleet health (dev)\n")
    assert "no successful poll yet" in files["md"]
