"""CallerDep in both AUTH_MODEs (spec §5.1, §5.3, §5.4)."""

import time
from datetime import UTC, datetime

import pytest
import yaml
from dbops_core import revocations
from dbops_core.auth import AuthConfig, RevocationCache, TokenVerifier
from dbops_core.db import make_engine
from dbops_core.errors import install_error_handlers
from dbops_core.identity import CallerDep, install_auth
from dbops_core.migrate import upgrade
from dbops_core_testing.fake_jwt import FakeIssuer
from fastapi import FastAPI
from fastapi.testclient import TestClient

TOKEN = "svc-token"
INTERNAL = "internal-secret"
UNAVAILABLE = {"error": {"code": "auth_unavailable", "message": "Sign-in can't be checked right now"}}


@pytest.fixture(scope="module")
def issuer():
    return FakeIssuer()


@pytest.fixture
def engine(tmp_path):
    url = f"sqlite:///{tmp_path / 'auth.db'}"
    upgrade(url)
    eng = make_engine(url)
    yield eng
    eng.dispose()


@pytest.fixture
def users_file(tmp_path):
    path = tmp_path / "users.yaml"
    path.write_text(yaml.safe_dump({"users": [{"username": "amit", "role": "READ"},
                                              {"username": "lakhan", "role": "PRIVILEGED"}]}))
    return path


def cognito_cfg(issuer: FakeIssuer, internal_token: str | None = INTERNAL) -> AuthConfig:
    return AuthConfig(mode="cognito", pool_id=issuer.pool_id, client_id=issuer.client_id, region=issuer.region,
                      internal_token=internal_token)


def make_app(cfg: AuthConfig, *, engine, users_file=None, accept_internal=False, fetch_jwks=None) -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)
    install_auth(app, cfg, engine=engine, users_file=users_file, service_token=TOKEN, accept_internal=accept_internal)
    if fetch_jwks is not None:
        app.state.auth.verifier = TokenVerifier(cfg, fetch_jwks=fetch_jwks)

    @app.get("/whoami")
    def whoami(caller: CallerDep):
        return {"username": caller.username, "role": caller.role.value}

    return app


@pytest.fixture
def client_local(engine, users_file):
    app = make_app(AuthConfig.from_env({}), engine=engine, users_file=users_file)
    return TestClient(app)


@pytest.fixture
def client_cognito(engine, issuer, tmp_path):
    # users_file points nowhere: cognito mode must not read it
    app = make_app(cognito_cfg(issuer), engine=engine, users_file=tmp_path / "missing.yaml", fetch_jwks=issuer.jwks)
    return TestClient(app)


@pytest.fixture
def client_health(engine, issuer):
    app = make_app(cognito_cfg(issuer), engine=engine, users_file=None, accept_internal=True,
                   fetch_jwks=issuer.jwks)
    return TestClient(app)


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def assert_401(r):
    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "unauthenticated"


# --- local mode ---------------------------------------------------------------------------------------------------

def test_local_mode_unchanged(client_local):
    r = client_local.get("/whoami", headers={"X-DBOps-User": "amit", "X-DBOps-Service-Token": TOKEN})
    assert r.json() == {"username": "amit", "role": "READ"}
    r = client_local.get("/whoami", headers={"X-DBOps-User": "amit", "X-DBOps-Service-Token": "wrong"})
    assert r.status_code == 401
    assert r.json() == {"error": {"code": "unauthenticated", "message": "Missing or wrong service token"}}
    r = client_local.get("/whoami", headers={"X-DBOps-User": "nobody", "X-DBOps-Service-Token": TOKEN})
    assert r.json() == {"error": {"code": "unauthenticated", "message": "Unknown user 'nobody'"}}


def test_local_mode_ignores_bearer(client_local, issuer):
    assert_401(client_local.get("/whoami", headers=bearer(issuer.token("lakhan", ["PRIVILEGED"]))))


def test_local_mode_needs_users_file(engine):
    with pytest.raises(RuntimeError, match="DBOPS_USERS_FILE"):
        make_app(AuthConfig.from_env({}), engine=engine, users_file=None)


# --- cognito mode: bearer -----------------------------------------------------------------------------------------

def test_cognito_bearer_ok(client_cognito, issuer):
    r = client_cognito.get("/whoami", headers=bearer(issuer.token("geeta", ["SAFE-WRITE"])))
    assert r.json() == {"username": "geeta", "role": "SAFE-WRITE"}


def test_cognito_bearer_scheme_case_insensitive(client_cognito, issuer):
    r = client_cognito.get("/whoami", headers={"Authorization": "bearer " + issuer.token("amit", ["READ"])})
    assert r.json() == {"username": "amit", "role": "READ"}


@pytest.mark.parametrize("value", ["", "Bearer", "Bearer ", "Basic abc", "Token x.y.z", "Bearer garbage"])
def test_cognito_bad_authorization_401(client_cognito, value):
    assert_401(client_cognito.get("/whoami", headers={"Authorization": value}))


def test_cognito_missing_authorization_401(client_cognito):
    assert_401(client_cognito.get("/whoami"))


def test_cognito_no_role_403(client_cognito, issuer):
    r = client_cognito.get("/whoami", headers=bearer(issuer.token("geeta", [])))
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "forbidden"


def test_cognito_rejects_service_token_on_executor_and_agent(client_cognito):
    assert_401(client_cognito.get("/whoami", headers={"X-DBOps-User": "lakhan", "X-DBOps-Service-Token": TOKEN}))


def test_cognito_rejects_internal_token_without_accept_internal(client_cognito):
    r = client_cognito.get("/whoami", headers={"X-DBOps-Internal-Token": INTERNAL, "X-DBOps-User": "lakhan",
                                               "X-DBOps-Role": "PRIVILEGED"})
    assert_401(r)


def test_user_header_ignored_with_bearer(client_cognito, client_health, issuer):
    for client in (client_cognito, client_health):
        r = client.get("/whoami", headers={**bearer(issuer.token("amit", ["READ"])), "X-DBOps-User": "someone-else",
                                           "X-DBOps-Role": "PRIVILEGED", "X-DBOps-Internal-Token": INTERNAL})
        assert r.json() == {"username": "amit", "role": "READ"}


def test_bad_bearer_does_not_fall_back_to_internal(client_health):
    r = client_health.get("/whoami", headers={"Authorization": "Bearer garbage", "X-DBOps-Internal-Token": INTERNAL,
                                              "X-DBOps-User": "lakhan", "X-DBOps-Role": "PRIVILEGED"})
    assert_401(r)


# --- cognito mode: internal path (health-analytics) ---------------------------------------------------------------

def test_health_accepts_internal_token_with_role(client_health):
    r = client_health.get("/whoami", headers={"X-DBOps-Internal-Token": INTERNAL, "X-DBOps-User": "geeta",
                                              "X-DBOps-Role": "SAFE-WRITE"})
    assert r.json() == {"username": "geeta", "role": "SAFE-WRITE"}


def test_health_rejects_role_header_without_internal_token(client_health):
    assert_401(client_health.get("/whoami", headers={"X-DBOps-User": "geeta", "X-DBOps-Role": "PRIVILEGED"}))
    assert_401(client_health.get("/whoami", headers={"X-DBOps-User": "geeta", "X-DBOps-Role": "PRIVILEGED",
                                                     "X-DBOps-Service-Token": TOKEN}))


@pytest.mark.parametrize("headers", [
    {"X-DBOps-Internal-Token": "wrong", "X-DBOps-User": "geeta", "X-DBOps-Role": "READ"},
    {"X-DBOps-Internal-Token": "", "X-DBOps-User": "geeta", "X-DBOps-Role": "READ"},
    {"X-DBOps-Internal-Token": INTERNAL, "X-DBOps-User": "geeta", "X-DBOps-Role": "ADMIN"},
    {"X-DBOps-Internal-Token": INTERNAL, "X-DBOps-User": "geeta"},
    {"X-DBOps-Internal-Token": INTERNAL, "X-DBOps-Role": "READ"},
    {"X-DBOps-Internal-Token": INTERNAL, "X-DBOps-User": "", "X-DBOps-Role": "READ"},
])
def test_health_internal_path_rejects(client_health, headers):
    assert_401(client_health.get("/whoami", headers=headers))


def test_health_internal_path_off_without_configured_token(engine, issuer):
    app = make_app(cognito_cfg(issuer, internal_token=None), engine=engine, accept_internal=True,
                   fetch_jwks=issuer.jwks)
    r = TestClient(app).get("/whoami", headers={"X-DBOps-Internal-Token": "", "X-DBOps-User": "geeta",
                                                "X-DBOps-Role": "READ"})
    assert_401(r)


# --- revocation and availability ----------------------------------------------------------------------------------

def test_revoked_token_401_after_refresh(engine, issuer):
    now = {"t": 1000.0}
    app = make_app(cognito_cfg(issuer), engine=engine, fetch_jwks=issuer.jwks)
    app.state.auth.revocations = RevocationCache(engine, clock=lambda: now["t"], load=revocations.load_all)
    client = TestClient(app)
    old = issuer.token("geeta", ["SAFE-WRITE"], iat=int(time.time()) - 100)
    assert client.get("/whoami", headers=bearer(old)).status_code == 200

    with engine.begin() as conn:
        revocations.revoke(conn, "geeta", "disabled", datetime.now(UTC))
    assert client.get("/whoami", headers=bearer(old)).status_code == 200  # cached copy, not yet refreshed
    now["t"] += 11
    assert_401(client.get("/whoami", headers=bearer(old)))

    newer = issuer.token("geeta", ["SAFE-WRITE"], iat=int(time.time()) + 5)
    assert client.get("/whoami", headers=bearer(newer)).status_code == 200
    # other users are unaffected
    assert client.get("/whoami", headers=bearer(issuer.token("amit", ["READ"], iat=int(time.time()) - 100))).json() \
        == {"username": "amit", "role": "READ"}


def test_auth_unavailable_503_when_jwks_unreachable(engine, issuer):
    def down():
        raise OSError("unreachable")

    client = TestClient(make_app(cognito_cfg(issuer), engine=engine, fetch_jwks=down))
    r = client.get("/whoami", headers=bearer(issuer.token("amit", ["READ"])))
    assert r.status_code == 503
    assert r.json() == UNAVAILABLE


def test_auth_unavailable_503(engine, issuer):
    """The revocation list can't be loaded: every bearer request fails closed."""
    now = {"t": 1000.0}

    def broken(_conn):
        raise RuntimeError("db down")

    app = make_app(cognito_cfg(issuer), engine=engine, fetch_jwks=issuer.jwks)
    app.state.auth.revocations = RevocationCache(engine, clock=lambda: now["t"], load=broken)
    r = TestClient(app).get("/whoami", headers=bearer(issuer.token("amit", ["READ"])))
    assert r.status_code == 503
    assert r.json() == UNAVAILABLE


def test_internal_path_does_not_need_revocation_list(engine, issuer):
    def broken(_conn):
        raise RuntimeError("db down")

    app = make_app(cognito_cfg(issuer), engine=engine, accept_internal=True, fetch_jwks=issuer.jwks)
    app.state.auth.revocations = RevocationCache(engine, load=broken)
    r = TestClient(app).get("/whoami", headers={"X-DBOps-Internal-Token": INTERNAL, "X-DBOps-User": "amit",
                                                "X-DBOps-Role": "READ"})
    assert r.json() == {"username": "amit", "role": "READ"}


def test_cognito_does_not_read_users_file(engine, issuer, tmp_path, monkeypatch):
    from dbops_core import identity

    def boom(_path):
        raise AssertionError("users file read in cognito mode")

    monkeypatch.setattr(identity, "load_roles", boom)
    make_app(cognito_cfg(issuer), engine=engine, users_file=tmp_path / "users.yaml")
