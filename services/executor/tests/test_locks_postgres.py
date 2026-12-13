"""Concurrency of approvals and job claims on real Postgres (skipped unless DBOPS_TEST_PG_URL is set)."""

import os
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from dbops_core import audit, crs
from dbops_core.db import make_engine
from dbops_core.migrate import upgrade
from dbops_core.schema import jobs as jobs_t
from executor import checks, decisions, jobs

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent_api" / "tests"))
from cr_helpers import add_cr, db, resize_fields, snapshot_fields, tags_fields

PG_URL = os.environ.get("DBOPS_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="DBOPS_TEST_PG_URL not set")
KEY, VAL = "dbops:managed", "true"
T0 = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)


def _reset(engine):
    with engine.begin() as c:
        c.execute(sa.text("DROP SCHEMA public CASCADE"))
        c.execute(sa.text("CREATE SCHEMA public"))


@pytest.fixture
def engine():
    eng = make_engine(PG_URL)
    _reset(eng)
    upgrade(PG_URL)
    yield eng
    _reset(eng)
    eng.dispose()


def resize(ident, **over):
    fields = {"database": db(ident), "params": {"from_class": "db.t4g.micro", "to_class": "db.t4g.small"},
              "diff": [{"field": "instance_class", "before": "db.t4g.micro", "after": "db.t4g.small"}]}
    return resize_fields(**{**fields, **over})


def _approved(engine):
    with engine.connect() as conn:
        return [r for r in audit.query_audit(conn, limit=200)["items"] if r["action"] == "change.approved"]


def _job_count(engine):
    with engine.connect() as conn:
        return conn.execute(sa.select(sa.func.count()).select_from(jobs_t)).scalar_one()


def _race(aws_client, monkeypatch, attempts):
    """Run the approvals at once; every thread finishes its AWS checks before any of them takes a lock."""
    barrier = threading.Barrier(len(attempts))
    real = checks.check_drift

    def drift_then_wait(cr, view):
        real(cr, view)
        barrier.wait(timeout=20)

    monkeypatch.setattr(decisions, "check_drift", drift_then_wait)
    results = {}

    def run(cr_id, body):
        r = aws_client("lakhan").post(f"/change-requests/{cr_id}/approve", json=body)
        results[cr_id] = (r.status_code, r.json())

    threads = [threading.Thread(target=run, args=a) for a in attempts]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert len(results) == len(attempts)
    return results


def _one_winner(results):
    winners = [cr_id for cr_id, (code, _) in results.items() if code == 202]
    losers = [(code, body["error"]["code"], body["error"]["message"])
              for code, body in results.values() if code != 202]
    assert len(winners) == 1 and [(c, e) for c, e, _ in losers] == [(409, "database_busy")], results
    return winners[0], losers[0][2]


def test_concurrent_approvals_exactly_one_wins(aws_client, engine, fake, monkeypatch):
    fake.add_instance("pg-1", tags={KEY: VAL, "env": "dev"})
    for round_ in range(5):
        a = add_cr(engine, tags_fields())
        b = add_cr(engine, snapshot_fields())
        results = _race(aws_client, monkeypatch, [(a["id"], {"mode": "now"}), (b["id"], {"mode": "now"})])
        winner, message = _one_winner(results)
        assert message == f"pg-1 already has a change in progress ({winner})"
        loser = b["id"] if winner == a["id"] else a["id"]
        with engine.begin() as conn:
            assert crs.get_cr(conn, winner)["lock_key"] == "us-east-1/instance/pg-1"
            row = crs.get_cr(conn, loser)
            assert row["status"] == "pending" and row["lock_key"] is None and row["approval"] is None
            # finish the winner so the next round can lock again
            conn.execute(sa.update(crs.t).where(crs.t.c.id == winner).values(status="succeeded", lock_key=None))
        assert len(_approved(engine)) == round_ + 1 and _job_count(engine) == round_ + 1


def test_scheduled_resize_blocks_resize_of_other_member_not_tags(aws_client, engine, fake, monkeypatch):
    fake.add_cluster("aur", tags={KEY: VAL})
    fake.add_instance("aur-1", engine="aurora-postgresql", cluster="aur", tags={KEY: VAL, "env": "dev"})
    fake.add_instance("aur-2", engine="aurora-postgresql", cluster="aur", tags={KEY: VAL, "env": "dev"})
    # Sequential: a scheduled resize of aur-1 refuses a resize of aur-2 but lets tag changes run.
    scheduled = add_cr(engine, resize("aur-1"))
    other = add_cr(engine, resize("aur-2"))
    tags = add_cr(engine, tags_fields(database=db("aur-2")))
    approve = aws_client("lakhan")
    r = approve.post(f"/change-requests/{scheduled['id']}/approve", json={"mode": "next_window"})
    assert r.status_code == 202 and r.json() == {"status": "scheduled"}
    with engine.connect() as conn:
        assert crs.get_cr(conn, scheduled["id"])["lock_key"] == "sched/us-east-1/cluster/aur"
    r = approve.post(f"/change-requests/{other['id']}/approve", json={"mode": "now", "override_reason": "x"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "database_busy"
    assert scheduled["id"] in r.json()["error"]["message"]
    r = approve.post(f"/change-requests/{tags['id']}/approve", json={"mode": "now"})
    assert r.status_code == 202, r.text
    with engine.begin() as conn:  # clear both so the race below starts from free keys
        conn.execute(sa.update(crs.t).where(crs.t.c.id.in_([scheduled["id"], tags["id"]]))
                     .values(status="succeeded", lock_key=None))

    # Concurrent: a scheduled resize (sched/ key) and a resize now (base key) of two members use different
    # unique keys, so only the advisory lock plus resize_blocked keeps them apart.
    for _ in range(3):
        x = add_cr(engine, resize("aur-1"))
        y = add_cr(engine, resize("aur-2"))
        results = _race(aws_client, monkeypatch, [(x["id"], {"mode": "next_window"}),
                                                  (y["id"], {"mode": "now", "override_reason": "x"})])
        winner, message = _one_winner(results)
        assert winner in message
        with engine.begin() as conn:
            conn.execute(sa.update(crs.t).where(crs.t.c.id == winner).values(status="succeeded", lock_key=None))


def test_claim_skip_locked_two_workers_distinct_jobs(engine):
    cr = add_cr(engine, tags_fields())
    with engine.begin() as conn:
        first = jobs.enqueue(conn, cr["id"], "execute", now=T0)
        second = jobs.enqueue(conn, cr["id"], "execute", now=T0)
    # Another worker is mid-claim on the first job: claim must skip it, not wait for it.
    with engine.connect() as other:
        tx = other.begin()
        other.execute(sa.select(jobs_t.c.id).where(jobs_t.c.id == first).with_for_update())
        got = {}
        t = threading.Thread(target=lambda: got.setdefault("job", jobs.claim(engine, "w2", T0)))
        t.start()
        t.join(10)
        assert not t.is_alive(), "claim waited for a locked row instead of skipping it"
        assert got["job"]["id"] == second and got["job"]["lease_owner"] == "w2"
        tx.rollback()
    assert jobs.claim(engine, "w1", T0)["id"] == first

    # Two workers claiming at once get distinct jobs.
    with engine.begin() as conn:
        ids = {jobs.enqueue(conn, cr["id"], "execute", now=T0) for _ in range(2)}
    barrier, claimed = threading.Barrier(2), []

    def worker(n):
        barrier.wait()
        claimed.append(jobs.claim(engine, f"w{n}", T0))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(10)
    assert sorted(j["id"] for j in claimed) == sorted(ids)
    assert jobs.claim(engine, "w3", T0) is None
