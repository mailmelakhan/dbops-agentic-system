"""modify_instance_class (spec 7.4): now (pre_snapshot -> modifying -> available), next window
(pre_snapshot -> scheduled -> applied, with the watcher) and cancel, driven through tick on FakeRds."""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from dbops_core import audit, crs
from dbops_core.errors import ApiProblem
from dbops_core.identity import Caller, Role
from dbops_core.schema import jobs as jobs_t
from executor import decisions, jobs
from executor.aws import RdsView
from executor.engine import TICK_ERROR_LIMIT, Worker, tick
from executor.steps import resize  # registers the plans

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent_api" / "tests"))
from cr_helpers import add_cr, db, resize_fields

T0 = datetime(2026, 11, 20, 10, 5, 30, tzinfo=UTC)  # a Friday
KEY, VAL = "dbops:managed", "true"
FROM, TO = "db.t4g.micro", "db.t4g.small"
INSIDE_T0 = "fri:10:00-fri:12:00"
ADMIN = Caller("ankit", Role.PRIVILEGED)
STAMP = "202611201006"  # drive() ticks first at T0 + 60 s


def iso(ts):
    return ts.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def run(engine, fake, settings):
    view = RdsView(lambda region: fake)
    clock = {"now": T0}

    def go(advance=0):
        clock["now"] += timedelta(seconds=advance)
        job = jobs.claim(engine, "w1", clock["now"])
        if job is not None:
            tick(engine, job, view=view, factory=lambda region: fake, settings=settings, now=clock["now"])
        return job

    go.clock = clock
    return go


def pg1(fake, window=INSIDE_T0, **kw):
    return fake.add_instance("pg-1", instance_class=FROM, tags={KEY: VAL}, window=window, **kw)


def member(fake):
    fake.add_cluster("aur", tags={KEY: VAL})
    return fake.add_instance("aur-1", engine="aurora-postgresql", cluster="aur", instance_class=FROM,
                             window=INSIDE_T0, tags={KEY: VAL})


def start(engine, mode="now", override=None, ident="pg-1", engine_name="postgres", params=None,
          at=T0) -> str:
    fields = resize_fields(database=db(ident, "instance", engine_name),
                           params=params or {"from_class": FROM, "to_class": TO},
                           diff=[{"field": "instance_class", "before": FROM, "after": TO}])
    cr = add_cr(engine, fields)
    steps = crs.NEXT_WINDOW_STEPS if mode == "next_window" else crs.STEPS["modify_instance_class"]
    with engine.begin() as conn:
        row = crs.get_cr(conn, cr["id"])
        progress = [{"step": s, "state": "pending", "at": None} for s in steps]
        progress[0].update(state="active", at=iso(at))
        approval = {"decision": "approved", "decided_by": "lakhan", "decided_at": iso(at), "mode": mode,
                    "override_reason": override, "reason": None}
        key = f"us-east-1/instance/{ident}"
        crs.update_cr(conn, cr["id"], {"status": "scheduled" if mode == "next_window" else "executing",
                                       "progress": progress, "approval": approval,
                                       "lock_key": ("sched/" + key) if mode == "next_window" else key},
                      expect_version=row["version"])
        jobs.enqueue(conn, cr["id"], "execute", now=at)
    return cr["id"]


def drive(run, fake, n=40, advance=60, aws=True):
    for _ in range(n):
        run(advance)
        if aws:
            fake.advance()


def cr_row(engine, cr_id):
    with engine.connect() as conn:
        return crs.get_cr(conn, cr_id)


def job_rows(engine, cr_id):
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(sa.select(jobs_t).where(jobs_t.c.cr_id == cr_id)
                                                        .order_by(jobs_t.c.id))]


def audits(engine, cr_id, action=None):
    with engine.connect() as conn:
        rows = audit.query_audit(conn, limit=500)["items"]
    return [r for r in reversed(rows) if r["change_request_id"] == cr_id and (action is None or r["action"] == action)]


def calls(fake, op):
    return [kw for name, kw in fake.calls if name == op]


def writes(fake):
    return [op for op, _ in fake.calls if not op.startswith(("describe_", "list_"))]


def states(row):
    return {p["step"]: p["state"] for p in row["progress"]}


def cancel(engine, cr_id, caller=ADMIN, reason="not this week", now=T0):
    with engine.begin() as conn:
        return decisions.cancel(conn, cr_id, caller, reason, now=now)


def schedule(engine, fake, run):
    """A next-window resize driven until the class change is pending in AWS."""
    pg1(fake)
    cr_id = start(engine, mode="next_window")
    drive(run, fake, n=6)
    assert (fake.instances["pg-1"].get("PendingModifiedValues") or {}).get("DBInstanceClass") == TO
    return cr_id


# --- mode=now ------------------------------------------------------------------------------------------------


def test_resize_now_snapshot_modify_available_succeeded(engine, fake, run):
    pg1(fake)
    cr_id = start(engine)
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert row["lock_key"] is None and row["status_reason"] is None
    assert states(row) == {"pre_snapshot": "done", "modifying": "done", "available": "done"}
    assert writes(fake) == ["create_db_snapshot", "modify_db_instance"]
    snap = calls(fake, "create_db_snapshot")[0]
    name = f"dbops-pre-{cr_id.lower()}-" + STAMP
    assert snap["DBSnapshotIdentifier"] == name and snap["DBInstanceIdentifier"] == "pg-1"
    assert {t["Key"]: t["Value"] for t in snap["Tags"]} == {"dbops:cr": cr_id, "dbops:created-by": "executor"}
    assert calls(fake, "modify_db_instance") == [
        {"DBInstanceIdentifier": "pg-1", "DBInstanceClass": TO, "ApplyImmediately": True}]
    assert fake.instances["pg-1"]["DBInstanceClass"] == TO
    assert row["result"]["outcome"] == "succeeded" and row["result"]["pre_snapshot"] == name
    assert [a["tool"] for a in audits(engine, cr_id, "aws.write")] == ["CreateDBSnapshot", "ModifyDBInstance"]
    assert [a["result"] for a in audits(engine, cr_id, "change.executed")] == ["ok"]


def test_resize_snapshot_name_stable_across_a_crash(engine, fake, run, monkeypatch):
    """The stamp comes from pre_snapshot's committed start, so a re-run of begin adopts the same snapshot."""
    pg1(fake)
    cr_id = start(engine)
    real = resize.take_snapshot

    def crash_after(ctx, *a):
        real(ctx, *a)
        raise SystemExit

    monkeypatch.setattr(resize, "take_snapshot", crash_after)
    with pytest.raises(SystemExit):
        run(0)
    monkeypatch.setattr(resize, "take_snapshot", real)
    run(200)  # the lease has expired; a minute later the stamp would differ if it were recomputed
    drive(run, fake)
    assert len(calls(fake, "create_db_snapshot")) == 1
    assert list(fake.snapshots) == [f"dbops-pre-{cr_id.lower()}-202611201005"]
    assert cr_row(engine, cr_id)["status"] == "succeeded"


def test_resize_member_takes_cluster_snapshot(engine, fake, run):
    member(fake)
    cr_id = start(engine, ident="aur-1", engine_name="aurora-postgresql")  # no params.cluster_identifier
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert writes(fake) == ["create_db_cluster_snapshot", "modify_db_instance"]
    snap = calls(fake, "create_db_cluster_snapshot")[0]
    assert snap["DBClusterIdentifier"] == "aur"
    assert snap["DBClusterSnapshotIdentifier"] == f"dbops-pre-{cr_id.lower()}-" + STAMP


def test_resize_member_cluster_param_disagreeing_with_aws_fails_before_any_write(engine, fake, run):
    member(fake)
    fake.add_cluster("other", tags={KEY: VAL})
    cr_id = start(engine, ident="aur-1", engine_name="aurora-postgresql",
                  params={"from_class": FROM, "to_class": TO, "cluster_identifier": "other"})
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row
    assert "aur" in row["status_reason"] and "other" in row["status_reason"]
    assert writes(fake) == []


def test_resize_snapshot_failure_fails_nothing_modified(engine, fake, run):
    pg1(fake)
    cr_id = start(engine)
    run(0)  # creates the snapshot
    fake.snapshots[f"dbops-pre-{cr_id.lower()}-202611201005"]["Status"] = "failed"
    drive(run, fake, aws=False)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed" and states(row)["pre_snapshot"] == "failed"
    assert calls(fake, "modify_db_instance") == []


def test_resize_now_window_closed_after_snapshot_fails_nothing_modified(engine, fake, run):
    pg1(fake, window="fri:10:00-fri:10:30")
    cr_id = start(engine)
    run(0)  # snapshot started inside the window
    drive(run, fake, n=3, advance=900, aws=False)  # the snapshot takes past 10:30
    drive(run, fake, n=5)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row
    assert row["status_reason"] == ("the maintenance window closed while the pre-change snapshot ran; "
                                    "nothing was modified")
    assert states(row)["modifying"] == "failed"
    assert calls(fake, "modify_db_instance") == []
    assert row["lock_key"] is None


def test_resize_now_with_override_not_rechecked(engine, fake, run):
    pg1(fake, window="sun:03:00-sun:03:30")  # outside at T0
    cr_id = start(engine, override="urgent: disk pressure")
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert calls(fake, "modify_db_instance")[0]["ApplyImmediately"] is True


def submitted_now(engine, fake, run):
    """A mode=now resize whose ModifyDBInstance was just called; AWS then stays `modifying`."""
    pg1(fake)
    cr_id = start(engine)
    drive(run, fake, n=2)  # the snapshot is available
    drive(run, fake, n=1, aws=False)  # ModifyDBInstance
    assert calls(fake, "modify_db_instance")
    assert fake.instances["pg-1"]["DBInstanceStatus"] == "modifying"
    return cr_id


def test_resize_modify_timeout_message(engine, fake, run, settings):
    cr_id = submitted_now(engine, fake, run)
    drive(run, fake, n=settings.modify_timeout_h * 60 + 5, aws=False)  # AWS never finishes modifying
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row
    assert row["status_reason"] == "AWS may still be applying this change; check the console"
    assert states(row)["available"] == "failed"


def test_resize_available_polls_every_60s(engine, fake, run):
    cr_id = submitted_now(engine, fake, run)
    for _ in range(3):  # modifying's poll, available's begin, then its first poll
        assert run(0) is not None
    assert run(0) is None
    job = job_rows(engine, cr_id)[0]
    assert job["step"] == 2
    nxt = job["next_run_at"] if job["next_run_at"].tzinfo else job["next_run_at"].replace(tzinfo=UTC)
    assert nxt - run.clock["now"] == timedelta(seconds=60)


def test_resize_now_modify_not_resubmitted_after_crash(engine, fake, run, monkeypatch):
    pg1(fake)
    cr_id = start(engine)
    drive(run, fake, n=2)  # snapshot available, modifying is next
    real = fake.modify_db_instance

    def crash(**kw):
        real(**kw)
        raise SystemExit

    monkeypatch.setattr(fake, "modify_db_instance", crash)
    with pytest.raises(SystemExit):
        drive(run, fake, n=3, aws=False)
    monkeypatch.setattr(fake, "modify_db_instance", real)
    drive(run, fake, advance=150)
    assert len(calls(fake, "modify_db_instance")) == 1
    assert cr_row(engine, cr_id)["status"] == "succeeded"


def worker(engine, fake, settings, clock):
    return Worker(engine, view=RdsView(lambda r: fake), factory=lambda r: fake, settings=settings, owner="w1",
                  clock=lambda: clock["now"], sleep=lambda s: None)


def _boom(*a):
    raise RuntimeError("finish blew up")


def test_resize_now_abort_after_modify_says_it_may_still_apply(engine, fake, settings, monkeypatch):
    pg1(fake)
    cr_id = start(engine)
    monkeypatch.setattr(resize, "finish", _boom)  # every tick that reaches the end raises
    clock = {"now": T0}
    w = worker(engine, fake, settings, clock)
    for _ in range(TICK_ERROR_LIMIT + 10):
        clock["now"] += timedelta(seconds=61)
        w.run_once()
        fake.advance()
    assert calls(fake, "modify_db_instance")
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row
    assert row["status_reason"].endswith(
        "The class change was submitted to AWS and may still be applying; check the console")
    assert row["lock_key"] is None


def test_resize_abort_before_modify_is_plain_failed(engine, fake, settings, monkeypatch):
    pg1(fake)
    cr_id = start(engine)
    with engine.begin() as conn:
        conn.execute(sa.update(jobs_t).where(jobs_t.c.cr_id == cr_id).values(step_state={"tick_errors": 4}))
    monkeypatch.setattr("executor.engine.plan_for", _boom)  # broken builder, then the tick-error limit
    clock = {"now": T0}
    worker(engine, fake, settings, clock).run_once()
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed" and "submitted" not in row["status_reason"]


# --- mode=next_window and the watcher ------------------------------------------------------------------------


def test_next_window_schedules_then_watcher_applies(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    assert calls(fake, "modify_db_instance") == [
        {"DBInstanceIdentifier": "pg-1", "DBInstanceClass": TO, "ApplyImmediately": False}]
    row = cr_row(engine, cr_id)
    assert row["status"] == "scheduled" and row["lock_key"] == "sched/us-east-1/instance/pg-1"
    assert states(row) == {"pre_snapshot": "done", "scheduled": "active", "applied": "pending"}
    job = job_rows(engine, cr_id)[0]
    assert job["kind"] == "watch_scheduled" and job["status"] == "active"
    assert job["step_state"]["states"][1]["modify_submitted"] is True
    drive(run, fake, n=5, advance=300)  # nothing happens until the window
    assert cr_row(engine, cr_id)["status"] == "scheduled"
    fake.apply_pending("pg-1")
    drive(run, fake, n=3, advance=300)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert states(row) == {"pre_snapshot": "done", "scheduled": "done", "applied": "done"}
    assert row["lock_key"] is None
    assert writes(fake) == ["create_db_snapshot", "modify_db_instance"]


def test_next_window_watcher_polls_every_5_minutes_without_timeout(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    drive(run, fake, n=20, advance=24 * 3600)  # weeks of deferral
    assert cr_row(engine, cr_id)["status"] == "scheduled"
    job = job_rows(engine, cr_id)[0]
    nxt = job["next_run_at"] if job["next_run_at"].tzinfo else job["next_run_at"].replace(tzinfo=UTC)
    assert nxt - run.clock["now"] == timedelta(seconds=300)


def test_next_window_pending_removed_outside_fails(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    fake.instances["pg-1"].pop("PendingModifiedValues")  # someone cleared it in the console
    drive(run, fake, n=3, advance=300)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row
    assert row["status_reason"] == "the pending change was removed outside DB Ops"
    assert row["lock_key"] is None and states(row)["scheduled"] == "failed"


def test_next_window_watcher_waits_while_aws_applies(engine, fake, run):
    """Mid-window the pending value may already be gone while the class still reads the old one."""
    cr_id = schedule(engine, fake, run)
    fake.instances["pg-1"].pop("PendingModifiedValues")
    fake.instances["pg-1"]["DBInstanceStatus"] = "modifying"
    drive(run, fake, n=3, advance=300, aws=False)
    assert cr_row(engine, cr_id)["status"] == "scheduled"
    fake.instances["pg-1"].update(DBInstanceStatus="available", DBInstanceClass=TO)
    drive(run, fake, n=3, advance=300)
    assert cr_row(engine, cr_id)["status"] == "succeeded"


def test_next_window_abort_after_submit_says_it_may_still_apply(engine, fake, settings, run, monkeypatch):
    cr_id = schedule(engine, fake, run)
    fake.apply_pending("pg-1")
    monkeypatch.setattr(resize, "finish", _boom)
    clock = {"now": run.clock["now"]}
    w = worker(engine, fake, settings, clock)
    for _ in range(TICK_ERROR_LIMIT + 10):
        clock["now"] += timedelta(seconds=301)
        w.run_once()
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row
    assert row["status_reason"].endswith(
        "The class change was submitted to AWS and may still apply in the maintenance window; check the console")


# --- cancel --------------------------------------------------------------------------------------------------


def test_cancel_before_modify_submitted_cancelled_without_aws_write(engine, fake, run):
    pg1(fake)
    cr_id = start(engine, mode="next_window")
    run(0)  # pre-change snapshot started
    fake.calls.clear()
    assert cancel(engine, cr_id) == "cancelled"
    row = cr_row(engine, cr_id)
    assert row["status"] == "cancelled" and row["lock_key"] is None
    assert "not this week" in row["status_reason"]
    assert [a["user"] for a in audits(engine, cr_id, "change.cancel_requested")] == ["ankit"]
    assert len(audits(engine, cr_id, "change.cancelled")) == 1
    drive(run, fake)
    assert writes(fake) == []
    assert cr_row(engine, cr_id)["status"] == "cancelled"
    assert [j["status"] for j in job_rows(engine, cr_id)] == ["failed"]


def test_cancel_fences_a_tick_in_flight(engine, fake, run, settings):
    """The execute job's lease is revoked: a tick that claimed it before the cancel can't begin the modify."""
    pg1(fake)
    cr_id = start(engine, mode="next_window")
    drive(run, fake, n=2)  # snapshot available; the scheduled step (the modify) is next
    job = jobs.claim(engine, "w1", run.clock["now"] + timedelta(seconds=60))
    assert job is not None and job["step"] == 1
    assert cancel(engine, cr_id) == "cancelled"
    tick(engine, job, view=RdsView(lambda r: fake), factory=lambda r: fake, settings=settings,
         now=run.clock["now"] + timedelta(seconds=60))
    assert calls(fake, "modify_db_instance") == []
    assert cr_row(engine, cr_id)["status"] == "cancelled"


def test_cancel_after_submit_clears_pending_then_cancelled(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    assert cancel(engine, cr_id) == "scheduled"
    kinds = [(j["kind"], j["status"]) for j in job_rows(engine, cr_id)]
    assert kinds == [("watch_scheduled", "failed"), ("cancel", "active")]
    drive(run, fake, n=5)
    row = cr_row(engine, cr_id)
    assert row["status"] == "cancelled", row
    assert row["lock_key"] is None and "not this week" in row["status_reason"]
    assert calls(fake, "modify_db_instance")[-1] == {"DBInstanceIdentifier": "pg-1", "DBInstanceClass": FROM,
                                                     "ApplyImmediately": False}
    assert "DBInstanceClass" not in (fake.instances["pg-1"].get("PendingModifiedValues") or {})
    assert [a["result"] for a in audits(engine, cr_id, "change.cancelled")] == ["ok"]
    assert len(audits(engine, cr_id, "change.cancel_requested")) == 1
    assert [a["tool"] for a in audits(engine, cr_id, "aws.write")][-1] == "ModifyDBInstance"
    fake.apply_pending("pg-1")
    assert fake.instances["pg-1"]["DBInstanceClass"] == FROM


def test_cancel_when_already_applied_succeeded_with_reason(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    fake.apply_pending("pg-1")  # the window ran before the watcher noticed
    assert cancel(engine, cr_id) == "scheduled"
    drive(run, fake, n=5)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert row["status_reason"] == "applied before the cancel took effect"
    assert calls(fake, "modify_db_instance")[-1]["DBInstanceClass"] == TO  # no cancel write once applied
    assert audits(engine, cr_id, "change.cancelled") == []
    assert len(audits(engine, cr_id, "change.executed")) == 1


def test_cancel_resubmits_when_a_racing_modify_lands_after_it(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    assert cancel(engine, cr_id) == "scheduled"
    run(60)  # the cancel job's begin: pending cleared
    fake.modify_db_instance(DBInstanceIdentifier="pg-1", DBInstanceClass=TO, ApplyImmediately=False)  # late
    drive(run, fake, n=5)
    assert cr_row(engine, cr_id)["status"] == "cancelled"
    assert "DBInstanceClass" not in (fake.instances["pg-1"].get("PendingModifiedValues") or {})


def test_watcher_and_cancel_cannot_both_end_the_cr(engine, fake, run, settings):
    cr_id = schedule(engine, fake, run)
    fake.apply_pending("pg-1")
    watcher = jobs.claim(engine, "w2", run.clock["now"] + timedelta(seconds=400))
    assert watcher is not None and watcher["kind"] == "watch_scheduled"
    assert cancel(engine, cr_id) == "scheduled"
    tick(engine, watcher, view=RdsView(lambda r: fake), factory=lambda r: fake, settings=settings,
         now=run.clock["now"] + timedelta(seconds=400))  # fenced: its lease was revoked
    assert cr_row(engine, cr_id)["status"] == "scheduled"
    drive(run, fake, n=5, advance=400)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded" and row["status_reason"] == "applied before the cancel took effect"
    ends = [a for a in audits(engine, cr_id) if a["action"] in ("change.executed", "change.cancelled",
                                                                "change.failed")]
    assert len(ends) == 1


def test_cancel_requires_privileged(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    with pytest.raises(ApiProblem) as err:
        cancel(engine, cr_id, caller=Caller("geeta", Role.SAFE_WRITE))
    assert err.value.status == 403 and err.value.code == "forbidden_role"
    assert [a["result"] for a in audits(engine, cr_id, "change.cancel_denied")] == ["denied"]
    assert cr_row(engine, cr_id)["status"] == "scheduled"
    assert [j["kind"] for j in job_rows(engine, cr_id)] == ["watch_scheduled"]


def test_cancel_from_non_scheduled_409(engine, fake, run):
    pg1(fake)
    cr_id = start(engine)  # executing (mode=now)
    with pytest.raises(ApiProblem) as err:
        cancel(engine, cr_id)
    assert err.value.status == 409 and err.value.code == "invalid_state"


def test_cancel_twice_409(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    cancel(engine, cr_id)
    with pytest.raises(ApiProblem) as err:
        cancel(engine, cr_id)
    assert err.value.status == 409 and err.value.code == "invalid_state"


def test_cancel_route_202_and_403(aws_client, engine, fake, contract):
    pg1(fake)
    cr_id = start(engine, mode="next_window")
    r = aws_client("geeta").post(f"/change-requests/{cr_id}/cancel", json={"reason": "x"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden_role"
    assert [a["result"] for a in audits(engine, cr_id, "change.cancel_denied")] == ["denied"]
    r = aws_client("lakhan").post(f"/change-requests/{cr_id}/cancel", json={"reason": "x"})
    assert r.status_code == 202, r.text
    contract.check("post", "/change-requests/{id}/cancel", 202, r.json())
    assert r.json() == {"status": "cancelled"}


# --- fix round 1 ---------------------------------------------------------------------------------------------


def test_cancel_waits_out_an_in_flight_modify(engine, fake, run, monkeypatch):
    """The tick committed `begun` and is still calling ModifyDBInstance when the cancel lands: the cancel job must
    not end the CR on a clean read until that tick's lease (plus a margin) is over."""
    pg1(fake)
    cr_id = start(engine, mode="next_window")
    drive(run, fake, n=2)  # snapshot available; the modify is next
    real = fake.modify_db_instance

    def stuck(**kw):
        raise SystemExit  # the call is still in flight

    monkeypatch.setattr(fake, "modify_db_instance", stuck)
    with pytest.raises(SystemExit):
        run(60)
    monkeypatch.setattr(fake, "modify_db_instance", real)
    assert cancel(engine, cr_id, now=run.clock["now"]) == "scheduled"
    run(1)  # the cancel job's begin
    run(0)  # its first poll: nothing pending yet
    assert cr_row(engine, cr_id)["status"] == "scheduled"
    real(DBInstanceIdentifier="pg-1", DBInstanceClass=TO, ApplyImmediately=False)  # the late modify lands
    drive(run, fake, n=10)
    row = cr_row(engine, cr_id)
    assert row["status"] == "cancelled", row
    assert "DBInstanceClass" not in (fake.instances["pg-1"].get("PendingModifiedValues") or {})


@pytest.mark.parametrize("mode", ["now", "next_window"])
def test_pending_modifications_before_modify_fail_nothing_modified(engine, fake, run, mode):
    pg1(fake)
    cr_id = start(engine, mode=mode)
    drive(run, fake, n=1)  # snapshot started (the pre-write drift check passed)
    fake.instances["pg-1"]["PendingModifiedValues"] = {"AllocatedStorage": 50}  # queued meanwhile
    drive(run, fake, n=5, aws=False)
    fake.advance()
    drive(run, fake, n=5, aws=False)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row
    assert row["status_reason"] == ("pg-1 has pending modifications that ApplyImmediately would also apply; "
                                    "nothing was modified")
    assert calls(fake, "modify_db_instance") == []


def test_resize_now_transient_limit_after_submit_keeps_tail(engine, fake, run):
    cr_id = submitted_now(engine, fake, run)
    for _ in range(20):
        fake.fail_next("describe_db_instances", "Throttling")
    drive(run, fake, n=20, advance=700, aws=False)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row
    assert row["status_reason"].endswith(resize.STILL_NOW)


def test_watcher_rides_out_throttling_without_a_cap(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    for _ in range(30):
        fake.fail_next("describe_db_instances", "Throttling")
    drive(run, fake, n=30, advance=300)
    assert cr_row(engine, cr_id)["status"] == "scheduled"
    fake.apply_pending("pg-1")
    drive(run, fake, n=3, advance=300)
    assert cr_row(engine, cr_id)["status"] == "succeeded"


def test_watcher_permanent_read_error_keeps_tail(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    fake.fail_next("describe_db_instances", "AccessDenied")
    drive(run, fake, n=3, advance=300)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row
    assert row["status_reason"].startswith("AccessDenied")
    assert row["status_reason"].endswith(resize.STILL_WINDOW)


def test_terminal_cancel_progress_has_no_active_or_pending(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    cancel(engine, cr_id)
    drive(run, fake, n=5)
    row = cr_row(engine, cr_id)
    assert row["status"] == "cancelled"
    assert not {"active", "pending"} & set(states(row).values()), row["progress"]


def test_applied_first_progress_all_done(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    fake.apply_pending("pg-1")
    cancel(engine, cr_id)
    drive(run, fake, n=5)
    row = cr_row(engine, cr_id)
    assert states(row) == {"pre_snapshot": "done", "scheduled": "done", "applied": "done"}


def test_cancel_pending_replaced_outside_fails(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    cancel(engine, cr_id)
    fake.instances["pg-1"]["PendingModifiedValues"] = {"DBInstanceClass": "db.t4g.medium"}
    drive(run, fake, n=5)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row
    assert row["status_reason"].startswith("the pending change was replaced outside DB Ops")


def test_direct_cancel_during_pre_snapshot_names_kept_snapshot(engine, fake, run):
    pg1(fake)
    cr_id = start(engine, mode="next_window")
    run(0)
    assert cancel(engine, cr_id) == "cancelled"
    row = cr_row(engine, cr_id)
    assert f"dbops-pre-{cr_id.lower()}-202611201005" in row["status_reason"] and "kept" in row["status_reason"]
    assert not {"active", "pending"} & set(states(row).values()), row["progress"]


# --- fix round 2 ---------------------------------------------------------------------------------------------


def test_rds_client_timeouts_bound_one_call():
    from executor import aws
    client = aws.rds_client_factory()("us-east-1")
    cfg = client.meta.config
    assert (cfg.connect_timeout, cfg.read_timeout) == (aws.CONNECT_TIMEOUT_S, aws.READ_TIMEOUT_S) == (10, 30)
    assert cfg.retries["total_max_attempts"] == aws.MAX_ATTEMPTS == 3
    assert aws.CALL_BOUND_S == aws.MAX_ATTEMPTS * (aws.CONNECT_TIMEOUT_S + aws.READ_TIMEOUT_S) + (
        aws.MAX_ATTEMPTS - 1) * aws.MAX_BACKOFF_S
    assert resize.SETTLE_MARGIN_S >= aws.CALL_BOUND_S


def test_lease_renewed_right_before_modify_so_settle_covers_the_call(engine, fake, run, settings, monkeypatch):
    """Slow reads before the modify must not eat into the cancel's settle window: the lease is renewed right
    before the call, so a cancel landing during it waits at least the call bound past the call's start."""
    from executor import aws
    pg1(fake)
    cr_id = start(engine, mode="next_window")
    drive(run, fake, n=2)  # snapshot available; the modify is next
    clock = {"now": run.clock["now"] + timedelta(seconds=60)}
    real_describe = fake.describe_db_instances

    def slow_describe(**kw):
        clock["now"] += timedelta(seconds=500)  # each read takes long
        return real_describe(**kw)

    seen = {}

    def in_flight(**kw):
        seen["call_at"] = clock["now"]
        cancel(engine, cr_id, now=clock["now"])  # lands while the call is in flight
        raise SystemExit

    monkeypatch.setattr(fake, "describe_db_instances", slow_describe)
    monkeypatch.setattr(fake, "modify_db_instance", in_flight)
    job = jobs.claim(engine, "w1", clock["now"])
    with pytest.raises(SystemExit):
        tick(engine, job, view=RdsView(lambda r: fake), factory=lambda r: fake, settings=settings,
             now=clock["now"], clock=lambda: clock["now"])
    cancel_job = next(j for j in job_rows(engine, cr_id) if j["kind"] == "cancel")
    settle = datetime.fromisoformat(cancel_job["step_state"]["states"][0]["settle_until"])
    assert settle - seen["call_at"] >= timedelta(seconds=aws.CALL_BOUND_S)


def test_lease_lost_before_modify_stops_without_calling(engine, fake, run, settings, monkeypatch):
    pg1(fake)
    cr_id = start(engine, mode="next_window")
    drive(run, fake, n=2)
    real_describe = fake.describe_db_instances

    def cancel_during_read(**kw):
        if not job_rows(engine, cr_id)[0]["step_state"].get("states", [{}, {}])[1].get("begun"):
            return real_describe(**kw)
        if cr_row(engine, cr_id)["status"] == "scheduled" and len(job_rows(engine, cr_id)) == 1:
            with engine.begin() as conn:  # the lease is revoked while begin() reads
                conn.execute(sa.update(jobs_t).where(jobs_t.c.cr_id == cr_id).values(
                    lease_owner=None, lease_until=None, status="failed"))
        return real_describe(**kw)

    monkeypatch.setattr(fake, "describe_db_instances", cancel_during_read)
    run(60)
    assert calls(fake, "modify_db_instance") == []


def test_reword_tail_once_modify_begun_even_if_not_submitted():
    from executor.engine import Failed as F
    cr = {"approval": {"mode": "next_window"}}
    out = resize.reword(cr, [{}, {"begun": True}], 1, F("ReadTimeoutError: AWS took too long to answer.", "x"))
    assert out.endswith(resize.STILL_WINDOW)
    assert resize.reword(cr, [{}, {}], 1, F("boom", "x")) == "boom"


@pytest.mark.parametrize("code", ["replaced_outside", "changed_outside"])
def test_outside_changes_get_no_tail(code):
    from executor.engine import Failed as F
    cr = {"approval": {"mode": "next_window"}}
    assert resize.reword(cr, [{}, {"begun": True, "modify_submitted": True}], 1, F("x outside", code)) == "x outside"
    assert resize.cancel_reword([{}], 0, F("x outside", code)) == "x outside"


def test_watcher_class_changed_outside_has_no_tail(engine, fake, run):
    cr_id = schedule(engine, fake, run)
    fake.instances["pg-1"].pop("PendingModifiedValues")
    fake.instances["pg-1"]["DBInstanceClass"] = "db.t4g.medium"
    drive(run, fake, n=3, advance=300)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed" and "outside DB Ops" in row["status_reason"]
    assert "may still apply" not in row["status_reason"]


def test_direct_cancel_snapshot_only_begun_may_have_been_kept(engine, fake, run, monkeypatch):
    pg1(fake)
    cr_id = start(engine, mode="next_window")
    monkeypatch.setattr(resize, "take_snapshot", lambda *a: (_ for _ in ()).throw(SystemExit))
    with pytest.raises(SystemExit):
        run(0)  # begun committed, the create may or may not have reached AWS
    cancel(engine, cr_id)
    row = cr_row(engine, cr_id)
    assert f"dbops-pre-{cr_id.lower()}-202611201005 may have been kept" in row["status_reason"]


def test_end_progress_raising_does_not_wedge_the_end(engine, fake, run, monkeypatch):
    pg1(fake)
    cr_id = start(engine)
    monkeypatch.setattr(resize, "end_progress", _boom)
    drive(run, fake)
    assert cr_row(engine, cr_id)["status"] == "succeeded"
