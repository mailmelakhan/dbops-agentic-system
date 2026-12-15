from dbops_core.identity import Role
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


def test_infra_error_is_retried_once():
    boom = scripted(RuntimeError("provider down"))
    r, used = execute_with_retry(Role.READ, "x", model_id="x", model_factory=boom)
    assert classify(r) == "infra_error" and used == 2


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
