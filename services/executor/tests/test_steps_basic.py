"""The tag, snapshot and delete-snapshot steps, driven end to end through tick on FakeRds."""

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
from executor.steps import snapshot, tags  # noqa: F401  (registers the plans)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent_api" / "tests"))
from cr_helpers import add_cr, db, snapshot_fields, tags_fields

T0 = datetime(2026, 11, 20, 10, 5, 30, tzinfo=UTC)
KEY, VAL = "dbops:managed", "true"
SNAP = "dbops-pg-1-202611201005"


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


def start(engine, fields, lock="us-east-1/instance/pg-1") -> str:
    cr = add_cr(engine, fields)
    with engine.begin() as conn:
        row = crs.get_cr(conn, cr["id"])
        progress = [{"step": s, "state": "pending", "at": None} for s in crs.STEPS[fields["change_type"]]]
        progress[0].update(state="active", at=iso(T0))
        crs.update_cr(conn, cr["id"], {"status": "executing", "lock_key": lock, "progress": progress},
                      expect_version=row["version"])
        jobs.enqueue(conn, cr["id"], "execute", now=T0)
    return cr["id"]


def drain(run, n=40, advance=0):
    for _ in range(n):
        if run(advance) is None:
            return


def cr_row(engine, cr_id):
    with engine.connect() as conn:
        return crs.get_cr(conn, cr_id)


def audits(engine, cr_id, action):
    with engine.connect() as conn:
        rows = audit.query_audit(conn, limit=200)["items"]
    return [r for r in reversed(rows) if r["change_request_id"] == cr_id and r["action"] == action]


def ops(fake):
    return [op for op, _ in fake.calls if not op.startswith(("describe_", "list_"))]


def tag_cr(engine, before, after):
    diff = [{"field": f"tag:{k}", "before": before.get(k), "after": after.get(k)}
            for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)]
    return start(engine, tags_fields(params={"before": before, "after": after}, diff=diff))


def test_tags_add_change_remove_then_verified(engine, fake, run):
    inst = fake.add_instance("pg-1", tags={KEY: VAL, "env": "dev", "owner": "ann", "keep": "1"})
    before = {KEY: VAL, "env": "dev", "owner": "ann", "keep": "1"}
    after = {KEY: VAL, "env": "prod", "team": "data", "keep": "1"}
    cr_id = tag_cr(engine, before, after)
    drain(run)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert fake.tags[inst["DBInstanceArn"]] == after
    adds = [kw for op, kw in fake.calls if op == "add_tags_to_resource"]
    rems = [kw for op, kw in fake.calls if op == "remove_tags_from_resource"]
    assert len(adds) == 1 and {t["Key"]: t["Value"] for t in adds[0]["Tags"]} == {"env": "prod", "team": "data"}
    assert len(rems) == 1 and rems[0]["TagKeys"] == ["owner"]
    assert ops(fake).index("add_tags_to_resource") < ops(fake).index("remove_tags_from_resource")


def test_tags_never_touch_scope_key(engine, fake, run):
    fake.add_instance("pg-1", tags={KEY: VAL, "env": "dev"})
    cr_id = tag_cr(engine, {KEY: VAL, "env": "dev"}, {KEY: VAL, "env": "prod"})
    drain(run)
    assert cr_row(engine, cr_id)["status"] == "succeeded"
    sent = [t["Key"] for op, kw in fake.calls if op == "add_tags_to_resource" for t in kw["Tags"]]
    assert sent == ["env"]
    assert not any(op == "remove_tags_from_resource" for op, _ in fake.calls)


def test_tags_verify_mismatch_fails(engine, fake, run, monkeypatch):
    inst = fake.add_instance("pg-1", tags={KEY: VAL, "env": "dev"})
    cr_id = tag_cr(engine, {KEY: VAL, "env": "dev"}, {KEY: VAL, "env": "prod"})
    run()  # applying begin
    run()  # applying poll -> done
    fake.tags[inst["DBInstanceArn"]]["env"] = "someone-else"  # changed behind our back
    drain(run)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed"
    assert "env" in row["status_reason"]


def test_tags_unrelated_change_during_run_is_reported_not_failed(engine, fake, run):
    """I-3 (spec 7.3 wins over 7.4): only the diff's keys are verified; other differences go in the message."""
    inst = fake.add_instance("pg-1", tags={KEY: VAL, "env": "dev", "owner": "ann"})
    cr_id = tag_cr(engine, {KEY: VAL, "env": "dev", "owner": "ann"}, {KEY: VAL, "env": "prod", "owner": "ann"})
    run()  # applying begin
    run()  # applying poll -> done
    fake.tags[inst["DBInstanceArn"]]["team"] = "data"  # someone else, unrelated keys
    fake.tags[inst["DBInstanceArn"]]["owner"] = "bob"
    drain(run)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert row["result"]["message"] == ("Tags on pg-1 now match the request. Tags outside this change differ from "
                                        "the request (changed outside DB Ops): owner, team")


def test_tags_rollback_after_unrelated_tag_change_succeeds(engine, fake, run):
    """A rollback CR re-applies the old values of its diff keys even though other tags moved on since."""
    inst = fake.add_instance("pg-1", tags={KEY: VAL, "env": "prod", "team": "data"})
    cr_id = tag_cr(engine, {KEY: VAL, "env": "prod"}, {KEY: VAL, "env": "dev"})  # params know nothing of team
    drain(run)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded", row
    assert fake.tags[inst["DBInstanceArn"]] == {KEY: VAL, "env": "dev", "team": "data"}
    assert "team" in row["result"]["message"]


def test_tags_verify_removed_key_back_fails(engine, fake, run):
    inst = fake.add_instance("pg-1", tags={KEY: VAL, "env": "dev", "owner": "ann"})
    cr_id = tag_cr(engine, {KEY: VAL, "env": "dev", "owner": "ann"}, {KEY: VAL, "env": "dev"})
    run()
    run()
    fake.tags[inst["DBInstanceArn"]]["owner"] = "ann"  # put back behind our back
    drain(run)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed"
    assert "owner" in row["status_reason"]


def test_snapshot_instance_and_cluster_kinds(engine, fake, run):
    fake.add_instance("pg-1", tags={KEY: VAL})
    fake.add_cluster("aur-1", tags={KEY: VAL})
    inst_id = start(engine, snapshot_fields("instance", "pg-1"))
    drain(run, n=3)  # begin, poll, wait
    fake.advance()
    drain(run, advance=30)
    row = cr_row(engine, inst_id)
    assert row["status"] == "succeeded", row
    arn = fake.snapshots[SNAP]["DBSnapshotArn"]
    assert arn in row["result"]["message"]
    assert fake.tags[arn] == {"dbops:cr": inst_id, "dbops:created-by": "executor"}
    assert [op for op in ops(fake)] == ["create_db_snapshot"]

    cname = "dbops-aur-1-202611201005"
    cl_id = start(engine, snapshot_fields("cluster", "aur-1"), lock="us-east-1/cluster/aur-1")
    drain(run, n=3)
    fake.advance()
    drain(run, advance=30)
    row = cr_row(engine, cl_id)
    assert row["status"] == "succeeded", row
    carn = fake.cluster_snapshots[cname]["DBClusterSnapshotArn"]
    assert carn in row["result"]["message"]
    assert fake.tags[carn] == {"dbops:cr": cl_id, "dbops:created-by": "executor"}
    assert "create_db_cluster_snapshot" in ops(fake)


def test_snapshot_adopts_existing_tagged_after_crash(engine, fake, run):
    fake.add_instance("pg-1", tags={KEY: VAL})
    cr_id = start(engine, snapshot_fields())
    run()  # begin: creates
    # crash simulation: forget that begin returned
    with engine.begin() as conn:
        row = conn.execute(sa.select(jobs_t).where(jobs_t.c.cr_id == cr_id)).one()._mapping
        st = dict(row["step_state"])
        st["states"][0].pop("called")
        conn.execute(sa.update(jobs_t).where(jobs_t.c.cr_id == cr_id).values(step_state=st))
    fake.advance()
    drain(run, advance=30)
    assert cr_row(engine, cr_id)["status"] == "succeeded"
    assert ops(fake).count("create_db_snapshot") == 1


def test_snapshot_untagged_existing_is_name_collision(engine, fake, run):
    fake.add_instance("pg-1", tags={KEY: VAL})
    cr_id = start(engine, snapshot_fields())
    job_state = {"prechecked": True}
    with engine.begin() as conn:
        conn.execute(sa.update(jobs_t).where(jobs_t.c.cr_id == cr_id).values(step_state=job_state))
    fake.create_db_snapshot(DBInstanceIdentifier="pg-1", DBSnapshotIdentifier=SNAP, Tags=[])
    drain(run)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed" and "already exists" in row["status_reason"]


def test_snapshot_already_exists_race_adopts_or_collides(engine, fake, run):
    fake.add_instance("pg-1", tags={KEY: VAL})
    cr_id = start(engine, snapshot_fields())
    real = fake.create_db_snapshot

    def racing(**kw):  # someone else's create lands between our check and our call
        real(**{**kw, "Tags": [{"Key": "dbops:cr", "Value": cr_id}]})
        return real(**kw)

    fake.create_db_snapshot = racing
    drain(run, n=2)
    fake.advance()
    drain(run, advance=30)
    assert cr_row(engine, cr_id)["status"] == "succeeded"


def test_snapshot_timeout_fails_with_console_message(engine, fake, run, settings):
    fake.add_instance("pg-1", tags={KEY: VAL})
    cr_id = start(engine, snapshot_fields())
    drain(run, n=4, advance=30)  # still creating (never advanced)
    assert cr_row(engine, cr_id)["status"] == "executing"
    run.clock["now"] += timedelta(hours=settings.snapshot_timeout_h)
    drain(run, advance=30)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed"
    assert row["status_reason"] == "AWS is still creating the snapshot; check the console"


def test_snapshot_failed_status_fails(engine, fake, run):
    fake.add_instance("pg-1", tags={KEY: VAL})
    cr_id = start(engine, snapshot_fields())
    drain(run, n=3)
    fake.snapshots[SNAP]["Status"] = "failed"
    drain(run, advance=30)
    assert cr_row(engine, cr_id)["status"] == "failed"


def delete_fields(kind="instance", ident="pg-1", name="dbops-old-snap"):
    return tags_fields(change_type="delete_snapshot", database=db(ident, kind), summary=f"Delete {name}",
                       params={"snapshot_identifier": name, "snapshot_kind": kind},
                       diff=[{"field": "snapshot", "before": name, "after": None}])


@pytest.mark.parametrize("kind", ["instance", "cluster"])
def test_delete_snapshot_until_gone(engine, fake, run, kind):
    if kind == "instance":
        fake.add_instance("pg-1", tags={KEY: VAL})
        fake.snapshots["dbops-old-snap"] = {"DBSnapshotIdentifier": "dbops-old-snap", "DBInstanceIdentifier": "pg-1",
                                      "Engine": "postgres", "Status": "available", "SnapshotType": "manual",
                                      "DBSnapshotArn": fake._arn("snapshot", "dbops-old-snap")}
        fake.tags[fake.snapshots["dbops-old-snap"]["DBSnapshotArn"]] = {"dbops:created-by": "executor"}
        lock = "us-east-1/instance/pg-1"
    else:
        fake.add_cluster("aur-1", tags={KEY: VAL})
        fake.cluster_snapshots["dbops-old-snap"] = {
            "DBClusterSnapshotIdentifier": "dbops-old-snap", "DBClusterIdentifier": "aur-1", "Engine": "aurora-postgresql",
            "Status": "available", "SnapshotType": "manual",
            "DBClusterSnapshotArn": fake._arn("cluster-snapshot", "dbops-old-snap")}
        fake.tags[fake.cluster_snapshots["dbops-old-snap"]["DBClusterSnapshotArn"]] = {"dbops:created-by": "executor"}
        lock = "us-east-1/cluster/aur-1"
    cr_id = start(engine, delete_fields(kind, "pg-1" if kind == "instance" else "aur-1"), lock=lock)
    drain(run, n=4)
    assert cr_row(engine, cr_id)["status"] == "executing"  # still deleting
    fake.advance()
    drain(run, advance=30)
    assert cr_row(engine, cr_id)["status"] == "succeeded"
    assert ops(fake) == ["delete_db_snapshot" if kind == "instance" else "delete_db_cluster_snapshot"]


def test_delete_snapshot_already_gone_is_fine(engine, fake, run):
    fake.add_instance("pg-1", tags={KEY: VAL})
    cr_id = start(engine, delete_fields())
    with engine.begin() as conn:
        conn.execute(sa.update(jobs_t).where(jobs_t.c.cr_id == cr_id).values(step_state={"prechecked": True}))
    drain(run)
    assert cr_row(engine, cr_id)["status"] == "succeeded"
    assert ops(fake) == []


def test_each_aws_write_audited_with_request_id(engine, fake, run):
    inst = fake.add_instance("pg-1", tags={KEY: VAL, "env": "dev", "owner": "x"})
    cr_id = tag_cr(engine, {KEY: VAL, "env": "dev", "owner": "x"}, {KEY: VAL, "env": "prod"})
    drain(run)
    rows = audits(engine, cr_id, "aws.write")
    assert [r["tool"] for r in rows] == ["AddTagsToResource", "RemoveTagsFromResource"]
    for r in rows:
        assert r["user"] == "executor" and r["database"] == "pg-1"
        assert r["detail"].startswith(f"{inst['DBInstanceArn']}; request_id=fake-req-")

    fake.add_cluster("aur-1", tags={KEY: VAL})
    sid = start(engine, snapshot_fields("instance", "pg-1"))
    drain(run, n=3)
    [w] = audits(engine, sid, "aws.write")
    assert (w["tool"], w["detail"].startswith(f"{SNAP}; request_id=fake-req-")) == ("CreateDBSnapshot", True)


def _old_snap(fake, snap_tags):
    fake.add_instance("pg-1", tags={KEY: VAL})
    arn = fake._arn("snapshot", "dbops-old-snap")
    fake.snapshots["dbops-old-snap"] = {"DBSnapshotIdentifier": "dbops-old-snap", "DBInstanceIdentifier": "pg-1",
                                  "Engine": "postgres", "Status": "available", "SnapshotType": "manual",
                                  "DBSnapshotArn": arn}
    fake.tags[arn] = snap_tags


def _prechecked(engine, cr_id):
    with engine.begin() as conn:
        conn.execute(sa.update(jobs_t).where(jobs_t.c.cr_id == cr_id).values(step_state={"prechecked": True}))


def test_delete_snapshot_refuses_untagged_at_execution(engine, fake, run):
    _old_snap(fake, {"owner": "someone"})
    cr_id = start(engine, delete_fields())
    _prechecked(engine, cr_id)
    drain(run)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed"
    assert row["status_reason"] == "dbops-old-snap wasn't created by DB Ops; not deleting it"
    assert "delete_db_snapshot" not in ops(fake)


def test_delete_snapshot_timeout(engine, fake, run, settings):
    _old_snap(fake, {"dbops:created-by": "executor"})
    cr_id = start(engine, delete_fields())
    drain(run, n=4)
    assert cr_row(engine, cr_id)["status"] == "executing"
    run.clock["now"] += timedelta(hours=settings.snapshot_timeout_h)
    drain(run, advance=30)
    row = cr_row(engine, cr_id)
    assert row["status"] == "failed"
    assert row["status_reason"] == "AWS is still deleting the snapshot; check the console"


def test_tags_verify_ignores_scope_key(engine, fake, run):
    inst = fake.add_instance("pg-1", tags={KEY: VAL, "env": "dev"})
    cr_id = tag_cr(engine, {"env": "dev"}, {"env": "prod"})  # the CR's sets omit the scope tag
    drain(run)
    assert cr_row(engine, cr_id)["status"] == "succeeded"
    assert fake.tags[inst["DBInstanceArn"]][KEY] == VAL


def test_tags_verify_reports_outside_changes(engine, fake, run):
    inst = fake.add_instance("pg-1", tags={KEY: VAL, "env": "dev"})
    cr_id = tag_cr(engine, {"env": "dev"}, {"env": "prod"})
    run()
    run()
    fake.tags[inst["DBInstanceArn"]]["surprise"] = "1"
    drain(run)
    row = cr_row(engine, cr_id)
    assert row["status"] == "succeeded"  # final review I-3: reported, not failed (spec 7.3)
    assert "changed outside DB Ops" in row["result"]["message"] and "surprise" in row["result"]["message"]
