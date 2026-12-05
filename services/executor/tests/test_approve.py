import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from botocore.exceptions import MissingDependencyException
from dbops_core import audit, crs
from dbops_core.schema import jobs as jobs_t

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent_api" / "tests"))
from cr_helpers import add_cr, db, resize_fields, restore_fields, snapshot_fields, tags_fields

KEY, VAL = "dbops:managed", "true"
NOW_ISO = "2026-11-20T10:05:30.000Z"  # conftest APPROVE_NOW


def _audit(engine, cr_id, action=None):
    with engine.connect() as conn:
        rows = [r for r in audit.query_audit(conn, limit=200)["items"] if r["change_request_id"] == cr_id]
    return [r for r in rows if action is None or r["action"] == action]


def _cr(engine, cr_id):
    with engine.connect() as conn:
        return crs.get_cr(conn, cr_id)


def _jobs(engine, cr_id=None):
    with engine.connect() as conn:
        q = sa.select(jobs_t)
        if cr_id is not None:
            q = q.where(jobs_t.c.cr_id == cr_id)
        return [dict(r._mapping) for r in conn.execute(q)]


def resize(ident="pg-1", **over):
    fields = {"database": db(ident), "params": {"from_class": "db.t4g.micro", "to_class": "db.t4g.small"},
              "diff": [{"field": "instance_class", "before": "db.t4g.micro", "after": "db.t4g.small"}]}
    return resize_fields(**{**fields, **over})


def _approve(client, cr_id, user="lakhan", **body):
    return client(user).post(f"/change-requests/{cr_id}/approve", json={"mode": "now", **body})


def assert_nothing_written(engine, cr_id):
    row = _cr(engine, cr_id)
    assert row["status"] == "pending" and row["approval"] is None and row["lock_key"] is None
    assert _jobs(engine, cr_id) == []
    assert _audit(engine, cr_id, "change.approved") == []


@pytest.fixture
def pg1(fake):
    return fake.add_instance("pg-1", tags={KEY: VAL, "env": "dev"})


def test_approve_low_starts_executing_and_enqueues_job_contract_202(aws_client, engine, contract, pg1):
    cr = add_cr(engine, tags_fields())
    r = _approve(aws_client, cr["id"], mode="next_window")  # ignored for LOW
    assert r.status_code == 202, r.text
    contract.check("post", "/change-requests/{id}/approve", 202, r.json())
    assert r.json() == {"status": "executing"}
    row = _cr(engine, cr["id"])
    assert row["status"] == "executing"
    assert row["lock_key"] == "us-east-1/instance/pg-1"
    assert row["approval"] == {"decision": "approved", "decided_by": "lakhan", "decided_at": NOW_ISO,
                               "mode": "now", "override_reason": None, "reason": None}
    assert row["progress"] == [{"step": "applying", "state": "active", "at": NOW_ISO},
                               {"step": "done", "state": "pending", "at": None}]
    [job] = _jobs(engine, cr["id"])
    assert (job["kind"], job["step"], job["status"], job["step_state"]) == ("execute", 0, "active", {})
    assert job["lease_owner"] is None
    [approved] = _audit(engine, cr["id"], "change.approved")
    assert (approved["user"], approved["result"], approved["detail"]) == ("lakhan", "ok", "mode=now")
    assert approved["database"] == "pg-1"


def test_approve_high_next_window_returns_scheduled(aws_client, engine, pg1):
    cr = add_cr(engine, resize())
    r = _approve(aws_client, cr["id"], mode="next_window")
    assert r.status_code == 202, r.text
    assert r.json() == {"status": "scheduled"}
    row = _cr(engine, cr["id"])
    assert row["status"] == "scheduled"
    assert row["lock_key"] == "sched/us-east-1/instance/pg-1"
    assert row["approval"]["mode"] == "next_window" and row["approval"]["override_reason"] is None
    assert row["progress"] == [{"step": "pre_snapshot", "state": "active", "at": NOW_ISO},
                               {"step": "scheduled", "state": "pending", "at": None},
                               {"step": "applied", "state": "pending", "at": None}]
    assert [j["kind"] for j in _jobs(engine, cr["id"])] == ["execute"]
    assert [a["detail"] for a in _audit(engine, cr["id"], "change.approved")] == ["mode=next_window"]


def test_approve_high_now_outside_window_without_reason_422(aws_client, engine, pg1):
    cr = add_cr(engine, resize())
    for reason in (None, "   "):
        r = _approve(aws_client, cr["id"], override_reason=reason)
        assert r.status_code == 422 and r.json()["error"]["code"] == "window_override_reason_required"
    assert_nothing_written(engine, cr["id"])


def test_approve_high_now_uses_live_window_not_cr_copy(aws_client, engine, fake):
    fake.add_instance("pg-1", tags={KEY: VAL}, window="fri:10:00-fri:11:00")  # live: inside now
    cr = add_cr(engine, resize())  # CR copy says inside_now False
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 202, r.text
    assert _cr(engine, cr["id"])["approval"]["override_reason"] is None


def test_approve_high_now_outside_window_with_reason_records_override(aws_client, engine, pg1):
    cr = add_cr(engine, resize())
    r = _approve(aws_client, cr["id"], override_reason=" incident 42 ")
    assert r.status_code == 202, r.text
    assert r.json() == {"status": "executing"}
    row = _cr(engine, cr["id"])
    assert row["approval"]["mode"] == "now" and row["approval"]["override_reason"] == "incident 42"
    assert row["lock_key"] == "us-east-1/instance/pg-1"
    assert row["progress"][0] == {"step": "pre_snapshot", "state": "active", "at": NOW_ISO}
    assert [s["step"] for s in row["progress"]] == crs.STEPS["modify_instance_class"]
    assert [a["detail"] for a in _audit(engine, cr["id"], "change.approved")] == ["mode=now; override: incident 42"]


def test_approve_drifted_409_nothing_written(aws_client, engine, fake):
    fake.add_instance("pg-1", tags={KEY: VAL, "env": "prod"})  # the diff says before=dev
    cr = add_cr(engine, tags_fields())
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "drifted"
    assert_nothing_written(engine, cr["id"])


def test_approve_out_of_scope_409(aws_client, engine, fake):
    fake.add_instance("pg-1", tags={"env": "dev"})  # no scope tag
    cr = add_cr(engine, tags_fields())
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "out_of_scope"
    assert "pg-1" in r.json()["error"]["message"]
    assert_nothing_written(engine, cr["id"])


def test_approve_member_of_untagged_cluster_out_of_scope(aws_client, engine, fake):
    fake.add_cluster("aur")
    fake.add_instance("aur-1", engine="aurora-postgresql", cluster="aur", tags={KEY: VAL, "env": "dev"})
    cr = add_cr(engine, tags_fields(database=db("aur-1")))
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "out_of_scope"
    assert r.json()["error"]["message"] == (
        "aur-1 and its cluster aur must both be tagged dbops:managed=true before DB Ops can change this "
        "instance. Add the tags in AWS, then approve again.")


def test_approve_untagged_member_of_tagged_cluster_out_of_scope(aws_client, engine, fake):
    fake.add_cluster("aur", tags={KEY: VAL})
    fake.add_instance("aur-1", engine="aurora-postgresql", cluster="aur")
    cr = add_cr(engine, tags_fields(database=db("aur-1")))
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "out_of_scope"
    assert r.json()["error"]["message"].startswith("aur-1 and its cluster aur must both be tagged")


@pytest.mark.parametrize("op", ["describe_db_clusters", "list_tags_for_resource"])
def test_approve_aws_unavailable_502(aws_client, engine, fake, pg1, op):
    fake.fail_next(op, "Throttling")  # the scope read, then the drift read
    cr = add_cr(engine, tags_fields())
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 502 and r.json()["error"]["code"] == "aws_unavailable"
    assert_nothing_written(engine, cr["id"])


def test_approve_invalid_shape_409_audited_before_aws(aws_client, engine, fake, pg1):
    cr = add_cr(engine, tags_fields(database={**db(), "kind": "database"}))
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "invalid_request"
    assert "database.kind" in r.json()["error"]["message"]
    assert fake.calls == []
    assert_nothing_written(engine, cr["id"])
    [row] = _audit(engine, cr["id"], "change.approve_invalid")
    assert row["result"] == "error" and "database.kind" in row["detail"]


def test_approve_self_approval_403_audited_and_no_aws(aws_client, engine, fake, pg1):
    cr = add_cr(engine, tags_fields(requested_by="lakhan"))
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 403 and r.json()["error"]["code"] == "self_approval"
    assert [a["result"] for a in _audit(engine, cr["id"], "change.approve_denied")] == ["denied"]
    assert fake.calls == []
    assert_nothing_written(engine, cr["id"])


def test_approve_high_by_safe_write_403_forbidden_role(aws_client, engine, pg1):
    cr = add_cr(engine, resize(requested_by="amit"))
    r = _approve(aws_client, cr["id"], user="geeta")
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden_role"
    assert [a["result"] for a in _audit(engine, cr["id"], "change.approve_denied")] == ["denied"]


def test_approve_not_pending_409_and_unknown_404(aws_client, engine, pg1):
    cr = add_cr(engine, tags_fields(), status="rejected")
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "invalid_state"
    assert _approve(aws_client, "CR-9999").status_code == 404


def test_approve_bad_mode_422(aws_client, engine, pg1):
    cr = add_cr(engine, tags_fields())
    r = _approve(aws_client, cr["id"], mode="later")
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"


def test_approve_second_change_same_db_409_database_busy(aws_client, engine, pg1):
    first = add_cr(engine, tags_fields())
    second = add_cr(engine, snapshot_fields())
    assert _approve(aws_client, first["id"]).status_code == 202
    r = _approve(aws_client, second["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "database_busy"
    assert r.json()["error"]["message"] == f"pg-1 already has a change in progress ({first['id']})"
    assert_nothing_written(engine, second["id"])


def test_lock_key_is_case_insensitive(aws_client, engine, pg1):
    first = add_cr(engine, tags_fields())
    second = add_cr(engine, snapshot_fields(database=db("PG-1")))
    assert _approve(aws_client, first["id"]).status_code == 202
    r = _approve(aws_client, second["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "database_busy"


def test_scheduled_resize_refuses_another_resize_of_same_instance_but_allows_tags(aws_client, engine, pg1):
    scheduled = add_cr(engine, resize())
    again = add_cr(engine, resize())
    tags = add_cr(engine, tags_fields())
    assert _approve(aws_client, scheduled["id"], mode="next_window").status_code == 202
    for mode in ("now", "next_window"):
        r = _approve(aws_client, again["id"], mode=mode, override_reason="urgent")
        assert r.status_code == 409 and r.json()["error"]["code"] == "database_busy"
        assert scheduled["id"] in r.json()["error"]["message"]
    assert_nothing_written(engine, again["id"])
    assert _approve(aws_client, tags["id"]).status_code == 202


def test_running_tag_change_blocks_resize(aws_client, engine, pg1):
    tags = add_cr(engine, tags_fields())
    sized = add_cr(engine, resize())
    assert _approve(aws_client, tags["id"]).status_code == 202
    r = _approve(aws_client, sized["id"], mode="next_window")
    assert r.status_code == 409 and r.json()["error"]["code"] == "database_busy"
    assert tags["id"] in r.json()["error"]["message"]


def test_lock_key_integrity_error_rolls_back_and_names_holder(aws_client, engine, pg1, monkeypatch):
    """The unique index is the backstop: a key held by a CR the busy checks don't see still gives 409."""
    holder = add_cr(engine, tags_fields(), status="succeeded")
    with engine.begin() as conn:  # a terminal CR that (wrongly) kept its key
        conn.execute(sa.update(crs.t).where(crs.t.c.id == holder["id"]).values(lock_key="us-east-1/instance/pg-1"))
    cr = add_cr(engine, tags_fields())
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "database_busy"
    assert r.json()["error"]["message"] == f"pg-1 already has a change in progress ({holder['id']})"
    assert_nothing_written(engine, cr["id"])


def test_restore_test_does_not_lock_source(aws_client, engine, fake, pg1):
    fake.create_db_snapshot(DBInstanceIdentifier="pg-1", DBSnapshotIdentifier="s1", Tags=[{"Key": KEY, "Value": VAL}])
    fake.advance()
    restore = add_cr(engine, restore_fields())
    tags = add_cr(engine, tags_fields())
    r = _approve(aws_client, restore["id"])
    assert r.status_code == 202, r.text
    row = _cr(engine, restore["id"])
    assert row["status"] == "executing" and row["lock_key"] is None
    assert [j["kind"] for j in _jobs(engine, restore["id"])] == ["execute"]
    assert _approve(aws_client, tags["id"]).status_code == 202


def test_aurora_member_lock_is_cluster_key(aws_client, engine, fake):
    fake.add_cluster("aur", tags={KEY: VAL})
    fake.add_instance("aur-1", engine="aurora-postgresql", cluster="aur", tags={KEY: VAL})
    fake.add_instance("aur-2", engine="aurora-postgresql", cluster="aur", tags={KEY: VAL})
    one = add_cr(engine, resize("aur-1"))  # no params.cluster_identifier: the live cluster decides
    two = add_cr(engine, resize("aur-2", params={"from_class": "db.t4g.micro", "to_class": "db.t4g.small",
                                                 "cluster_identifier": "aur"}))
    assert _approve(aws_client, one["id"], override_reason="x").status_code == 202
    assert _cr(engine, one["id"])["lock_key"] == "us-east-1/cluster/aur"
    r = _approve(aws_client, two["id"], override_reason="x")
    assert r.status_code == 409 and r.json()["error"]["code"] == "database_busy"
    assert one["id"] in r.json()["error"]["message"]


def test_restore_from_untagged_snapshot_refused_out_of_scope(aws_client, engine, fake, pg1):
    """Fix round 1: an automated snapshot without the scope tag would fail AccessDenied after approval."""
    fake.add_snapshot("s1", "pg-1")
    cr = add_cr(engine, restore_fields())
    r = _approve(aws_client, cr["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "out_of_scope"
    assert "CopyTagsToSnapshot" in r.json()["error"]["message"]
    assert_nothing_written(engine, cr["id"])


@pytest.mark.parametrize("fields,field", [
    (lambda: resize("aur", database=db("aur", "cluster", "aurora-postgresql")), "database.kind"),  # I-1
    (lambda: resize(diff=[{"field": "instance_class", "before": "db.t4g.micro", "after": "db.r6g.4xlarge"}]),
     "diff"),  # I-2: the approver would approve one class, the executor apply another
    (lambda: snapshot_fields(diff=[]), "diff"),
    (lambda: restore_fields(diff=[{"field": "source_snapshot", "before": None, "after": "s1"}]), "diff"),
])
def test_approve_invalid_request_before_aws(aws_client, engine, fake, pg1, fields, field):
    fake.add_cluster("aur", tags={KEY: VAL})
    fake.calls.clear()
    cr = add_cr(engine, fields())
    r = _approve(aws_client, cr["id"], override_reason="x")
    assert r.status_code == 409 and r.json()["error"]["code"] == "invalid_request", r.text
    assert r.json()["error"]["message"].startswith(f"{field}:")
    assert fake.calls == []
    assert_nothing_written(engine, cr["id"])


def test_approve_credentials_unloadable_502_names_credentials(aws_client, engine, fake, pg1, monkeypatch, caplog):
    def broken(*a, **kw):
        raise MissingDependencyException(msg='pip install "botocore[crt]"')

    monkeypatch.setattr(fake, "get_paginator", broken)  # the scope read is the first AWS call
    cr = add_cr(engine, tags_fields())
    with caplog.at_level("WARNING"):
        r = _approve(aws_client, cr["id"])
    assert r.status_code == 502 and r.json()["error"]["code"] == "aws_credentials"
    assert r.json()["error"]["message"] == ("The executor couldn't load its AWS credentials "
                                           "(MissingDependencyException); nothing was changed")
    assert "MissingDependencyException" in caplog.text
    assert_nothing_written(engine, cr["id"])
