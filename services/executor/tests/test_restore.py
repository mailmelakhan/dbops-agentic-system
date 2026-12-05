"""The restore test (spec 7.4): restoring -> available -> verified -> cleaned_up, driven through tick on FakeRds."""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from botocore.exceptions import ClientError
from dbops_core import audit, crs, reports
from dbops_core.identity import Caller, Role
from dbops_core.schema import jobs as jobs_t
from executor import decisions, jobs, restore_report
from executor.aws import RdsView
from executor.engine import TICK_ERROR_LIMIT, Worker, tick
from executor.steps import restore  # also registers the plans

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent_api" / "tests"))
from cr_helpers import add_cr, db, restore_fields

T0 = datetime(2026, 11, 20, 10, 5, 30, tzinfo=UTC)
LATER = T0 + timedelta(hours=1)  # an event time after restoring started
KEY, VAL = "dbops:managed", "true"
TEMP = "restoretest-pg-1-202611201005"
CTEMP = "restoretest-aurora-1-202611201005"
OURS = {"dbops:cr", "dbops:created-by", "dbops:restore-test"}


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


def source_instance(fake):
    fake.add_instance("pg-1", tags={KEY: VAL}, subnet_group="app-subnets", security_groups=["sg-a", "sg-b"])
    fake.add_snapshot("s1", "pg-1", tags={KEY: VAL})


def source_cluster(fake):
    fake.add_cluster("aurora-1", tags={KEY: VAL}, subnet_group="aurora-subnets", security_groups=["sg-c"],
                     engine_version="16.6")
    fake.add_instance("aurora-1-a", engine="aurora-postgresql", cluster="aurora-1", instance_class="db.r6g.large")
    fake.add_snapshot("cs1", "aurora-1", kind="cluster", tags={KEY: VAL})


def start(engine, kind="instance") -> str:
    if kind == "cluster":
        fields = restore_fields(database=db("aurora-1", "cluster", "aurora-postgresql"),
                                summary="Restore-test aurora-1",
                                params={"source_snapshot": "cs1", "temporary_identifier": CTEMP,
                                        "instance_class": "db.t4g.medium"})
    else:
        fields = restore_fields()
    cr = add_cr(engine, fields)
    with engine.begin() as conn:
        row = crs.get_cr(conn, cr["id"])
        progress = [{"step": s, "state": "pending", "at": None} for s in crs.STEPS["restore_test"]]
        progress[0].update(state="active", at=iso(T0))
        crs.update_cr(conn, cr["id"], {"status": "executing", "progress": progress}, expect_version=row["version"])
        jobs.enqueue(conn, cr["id"], "execute", now=T0)
    return cr["id"]


def drive(run, fake, n=60, advance=60, aws=True):
    """Tick, letting AWS move one step after each tick."""
    for _ in range(n):
        run(advance)
        if aws:
            fake.advance()


def cr_row(engine, cr_id):
    with engine.connect() as conn:
        return crs.get_cr(conn, cr_id)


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


def report_text(engine, row, fmt="md"):
    with engine.connect() as conn:
        return reports.report_file(conn, row["result"]["report_id"], fmt)


def make_stuck(engine, fake, run):
    """A restore test whose cleanup fails four times in a row (the first try and three retries)."""
    for _ in range(4):
        fake.fail_next("delete_db_instance", "AccessDenied")
    cr_id = start(engine)
    drive(run, fake, n=40, advance=1000)
    return cr_id


# --- the happy paths -----------------------------------------------------------------------------------------


def test_restore_instance_passes_and_cleans_up_succeeded(engine, fake, run):
    source_instance(fake)
    cr_id = start(engine)
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert row["lock_key"] is None and row["status_reason"] is None
    assert states(row) == {"restoring": "done", "available": "done", "verified": "done", "cleaned_up": "done"}
    assert row["result"]["outcome"] == "succeeded" and row["result"]["test_outcome"] == "passed"
    assert row["result"]["report_id"]
    assert writes(fake) == ["restore_db_instance_from_db_snapshot", "delete_db_instance"]
    restore_kw = calls(fake, "restore_db_instance_from_db_snapshot")[0]
    assert restore_kw["DBInstanceIdentifier"] == TEMP and restore_kw["DBSnapshotIdentifier"] == "s1"
    assert restore_kw["DBInstanceClass"] == "db.t4g.micro"
    assert {t["Key"]: t["Value"] for t in restore_kw["Tags"]} == {
        "dbops:cr": cr_id, "dbops:created-by": "executor", "dbops:restore-test": "true"}
    assert calls(fake, "delete_db_instance") == [
        {"DBInstanceIdentifier": TEMP, "SkipFinalSnapshot": True, "DeleteAutomatedBackups": True}]
    assert TEMP not in fake.instances and "pg-1" in fake.instances
    assert [a["tool"] for a in audits(engine, cr_id, "aws.write")] == [
        "RestoreDBInstanceFromDBSnapshot", "DeleteDBInstance"]
    assert [a["result"] for a in audits(engine, cr_id, "change.executed")] == ["ok"]


def test_restore_cluster_creates_cluster_then_instance_and_deletes_both(engine, fake, run):
    source_cluster(fake)
    cr_id = start(engine, "cluster")
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert writes(fake) == ["restore_db_cluster_from_snapshot", "create_db_instance", "delete_db_instance",
                            "delete_db_cluster"]
    tags = {"dbops:cr": cr_id, "dbops:created-by": "executor", "dbops:restore-test": "true"}
    cl_kw = calls(fake, "restore_db_cluster_from_snapshot")[0]
    assert cl_kw["DBClusterIdentifier"] == CTEMP and cl_kw["SnapshotIdentifier"] == "cs1"
    assert (cl_kw["Engine"], cl_kw["EngineVersion"]) == ("aurora-postgresql", "16.6")
    assert cl_kw["DeletionProtection"] is False
    assert {t["Key"]: t["Value"] for t in cl_kw["Tags"]} == tags
    inst_kw = calls(fake, "create_db_instance")[0]
    assert inst_kw["DBInstanceIdentifier"] == CTEMP and inst_kw["DBClusterIdentifier"] == CTEMP
    assert inst_kw["DBInstanceClass"] == "db.t4g.medium" and inst_kw["Engine"] == "aurora-postgresql"
    assert inst_kw["PubliclyAccessible"] is False
    assert {t["Key"]: t["Value"] for t in inst_kw["Tags"]} == tags
    assert calls(fake, "delete_db_instance") == [
        {"DBInstanceIdentifier": CTEMP, "SkipFinalSnapshot": True, "DeleteAutomatedBackups": True}]
    assert calls(fake, "delete_db_cluster") == [{"DBClusterIdentifier": CTEMP, "SkipFinalSnapshot": True}]
    assert CTEMP not in fake.clusters and CTEMP not in fake.instances and "aurora-1" in fake.clusters


def test_restore_uses_source_subnet_group_and_security_groups_not_public(engine, fake, run):
    source_instance(fake)
    cr_id = start(engine)
    drive(run, fake, n=3)
    kw = calls(fake, "restore_db_instance_from_db_snapshot")[0]
    assert kw["DBSubnetGroupName"] == "app-subnets" and kw["VpcSecurityGroupIds"] == ["sg-a", "sg-b"]
    assert (kw["PubliclyAccessible"], kw["MultiAZ"], kw["DeletionProtection"]) == (False, False, False)
    drive(run, fake)
    assert cr_row(engine, cr_id)["status"] == "succeeded"


def test_cluster_restore_uses_source_cluster_network(engine, fake, run):
    source_cluster(fake)
    start(engine, "cluster")
    drive(run, fake, n=3)
    kw = calls(fake, "restore_db_cluster_from_snapshot")[0]
    assert kw["DBSubnetGroupName"] == "aurora-subnets" and kw["VpcSecurityGroupIds"] == ["sg-c"]


# --- failures always clean up --------------------------------------------------------------------------------


def test_restore_failing_at_restoring_still_runs_cleanup_final_failed_with_report(engine, fake, run):
    source_instance(fake)
    fake.fail_next("restore_db_instance_from_db_snapshot", "InsufficientDBInstanceCapacity")
    cr_id = start(engine)
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row
    assert row["lock_key"] is None
    assert "InsufficientDBInstanceCapacity" in row["status_reason"]
    assert states(row) == {"restoring": "failed", "available": "pending", "verified": "pending", "cleaned_up": "done"}
    assert row["result"]["outcome"] == "failed" and row["result"]["test_outcome"] == "failed"
    assert row["result"]["cleanup"] == "cleaned"
    md = report_text(engine, row)
    assert "failed" in md and "InsufficientDBInstanceCapacity" in md
    assert [a["result"] for a in audits(engine, cr_id, "change.failed")] == ["error"]


def test_restore_failing_after_create_deletes_the_instance(engine, fake, run):
    source_instance(fake)
    cr_id = start(engine)
    run()  # restoring begin: the restore call
    fake.instances[TEMP]["DBInstanceStatus"] = "incompatible-restore"
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed" and "incompatible-restore" in row["status_reason"]
    assert states(row)["available"] == "failed" and states(row)["cleaned_up"] == "done"
    assert TEMP not in fake.instances


def test_restore_timeout_fails_then_cleans_up(engine, fake, run, settings):
    source_instance(fake)
    cr_id = start(engine)
    for _ in range(20):  # AWS never finishes the restore
        run(600)
        if states(cr_row(engine, cr_id))["cleaned_up"] == "active":
            break
    row = cr_row(engine, cr_id)
    assert states(row)["available"] == "failed", row["progress"]
    failed_at = datetime.fromisoformat(next(p["at"] for p in row["progress"] if p["step"] == "available"))
    assert failed_at - T0 >= timedelta(minutes=settings.restore_timeout_min)
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed" and str(settings.restore_timeout_min) in row["status_reason"]
    assert TEMP not in fake.instances
    assert calls(fake, "delete_db_instance")


@pytest.mark.parametrize("categories,outcome", [(["failure"], "failed"), (["recovery"], "passed"),
                                                (["restoration"], "passed"), ([], "passed")])
def test_failure_event_marks_test_failed(engine, fake, run, categories, outcome):
    source_instance(fake)
    cr_id = start(engine)
    fake.add_event(TEMP, "db-instance", "Something happened", categories, date=LATER)
    fake.add_event(TEMP, "db-instance", "An old event", ["failure"], date=T0 - timedelta(days=1))  # before restoring
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["result"]["test_outcome"] == outcome
    assert row["status"] == ("succeeded" if outcome == "passed" else "failed")
    assert TEMP not in fake.instances
    if outcome == "failed":
        assert "Something happened" in row["status_reason"]
        assert states(row)["verified"] == "done"  # the step ran; the test failed
    md = report_text(engine, row)
    assert "Something happened" in md and "An old event" not in md


def test_cluster_failure_event_marks_test_failed(engine, fake, run):
    source_cluster(fake)
    cr_id = start(engine, "cluster")
    fake.add_event(CTEMP, "db-cluster", "Cluster can't be created", ["failure"], date=LATER)
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed" and row["result"]["test_outcome"] == "failed"
    assert CTEMP not in fake.clusters


def test_cleanup_three_failures_failed_cleanup_pending(engine, fake, run):
    source_instance(fake)
    for _ in range(4):
        fake.fail_next("delete_db_instance", "AccessDenied")
    cr_id = start(engine)
    waits = []
    for _ in range(40):
        before = len(calls(fake, "delete_db_instance"))
        job = run(1000)
        fake.advance()
        if job is not None and len(calls(fake, "delete_db_instance")) > before:
            with engine.connect() as conn:
                nxt = conn.execute(sa.select(jobs_t.c.next_run_at).where(jobs_t.c.id == job["id"])).scalar()
            waits.append((nxt.replace(tzinfo=UTC) - run.clock["now"]).total_seconds())
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed_cleanup_pending", row
    assert row["lock_key"] is None
    assert len(calls(fake, "delete_db_instance")) == 4
    assert waits[:3] == [60, 300, 900]
    assert states(row)["cleaned_up"] == "failed"
    assert row["result"]["cleanup"] == "stuck" and row["result"]["test_outcome"] == "passed"
    assert TEMP in row["status_reason"] and "AccessDenied" in row["status_reason"]
    assert [a["result"] for a in audits(engine, cr_id, "change.cleanup_failed")] == ["error"]
    assert TEMP in fake.instances  # still there: a person has to look
    cleanup_steps = [a for a in audits(engine, cr_id, "change.step") if a["detail"].startswith("cleaned_up")]
    assert [a["result"] for a in cleanup_steps] == ["error"]  # stuck is not a successful step
    assert "stuck" in report_text(engine, row)


def test_cleanup_never_deletes_resources_it_did_not_create(engine, fake, run):
    source_instance(fake)
    cr_id = start(engine)
    run()  # restoring begin
    fake.advance()
    fake.tags[fake.instances[TEMP]["DBInstanceArn"]]["dbops:cr"] = "CR-9999"  # someone else's now
    fake.instances[TEMP]["DBInstanceStatus"] = "failed"
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed"
    assert calls(fake, "delete_db_instance") == []
    assert TEMP in fake.instances
    assert "wasn't created by this change" in row["result"]["cleanup_detail"]


def test_restoring_collides_with_untagged_existing_instance(engine, fake, run):
    source_instance(fake)
    fake.fail_next("restore_db_instance_from_db_snapshot", "DBInstanceAlreadyExists")
    cr_id = start(engine)
    run()  # precheck passes; then someone creates the name before our call lands
    row = cr_row(engine, cr_id)
    assert states(row)["restoring"] == "failed"


# --- retry cleanup -------------------------------------------------------------------------------------------


def test_retry_cleanup_privileged_only(engine, fake, run, client):
    source_instance(fake)
    cr_id = make_stuck(engine, fake, run)
    assert cr_row(engine, cr_id)["status"] == "failed_cleanup_pending"
    r = client("geeta").post(f"/change-requests/{cr_id}/retry-cleanup")
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden_role"
    assert [a["result"] for a in audits(engine, cr_id, "change.retry_denied")] == ["denied"]
    assert cr_row(engine, cr_id)["status"] == "failed_cleanup_pending"
    r = client("lakhan").post(f"/change-requests/{cr_id}/retry-cleanup")
    assert r.status_code == 202 and r.json() == {"status": "failed_cleanup_pending"}
    assert [a["user"] for a in audits(engine, cr_id, "change.cleanup_retry")] == ["lakhan"]
    assert states(cr_row(engine, cr_id))["cleaned_up"] == "active"
    r = client("lakhan").post(f"/change-requests/{cr_id}/retry-cleanup")  # already running
    assert r.status_code == 409
    run.clock["now"] = datetime.now(UTC)  # the app's clock is the real one; the job is due from then
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert row["lock_key"] is None and states(row)["cleaned_up"] == "done"
    assert row["result"]["cleanup"] == "cleaned"
    assert TEMP not in fake.instances
    actions = [a["action"] for a in audits(engine, cr_id) if a["action"].startswith("change.cleanup")]
    assert actions == ["change.cleanup_failed", "change.cleanup_retry", "change.cleanup_retried"]
    assert "change.executed" not in [a["action"] for a in audits(engine, cr_id)]
    assert "retr" in report_text(engine, row).lower()


def test_retry_cleanup_refused_outside_failed_cleanup_pending(engine, client):
    cr = add_cr(engine, restore_fields(), status="failed")
    r = client("lakhan").post(f"/change-requests/{cr['id']}/retry-cleanup")
    assert r.status_code == 409 and r.json()["error"]["code"] == "invalid_state"


def test_retry_cleanup_after_failed_test_ends_failed(engine, fake, run):
    source_instance(fake)
    fake.add_event(TEMP, "db-instance", "Restore failed", ["failure"], date=LATER)
    cr_id = make_stuck(engine, fake, run)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed_cleanup_pending" and row["result"]["test_outcome"] == "failed"
    with engine.begin() as conn:
        status = decisions.retry_cleanup(conn, cr_id, Caller("ankit", Role.PRIVILEGED), run.clock["now"])
    assert status == "failed_cleanup_pending"
    with engine.connect() as conn:
        kinds = [r.kind for r in conn.execute(sa.select(jobs_t.c.kind).where(jobs_t.c.cr_id == cr_id))]
    assert kinds == ["execute", "cleanup_retry"]
    drive(run, fake)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row
    assert row["result"]["test_outcome"] == "failed" and row["result"]["cleanup"] == "cleaned"
    assert "Restore failed" in row["status_reason"]
    assert TEMP not in fake.instances
    retried = audits(engine, cr_id, "change.cleanup_retried")
    assert len(retried) == 1 and retried[0]["result"] == "ok"
    assert len(calls(fake, "restore_db_instance_from_db_snapshot")) == 1  # only cleaned_up ran again


# --- the report ----------------------------------------------------------------------------------------------


def test_restore_report_contents(engine, fake, run):
    source_instance(fake)
    cr_id = start(engine)
    fake.add_event(TEMP, "db-instance", "Restored from snapshot s1", ["restoration"], date=LATER)
    drive(run, fake)
    row = cr_row(engine, cr_id)
    with engine.connect() as conn:
        meta = reports.get_report(conn, row["result"]["report_id"])
    assert meta["kind"] == "restore_test" and meta["created_by"] == "executor" and meta["status"] == "ready"
    assert meta["formats"] == ["csv", "md"]
    md, csv_text = report_text(engine, row, "md"), report_text(engine, row, "csv")
    for text in (md, csv_text):
        for needle in ("pg-1", "s1", "db.t4g.micro", TEMP, "restoring", "available", "verified", "cleaned_up",
                       "Restored from snapshot s1", "restoration", "passed", "cleaned"):
            assert needle in text, (needle, text)
        assert "2026-11-20T10:06:30" in text  # restoring's start (the first tick)


def test_restore_report_build_unit():
    cr = {"id": "CR-0007", "database": db("aurora-1", "cluster", "aurora-postgresql"),
          "params": {"source_snapshot": "cs1", "temporary_identifier": CTEMP, "instance_class": "db.t4g.medium"}}
    states = [
        {"started_at": "2026-11-20T10:00:00.000Z", "done_at": "2026-11-20T10:04:00.000Z"},
        {"started_at": "2026-11-20T10:04:00.000Z",
         "failed": {"reason": "The restore didn't finish within 60 minutes", "code": "timeout",
                    "at": "2026-11-20T11:00:00.000Z"}},
        {},
        {"started_at": "2026-11-20T11:00:00.000Z", "done_at": "2026-11-20T11:05:00.000Z", "cleanup": "cleaned",
         "cleanup_detail": "Deleted instance and cluster"},
    ]
    files = restore_report.build(cr, states)
    assert set(files) == {"md", "csv"}
    for text in files.values():
        assert "CR-0007" in text and "aurora-1" in text and "cs1" in text and CTEMP in text
        assert "2026-11-20T11:00:00.000Z" in text and "didn't finish within 60 minutes" in text
        assert "failed" in text and "cleaned" in text
    assert "| cleaned_up |" in files["md"]
    assert files["csv"].splitlines()[0].startswith("section,")


# --- fix round 1 ---------------------------------------------------------------------------------------------


class Crash(BaseException):
    """The process dies right after an AWS call, before the tick commits."""


def after(fake, op, exc):
    """Make `op` do its real work, then raise `exc` (a crash, or AWS saying the resource already exists)."""
    real = getattr(fake, op)

    def wrapped(**kw):
        real(**kw)
        setattr(fake, op, real)  # once
        raise exc

    setattr(fake, op, wrapped)


def exists(code):
    return ClientError({"Error": {"Code": code, "Message": "exists"}}, "Op")


def test_restoring_adopts_our_instance_after_a_crash(engine, fake, run):
    source_instance(fake)
    cr_id = start(engine)
    after(fake, "restore_db_instance_from_db_snapshot", Crash())
    with pytest.raises(Crash):
        run()
    drive(run, fake, advance=200)  # the lease expires; begin() runs again and finds our instance
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert len(calls(fake, "restore_db_instance_from_db_snapshot")) == 1
    assert TEMP not in fake.instances


def test_restoring_adopts_our_instance_on_already_exists(engine, fake, run):
    source_instance(fake)
    cr_id = start(engine)
    after(fake, "restore_db_instance_from_db_snapshot", exists("DBInstanceAlreadyExists"))
    drive(run, fake)
    assert cr_row(engine, cr_id)["status"] == "succeeded"
    assert len(calls(fake, "restore_db_instance_from_db_snapshot")) == 1


@pytest.mark.parametrize("exc", [Crash(), exists("DBInstanceAlreadyExists")], ids=["crash", "already_exists"])
def test_cluster_member_adopted_when_ours(engine, fake, run, exc):
    source_cluster(fake)
    cr_id = start(engine, "cluster")
    after(fake, "create_db_instance", exc)
    for _ in range(60):
        try:
            run(200)
        except Crash:
            pass
        fake.advance()
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert len(calls(fake, "create_db_instance")) == 1
    assert CTEMP not in fake.instances and CTEMP not in fake.clusters


def test_cluster_member_not_ours_collides(engine, fake, run):
    source_cluster(fake)
    cr_id = start(engine, "cluster")
    run()  # cluster restore call
    fake.advance()
    fake.add_instance(CTEMP, engine="aurora-postgresql", cluster=CTEMP)  # someone else's, untagged
    drive(run, fake, n=120, advance=120)  # cleanup waits out "has members" until its deadline, then retries
    row = cr_row(engine, cr_id)
    assert states(row)["restoring"] == "failed"
    assert calls(fake, "create_db_instance") == []
    assert calls(fake, "delete_db_instance") == [] and CTEMP in fake.instances  # never touched
    # our cluster can't be deleted while someone else's instance is in it: a person has to look
    assert row["status"] == "failed_cleanup_pending" and "wasn't created by this change" in row["status_reason"]


def test_cleanup_waits_for_a_creating_cluster_after_timeout(engine, fake, run, settings):
    source_cluster(fake)
    cr_id = start(engine, "cluster")
    for _ in range(20):  # AWS never finishes the cluster restore
        run(600)
        if states(cr_row(engine, cr_id))["cleaned_up"] == "active":
            break
    assert states(cr_row(engine, cr_id))["restoring"] == "failed"
    for _ in range(5):  # cleanup waits; the cluster is still creating
        run(30)
    assert calls(fake, "delete_db_cluster") == []
    drive(run, fake, advance=30)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row  # the test failed (timeout), cleanup finished
    assert row["result"]["cleanup"] == "cleaned"
    assert CTEMP not in fake.clusters
    assert len(calls(fake, "delete_db_cluster")) == 1


def test_cleanup_invalid_state_is_waited_out_not_counted(engine, fake, run):
    source_instance(fake)
    for _ in range(6):  # more than the retry budget
        fake.fail_next("delete_db_instance", "InvalidDBInstanceState")
    cr_id = start(engine)
    drive(run, fake, advance=30)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert len(calls(fake, "delete_db_instance")) == 7


def test_cleanup_invalid_state_past_the_deadline_counts(engine, fake, run, settings):
    source_instance(fake)
    for _ in range(40):
        fake.fail_next("delete_db_instance", "InvalidDBInstanceState")
    cr_id = start(engine)
    drive(run, fake, n=80, advance=300)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed_cleanup_pending", row
    assert "InvalidDBInstanceState" in row["status_reason"]


def test_cleanup_failures_counted_in_a_row(engine, fake, run):
    source_cluster(fake)
    for _ in range(3):
        fake.fail_next("delete_db_instance", "AccessDenied")
        fake.fail_next("delete_db_cluster", "AccessDenied")
    cr_id = start(engine, "cluster")
    drive(run, fake, n=80, advance=1000)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row  # 3 + 3 failures, never 4 in a row
    assert CTEMP not in fake.clusters


def worker(engine, fake, settings, clock):
    return Worker(engine, view=RdsView(lambda r: fake), factory=lambda r: fake, settings=settings, owner="w1",
                  clock=lambda: clock["now"], sleep=lambda s: None)


def work(w, fake, clock, n=60, advance=61):
    for _ in range(n):
        clock["now"] += timedelta(seconds=advance)
        w.run_once()
        fake.advance()


def test_repeated_tick_errors_after_restoring_began_end_failed_cleanup_pending(engine, fake, settings,
                                                                              monkeypatch):
    source_instance(fake)
    cr_id = start(engine)
    monkeypatch.setattr(restore.restore_report, "build", lambda cr, states: 1 / 0)  # finish always raises
    clock = {"now": T0}
    work(worker(engine, fake, settings, clock), fake, clock)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed_cleanup_pending", row
    assert row["lock_key"] is None
    assert "temporary" in row["status_reason"] and TEMP in row["status_reason"]
    assert row["result"]["cleanup"] == "stuck" and row["result"]["outcome"] == "failed"
    assert states(row)["cleaned_up"] == "failed"
    assert [a["result"] for a in audits(engine, cr_id, "change.cleanup_failed")] == ["error"]
    assert audits(engine, cr_id, "change.failed") == []


def test_repeated_tick_errors_before_any_write_stay_failed(engine, fake, settings, monkeypatch):
    source_instance(fake)
    cr_id = start(engine)
    monkeypatch.setattr(restore.Restoring, "begin", lambda self, ctx: None)  # nothing is ever created
    monkeypatch.setattr(restore.restore_report, "build", lambda cr, states: 1 / 0)
    with engine.begin() as conn:  # the job never reached restoring's begin
        conn.execute(sa.update(jobs_t).where(jobs_t.c.cr_id == cr_id).values(step_state={"tick_errors": 4}))
    clock = {"now": T0}
    w = worker(engine, fake, settings, clock)
    monkeypatch.setattr("executor.engine.plan_for", lambda cr, kind: 1 / 0)  # a broken builder, then the limit
    work(w, fake, clock, n=1)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed", row


def test_repeated_tick_errors_in_cleanup_retry_keep_failed_cleanup_pending(engine, fake, run, settings,
                                                                           monkeypatch):
    source_instance(fake)
    cr_id = make_stuck(engine, fake, run)
    before = cr_row(engine, cr_id)["result"]
    with engine.begin() as conn:
        decisions.retry_cleanup(conn, cr_id, Caller("ankit", Role.PRIVILEGED), run.clock["now"])
    monkeypatch.setattr(restore.restore_report, "add_retry", lambda *a: 1 / 0)
    clock = {"now": run.clock["now"]}
    work(worker(engine, fake, settings, clock), fake, clock, n=TICK_ERROR_LIMIT + 10)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed_cleanup_pending", row
    assert row["result"]["report_id"] == before["report_id"]
    assert row["result"]["test_outcome"] == before["test_outcome"]
    assert audits(engine, cr_id, "change.failed") == []
    with engine.begin() as conn:  # a person can still retry
        assert decisions.retry_cleanup(conn, cr_id, Caller("ankit", Role.PRIVILEGED), clock["now"]) == \
            "failed_cleanup_pending"
