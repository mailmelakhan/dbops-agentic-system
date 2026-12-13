"""health-analytics in AUTH_MODE=cognito: bearer, or the internal token with X-DBOps-User and X-DBOps-Role (§5.4)."""

from datetime import UTC, datetime

import pytest
from dbops_core import revocations
from dbops_core.auth import TokenVerifier
from dbops_core.db import make_engine
from dbops_core.migrate import upgrade
from dbops_core_testing.fake_jwt import FakeIssuer
from fastapi.testclient import TestClient
from health_analytics.app import create_app
from health_analytics.config import load_config
from health_analytics.settings import load_settings

TOKEN = "test-token"
INTERNAL = "internal-secret"
REPO_CONFIG = __import__("pathlib").Path(__file__).resolve().parents[3] / "config" / "health.yaml"


@pytest.fixture(scope="module")
def issuer():
    return FakeIssuer()


def cognito_env(issuer: FakeIssuer) -> dict[str, str]:
    return {"AUTH_MODE": "cognito", "COGNITO_USER_POOL_ID": issuer.pool_id,
            "COGNITO_APP_CLIENT_ID": issuer.client_id, "COGNITO_REGION": issuer.region}


@pytest.fixture
def cognito_app(issuer, tmp_path):
    url = f"sqlite:///{tmp_path / 'health.db'}"
    settings = load_settings({**cognito_env(issuer), "DATABASE_URL": url, "DBOPS_SERVICE_TOKEN": TOKEN,
                              "DBOPS_INTERNAL_TOKEN": INTERNAL, "DBOPS_HEALTH_CONFIG": str(REPO_CONFIG),
                              "DBOPS_USERS_FILE": str(tmp_path / "missing.yaml")})  # never read
    upgrade(url)
    engine = make_engine(url)
    app = create_app(settings, engine, load_config(settings.config_path))
    app.state.auth.verifier = TokenVerifier(settings.auth, fetch_jwks=issuer.jwks)
    yield app
    engine.dispose()


def get_fleet(app, headers: dict):
    with TestClient(app, headers=headers) as c:
        return c.get("/fleet")


def assert_authenticated(r):
    # no poll yet: an identified caller gets 503 stale, not 401
    assert r.status_code == 503 and r.json()["error"]["code"] == "stale", r.text


def assert_401(r):
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated", r.text


def test_settings_auth_defaults_to_local():
    assert load_settings({}).auth.mode == "local"


def test_local_mode_unchanged(settings, engine, cfg):
    app = create_app(settings, engine, cfg)
    assert_authenticated(get_fleet(app, {"X-DBOps-User": "amit", "X-DBOps-Service-Token": TOKEN}))
    assert_401(get_fleet(app, {"X-DBOps-User": "nobody", "X-DBOps-Service-Token": TOKEN}))


def test_cognito_bearer_ok(cognito_app, issuer):
    assert_authenticated(get_fleet(cognito_app, {"Authorization": f"Bearer {issuer.token('amit', ['READ'])}"}))


def test_health_accepts_internal_token_with_role(cognito_app):
    assert_authenticated(get_fleet(cognito_app, {"X-DBOps-Internal-Token": INTERNAL, "X-DBOps-User": "amit",
                                                 "X-DBOps-Role": "READ"}))


def test_health_rejects_role_header_without_internal_token(cognito_app):
    assert_401(get_fleet(cognito_app, {"X-DBOps-User": "amit", "X-DBOps-Role": "READ"}))
    assert_401(get_fleet(cognito_app, {"X-DBOps-User": "amit", "X-DBOps-Service-Token": TOKEN}))
    assert_401(get_fleet(cognito_app, {"X-DBOps-Internal-Token": "wrong", "X-DBOps-User": "amit",
                                       "X-DBOps-Role": "READ"}))


def test_revoked_token_401(cognito_app, issuer):
    token = issuer.token("amit", ["READ"])
    with cognito_app.state.engine.begin() as conn:
        revocations.revoke(conn, "amit", "disabled", datetime.now(UTC))
    assert_401(get_fleet(cognito_app, {"Authorization": f"Bearer {token}"}))


def test_cognito_missing_env_fails_startup(monkeypatch, issuer):
    from health_analytics.main import build_from_env

    monkeypatch.setenv("HEALTH_AWS_PROFILE", "health-profile")
    monkeypatch.delenv("AGENT_API_AWS_PROFILE", raising=False)
    monkeypatch.delenv("EXECUTOR_AWS_PROFILE", raising=False)
    for name, value in cognito_env(issuer).items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("COGNITO_REGION")
    with pytest.raises(RuntimeError, match="COGNITO_REGION"):
        build_from_env()


def test_cognito_without_internal_token_fails_settings_load(issuer):
    with pytest.raises(RuntimeError, match="DBOPS_INTERNAL_TOKEN"):
        load_settings(cognito_env(issuer))
