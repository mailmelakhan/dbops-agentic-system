"""agent-api in AUTH_MODE=cognito: bearer only, users.yaml not read (spec §5.1, §5.4)."""

from datetime import UTC, datetime

import pytest
from agent_api.app import create_app
from agent_api.settings import load_settings
from agent_api.store import Store
from dbops_core import revocations
from dbops_core.auth import TokenVerifier
from dbops_core.migrate import upgrade
from dbops_core_testing.fake_jwt import FakeIssuer
from fastapi.testclient import TestClient

TOKEN = "test-token"
INTERNAL = "internal-secret"


@pytest.fixture(scope="module")
def issuer():
    return FakeIssuer()


def cognito_env(issuer: FakeIssuer) -> dict[str, str]:
    return {"AUTH_MODE": "cognito", "COGNITO_USER_POOL_ID": issuer.pool_id,
            "COGNITO_APP_CLIENT_ID": issuer.client_id, "COGNITO_REGION": issuer.region}


@pytest.fixture
def cognito_app(issuer, tmp_path, fake_runner):
    url = f"sqlite:///{tmp_path / 'agent.db'}"
    settings = load_settings({**cognito_env(issuer), "DATABASE_URL": url, "DBOPS_SERVICE_TOKEN": TOKEN,
                              "DBOPS_INTERNAL_TOKEN": INTERNAL,
                              "DBOPS_USERS_FILE": str(tmp_path / "missing.yaml")})  # never read
    upgrade(url)
    app = create_app(settings, Store(url), fake_runner)
    app.state.auth.verifier = TokenVerifier(settings.auth, fetch_jwks=issuer.jwks)
    return app


def test_settings_auth_defaults_to_local():
    assert load_settings({}).auth.mode == "local"


def test_local_mode_unchanged(client):
    assert client("amit").get("/conversations").status_code == 200
    assert client("nobody").get("/conversations").status_code == 401


def test_cognito_bearer_ok(cognito_app, issuer):
    client = TestClient(cognito_app, headers={"Authorization": f"Bearer {issuer.token('amit', ['READ'])}",
                                              "X-DBOps-User": "someone-else"})
    assert client.get("/conversations").status_code == 200
    assert client.post("/conversations").status_code == 201
    store = cognito_app.state.store
    with store.engine.connect() as conn:
        owners = {r[0] for r in conn.exec_driver_sql("SELECT username FROM conversations")}
    assert owners == {"amit"}


def test_cognito_rejects_service_token_on_executor_and_agent(cognito_app):
    for headers in ({"X-DBOps-User": "lakhan", "X-DBOps-Service-Token": TOKEN},
                    {"X-DBOps-User": "lakhan", "X-DBOps-Role": "PRIVILEGED", "X-DBOps-Internal-Token": INTERNAL},
                    {}):
        r = TestClient(cognito_app, headers=headers).get("/conversations")
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"


def test_revoked_token_401(cognito_app, issuer):
    token = issuer.token("amit", ["READ"])
    with cognito_app.state.store.engine.begin() as conn:
        revocations.revoke(conn, "amit", "disabled", datetime.now(UTC))
    r = TestClient(cognito_app, headers={"Authorization": f"Bearer {token}"}).get("/conversations")
    assert r.status_code == 401


def test_cognito_missing_env_fails_startup(monkeypatch, issuer):
    from agent_api.main import build_from_env

    for name, value in cognito_env(issuer).items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("COGNITO_APP_CLIENT_ID")
    with pytest.raises(RuntimeError, match="COGNITO_APP_CLIENT_ID"):
        build_from_env()


def test_cognito_without_internal_token_fails_settings_load(issuer):
    with pytest.raises(RuntimeError, match="DBOPS_INTERNAL_TOKEN"):
        load_settings(cognito_env(issuer))
