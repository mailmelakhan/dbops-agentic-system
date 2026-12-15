"""Alembic migrations: fresh databases, databases that part 2's create_all already populated, idempotence and the
lock_key unique index. The Postgres variants run when DBOPS_TEST_PG_URL is set."""

import os
import uuid

import pytest
import sqlalchemy as sa
from dbops_core.db import make_engine, now
from dbops_core.migrate import upgrade
from sqlalchemy.exc import IntegrityError

PG_URL = os.environ.get("DBOPS_TEST_PG_URL")
PART2 = {"conversations", "messages", "runs", "run_events"}
TS = sa.DateTime(timezone=True)
PART3 = {"change_requests", "jobs", "audit", "reports", "report_files"}


def _frozen_part2() -> sa.MetaData:
    """Part 2's create_all DDL, frozen here so later schema edits cannot change what the test simulates."""
    md = sa.MetaData()
    json_t = sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql")
    ts = sa.DateTime(timezone=True)
    sa.Table("conversations", md,
             sa.Column("id", sa.String, primary_key=True),
             sa.Column("username", sa.String, nullable=False, index=True),
             sa.Column("title", sa.String, nullable=False),
             sa.Column("created_at", ts, nullable=False), sa.Column("updated_at", ts, nullable=False))
    sa.Table("messages", md,
             sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
             sa.Column("conversation_id", sa.String, sa.ForeignKey("conversations.id"), nullable=False, index=True),
             sa.Column("role", sa.String, nullable=False), sa.Column("text", sa.Text, nullable=False),
             sa.Column("tool_steps", json_t, nullable=False), sa.Column("change_request_ids", json_t, nullable=False),
             sa.Column("run_id", sa.String, nullable=True), sa.Column("created_at", ts, nullable=False))
    runs = sa.Table("runs", md,
                    sa.Column("run_id", sa.String, primary_key=True),
                    sa.Column("conversation_id", sa.String, sa.ForeignKey("conversations.id"), nullable=False,
                              index=True),
                    sa.Column("username", sa.String, nullable=False), sa.Column("status", sa.String, nullable=False),
                    sa.Column("error", sa.Text, nullable=True), sa.Column("cancel_requested", sa.Boolean, nullable=False),
                    sa.Column("started_at", ts, nullable=False), sa.Column("ended_at", ts, nullable=True))
    sa.Table("run_events", md,
             sa.Column("run_id", sa.String, sa.ForeignKey("runs.run_id"), primary_key=True),
             sa.Column("seq", sa.Integer, primary_key=True),
             sa.Column("payload", json_t, nullable=False), sa.Column("created_at", ts, nullable=False))
    sa.Index("runs_one_active", runs.c.conversation_id, unique=True,
             postgresql_where=runs.c.status == "running", sqlite_where=runs.c.status == "running")
    return md


def _drop_all(engine):
    with engine.begin() as c:
        if engine.dialect.name == "postgresql":
            c.execute(sa.text("DROP SCHEMA public CASCADE"))
            c.execute(sa.text("CREATE SCHEMA public"))
        else:
            for t in sa.inspect(c).get_table_names():
                c.execute(sa.text(f'DROP TABLE "{t}"'))


@pytest.fixture(params=["sqlite", pytest.param("pg", marks=pytest.mark.skipif(
    not PG_URL, reason="DBOPS_TEST_PG_URL not set"))])
def url(request, tmp_path):
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'm.db'}"
        return
    engine = make_engine(PG_URL)
    _drop_all(engine)
    yield PG_URL
    _drop_all(engine)
    engine.dispose()


def _tables(url):
    engine = make_engine(url)
    try:
        return set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_upgrade_fresh_creates_all_tables(url):
    upgrade(url)
    assert _tables(url) >= PART2 | PART3


def test_upgrade_over_part2_create_all_database(url):
    engine = make_engine(url)
    _frozen_part2().create_all(engine)
    ts = now()
    with engine.begin() as c:
        c.execute(sa.text("INSERT INTO conversations (id, username, title, created_at, updated_at) "
                          "VALUES ('conv-1', 'lakhan', 'Hi', :t, :t)").bindparams(sa.bindparam("t", type_=TS)), {"t": ts})
    upgrade(url)
    with engine.connect() as c:
        assert c.execute(sa.text("SELECT title FROM conversations WHERE id='conv-1'")).scalar_one() == "Hi"
        idx = {i["name"] for i in sa.inspect(c).get_indexes("runs")}
    assert "runs_one_active" in idx
    assert _tables(url) >= PART2 | PART3
    engine.dispose()


def test_upgrade_is_idempotent(url):
    upgrade(url)
    upgrade(url)
    assert _tables(url) >= PART2 | PART3


def _insert_cr(c, cr_id, lock_key):
    t = now()
    c.execute(sa.text(
        "INSERT INTO change_requests (id, change_type, risk_tier, database, requested_by, requested_via, "
        "created_at, summary, params, diff, impact, rollback_plan, maintenance_window, status, progress, "
        "lock_key, updated_at) VALUES (:id, 'modify_instance_class', 'medium', '{}', 'u', 'chat', :t, 's', "
        "'{}', '[]', 'i', '[]', '{}', 'pending', '[]', :lk, :t)").bindparams(sa.bindparam("t", type_=TS)),
        {"id": cr_id, "t": t, "lk": lock_key})


def test_lock_key_unique(url):
    upgrade(url)
    engine = make_engine(url)
    key = f"k-{uuid.uuid4().hex[:6]}"
    with engine.begin() as c:
        _insert_cr(c, "CR-A", key)
    with pytest.raises(IntegrityError), engine.begin() as c:
        _insert_cr(c, "CR-B", key)
    with engine.begin() as c:
        _insert_cr(c, "CR-C", None)
        _insert_cr(c, "CR-D", None)
        assert c.execute(sa.text("SELECT version FROM change_requests WHERE id='CR-C'")).scalar_one() == 1
    engine.dispose()


def test_schema_module_matches_migrations(url):
    """The metadata and the migrated database agree on table, column and index names."""
    from dbops_core.schema import metadata
    upgrade(url)
    engine = make_engine(url)
    insp = sa.inspect(engine)
    for table in metadata.tables.values():
        assert {c["name"] for c in insp.get_columns(table.name)} == {c.name for c in table.columns}, table.name
        assert {i["name"] for i in insp.get_indexes(table.name)} == {i.name for i in table.indexes}, table.name
    engine.dispose()


PART4 = {"health_current", "health_polls", "alerts", "refresh_requests"}


def test_migration_0003_tables(url):
    upgrade(url)
    engine = make_engine(url)
    insp = sa.inspect(engine)
    assert _tables(url) >= PART4
    cols = {t: {c["name"] for c in insp.get_columns(t)} for t in PART4}
    assert cols["health_current"] == {"region", "kind", "identifier", "parent_cluster", "fleet_row", "payload",
                                      "checks", "recommendations", "alarms", "inputs", "polled_at",
                                      "missing_since_poll", "updated_at"}
    assert cols["health_polls"] == {"id", "started_at", "ended_at", "ok", "error", "db_count"}
    assert cols["alerts"] == {"id", "sqs_message_id", "region", "alarm_name", "database", "metric", "level", "state",
                              "previous_state", "at", "reason", "published", "published_at", "created_at"}
    assert cols["refresh_requests"] == {"id", "last_at"}
    assert set(insp.get_pk_constraint("health_current")["constrained_columns"]) == {"region", "kind", "identifier"}
    uniques = [set(u["column_names"]) for u in insp.get_unique_constraints("alerts")]
    uniques += [set(i["column_names"]) for i in insp.get_indexes("alerts") if i.get("unique")]
    assert {"sqs_message_id"} in uniques
    engine.dispose()


    from alembic import command
    from dbops_core.migrate import _config
    engine = make_engine(url)
    with engine.begin() as conn:
        cfg = _config()
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0002")
    engine.dispose()
    assert not (_tables(url) & PART4)
    assert _tables(url) >= PART3


def test_part5_tables_exist(url):
    upgrade(url)
    engine = make_engine(url)
    insp = sa.inspect(engine)
    assert _tables(url) >= {"slow_query_windows", "slow_query_statements", "slow_query_samples"}
    assert insp.get_pk_constraint("slow_query_windows")["constrained_columns"] == ["resource_id", "window_end"]
    assert insp.get_pk_constraint("slow_query_statements")["constrained_columns"] == [
        "region", "resource_id", "statement_id"]
    assert insp.get_pk_constraint("slow_query_samples")["constrained_columns"] == [
        "resource_id", "window_end", "statement_id"]
    fks = insp.get_foreign_keys("slow_query_samples")
    assert [(f["constrained_columns"], f["referred_table"]) for f in fks] == [
        (["resource_id", "window_end"], "slow_query_windows")]
    assert fks[0]["options"].get("ondelete", "").upper() == "CASCADE"
    engine.dispose()


def test_auth_revocations_table_exists(url):
    upgrade(url)
    engine = make_engine(url)
    insp = sa.inspect(engine)
    assert "auth_revocations" in _tables(url)
    cols = {c["name"]: c for c in insp.get_columns("auth_revocations")}
    assert set(cols) == {"username", "revoked_at", "reason"}
    assert not cols["revoked_at"]["nullable"] and not cols["reason"]["nullable"]
    assert insp.get_pk_constraint("auth_revocations")["constrained_columns"] == ["username"]
    engine.dispose()


def test_conversations_can_be_hidden(url):
    upgrade(url)
    engine = make_engine(url)
    cols = {c["name"]: c for c in sa.inspect(engine).get_columns("conversations")}
    assert "deleted_at" in cols and cols["deleted_at"]["nullable"]
    engine.dispose()


MIGRATE_LOCK = "SELECT pg_advisory_lock(hashtext('dbops-migrate'))"
MIGRATE_UNLOCK = "SELECT pg_advisory_unlock(hashtext('dbops-migrate'))"


@pytest.mark.skipif(not PG_URL, reason="DBOPS_TEST_PG_URL not set")
def test_upgrade_waits_for_the_migrate_advisory_lock_on_postgres():
    """Two dbops-migrate tasks (a retried pipeline stage) never migrate at the same time."""
    import threading

    upgrade(PG_URL)  # at head, so the second upgrade only has to get the lock
    holder = make_engine(PG_URL)
    done = threading.Event()
    errors: list[BaseException] = []

    def run():
        try:
            upgrade(PG_URL)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            done.set()

    try:
        with holder.connect() as conn:
            conn.execute(sa.text(MIGRATE_LOCK))
            t = threading.Thread(target=run, daemon=True)
            t.start()
            assert not done.wait(1.5), "upgrade ran while another migrate held the lock"
            conn.execute(sa.text(MIGRATE_UNLOCK))
            conn.commit()
            assert done.wait(30), "upgrade never got the lock"
        assert not errors, errors
    finally:
        holder.dispose()
