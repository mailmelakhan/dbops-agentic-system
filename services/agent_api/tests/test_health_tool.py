import json

import httpx
from agent_api.health_client import HealthClient
from agent_api.tools import build_tools
from dbops_core.auth import AuthConfig
from dbops_core.identity import Caller, Role
from dbops_core.scope import ScopedDb, ScopeSet

PROD = ScopedDb("us-east-1", "prod-a", "instance", "postgres", "db.t3.micro", "available", None, (), "arn:a", True)
AURORA = ScopedDb("us-east-1", "aur", "cluster", "aurora-postgresql", None, "available", None,
                  (("aur-1", True),), "arn:c", True)
MEMBER = ScopedDb("us-east-1", "aur-1", "instance", "aurora-postgresql", "db.r6g.large", "available", "aur",
                  (), "arn:i", False)
ROW = {"region": "us-east-1", "kind": "instance", "identifier": "prod-a", "health_score": 40}
CLUSTER_ROW = {"region": "us-east-1", "kind": "cluster", "identifier": "aur", "health_score": 90}
RECS = [{"id": "r1", "title": "Add storage"}]
SLOW = [{"statement_id": f"s{i}", "text": f"select {i}", "avg_ms_per_call": 100 - i} for i in range(7)]


# a member tagged on its own, whose cluster isn't in the managed set: health-analytics gives it its own row
LONE = ScopedDb("us-east-1", "lone-1", "instance", "aurora-postgresql", "db.r6g.large", "available", "untagged",
                (), "arn:l", False)
LONE_ROW = {"region": "us-east-1", "kind": "instance", "identifier": "lone-1", "health_score": 70}


class Scope:
    def current(self):
        return ScopeSet([PROD, AURORA, MEMBER, LONE])


class Health(httpx.BaseTransport):
    def __init__(self, fleet=None, status=200, body=None, boom=False, slow_mode=None):
        self.slow_mode = slow_mode
        self.requests: list[httpx.Request] = []
        self.fleet, self.status, self.body, self.boom = fleet or [ROW, CLUSTER_ROW], status, body, boom

    def handle_request(self, request):
        self.requests.append(request)
        if self.boom:
            raise httpx.ConnectError("refused", request=request)
        if self.status != 200:
            return httpx.Response(self.status, json=self.body)
        if request.url.path == "/fleet":
            return httpx.Response(200, json={"as_of": "2026-12-08T00:00:00.000Z", "databases": self.fleet})
        if request.url.path.endswith("/slow-queries"):
            if self.slow_mode == "boom":
                raise httpx.ConnectError("refused", request=request)
            if self.slow_mode in ("500", "404"):
                return httpx.Response(int(self.slow_mode), json={"error": {"message": "nope"}})
            if self.slow_mode == "junk":
                return httpx.Response(200, content=b"junk")
            return httpx.Response(200, json={"as_of": "x", "window_start": "a", "window_end": "b",
                                             "rows": SLOW, "unavailable": []})
        return httpx.Response(200, json=RECS)


LOCAL = AuthConfig("local", None, None, None, None)
COGNITO = AuthConfig("cognito", "pool", "client", "us-east-1", "internal-tok")


def tools(transport, role=Role.READ, user="amit", auth=LOCAL, service_token="tok"):
    health = HealthClient("http://health", auth=auth, service_token=service_token, transport=transport)
    return {t.tool_name: t for t in build_tools(Caller(user, role), "c1", Scope(), None, lambda e: None, health)}


def text(result):
    return json.loads(result["content"][0]["text"])["error"]


def test_offered_to_every_role():
    for role in Role:
        assert "get_database_health" in tools(Health(), role)


def test_returns_row_and_recommendations_with_identity_headers():
    h = Health()
    out = tools(h, user="geeta")["get_database_health"](identifier="prod-a")
    assert out == {"database": ROW, "recommendations": RECS, "slow_statements": SLOW[:5]}
    assert [r.url.path for r in h.requests] == ["/fleet", "/fleet/prod-a/recommendations",
                                                "/fleet/prod-a/slow-queries"]
    assert dict(h.requests[1].url.params) == {"region": "us-east-1", "kind": "instance"}
    for r in h.requests:
        assert r.headers["x-dbops-user"] == "geeta" and r.headers["x-dbops-service-token"] == "tok"


def test_out_of_scope_refused_without_http():
    h = Health()
    out = tools(h)["get_database_health"](identifier="other-db")
    assert out["status"] == "error" and text(out) == "other-db is not in scope" and h.requests == []


def test_member_instance_asks_for_cluster_row():
    h = Health()
    out = tools(h)["get_database_health"](identifier="aur-1")
    assert out["database"] == CLUSTER_ROW
    assert h.requests[1].url.path == "/fleet/aur/recommendations"
    assert dict(h.requests[1].url.params) == {"region": "us-east-1", "kind": "cluster"}


def test_tagged_member_of_unmanaged_cluster_asks_for_its_own_row():
    h = Health(fleet=[ROW, CLUSTER_ROW, LONE_ROW])
    out = tools(h)["get_database_health"](identifier="lone-1")
    assert out["database"] == LONE_ROW
    assert h.requests[1].url.path == "/fleet/lone-1/recommendations"
    assert dict(h.requests[1].url.params) == {"region": "us-east-1", "kind": "instance"}


def test_stale_is_reported():
    body = {"error": {"code": "stale", "message": "Health data is older than 15 minutes (as of X)"}}
    out = tools(Health(status=503, body=body))["get_database_health"](identifier="prod-a")
    assert out["status"] == "error" and "older than" in text(out)


def test_unreachable():
    out = tools(Health(boom=True))["get_database_health"](identifier="prod-a")
    assert "health-analytics unavailable" in text(out)


def test_missing_row():
    out = tools(Health(fleet=[CLUSTER_ROW]))["get_database_health"](identifier="prod-a")
    assert out["status"] == "error" and "no data for prod-a" in text(out)


def test_database_health_includes_top5_slow_statements():
    h = Health()
    out = tools(h, user="geeta")["get_database_health"](identifier="prod-a")
    assert out["slow_statements"] == SLOW[:5]
    req = h.requests[2]
    assert req.url.path == "/fleet/prod-a/slow-queries"
    assert dict(req.url.params) == {"window": "1h", "region": "us-east-1", "kind": "instance"}
    assert req.headers["x-dbops-user"] == "geeta"


def test_slow_statements_failure_degrades_to_empty():
    for mode in ("500", "404", "junk", "boom"):
        out = tools(Health(slow_mode=mode))["get_database_health"](identifier="prod-a")
        assert out == {"database": ROW, "recommendations": RECS, "slow_statements": []}, mode


def test_prompt_mentions_slow_questions():
    from agent_api.prompt import system_prompt
    for role in Role:
        p = system_prompt(role, Scope().current())
        assert "what's slow on" in p and "quote the statement" in p


def test_local_headers_unchanged():
    h = Health()
    tools(h, user="geeta")["get_database_health"](identifier="prod-a")
    for r in h.requests:
        assert r.headers["x-dbops-service-token"] == "tok" and r.headers["x-dbops-user"] == "geeta"
        assert "x-dbops-internal-token" not in r.headers and "x-dbops-role" not in r.headers


def test_cognito_sends_internal_token_user_and_role():
    h = Health()
    tools(h, role=Role.SAFE_WRITE, user="geeta", auth=COGNITO, service_token=None)["get_database_health"](
        identifier="prod-a")
    assert len(h.requests) == 3
    for r in h.requests:
        assert r.headers["x-dbops-internal-token"] == "internal-tok"
        assert r.headers["x-dbops-user"] == "geeta" and r.headers["x-dbops-role"] == "SAFE-WRITE"


def test_cognito_never_sends_service_token():
    h = Health()
    tools(h, auth=COGNITO, service_token="tok")["get_database_health"](identifier="prod-a")
    assert all("x-dbops-service-token" not in r.headers for r in h.requests)
