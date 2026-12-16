"""Agent tools and prompt for DynamoDB tables: listed, 'not yet' for health and changes, never items."""

import json

import httpx
import pytest
from agent_api import main
from agent_api.health_client import HealthClient
from agent_api.prompt import PROMPT_TABLE_LIMIT, system_prompt
from agent_api.tools import TABLE_CHANGES_NOT_YET, TABLE_HEALTH_NOT_YET, build_tools
from dbops_core.auth import AuthConfig
from dbops_core.identity import Caller, Role
from dbops_core.migrate import upgrade
from dbops_core.scope import TABLES_UNAVAILABLE, ScopedDb, ScopedTable, ScopeSet
from fastapi.testclient import TestClient

ORDERS_DB = ScopedDb("us-east-1", "orders", "instance", "postgres", "db.t3.micro", "available", None, (),
                     "arn:aws:rds:us-east-1:123:db:orders", True)


def _table(name, status="ACTIVE", billing="PAY_PER_REQUEST", size=1024, items=10):
    return ScopedTable(region="us-east-1", identifier=name, arn=f"arn:aws:dynamodb:us-east-1:123:table/{name}",
                       status=status, billing_mode=billing, size_bytes=size, item_count=items)


SESSIONS = _table("Sessions")
ORDERS_TABLE = _table("orders")


class Scope:
    def __init__(self, scope_set):
        self.scope_set = scope_set

    def current(self):
        return self.scope_set


class Health(httpx.BaseTransport):
    def __init__(self):
        self.requests = []

    def handle_request(self, request):
        self.requests.append(request)
        if request.url.path == "/fleet":
            return httpx.Response(200, json={"as_of": "x", "databases": [
                {"region": "us-east-1", "kind": "instance", "identifier": "orders", "health_score": 50}]})
        if request.url.path.endswith("/slow-queries"):
            return httpx.Response(200, json={"as_of": "x", "window_start": "a", "window_end": "b", "rows": [],
                                             "unavailable": []})
        return httpx.Response(200, json=[])


class Proposer:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append(name)
            return {"id": "cr-1", "change_type": name, "risk_tier": "LOW"}
        return record


def tools(scope_set, role=Role.PRIVILEGED, health=None, proposer=None):
    client = HealthClient("http://health", auth=AuthConfig("local", None, None, None, None), service_token="tok",
                          transport=health or Health())
    built = build_tools(Caller("amit", role), "c1", Scope(scope_set), proposer or Proposer(), lambda e: None, client)
    return {t.tool_name: t for t in built}


def error_text(result):
    return json.loads(result["content"][0]["text"])["error"]


def test_messages():
    assert TABLE_HEALTH_NOT_YET == ("Health scores for DynamoDB tables aren't available yet. Use describe-table and "
                                    "AWS/DynamoDB CloudWatch metrics instead.")
    assert TABLE_CHANGES_NOT_YET == "Changes to DynamoDB tables aren't supported yet."


def test_list_includes_tables():
    out = tools(ScopeSet([ORDERS_DB], tables=[SESSIONS]))["list_managed_databases"]()
    assert out[0]["identifier"] == "orders" and out[0]["kind"] == "instance"
    assert out[1] == {"identifier": "Sessions", "kind": "table", "engine": "dynamodb", "region": "us-east-1",
                      "status": "ACTIVE", "billing_mode": "PAY_PER_REQUEST", "size_bytes": 1024, "item_count": 10}
    assert len(out) == 2


def test_list_says_when_tables_unavailable():
    out = tools(ScopeSet([ORDERS_DB], tables_unavailable=True))["list_managed_databases"]()
    assert out[-1] == {"tables_unavailable": TABLES_UNAVAILABLE}


def test_health_of_a_table_is_not_yet():
    h = Health()
    out = tools(ScopeSet([], tables=[SESSIONS]), health=h)["get_database_health"](identifier="Sessions")
    assert out["status"] == "error" and error_text(out) == TABLE_HEALTH_NOT_YET
    assert h.requests == []


def test_health_prefers_rds_on_a_shared_name():
    out = tools(ScopeSet([ORDERS_DB], tables=[ORDERS_TABLE]))["get_database_health"](identifier="orders")
    assert out["database"]["identifier"] == "orders"


def test_health_of_unknown_name_unchanged():
    out = tools(ScopeSet([ORDERS_DB], tables=[SESSIONS]))["get_database_health"](identifier="sessions")
    assert error_text(out) == "sessions is not in scope"


PROPOSE_CALLS = [
    ("propose_modify_tags", {"add": {"a": "b"}}),
    ("propose_create_snapshot", {}),
    ("propose_restore_test", {}),
    ("propose_modify_instance_class", {"to_class": "db.t4g.large"}),
    ("propose_reboot_instance", {}),
]


@pytest.mark.parametrize(("name", "kwargs"), PROPOSE_CALLS)
def test_propose_on_a_table_is_not_yet(name, kwargs):
    proposer = Proposer()
    out = tools(ScopeSet([], tables=[SESSIONS]), proposer=proposer)[name](identifier="Sessions", **kwargs)
    assert out["status"] == "error" and error_text(out) == TABLE_CHANGES_NOT_YET
    assert proposer.calls == []


@pytest.mark.parametrize(("name", "kwargs"), PROPOSE_CALLS)
def test_propose_on_rds_or_unknown_still_reaches_proposer(name, kwargs):
    proposer = Proposer()
    built = tools(ScopeSet([ORDERS_DB], tables=[ORDERS_TABLE]), proposer=proposer)
    built[name](identifier="orders", **kwargs)  # RDS wins on a shared name
    built[name](identifier="nobody", **kwargs)  # the proposer says "not in scope", as before
    assert len(proposer.calls) == 2


@pytest.mark.parametrize("role", list(Role))
def test_prompt_tables_and_rules(role):
    text = system_prompt(role, ScopeSet([ORDERS_DB], tables=[SESSIONS]))
    assert "DynamoDB" in text
    assert "- Sessions (table, dynamodb, us-east-1)" in text
    assert "Changes to DynamoDB tables aren't supported yet" in text
    role_sentence = "You are read-only"
    assert text.index("Changes to DynamoDB tables aren't supported yet") < text.index(role_sentence)
    for word in ("scan", "query", "get-item"):
        assert word in text
    assert "dynamodb: describe-continuous-backups, describe-limits, describe-table" in text
    assert "--table-name" in text
    assert TABLES_UNAVAILABLE not in text


def test_prompt_caps_the_table_list():
    tables = [_table(f"t{i:02d}") for i in range(PROMPT_TABLE_LIMIT + 1)]
    text = system_prompt(Role.READ, ScopeSet([], tables=tables))
    assert PROMPT_TABLE_LIMIT == 50
    assert "- t49 (table" in text and "- t50 (table" not in text
    assert "and 1 more table" in text and "list_managed_databases" in text


def test_prompt_says_when_tables_unavailable():
    text = system_prompt(Role.READ, ScopeSet([ORDERS_DB], tables_unavailable=True))
    assert TABLES_UNAVAILABLE in text


def test_build_from_env_wires_table_clients(monkeypatch, users_file, tmp_path):
    import boto3
    built = []
    monkeypatch.setattr(boto3, "client", lambda service, **k: built.append((service, k)) or object())
    captured = {}
    real = main.ScopeResolver

    def capture(*args, **kwargs):
        captured.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(main, "ScopeResolver", capture)
    prices = tmp_path / "prices.yaml"
    prices.write_text("postgres: {}\n")
    env = {"DATABASE_URL": f"sqlite:///{tmp_path / 'a.db'}", "DEEPSEEK_API_KEY": "dummy",
           "DBOPS_USERS_FILE": str(users_file), "DBOPS_SERVICE_TOKEN": "tok", "DBOPS_PRICES_FILE": str(prices)}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    upgrade(env["DATABASE_URL"])
    with TestClient(main.build_from_env()):
        assert built == []  # clients are made on first use, not at startup
        captured["dynamodb_client_factory"]("eu-west-1")
        captured["tagging_client_factory"]("eu-west-1")
    assert built == [("dynamodb", {"region_name": "eu-west-1"}),
                     ("resourcegroupstaggingapi", {"region_name": "eu-west-1"})]
