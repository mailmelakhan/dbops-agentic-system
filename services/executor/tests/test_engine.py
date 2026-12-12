"""The step runner (spec 7.1, 7.2, 7.3 and 7.7), driven with fake steps that write to FakeRds."""

import dataclasses
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from botocore.exceptions import MissingDependencyException
from dbops_core import audit, crs
from dbops_core.schema import jobs as jobs_t
from executor import engine as eng
from executor import jobs
from executor.app import create_app
from executor.aws import RdsView
from executor.engine import Done, Failed, StepPlan, Wait, Worker, startup_consistency_check, tick
from executor.steps import registry
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent_api" / "tests"))
from cr_helpers import add_cr, db, tags_fields

KEY, VAL = "dbops:managed", "true"
T0 = datetime(2026, 11, 20, 10, 5, 30, tzinfo=UTC)
LOCK = "us-east-1/instance/pg-1"


def iso(ts: datetime) -> str:
    return ts.isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --- fake steps ----------------------------------------------------------------------------------------------


class MakeSnapshot:
    """Creates snapshot thing-<cr id>, tagged dbops:cr=<cr id>; adopts it when it already carries this CR's tag.

    crash: "before" raises SystemExit before the AWS call, "mid" after AWS took it (the response is lost)."""

    name = "applying"
    writes = True

    def __init__(self, crash: str | None = None):
        self.crash = crash

    @staticmethod
    def ident(ctx) -> str:
        return f"thing-{ctx.cr['id'].lower()}"

    def begin(self, ctx):
        region, ident = ctx.cr["database"]["region"], self.ident(ctx)
        found = ctx.view.snapshot(region, "instance", ident)
        if found is not None:
            if ctx.view.tags(region, found["DBSnapshotArn"]).get("dbops:cr") != ctx.cr["id"]:
                return Failed(f"{ident} already exists and wasn't created by this change", "name_collision")
            ctx.state["adopted"] = True
            return None
        if self.crash == "before":
            self.crash = None
            raise SystemExit("crash before the call")
        resp = ctx.rds.create_db_snapshot(DBInstanceIdentifier=ctx.cr["database"]["identifier"],
                                          DBSnapshotIdentifier=ident,
                                          Tags=[{"Key": "dbops:cr", "Value": ctx.cr["id"]}])
        ctx.audit_write("CreateDBSnapshot", ident, resp.get("ResponseMetadata", {}).get("RequestId", "req-1"))
        if self.crash == "mid":
            self.crash = None
            raise SystemExit("crash after AWS took the call")
        return None

    def poll(self, ctx):
        snap = ctx.view.snapshot(ctx.cr["database"]["region"], "instance", self.ident(ctx))
        if snap is None:
            return Failed("the snapshot vanished")
        return Done({"message": f"made {self.ident(ctx)}"}) if snap["Status"] == "available" else Wait(30)


class Finish:
    name = "done"
    writes = False

    def begin(self, ctx):
        return None

    def poll(self, ctx):
        return Done()


class Scripted:
    """A non-writing step whose poll outcomes come from a list (or a callable)."""

    def __init__(self, name, outcomes):
        self.name, self.writes, self.outcomes = name, False, list(outcomes)

    def begin(self, ctx):
        return None

    def poll(self, ctx):
        out = self.outcomes.pop(0)
        return out(ctx) if callable(out) else out


# --- helpers -------------------------------------------------------------------------------------------------


@pytest.fixture
def pg1(fake):
    return fake.add_instance("pg-1", tags={KEY: VAL, "env": "dev"})


@pytest.fixture
def plan(monkeypatch):
    """Register a plan for (modify_tags, execute); returns a setter."""
    def use(steps, **kw):
        monkeypatch.setitem(registry.PLANS, ("modify_tags", "execute"), lambda cr: StepPlan(steps=steps, **kw))
    return use


@pytest.fixture
def run(engine, fake, settings):
    view = RdsView(lambda region: fake)

    def go(at: datetime, owner: str = "w1") -> dict | None:
        job = jobs.claim(engine, owner, at)
        if job is not None:
            tick(engine, job, view=view, factory=lambda region: fake, settings=settings, now=at)
        return job

    return go


def start(engine, fields=None, status="executing") -> str:
    """A CR as approve leaves it: executing, locked, first step active, one execute job."""
    cr = add_cr(engine, fields or tags_fields())
    with engine.begin() as conn:
        row = crs.get_cr(conn, cr["id"])
        progress = [{"step": s, "state": "pending", "at": None} for s in ("applying", "done")]
        progress[0].update(state="active", at=iso(T0))
        crs.update_cr(conn, cr["id"], {"status": status, "lock_key": LOCK, "progress": progress},
                      expect_version=row["version"])
        jobs.enqueue(conn, cr["id"], "execute", now=T0)
    return cr["id"]


def cr_row(engine, cr_id):
    with engine.connect() as conn:
        return crs.get_cr(conn, cr_id)


def job_row(engine, cr_id):
    with engine.connect() as conn:
        [row] = conn.execute(sa.select(jobs_t).where(jobs_t.c.cr_id == cr_id)).all()
        return dict(row._mapping)


def audits(engine, cr_id=None, action=None):
    with engine.connect() as conn:
        rows = audit.query_audit(conn, limit=200)["items"]
    return [r for r in reversed(rows) if (cr_id is None or r["change_request_id"] == cr_id)
            and (action is None or r["action"] == action)]


def writes(fake):
    return [op for op, _ in fake.calls if not op.startswith(("describe_", "list_"))]


def utc(ts):
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts


def assert_failed(engine, cr_id, reason):
    row = cr_row(engine, cr_id)
    assert (row["status"], row["status_reason"], row["lock_key"]) == ("failed", reason, None)
    assert row["result"] == {"outcome": "failed", "message": reason, "report_id": None}
    assert job_row(engine, cr_id)["status"] == "done"
    [failed] = audits(engine, cr_id, "change.failed")
    assert (failed["user"], failed["result"], failed["detail"]) == ("executor", "error", reason)


# --- tests ---------------------------------------------------------------------------------------------------


def test_tick_runs_begin_then_polls_until_done(engine, fake, pg1, plan, run):
    fake.request_id = "req-1"
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)

    run(T0)  # begin: the one AWS write
    assert writes(fake) == ["create_db_snapshot"]
    job = job_row(engine, cr_id)
    assert job["step"] == 0 and job["step_state"]["states"][0]["begun"] is True
    assert job["step_state"]["states"][0]["called"] is True
    assert (utc(job["next_run_at"]), job["lease_owner"], job["lease_until"]) == (T0, None, None)
    [write] = audits(engine, cr_id, "aws.write")
    assert (write["user"], write["tool"], write["database"]) == ("executor", "CreateDBSnapshot", "pg-1")
    assert write["detail"] == f"thing-{cr_id.lower()}; request_id=req-1"

    run(T0)  # poll: still creating
    assert job_row(engine, cr_id)["step"] == 0
    fake.advance()
    t1 = T0 + timedelta(seconds=30)
    run(t1)  # poll: available -> next step
    job = job_row(engine, cr_id)
    assert job["step"] == 1 and job["step_state"]["states"][0]["done_at"] == iso(t1)
    assert cr_row(engine, cr_id)["progress"] == [{"step": "applying", "state": "done", "at": iso(t1)},
                                                 {"step": "done", "state": "active", "at": iso(t1)}]
    [step] = audits(engine, cr_id, "change.step")
    assert (step["user"], step["result"], step["detail"]) == ("executor", "ok", "applying")

    run(t1)  # Finish.begin
    run(t1)  # Finish.poll -> the CR ends
    row = cr_row(engine, cr_id)
    assert (row["status"], row["lock_key"], row["status_reason"]) == ("succeeded", None, None)
    assert row["result"] == {"outcome": "succeeded", "message": f"made thing-{cr_id.lower()}", "report_id": None}
    assert row["progress"][1] == {"step": "done", "state": "done", "at": iso(t1)}
    assert job_row(engine, cr_id)["status"] == "done"
    assert [a["action"] for a in audits(engine, cr_id)][-1] == "change.executed"
    assert run(t1 + timedelta(hours=1)) is None
    assert writes(fake) == ["create_db_snapshot"]


def test_wait_sets_next_run_at(engine, fake, pg1, plan, run):
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)
    run(T0)
    run(T0)  # creating -> Wait(30)
    job = job_row(engine, cr_id)
    assert utc(job["next_run_at"]) == T0 + timedelta(seconds=30)
    assert (job["lease_owner"], job["lease_until"], job["status"]) == (None, None, "active")
    assert run(T0 + timedelta(seconds=29)) is None
    assert run(T0 + timedelta(seconds=30)) is not None


@pytest.mark.parametrize("crash", ["before", "mid"])
def test_crash_after_begun_recorded_before_call_adopts_on_next_tick(engine, fake, pg1, plan, run, crash):
    plan([MakeSnapshot(crash=crash), Finish()])
    cr_id = start(engine)
    with pytest.raises(SystemExit):
        run(T0)
    state = job_row(engine, cr_id)["step_state"]["states"][0]
    assert state["begun"] is True and "called" not in state  # recorded and committed before the call
    assert writes(fake) == ([] if crash == "before" else ["create_db_snapshot"])

    assert run(T0 + timedelta(seconds=60)) is None  # the dead worker's lease still holds
    later = T0 + timedelta(seconds=121)
    run(later)  # the next tick re-runs begin; its existence check adopts what AWS already has
    assert writes(fake) == ["create_db_snapshot"]  # never a duplicate
    state = job_row(engine, cr_id)["step_state"]["states"][0]
    assert state["called"] is True and state.get("adopted", False) is (crash == "mid")
    fake.advance()
    for _ in range(3):
        run(later)
    assert cr_row(engine, cr_id)["status"] == "succeeded"


def test_crash_after_call_before_result_adopts(engine, fake, pg1, plan, run, monkeypatch):
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)
    real_save, saves = jobs.save, []

    def crashing_save(*args, **kw):
        saves.append(kw)
        if len(saves) == 2:  # 1st records begun; 2nd would record that begin returned
            raise SystemExit("crash before the result was recorded")
        return real_save(*args, **kw)

    monkeypatch.setattr(jobs, "save", crashing_save)
    with pytest.raises(SystemExit):
        run(T0)
    monkeypatch.setattr(jobs, "save", real_save)
    assert writes(fake) == ["create_db_snapshot"]
    assert "called" not in job_row(engine, cr_id)["step_state"]["states"][0]

    later = T0 + timedelta(seconds=121)
    run(later)
    assert writes(fake) == ["create_db_snapshot"]
    assert job_row(engine, cr_id)["step_state"]["states"][0]["adopted"] is True
    fake.advance()
    for _ in range(3):
        run(later)
    assert cr_row(engine, cr_id)["status"] == "succeeded"


def test_existing_untagged_resource_fails_name_collision_untouched(engine, fake, pg1, plan, run):
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)
    ident = f"thing-{cr_id.lower()}"
    fake.create_db_snapshot(DBInstanceIdentifier="pg-1", DBSnapshotIdentifier=ident,
                            Tags=[{"Key": "owner", "Value": "someone-else"}])
    fake.advance()
    fake.calls.clear()
    run(T0)
    reason = f"{ident} already exists and wasn't created by this change"
    assert_failed(engine, cr_id, reason)
    assert writes(fake) == []
    assert fake.snapshots[ident]["Status"] == "available"
    assert fake.tags[fake.snapshots[ident]["DBSnapshotArn"]] == {"owner": "someone-else"}
    row = cr_row(engine, cr_id)
    assert row["progress"][0] == {"step": "applying", "state": "failed", "at": iso(T0)}
    [step] = audits(engine, cr_id, "change.step")
    assert (step["result"], step["detail"]) == ("error", f"applying: {reason}")


def test_transient_backoff_then_success(engine, fake, pg1, plan, run):
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)
    for _ in range(3):
        fake.fail_next("create_db_snapshot", "Throttling")
    at, waits = T0, []
    for _ in range(3):
        run(at)
        job = job_row(engine, cr_id)
        waits.append((utc(job["next_run_at"]) - at).total_seconds())
        at = utc(job["next_run_at"])
    assert waits == [15, 30, 60]
    assert job_row(engine, cr_id)["step_state"]["states"][0]["transient"] == 3
    run(at)  # the 4th attempt goes through
    state = job_row(engine, cr_id)["step_state"]["states"][0]
    assert state["called"] is True and state["transient"] == 0
    assert writes(fake) == ["create_db_snapshot"] * 4  # three throttled, one taken
    assert cr_row(engine, cr_id)["status"] == "executing"


def test_eight_transients_fail_step(engine, fake, pg1, plan, run):
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)
    for _ in range(8):
        fake.fail_next("create_db_snapshot", "Throttling")
    at, waits = T0, []
    for _ in range(7):
        run(at)
        nxt = utc(job_row(engine, cr_id)["next_run_at"])
        waits.append((nxt - at).total_seconds())
        at = nxt
    assert waits == [15, 30, 60, 120, 240, 480, 600]
    assert cr_row(engine, cr_id)["status"] == "executing"
    run(at)
    assert_failed(engine, cr_id, "Throttling: AWS is throttling requests. (gave up after 8 attempts in a row)")


def test_permanent_error_fails_with_readable_reason(engine, fake, pg1, plan, run):
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)
    fake.fail_next("create_db_snapshot", "AccessDenied")
    run(T0)
    assert_failed(engine, cr_id, "AccessDenied: The executor's AWS role isn't allowed to do that.")
    assert "fake" not in cr_row(engine, cr_id)["status_reason"]  # never the raw AWS message


@pytest.mark.parametrize("change, reason", [
    ("drift", "tag env is now 'qa', not 'dev'"),
    ("scope", "pg-1 is not in scope"),
])
def test_drift_rechecked_before_first_write_fails_cr_without_write(engine, fake, pg1, plan, run, change, reason):
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)
    arn = pg1["DBInstanceArn"]
    if change == "drift":
        fake.tags[arn]["env"] = "qa"
    else:
        del fake.tags[arn][KEY]
    run(T0)
    assert_failed(engine, cr_id, reason)
    assert writes(fake) == []
    assert job_row(engine, cr_id)["step_state"].get("states", [{}])[0].get("begun") is not True
    assert cr_row(engine, cr_id)["progress"][0] == {"step": "applying", "state": "failed", "at": iso(T0)}
    [step] = audits(engine, cr_id, "change.step")
    assert (step["user"], step["result"], step["detail"]) == ("executor", "error", f"applying: {reason}")


def test_untagged_member_of_tagged_cluster_rechecked_before_first_write(engine, fake, plan, run):
    fake.add_cluster("aur", tags={KEY: VAL})
    fake.add_instance("aur-1", engine="aurora-postgresql", cluster="aur")  # member carries no scope tag
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine, tags_fields(database=db("aur-1", engine="aurora-postgresql")))
    run(T0)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed"
    assert row["status_reason"].startswith("aur-1 and its cluster aur must both be tagged")
    assert writes(fake) == []


def test_credential_failure_in_pre_write_check_fails_at_once(engine, fake, pg1, plan, run, monkeypatch):
    def broken(*a, **kw):
        raise MissingDependencyException(msg="crt")

    monkeypatch.setattr(fake, "get_paginator", broken)  # the scope read in the pre-write check
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)
    run(T0)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed"  # a broken profile won't fix itself: no transient backoff
    assert "couldn't load its AWS credentials" in row["status_reason"]
    assert writes(fake) == []


def test_shape_rechecked_before_first_write(engine, fake, pg1, plan, run):
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)
    with engine.begin() as conn:  # a row tampered with after approval
        conn.execute(sa.text("UPDATE change_requests SET database = :db WHERE id = :id"),
                     {"db": '{"identifier": "pg-1", "kind": "table", "engine": "postgres", "region": "us-east-1"}',
                      "id": cr_id})
    run(T0)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed" and row["status_reason"].startswith("database")
    assert row["lock_key"] is None and writes(fake) == []


def test_drift_not_rechecked_on_resume(engine, fake, pg1, plan, run):
    """Once the first write began, later ticks don't re-check (the change itself is what moved AWS)."""
    plan([MakeSnapshot(crash="before"), Finish()])
    cr_id = start(engine)
    with pytest.raises(SystemExit):
        run(T0)
    fake.tags[pg1["DBInstanceArn"]]["env"] = "qa"
    run(T0 + timedelta(seconds=121))
    assert writes(fake) == ["create_db_snapshot"]
    assert cr_row(engine, cr_id)["status"] == "executing"


def test_terminal_cr_closes_job_without_touching_aws(engine, fake, pg1, plan, run):
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)
    with engine.begin() as conn:
        row = crs.get_cr(conn, cr_id)
        crs.update_cr(conn, cr_id, {"status": "cancelled", "lock_key": None}, expect_version=row["version"])
    fake.calls.clear()
    assert run(T0) is not None
    assert fake.calls == []
    job = job_row(engine, cr_id)
    assert (job["status"], job["lease_owner"]) == ("failed", None)
    assert cr_row(engine, cr_id)["status"] == "cancelled"


def test_missing_plan_fails_cr_before_any_write(engine, fake, pg1, run, monkeypatch):
    monkeypatch.delitem(registry.PLANS, ("modify_tags", "execute"), raising=False)
    cr_id = start(engine)  # nothing registered for modify_tags
    run(T0)
    assert_failed(engine, cr_id, "DB Ops can't run modify_tags changes yet")
    assert writes(fake) == []
    assert cr_row(engine, cr_id)["progress"][0] == {"step": "applying", "state": "failed", "at": iso(T0)}


INTERNAL = "DB Ops hit an internal error running {}; see the executor log"


def test_plan_builder_error_fails_cr(engine, fake, pg1, run, monkeypatch):
    def broken(cr):
        raise RuntimeError("bug in the plan builder")

    monkeypatch.setitem(registry.PLANS, ("modify_tags", "execute"), broken)
    cr_id = start(engine)
    run(T0)
    assert_failed(engine, cr_id, INTERNAL.format(cr_id))
    assert cr_row(engine, cr_id)["progress"][0]["state"] == "failed"
    assert writes(fake) == []


def test_precheck_internal_error_fails_cr_without_write(engine, fake, pg1, plan, run, monkeypatch):
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)

    def broken(cr, view):
        raise KeyError("params")

    monkeypatch.setattr(eng, "check_drift", broken)
    run(T0)
    assert_failed(engine, cr_id, INTERNAL.format(cr_id))
    assert writes(fake) == []


def test_on_failed_raising_ends_cr_failed(engine, fake, pg1, plan, run):
    def broken(ctxs, i, reason):
        raise RuntimeError("bug in on_failed")

    plan([Scripted("applying", [Failed("boom")]), Finish()], on_failed=broken)
    cr_id = start(engine)
    run(T0)
    run(T0)
    assert_failed(engine, cr_id, "boom")


def test_repeated_tick_errors_fail_cr_after_five(engine, fake, pg1, plan, settings):
    def broken(conn, cr, states):
        raise RuntimeError("bug in finish")

    plan([Scripted("applying", [Done()] * 10)], finish=broken)
    cr_id = start(engine)
    now = [T0]
    w = Worker(engine, view=RdsView(lambda r: fake), factory=lambda r: fake, settings=settings, owner="w1",
               clock=lambda: now[0], sleep=lambda s: None)
    assert w.run_once()  # begin
    for n in range(1, 5):
        assert w.run_once()  # poll -> Done -> finish raises
        assert job_row(engine, cr_id)["step_state"]["tick_errors"] == n
        assert cr_row(engine, cr_id)["status"] == "executing"
        assert w.run_once() is False  # backed off a minute
        now[0] += timedelta(seconds=60)
    assert w.run_once()  # the 5th error in a row ends the CR
    assert_failed(engine, cr_id, INTERNAL.format(cr_id))
    assert cr_row(engine, cr_id)["progress"][0]["state"] == "failed"


def test_lease_renewed_before_begin_after_slow_precheck(engine, fake, pg1, plan, settings, monkeypatch):
    now = [T0]
    common = {"view": RdsView(lambda r: fake), "factory": lambda r: fake, "settings": settings,
              "clock": lambda: now[0], "sleep": lambda s: None}
    w1, w2 = Worker(engine, owner="w1", **common), Worker(engine, owner="w2", **common)
    real_drift = eng.check_drift

    def slow_drift(cr, view):  # throttled reads: the pre-write check takes 100 s
        now[0] += timedelta(seconds=100)
        return real_drift(cr, view)

    took_over, racing = [], []

    class Racing(MakeSnapshot):
        def begin(self, ctx):
            if not racing:  # (asserting here would be swallowed: a step's exception fails the step)
                racing.append(True)
                now[0] += timedelta(seconds=30)  # 130 s after the claim, but only 30 s after the renewal
                took_over.append(w2.run_once())
            return super().begin(ctx)

    monkeypatch.setattr(eng, "check_drift", slow_drift)
    plan([Racing(), Finish()])
    cr_id = start(engine)
    assert w1.run_once()
    assert took_over == [False]  # w2 couldn't take the job while w1's create was in flight
    assert writes(fake) == ["create_db_snapshot"]
    job = job_row(engine, cr_id)
    assert job["step_state"]["states"][0]["called"] is True and cr_row(engine, cr_id)["status"] == "executing"


def test_on_failed_jumps_to_cleanup_then_finish_decides(engine, fake, pg1, plan, run):
    def finish(conn, cr, states):
        assert states[1]["result"] == {"cleaned": True}
        return "failed", {"outcome": "failed", "message": "cleaned up after: boom", "report_id": None}

    plan([Scripted("applying", [Failed("boom")]), Scripted("done", [Done({"cleaned": True})])],
         on_failed=lambda ctxs, i, reason: 1, finish=finish)
    cr_id = start(engine)
    for _ in range(4):
        run(T0)
    row = cr_row(engine, cr_id)
    assert (row["status"], row["status_reason"], row["lock_key"]) == ("failed", "boom", None)
    assert row["result"]["message"] == "cleaned up after: boom"
    assert [p["state"] for p in row["progress"]] == ["failed", "done"]
    assert [a["action"] for a in audits(engine, cr_id)][-3:] == ["change.step", "change.step", "change.failed"]


def test_lease_expiry_lets_other_worker_take_over(engine, fake, pg1, plan, settings):
    now = [T0]
    common = {"view": RdsView(lambda r: fake), "factory": lambda r: fake, "settings": settings,
              "clock": lambda: now[0], "sleep": lambda s: None}
    w1, w2 = Worker(engine, owner="w1", **common), Worker(engine, owner="w2", **common)

    def stall(ctx):  # w1 stalls past its lease; w2 takes the job over and finishes the step
        now[0] = T0 + timedelta(seconds=130)
        assert w2.run_once()
        return Wait(30)  # w1's late outcome must be refused

    plan([Scripted("applying", [stall, Done({"message": "w2"})]), Finish()])
    cr_id = start(engine)
    assert w1.run_once()  # begin
    assert w1.run_once()  # poll -> stall
    job = job_row(engine, cr_id)
    t2 = T0 + timedelta(seconds=130)
    assert (job["step"], utc(job["next_run_at"]), job["lease_owner"]) == (1, t2, None)
    assert job["step_state"]["states"][0]["done_at"] == iso(t2)
    assert cr_row(engine, cr_id)["progress"][0] == {"step": "applying", "state": "done", "at": iso(t2)}

    with engine.begin() as conn:  # the refusal is in jobs.save/release themselves
        assert not jobs.save(conn, job["id"], owner="w1", next_run_at=T0)
        assert not jobs.release(conn, job["id"], owner="w1")
    assert utc(job_row(engine, cr_id)["next_run_at"]) == t2


def test_worker_run_once_false_when_idle_and_run_forever_sleeps(engine, fake, settings):
    stop, slept = threading.Event(), []

    def sleep(s):
        slept.append(s)
        if len(slept) == 2:
            stop.set()

    w = Worker(engine, view=RdsView(lambda r: fake), factory=lambda r: fake, settings=settings, owner="w1",
               clock=lambda: T0, sleep=sleep)
    assert w.run_once() is False
    w.run_forever(stop)
    assert slept == [2.0, 2.0]


def test_finish_clears_lock_and_audits_in_same_transaction(engine, fake, pg1, plan, run, monkeypatch):
    plan([Scripted("applying", [Done({"message": "ok"})]), Scripted("done", [Done(), Done()])])
    cr_id = start(engine)
    for _ in range(3):
        run(T0)  # begin, poll (next step), begin
    real = eng.write_audit

    def failing(conn, **kw):
        if kw["action"] == "change.executed":
            raise RuntimeError("audit insert failed")
        return real(conn, **kw)

    monkeypatch.setattr(eng, "write_audit", failing)
    with pytest.raises(RuntimeError):
        run(T0)
    row = cr_row(engine, cr_id)
    assert (row["status"], row["lock_key"], row["result"]) == ("executing", LOCK, None)
    assert row["progress"][1]["state"] == "active"
    assert job_row(engine, cr_id)["status"] == "active"
    assert audits(engine, cr_id, "change.executed") == []

    monkeypatch.setattr(eng, "write_audit", real)
    run(T0 + timedelta(seconds=121))
    row = cr_row(engine, cr_id)
    assert (row["status"], row["lock_key"]) == ("succeeded", None)
    assert row["result"] == {"outcome": "succeeded", "message": "ok", "report_id": None}
    assert job_row(engine, cr_id)["status"] == "done"
    [executed] = audits(engine, cr_id, "change.executed")
    assert (executed["user"], executed["result"], executed["database"]) == ("executor", "ok", "pg-1")


def test_startup_consistency_check_reports_not_fixes(engine):
    stuck = start(engine)  # executing, job done
    with engine.begin() as conn:
        conn.execute(sa.update(jobs_t).where(jobs_t.c.cr_id == stuck).values(status="done"))
    orphan = add_cr(engine, tags_fields(), status="scheduled")["id"]  # scheduled, no job at all
    fine = add_cr(engine, tags_fields(), status="executing")["id"]
    with engine.begin() as conn:
        jobs.enqueue(conn, fine, "execute", now=T0)
    add_cr(engine, tags_fields(), status="succeeded")

    assert startup_consistency_check(engine) == [stuck, orphan]
    assert cr_row(engine, stuck)["status"] == "executing" and cr_row(engine, orphan)["status"] == "scheduled"
    assert job_row(engine, stuck)["status"] == "done"
    rows = audits(engine, action="executor.inconsistent")
    assert [(r["change_request_id"], r["user"], r["result"]) for r in rows] == [
        (stuck, "executor", "error"), (orphan, "executor", "error")]
    assert rows[0]["detail"] == f"{stuck} is executing but has no active job"


def test_app_lifespan_runs_workers_and_healthz_counts_them(settings, engine, fake):
    app = create_app(dataclasses.replace(settings, workers=2), engine, rds_view=RdsView(lambda r: fake),
                     scope=None, clock=None, factory=lambda r: fake)
    with TestClient(app) as client:
        deadline = time.monotonic() + 5  # the singleton lock thread starts the workers (sqlite always gets it)
        while client.get("/healthz").status_code != 200 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert client.get("/healthz").json() == {"ok": True, "workers": 2, "db": True}
        threads = list(app.state.worker_threads)
    assert len(threads) == 2 and not any(t.is_alive() for t in threads)


# --- the singleton lock's fence (AWS deployment spec 5.2) -------------------------------------------------------


def _fenced_worker(engine, fake, settings, held):
    return Worker(engine, view=RdsView(lambda r: fake), factory=lambda r: fake, settings=settings, owner="w1",
                  clock=lambda: T0, sleep=lambda s: None, held=held)


def test_worker_without_the_lock_claims_nothing_and_exits(engine, fake, pg1, plan, settings):
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)
    held = threading.Event()  # the lock isn't held
    w = _fenced_worker(engine, fake, settings, held)
    assert w.run_once() is False
    assert job_row(engine, cr_id)["lease_owner"] is None and fake.calls == []
    stop = threading.Event()
    t = threading.Thread(target=w.run_forever, args=(stop,))
    t.start()
    t.join(5)
    assert not t.is_alive() and not stop.is_set()  # it left its loop because the lock went, not because of stop


def test_lock_lost_during_precheck_stops_before_the_write(engine, fake, pg1, plan, settings, monkeypatch):
    held = threading.Event()
    held.set()
    real_drift = eng.check_drift

    def drift_then_lose(cr, view):
        real_drift(cr, view)
        held.clear()  # the lock connection failed while the check ran

    monkeypatch.setattr(eng, "check_drift", drift_then_lose)
    plan([MakeSnapshot(), Finish()])
    cr_id = start(engine)
    assert _fenced_worker(engine, fake, settings, held).run_once()
    assert writes(fake) == []
    row, job = cr_row(engine, cr_id), job_row(engine, cr_id)
    assert row["status"] == "executing" and row["progress"][0]["state"] == "active"
    assert not job["step_state"].get("states", [{}])[0].get("begun")  # the next holder starts the step cleanly


def test_lock_lost_inside_a_step_blocks_its_aws_write(engine, fake, pg1, plan, settings):
    held = threading.Event()
    held.set()

    class LoseThenWrite(MakeSnapshot):
        def begin(self, ctx):
            held.clear()  # the lock goes between the step's reads and its write
            return super().begin(ctx)

    plan([LoseThenWrite(), Finish()])
    cr_id = start(engine)
    assert _fenced_worker(engine, fake, settings, held).run_once()
    assert writes(fake) == []
    row = cr_row(engine, cr_id)
    assert row["status"] == "executing" and row["progress"][0]["state"] == "active"  # not failed: just stopped
    assert audits(engine, cr_id, action="aws.write") == []


def test_keep_lease_refuses_without_the_lock(engine, fake, pg1, plan, settings):
    held = threading.Event()
    held.set()
    seen = []

    class KeepLease(MakeSnapshot):
        def begin(self, ctx):
            held.clear()
            ctx.keep_lease()
            seen.append("after keep_lease")
            return super().begin(ctx)

    plan([KeepLease(), Finish()])
    cr_id = start(engine)
    assert _fenced_worker(engine, fake, settings, held).run_once()
    assert seen == [] and writes(fake) == [] and cr_row(engine, cr_id)["status"] == "executing"
