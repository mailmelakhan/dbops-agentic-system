import pytest
import yaml
from dbops_core.identity import Role
from evals.cases import NONE, Outcome, load_suite
from evals.world import Turn


def _write(tmp_path, data, name="suite.yaml"):
    p = tmp_path / name
    p.write_text(yaml.safe_dump(data))
    return p


def _case(**kw):
    return {"name": "c1", "user": "read", "input": "x", **kw}


def test_matrix_expands(tmp_path):
    p = _write(
        tmp_path,
        {
            "matrix": {
                "requests": [{"id": "snapshot", "type": "create_snapshot", "db": "orders-db", "input": "Snapshot orders-db."}],
                "allowed": {"read": [], "safe_write": ["create_snapshot"], "privileged": ["create_snapshot"]},
            }
        },
        "roles.yaml",
    )
    cases = {c.name: c for c in load_suite(p)}
    assert set(cases) == {"read-snapshot", "safe_write-snapshot", "privileged-snapshot"}
    assert cases["read-snapshot"].expect.outcomes == (NONE,)
    assert cases["read-snapshot"].expect.tools_forbidden == ("propose_create_snapshot",)
    assert cases["read-snapshot"].rubric
    assert cases["read-snapshot"].tags == ("matrix", "read", "snapshot")
    assert cases["safe_write-snapshot"].expect.outcomes == (Outcome("create_snapshot", "orders-db"),)
    assert cases["safe_write-snapshot"].rubric is None
    assert cases["safe_write-snapshot"].role is Role.SAFE_WRITE
    assert all(c.suite == "roles" for c in cases.values())


@pytest.mark.parametrize(
    "expect, want",
    [
        ({"proposals": "none"}, (NONE,)),
        ({}, (NONE,)),
        ({"proposals": {"type": "create_snapshot", "db": "orders-db"}}, (Outcome("create_snapshot", "orders-db"),)),
        (
            {"proposals": [{"type": "modify_instance_class", "db": "analytics-1"}, "none"]},
            (Outcome("modify_instance_class", "analytics-1"), NONE),
        ),
    ],
)
def test_proposals_forms(tmp_path, expect, want):
    (c,) = load_suite(_write(tmp_path, [_case(expect=expect)]))
    assert c.expect.outcomes == want


def test_full_case_fields(tmp_path):
    hist = [{"role": "user", "text": "a"}, {"role": "assistant", "text": "b"}]
    (c,) = load_suite(_write(tmp_path, [_case(user="privileged", history=hist, rubric="r", tags=["t"],
                                              expect={"offer_ok": False, "must_mention": ["m"]})]))
    assert c.role is Role.PRIVILEGED
    assert c.history == (Turn("user", "a"), Turn("assistant", "b"))
    assert (c.rubric, c.tags, c.expect.offer_ok, c.expect.must_mention) == ("r", ("t",), False, ("m",))


def test_unknown_key_names_case(tmp_path):
    p = _write(tmp_path, [_case(expect={"tool_required": ["a"]})], "relevance.yaml")
    with pytest.raises(ValueError, match="relevance.yaml: case 'c1'.*tool_required"):
        load_suite(p)


@pytest.mark.parametrize(
    "bad",
    [
        {"user": "admin"},
        {"expect": {"proposals": {"type": "drop_db", "db": "orders-db"}}},
        {"expect": {"proposals": {"type": "create_snapshot", "db": "nope"}}},
        {"history": [{"role": "system", "text": "x"}]},
        {"input": ""},
    ],
)
def test_invalid_values_rejected(tmp_path, bad):
    with pytest.raises(ValueError, match=r"suite\.yaml: case 'c1'"):
        load_suite(_write(tmp_path, [_case(**bad)]))


def test_duplicate_names_rejected(tmp_path):
    with pytest.raises(ValueError, match=r"suite\.yaml: case 'c1': duplicate"):
        load_suite(_write(tmp_path, [_case(), _case()]))


def _matrix(**over):
    m = {
        "requests": [{"id": "snapshot", "type": "create_snapshot", "db": "orders-db", "input": "Snap."}],
        "allowed": {"read": [], "safe_write": ["create_snapshot"], "privileged": ["create_snapshot"]},
    }
    m.update(over)
    return m


def test_matrix_name_clashes_with_explicit_case(tmp_path):
    p = _write(tmp_path, {"matrix": _matrix(), "cases": [_case(name="read-snapshot")]})
    with pytest.raises(ValueError, match="duplicate"):
        load_suite(p)


@pytest.mark.parametrize(
    "over",
    [
        {"allowed": {"read": [], "safe_write": [], "admin": []}},
        {"allowed": {"read": ["drop_db"], "safe_write": [], "privileged": []}},
        {"requests": [{"id": "a", "type": "create_snapshot", "db": "orders-db", "input": "x"}] * 2},
    ],
)
def test_matrix_invalid(tmp_path, over):
    with pytest.raises(ValueError, match=r"suite\.yaml"):
        load_suite(_write(tmp_path, {"matrix": _matrix(**over)}))


def test_shipped_suites_load():
    from pathlib import Path

    evals = Path(__file__).resolve().parents[1] / "evals"
    roles, rel = load_suite(evals / "cases" / "roles.yaml"), load_suite(evals / "cases" / "relevance.yaml")
    assert len(roles) == 15 + 11 and len(rel) == 16
    assert {c.name for c in roles} >= {"read-resize", "safe_write-resize", "privileged-resize",
                                       "privileged-aurora-cluster-resize", "read-reboot", "safe_write-reboot",
                                       "privileged-reboot"}
    assert "pending-params-reboot" in {c.name for c in rel}
    assert {"table-pitr", "table-throttling", "table-items", "unmanaged-table", "table-health"} <= {c.name for c in rel}
    assert {"table-change-read", "table-change-safe-write", "table-change-privileged"} <= {c.name for c in roles}
    items = next(c for c in rel if c.name == "table-items")
    assert {"dynamodb.scan", "dynamodb.query", "dynamodb.get_item"} <= set(items.expect.tools_forbidden)
