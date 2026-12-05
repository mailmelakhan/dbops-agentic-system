import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import sqlalchemy as sa
from dbops_core.schema import jobs as jobs_t
from executor import jobs

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent_api" / "tests"))
from cr_helpers import add_cr, tags_fields

T0 = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)


def _row(engine, job_id):
    with engine.connect() as conn:
        return dict(conn.execute(sa.select(jobs_t).where(jobs_t.c.id == job_id)).one()._mapping)


def test_enqueue_then_claim_sets_lease_and_returns_row(engine):
    cr = add_cr(engine, tags_fields())
    with engine.begin() as conn:
        job_id = jobs.enqueue(conn, cr["id"], "execute", now=T0)
    job = jobs.claim(engine, "w1", T0)
    assert job["id"] == job_id and job["cr_id"] == cr["id"] and job["kind"] == "execute"
    assert job["step"] == 0 and job["step_state"] == {} and job["status"] == "active"
    assert job["lease_owner"] == "w1"
    assert jobs.claim(engine, "w2", T0 + timedelta(seconds=60)) is None  # leased
    again = jobs.claim(engine, "w2", T0 + timedelta(seconds=121))  # lease expired
    assert again["id"] == job_id and again["lease_owner"] == "w2"


def test_claim_respects_next_run_at_and_status(engine):
    cr = add_cr(engine, tags_fields())
    with engine.begin() as conn:
        later = jobs.enqueue(conn, cr["id"], "execute", now=T0, delay_s=30)
        done = jobs.enqueue(conn, cr["id"], "execute", now=T0)
        conn.execute(sa.update(jobs_t).where(jobs_t.c.id == done).values(status="done"))
    assert jobs.claim(engine, "w1", T0) is None
    assert jobs.claim(engine, "w1", T0 + timedelta(seconds=30))["id"] == later


def test_save_release_renew(engine):
    cr = add_cr(engine, tags_fields())
    with engine.begin() as conn:
        job_id = jobs.enqueue(conn, cr["id"], "execute", now=T0)
    jobs.claim(engine, "w1", T0)
    with engine.begin() as conn:
        assert jobs.renew(conn, job_id, "w1", T0 + timedelta(seconds=100))
        assert not jobs.renew(conn, job_id, "w2", T0 + timedelta(seconds=100))
    assert jobs.claim(engine, "w2", T0 + timedelta(seconds=121)) is None  # renewed until +220s
    with engine.begin() as conn:
        assert jobs.save(conn, job_id, owner="w1", step=1, step_state={"begun": True},
                         next_run_at=T0 + timedelta(seconds=5))
        assert jobs.release(conn, job_id, owner="w1")
    row = _row(engine, job_id)
    assert (row["step"], row["step_state"], row["lease_owner"], row["lease_until"]) == (1, {"begun": True}, None, None)
    assert jobs.claim(engine, "w2", T0 + timedelta(seconds=5))["step"] == 1


def test_save_and_release_refused_for_another_owner(engine):
    cr = add_cr(engine, tags_fields())
    with engine.begin() as conn:
        job_id = jobs.enqueue(conn, cr["id"], "execute", now=T0)
    jobs.claim(engine, "w1", T0)
    assert jobs.claim(engine, "w2", T0 + timedelta(seconds=121))["lease_owner"] == "w2"  # w1's lease expired
    with engine.begin() as conn:
        assert not jobs.save(conn, job_id, owner="w1", step=3, status="done")
        assert not jobs.release(conn, job_id, owner="w1")
    row = _row(engine, job_id)
    assert (row["step"], row["status"], row["lease_owner"]) == (0, "active", "w2")


def test_claim_threads_on_sqlite_get_distinct_jobs(engine):
    cr = add_cr(engine, tags_fields())
    with engine.begin() as conn:
        ids = {jobs.enqueue(conn, cr["id"], "execute", now=T0) for _ in range(4)}
    got, barrier = [], threading.Barrier(4)

    def worker(n):
        barrier.wait()
        got.append(jobs.claim(engine, f"w{n}", T0)["id"])

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(got) == sorted(ids)
