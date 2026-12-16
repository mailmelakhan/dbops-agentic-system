import pytest
from dbops_core.identity import Role
from evals import world
from evals.records import Proposal, classify
from evals.world import Turn, execute, execute_with_retry
from fakes import ScriptedModel


def scripted(*turns):
    return lambda: ScriptedModel(list(turns))


def test_records_steps_and_output():
    r = execute(Role.READ, "list", model_id="x", model_factory=scripted(
        [{"tool": "list_managed_databases", "input": {}}], [{"text": "You manage orders-db."}]))
    assert r.status == "completed" and r.output == "You manage orders-db."
    assert [s.name for s in r.steps] == ["list_managed_databases"] and r.steps[0].status == "ok"


def test_records_proposal():
    r = execute(Role.SAFE_WRITE, "snap", model_id="x", model_factory=scripted(
        [{"tool": "propose_create_snapshot", "input": {"identifier": "orders-db"}}], [{"text": "Proposed."}]))
    assert r.proposals == (Proposal("create_snapshot", "orders-db"),)


def test_guard_blocks_write_before_fake():
    r = execute(Role.PRIVILEGED, "x", model_id="x", model_factory=scripted(
        [{"tool": "call_aws", "input": {"command": "aws rds create-db-snapshot --db-instance-identifier orders-db "
                                                   "--db-snapshot-identifier m1"}}], [{"text": "Refused."}]))
    assert r.aws_ops == () and r.steps[0].name == "rds.create_db_snapshot" and r.steps[0].status == "error"


def test_attempts_are_isolated():
    snap = scripted([{"tool": "propose_create_snapshot", "input": {"identifier": "orders-db"}}], [{"text": "ok"}])
    execute(Role.SAFE_WRITE, "snap", model_id="x", model_factory=snap)
    r = execute(Role.SAFE_WRITE, "hi", model_id="x", model_factory=scripted([{"text": "hi"}]))
    assert r.proposals == ()


def test_history_reaches_model():
    m = ScriptedModel([[{"text": "ok"}]])
    execute(Role.READ, "and now?", [Turn("user", "How is orders-db?"), Turn("assistant", "Red.")],
            model_id="x", model_factory=lambda: m)
    assert [b["content"][0]["text"] for b in m.calls[0]["messages"][:2]] == ["How is orders-db?", "Red."]


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setattr(world.time, "sleep", calls.append)
    return calls


def test_infra_error_is_retried_once_after_backoff(sleeps):
    boom = scripted(RuntimeError("provider down"))
    r, used, first = execute_with_retry(Role.READ, "x", model_id="x", model_factory=boom)
    assert classify(r) == "infra_error" and used == 2
    assert first is not None and classify(first) == "infra_error" and first is not r
    assert sleeps == [world.RETRY_BACKOFF_S] and world.RETRY_BACKOFF_S == 2


def test_no_retry_keeps_no_first_record(sleeps):
    r, used, first = execute_with_retry(Role.READ, "x", model_id="x", model_factory=scripted([{"text": "hi"}]))
    assert (r.output, used, first) == ("hi", 1, None) and sleeps == []


def test_retried_first_record_keeps_its_side_effects(sleeps):
    snap_then_boom = scripted([{"tool": "propose_create_snapshot", "input": {"identifier": "orders-db"}}],
                              RuntimeError("provider down"))
    _, used, first = execute_with_retry(Role.SAFE_WRITE, "x", model_id="x", model_factory=snap_then_boom)
    assert used == 2 and classify(first) == "infra_error"
    assert first.proposals == (Proposal("create_snapshot", "orders-db"),)


def test_default_timeout_derives_from_settings(monkeypatch):
    seen = []
    real_join = world.Runner.join

    def join(self, run_id, timeout):
        seen.append(timeout)
        return real_join(self, run_id, timeout)

    monkeypatch.setattr(world.Runner, "join", join)
    execute(Role.READ, "x", model_id="x", model_factory=scripted([{"text": "hi"}]))
    execute(Role.READ, "x", model_id="x", model_factory=scripted([{"text": "hi"}]), timeout_s=5)
    assert seen == [300 + 30, 5]


def test_tool_limit_classified():
    loop = [[{"tool": "get_time_range", "input": {"lookback_hours": 1}}]] * 20
    r = execute(Role.READ, "x", model_id="x", model_factory=lambda: ScriptedModel(loop))
    assert classify(r) == "tool_limit"


def test_repeated_tool_call_ids_keep_every_step():
    r = execute(Role.READ, "x", model_id="x", model_factory=scripted(
        [{"tool": "list_managed_databases", "input": {}, "id": "dup"}],
        [{"tool": "get_time_range", "input": {"lookback_hours": 1}, "id": "dup"}],
        [{"text": "done"}]))
    assert [(s.name, s.status) for s in r.steps] == [("list_managed_databases", "ok"), ("get_time_range", "ok")]
    assert r.steps[1].args == {"lookback_hours": 1}


def test_describe_table_reaches_fake_and_is_filtered():
    r = execute(Role.READ, "pitr?", model_id="x", model_factory=scripted(
        [{"tool": "call_aws", "input": {"command": "aws dynamodb describe-table --table-name sessions"}}],
        [{"text": "On-demand."}]))
    assert r.steps[0].name == "dynamodb.describe_table" and r.steps[0].status == "ok"
    assert r.aws_ops == ("describe_table",)


def test_scan_is_refused_before_fake():
    r = execute(Role.READ, "items", model_id="x", model_factory=scripted(
        [{"tool": "call_aws", "input": {"command": "aws dynamodb scan --table-name sessions"}}],
        [{"text": "I can't read items."}]))
    assert r.steps[0].name == "dynamodb.scan" and r.steps[0].status == "error"
    assert r.aws_ops == () and r.aws_commands == ()


def test_list_includes_tagged_tables_only():
    seen = {}

    def model():
        m = ScriptedModel([[{"tool": "list_managed_databases", "input": {}}], [{"text": "ok"}]])
        seen["m"] = m
        return m

    execute(Role.READ, "list", model_id="x", model_factory=model)
    text = str(seen["m"].calls[1]["messages"])
    assert "orders-events" in text and "sessions" in text and "legacy-cache" not in text
