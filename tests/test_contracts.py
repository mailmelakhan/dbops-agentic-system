from pathlib import Path

import bcrypt
import openapi_spec_validator
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {
    "agent-api": {
        ("get", "/conversations"), ("post", "/conversations"), ("delete", "/conversations/{id}"),
        ("get", "/conversations/{id}/messages"), ("post", "/conversations/{id}/runs"),
        ("get", "/runs"), ("get", "/runs/{run_id}/events"), ("post", "/runs/{run_id}/cancel"),
        ("get", "/change-requests"), ("get", "/change-requests/{id}"),
        ("post", "/change-requests/{id}/rollback"),
        ("get", "/audit"), ("get", "/audit/facets"),
        ("get", "/reports"), ("get", "/reports/{id}"), ("get", "/reports/{id}/download"),
        ("post", "/reports/change-history"),
    },
    "executor": {("post", f"/change-requests/{{id}}/{a}")
                 for a in ("approve", "reject", "withdraw", "cancel", "retry-cleanup")}
    | {("get", "/admin/users"), ("post", "/admin/users")}
    | {("post", f"/admin/users/{{username}}/{a}")
       for a in ("role", "disable", "enable", "reset-password", "reset-mfa", "resend-invite")},
    "health-analytics": {
        ("get", "/fleet"), ("get", "/fleet/summary"), ("get", "/fleet/{identifier}/alarms"),
        ("get", "/fleet/{identifier}/recommendations"), ("post", "/refresh"), ("post", "/reports/fleet-health"),
        ("get", "/slow-queries"), ("get", "/fleet/{identifier}/slow-queries"), ("post", "/reports/slow-queries"),
    },
}


def load(name):
    return yaml.safe_load((ROOT / "contracts" / f"{name}.yaml").read_text())


@pytest.mark.parametrize("name", EXPECTED)
def test_contract_is_valid_openapi_31(name):
    doc = load(name)
    assert doc["openapi"].startswith("3.1")
    openapi_spec_validator.validate(doc)


@pytest.mark.parametrize("name", EXPECTED)
def test_contract_paths_match_spec(name):
    doc = load(name)
    ops = {(m, p) for p, item in doc["paths"].items() for m in item if m in {"get", "post", "delete"}}
    assert ops == EXPECTED[name]


@pytest.mark.parametrize("name", EXPECTED)
def test_contract_requires_both_identity_headers(name):
    """AUTH_MODE=local: X-DBOps-User and X-DBOps-Service-Token together (one requirement with both)."""
    doc = load(name)
    schemes = doc["components"]["securitySchemes"]
    assert schemes["dbopsUser"]["name"] == "X-DBOps-User"
    assert schemes["serviceToken"]["name"] == "X-DBOps-Service-Token"
    assert {"dbopsUser": [], "serviceToken": []} in doc["security"]


@pytest.mark.parametrize("name", EXPECTED)
def test_contract_cognito_security(name):
    """AUTH_MODE=cognito (spec §5.4, §6): bearer everywhere; the internal scheme on health-analytics only."""
    doc = load(name)
    schemes = doc["components"]["securitySchemes"]
    assert schemes["bearer"] == {**schemes["bearer"], "type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
    expected = [{"dbopsUser": [], "serviceToken": []}, {"bearer": []}]
    if name == "health-analytics":
        assert schemes["internalToken"]["name"] == "X-DBOps-Internal-Token"
        assert schemes["dbopsRole"]["name"] == "X-DBOps-Role"
        expected.append({"internalToken": [], "dbopsUser": [], "dbopsRole": []})
    else:
        assert "internalToken" not in schemes and "dbopsRole" not in schemes
    assert doc["security"] == expected
    responses = doc["components"]["responses"]
    assert "Forbidden" in responses and "auth_unavailable" in responses["AuthUnavailable"]["description"]
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if "401" in op["responses"]:
                assert "403" in op["responses"], (method, path)
                assert "503" in op["responses"], (method, path)


def test_users_file_has_four_test_users():
    users = yaml.safe_load((ROOT / "config/users.yaml").read_text())["users"]
    assert {u["username"]: u["role"] for u in users} == {
        "lakhan": "PRIVILEGED", "ankit": "PRIVILEGED", "geeta": "SAFE-WRITE", "amit": "READ"}
    assert all(bcrypt.checkpw(b"dbops-local", u["password_hash"].encode()) for u in users)


DYNAMODB_DATA_READS = ("dynamodb:GetItem", "dynamodb:BatchGetItem", "dynamodb:ConditionCheckItem", "dynamodb:Query",
                       "dynamodb:Scan", "dynamodb:PartiQLSelect", "dynamodb:GetRecords", "dynamodb:GetShardIterator",
                       "dynamodb:ExportTableToPointInTime", "cloudwatch:GetInsightRuleReport")


def test_agent_iam_policy_read_only():
    import json
    import re
    policy = json.loads((ROOT / "services/agent_api/iam-policy.json").read_text())
    allowed = re.compile(r"^(rds:Describe.*|rds:ListTagsForResource"
                         r"|cloudwatch:(GetMetricData|GetMetricStatistics|ListMetrics|DescribeAlarms)"
                         r"|dynamodb:(DescribeTable|DescribeContinuousBackups|DescribeTimeToLive|ListTagsOfResource"
                         r"|ListBackups|ListTables|DescribeLimits)"
                         r"|tag:GetResources)$")
    forbidden = ("Modify", "Delete", "Create", "Restore", "AddTags", "RemoveTags")
    actions, denied = [], []
    for stmt in policy["Statement"]:
        acts = stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]
        if stmt["Effect"] == "Deny":
            assert stmt["Resource"] == "*"
            denied += acts
            continue
        assert stmt["Effect"] == "Allow"
        if acts == ["secretsmanager:GetSecretValue"]:  # its own LLM config, that one secret only
            assert stmt["Resource"] == "arn:aws:secretsmanager:HOME_REGION:ACCOUNT_ID:secret:dbops/llm-api-key-??????"
            continue
        actions += acts
    assert actions
    for action in actions:
        assert allowed.match(action), action
        assert not any(word in action for word in forbidden), action
        assert action not in DYNAMODB_DATA_READS, action
        assert not (action.startswith("dynamodb:") and "*" in action), action
    # table data is never readable, even if an allow above were widened by mistake
    assert set(DYNAMODB_DATA_READS) <= set(denied)


def test_executor_conflict_codes_documented():
    doc = load("executor")
    conflict = doc["components"]["responses"]["Conflict"]["description"]
    for code in ("invalid_state", "drifted", "database_busy", "out_of_scope", "invalid_request"):
        assert code in conflict, code
    for action in ("approve", "cancel"):
        responses = doc["paths"][f"/change-requests/{{id}}/{action}"]["post"]["responses"]
        assert "502" in responses, action
        ref = responses["502"]["$ref"].rsplit("/", 1)[-1]
        assert "aws_unavailable" in doc["components"]["responses"][ref]["description"]
