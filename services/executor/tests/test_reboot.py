"""reboot_instance (reboot-instance design): rebooting -> available, never twice, driven through tick on FakeRds."""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from dbops_core import audit, crs
from dbops_core.schema import jobs as jobs_t
from executor import jobs
from executor.aws import RdsView
from executor.engine import tick
from executor.steps import reboot  # noqa: F401  (registers the plan)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent_api" / "tests"))
from cr_helpers import add_cr, db, reboot_fields

T0 = datetime(2026, 11, 20, 10, 5, 30, tzinfo=UTC)
KEY, VAL = "dbops:managed", "true"


def iso(ts):
    return ts.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def run(engine, fake, settings):
    view = RdsView(lambda region: fake)
    clock = {"now": T0}
    fake.event_time = lambda: clock["now"] + timedelta(seconds=30)  # RDS logs the restart after the call

    def go(advance=0):
        clock["now"] += timedelta(seconds=advance)
        job = jobs.claim(engine, "w1", clock["now"])
        if job is not None:
            tick(engine, job, view=view, factory=lambda region: fake, settings=settings, now=clock["now"])
        return job

    go.clock = clock
    return go


def pg1(fake, **kw):
    inst = fake.add_instance("pg-1", tags={KEY: VAL}, window="fri:10:00-fri:12:00")
    inst.update(kw)
    return inst


def start(engine, force_failover=False) -> str:
    cr = add_cr(engine, reboot_fields(force_failover, database=db("pg-1")))
    with engine.begin() as conn:
        row = crs.get_cr(conn, cr["id"])
        progress = [{"step": s, "state": "pending", "at": None} for s in crs.STEPS["reboot_instance"]]
        progress[0].update(state="active", at=iso(T0))
        approval = {"decision": "approved", "decided_by": "lakhan", "decided_at": iso(T0), "mode": "now",
                    "override_reason": None, "reason": None}
        crs.update_cr(conn, cr["id"], {"status": "executing", "progress": progress, "approval": approval,
                                       "lock_key": "us-east-1/instance/pg-1"}, expect_version=row["version"])
        jobs.enqueue(conn, cr["id"], "execute", now=T0)
    return cr["id"]


def drive(run, fake, n=10, advance=60, aws=True):
    for _ in range(n):
        run(advance)
        if aws:
            fake.advance()


def cr_row(engine, cr_id):
    with engine.connect() as conn:
        return crs.get_cr(conn, cr_id)


def reboots(fake):
    return [kw for name, kw in fake.calls if name == "reboot_db_instance"]


def test_reboot_restarts_once_and_succeeds(engine, fake, run):
    pg1(fake)
    cr_id = start(engine)
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert {p["step"]: p["state"] for p in row["progress"]} == {"rebooting": "done", "available": "done"}
    assert reboots(fake) == [{"DBInstanceIdentifier": "pg-1"}]
    assert row["result"]["message"] == "pg-1 restarted and is available"
    with engine.connect() as conn:
        rows = audit.query_audit(conn, limit=100)["items"]
    assert [r["tool"] for r in rows if r["change_request_id"] == cr_id and r["action"] == "aws.write"] == [
        "RebootDBInstance"]


def test_force_failover_is_passed_only_when_asked(engine, fake, run):
    pg1(fake, MultiAZ=True)
    start(engine, force_failover=True)
    drive(run, fake)
    assert reboots(fake) == [{"DBInstanceIdentifier": "pg-1", "ForceFailover": True}]


def _crash_after_reboot(fake, monkeypatch):
    real = fake.reboot_db_instance

    def crash(**kw):  # the reboot landed in AWS, the tick died before recording it
        real(**kw)
        raise SystemExit

    monkeypatch.setattr(fake, "reboot_db_instance", crash)
    return real


def test_a_rerun_after_a_crash_adopts_a_rebooting_instance(engine, fake, run, monkeypatch):
    pg1(fake)
    cr_id = start(engine)
    real = _crash_after_reboot(fake, monkeypatch)
    with pytest.raises(SystemExit):
        run(60)
    monkeypatch.setattr(fake, "reboot_db_instance", real)
    assert fake.instances["pg-1"]["DBInstanceStatus"] == "rebooting"
    drive(run, fake, advance=150)
    assert len(reboots(fake)) == 1
    assert cr_row(engine, cr_id)["status"] == "succeeded"


def test_a_rerun_adopts_a_restart_that_already_finished(engine, fake, run, monkeypatch):
    pg1(fake)
    cr_id = start(engine)
    real = _crash_after_reboot(fake, monkeypatch)
    with pytest.raises(SystemExit):
        run(60)
    monkeypatch.setattr(fake, "reboot_db_instance", real)
    fake.advance()  # back to available before the re-run: only the restart event is left to go on
    drive(run, fake, advance=150)
    assert len(reboots(fake)) == 1
    assert cr_row(engine, cr_id)["status"] == "succeeded"


def test_an_early_poll_that_still_sees_available_does_not_finish(engine, fake, run):
    pg1(fake)
    cr_id = start(engine)
    real = fake.reboot_db_instance

    def slow_flip(**kw):  # AWS accepted the reboot but still reports available, with no event yet
        resp = real(**kw)
        fake.instances["pg-1"]["DBInstanceStatus"] = "available"
        fake.events.clear()
        return resp

    fake.reboot_db_instance = slow_flip
    drive(run, fake, n=4, aws=False)
    assert cr_row(engine, cr_id)["status"] == "executing"
    assert {p["step"]: p["state"] for p in cr_row(engine, cr_id)["progress"]}["rebooting"] == "active"


def test_still_not_available_after_an_hour_fails_plainly(engine, fake, run):
    pg1(fake)
    cr_id = start(engine)
    run(60)  # reboot
    drive(run, fake, n=70, aws=False)  # stays rebooting
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed"
    assert row["status_reason"] == "AWS may still be restarting pg-1; check the console"


def test_an_instance_that_isnt_available_is_not_restarted(engine, fake, run):
    pg1(fake, DBInstanceStatus="modifying")
    cr_id = start(engine)
    drive(run, fake, n=3, aws=False)
    assert reboots(fake) == []
    assert cr_row(engine, cr_id)["status"] == "failed"


# --- approval ------------------------------------------------------------------------------------------------


def _approve(aws_client, cr_id, **body):
    return aws_client("lakhan").post(f"/change-requests/{cr_id}/approve",
                                     json={"mode": "now", "override_reason": "planned restart", **body})


def _jobs(engine, cr_id):
    with engine.connect() as conn:
        return list(conn.execute(sa.select(jobs_t).where(jobs_t.c.cr_id == cr_id)))


def test_approve_now_starts_the_restart(aws_client, engine, fake):
    pg1(fake)
    cr = add_cr(engine, reboot_fields(database=db("pg-1")))
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 202, r.text
    assert cr_row(engine, cr["id"])["status"] == "executing"


def test_a_restart_cannot_be_scheduled_for_the_window(aws_client, engine, fake):
    pg1(fake)
    cr = add_cr(engine, reboot_fields(database=db("pg-1")))
    r = _approve(aws_client, cr["id"], mode="next_window")
    assert r.status_code == 422 and r.json()["error"]["code"] == "reboot_now_only"
    assert cr_row(engine, cr["id"])["status"] == "pending" and _jobs(engine, cr["id"]) == []


def test_approve_refuses_failover_on_a_single_az_instance(aws_client, engine, fake):
    pg1(fake, MultiAZ=False)
    cr = add_cr(engine, reboot_fields(True, database=db("pg-1")))
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 409 and "Multi-AZ" in r.json()["error"]["message"]
    assert _jobs(engine, cr["id"]) == []


def test_approve_refuses_failover_on_an_aurora_member(aws_client, engine, fake):
    fake.add_cluster("aur", tags={KEY: VAL})
    fake.add_instance("aur-1", engine="aurora-postgresql", cluster="aur", tags={KEY: VAL}).update(MultiAZ=True)
    cr = add_cr(engine, reboot_fields(True, database=db("aur-1", "instance", "aurora-postgresql")))
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 409 and "Aurora" in r.json()["error"]["message"]


def test_approve_refuses_an_instance_that_isnt_available(aws_client, engine, fake):
    pg1(fake, DBInstanceStatus="rebooting")
    cr = add_cr(engine, reboot_fields(database=db("pg-1")))
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "drifted"


# --- final review fixes ----------------------------------------------------------------------------------------


def _event(fake, at, message="DB instance restarted"):
    fake.events.append({"SourceIdentifier": "pg-1", "SourceType": "db-instance", "Date": at, "Message": message,
                        "EventCategories": ["availability"]})


def _accepted_but_silent(fake, monkeypatch, then=None):
    """AWS accepts the reboot but the instance still reads `available` and no restart event appears."""
    real = fake.reboot_db_instance

    def call(**kw):
        resp = real(**kw)
        fake.instances["pg-1"]["DBInstanceStatus"] = "available"
        if then:
            then()
        return resp

    monkeypatch.setattr(fake, "reboot_db_instance", call)


def test_a_restart_just_before_approval_does_not_stand_in_for_this_one(engine, fake, run):
    pg1(fake)
    cr_id = start(engine)
    _event(fake, T0 + timedelta(seconds=60))  # dated exactly when the first tick (and the step) starts
    drive(run, fake)
    assert len(reboots(fake)) == 1
    assert cr_row(engine, cr_id)["status"] == "succeeded"


def test_a_refused_failover_notice_is_not_taken_as_the_restart(engine, fake, run, monkeypatch):
    pg1(fake, MultiAZ=True)
    cr_id = start(engine, force_failover=True)
    _accepted_but_silent(fake, monkeypatch, then=lambda: _event(
        fake, run.clock["now"] + timedelta(seconds=1), "Amazon RDS is not attempting a requested failover because "
        "a failover recently occurred on the DB instance."))
    drive(run, fake, n=4, aws=False)
    assert cr_row(engine, cr_id)["status"] == "executing"


def test_no_sign_of_the_restart_for_an_hour_fails_and_frees_the_database(engine, fake, run, monkeypatch):
    pg1(fake)
    cr_id = start(engine)
    _accepted_but_silent(fake, monkeypatch)
    drive(run, fake, n=70, aws=False)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed" and row["lock_key"] is None
    assert row["status_reason"] == "AWS may still be restarting pg-1; check the console"
