"""The executor in AUTH_MODE=cognito: bearer only, users.yaml not read (spec §5.1, §5.4)."""

from datetime import UTC, datetime

import pytest
from dbops_core import revocations
from dbops_core.auth import TokenVerifier
from dbops_core.db import make_engine
from dbops_core.migrate import upgrade
from dbops_core_testing.fake_cognito import POOL_ID, FakeCognito
from dbops_core_testing.fake_jwt import FakeIssuer
from executor.app import create_app
from executor.settings import load_settings
from executor.users import CognitoDirectory
from fastapi.testclient import TestClient

TOKEN = "test-token"
INTERNAL = "internal-secret"
WITHDRAW = "/change-requests/no-such-cr/withdraw"


@pytest.fixture(scope="module")
def issuer():
    return FakeIssuer()


def cognito_env(issuer: FakeIssuer) -> dict[str, str]:
    return {"AUTH_MODE": "cognito", "COGNITO_USER_POOL_ID": issuer.pool_id,
            "COGNITO_APP_CLIENT_ID": issuer.client_id, "COGNITO_REGION": issuer.region}


@pytest.fixture
def cognito_app(issuer, tmp_path):
    url = f"sqlite:///{tmp_path / 'exec.db'}"
    settings = load_settings({**cognito_env(issuer), "DATABASE_URL": url, "DBOPS_SERVICE_TOKEN": TOKEN,
                              "DBOPS_INTERNAL_TOKEN": INTERNAL,
                              "DBOPS_USERS_FILE": str(tmp_path / "missing.yaml")})  # never read
    upgrade(url)
    engine = make_engine(url)
    app = create_app(settings, engine, rds_view=None, scope=None, clock=None,
                     directory=CognitoDirectory(FakeCognito(), POOL_ID))
    app.state.auth.verifier = TokenVerifier(settings.auth, fetch_jwks=issuer.jwks)
    yield app
    engine.dispose()


def test_settings_auth_defaults_to_local():
    assert load_settings({}).auth.mode == "local"


def test_local_mode_unchanged(client):
    assert client("lakhan").post(WITHDRAW).status_code == 404
    assert client("nobody").post(WITHDRAW).status_code == 401


def test_cognito_bearer_ok(cognito_app, issuer):
    client = TestClient(cognito_app, headers={"Authorization": f"Bearer {issuer.token('lakhan', ['PRIVILEGED'])}"})
    r = client.post(WITHDRAW)
    assert r.status_code == 404, r.text


def test_cognito_rejects_service_token_on_executor_and_agent(cognito_app):
    for headers in ({"X-DBOps-User": "lakhan", "X-DBOps-Service-Token": TOKEN},
                    {"X-DBOps-User": "lakhan", "X-DBOps-Role": "PRIVILEGED", "X-DBOps-Internal-Token": INTERNAL},
                    {}):
        r = TestClient(cognito_app, headers=headers).post(WITHDRAW)
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"


def test_revoked_token_401(cognito_app, issuer):
    token = issuer.token("lakhan", ["PRIVILEGED"])
    with cognito_app.state.engine.begin() as conn:
        revocations.revoke(conn, "lakhan", "role changed", datetime.now(UTC))
    r = TestClient(cognito_app, headers={"Authorization": f"Bearer {token}"}).post(WITHDRAW)
    assert r.status_code == 401


def test_cognito_missing_env_fails_startup(monkeypatch, issuer):
    from executor.main import build_from_env

    monkeypatch.setenv("EXECUTOR_AWS_PROFILE", "exec-profile")
    monkeypatch.setenv("AGENT_API_AWS_PROFILE", "agent-profile")
    for name, value in cognito_env(issuer).items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("COGNITO_USER_POOL_ID")
    with pytest.raises(RuntimeError, match="COGNITO_USER_POOL_ID"):
        build_from_env()


def test_cognito_without_internal_token_still_loads(issuer):
    s = load_settings(cognito_env(issuer))
    assert s.auth.mode == "cognito" and s.auth.internal_token is None
