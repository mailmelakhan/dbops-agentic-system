"""/admin/users* over HTTP: PRIVILEGED only, contract-checked, local mode read-only (login design §5.5, §6)."""

import pytest
import sqlalchemy as sa
from dbops_core import revocations
from dbops_core.db import make_engine
from dbops_core.migrate import upgrade
from dbops_core.schema import audit
from dbops_core_testing.fake_cognito import POOL_ID, FakeCognito
from dbops_core_testing.fake_jwt import FakeIssuer
from executor.app import create_app
from executor.settings import load_settings
from executor.users import CognitoDirectory
from fastapi.testclient import TestClient

ROUTES = [
    ("get", "/admin/users", None),
    ("post", "/admin/users", {"username": "newbie", "email": "newbie@example.com", "role": "READ"}),
    ("post", "/admin/users/amit/role", {"role": "SAFE-WRITE"}),
    ("post", "/admin/users/amit/disable", None),
    ("post", "/admin/users/amit/enable", None),
    ("post", "/admin/users/amit/reset-password", None),
    ("post", "/admin/users/amit/reset-mfa", None),
    ("post", "/admin/users/amit/resend-invite", None),
]


@pytest.fixture(scope="module")
def issuer():
    return FakeIssuer()


@pytest.fixture
def fake_cognito():
    f = FakeCognito()
    f.add_user("lakhan", groups=("PRIVILEGED",))
    f.add_user("ankit", groups=("PRIVILEGED",))
    f.add_user("geeta", groups=("SAFE-WRITE",))
    f.add_user("amit", groups=("READ",), mfa=False)
    return f


@pytest.fixture
def cognito_client(issuer, fake_cognito, tmp_path):
    url = f"sqlite:///{tmp_path / 'exec.db'}"
    settings = load_settings({
        "AUTH_MODE": "cognito", "COGNITO_USER_POOL_ID": issuer.pool_id, "COGNITO_APP_CLIENT_ID": issuer.client_id,
        "COGNITO_REGION": issuer.region, "DATABASE_URL": url, "DBOPS_USERS_FILE": str(tmp_path / "missing.yaml")})
    upgrade(url)
    engine = make_engine(url)
    app = create_app(settings, engine, rds_view=None, scope=None, clock=None,
                     directory=CognitoDirectory(fake_cognito, POOL_ID))
    from dbops_core.auth import TokenVerifier
    app.state.auth.verifier = TokenVerifier(settings.auth, fetch_jwks=issuer.jwks)

    def make(username: str, role: str) -> TestClient:
        return TestClient(app, headers={"Authorization": f"Bearer {issuer.token(username, [role])}"})

    yield make
    engine.dispose()


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_non_privileged_403(cognito_client, method, path, body):
    for username, role in (("geeta", "SAFE-WRITE"), ("amit", "READ")):
        r = cognito_client(username, role).request(method, path, json=body)
        assert r.status_code == 403, r.text
        assert r.json()["error"]["code"] == "forbidden_role"


def test_non_privileged_403_in_local_mode(client):
    assert client("geeta").get("/admin/users").status_code == 403
    assert client("geeta").post("/admin/users/amit/disable").status_code == 403


def test_list(cognito_client, contract):
    r = cognito_client("lakhan", "PRIVILEGED").get("/admin/users")
    assert r.status_code == 200, r.text
    contract.check("get", "/admin/users", 200, r.json())
    assert [u["username"] for u in r.json()] == ["amit", "ankit", "geeta", "lakhan"]
    amit = next(u for u in r.json() if u["username"] == "amit")
    assert amit["role"] == "READ" and amit["status"] == "enabled" and amit["mfa_enabled"] is False


def test_create(cognito_client, contract):
    r = cognito_client("lakhan", "PRIVILEGED").post(
        "/admin/users", json={"username": "newbie", "email": "newbie@example.com", "role": "READ"})
    assert r.status_code == 200, r.text
    contract.check("post", "/admin/users", 200, r.json())
    assert r.json()["username"] == "newbie" and r.json()["role"] == "READ"
    assert r.json()["status"] == "must_change_password"


def test_create_errors(cognito_client, contract):
    c = cognito_client("lakhan", "PRIVILEGED")
    r = c.post("/admin/users", json={"username": "BAD NAME", "email": "x@example.com", "role": "READ"})
    assert r.status_code == 400
    contract.check("post", "/admin/users", 400, r.json())
    r = c.post("/admin/users", json={"username": "amit", "email": "x@example.com", "role": "READ"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "exists"
    contract.check("post", "/admin/users", 409, r.json())
    assert c.post("/admin/users", json={"username": "someone", "email": "x@example.com", "role": "ROOT"}
                  ).status_code == 422


def test_change_role(cognito_client, contract):
    c = cognito_client("lakhan", "PRIVILEGED")
    r = c.post("/admin/users/amit/role", json={"role": "SAFE-WRITE"})
    assert r.status_code == 200, r.text
    contract.check("post", "/admin/users/{username}/role", 200, r.json())
    assert r.json()["role"] == "SAFE-WRITE"
    r = c.post("/admin/users/ghost/role", json={"role": "READ"})
    assert r.status_code == 404
    contract.check("post", "/admin/users/{username}/role", 404, r.json())
    r = c.post("/admin/users/lakhan/role", json={"role": "READ"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "self_change"
    contract.check("post", "/admin/users/{username}/role", 409, r.json())


def test_disable_and_enable(cognito_client, contract):
    c = cognito_client("lakhan", "PRIVILEGED")
    r = c.post("/admin/users/amit/disable")
    assert r.status_code == 200, r.text
    contract.check("post", "/admin/users/{username}/disable", 200, r.json())
    assert r.json()["status"] == "disabled"
    r = c.post("/admin/users/amit/enable")
    assert r.status_code == 200, r.text
    contract.check("post", "/admin/users/{username}/enable", 200, r.json())
    assert r.json()["status"] == "enabled"
    assert c.post("/admin/users/ghost/disable").status_code == 404
    assert c.post("/admin/users/lakhan/disable").json()["error"]["code"] == "self_change"


@pytest.mark.parametrize("action", ["reset-password", "reset-mfa", "resend-invite"])
def test_no_body_actions(cognito_client, contract, fake_cognito, action):
    if action == "resend-invite":
        fake_cognito.add_user("fresh", groups=("READ",), status="FORCE_CHANGE_PASSWORD")
        username = "fresh"
    else:
        username = "amit"
    r = cognito_client("lakhan", "PRIVILEGED").post(f"/admin/users/{username}/{action}")
    assert r.status_code == 200, r.text
    assert r.json() == {}
    contract.check("post", f"/admin/users/{{username}}/{action}", 200, r.json())


def test_local_mode_lists_users_yaml_readonly(client, contract):
    r = client("lakhan").get("/admin/users")
    assert r.status_code == 200, r.text
    contract.check("get", "/admin/users", 200, r.json())
    by = {u["username"]: u for u in r.json()}
    assert set(by) == {"lakhan", "ankit", "geeta", "amit"}
    assert by["geeta"] == {"username": "geeta", "email": "", "role": "SAFE-WRITE", "status": "enabled",
                           "mfa_enabled": False, "created_at": None}


@pytest.mark.parametrize("method,path,body", [r for r in ROUTES if r[0] == "post"])
def test_local_mode_mutations_409(client, contract, method, path, body):
    r = client("lakhan").post(path, json=body)
    assert r.status_code == 409, r.text
    assert r.json()["error"] == {"code": "local_mode", "message": "User management runs in AWS (AUTH_MODE=cognito)"}
    key = "/admin/users" if path == "/admin/users" else "/admin/users/{username}/" + path.rsplit("/", 1)[1]
    contract.check("post", key, 409, r.json())


@pytest.mark.parametrize("action", ["enable", "reset-password", "reset-mfa", "resend-invite", "disable"])
def test_unknown_user_404_no_audit_no_revocation(cognito_client, contract, action):
    c = cognito_client("lakhan", "PRIVILEGED")
    r = c.post(f"/admin/users/ghost/{action}")
    assert r.status_code == 404, r.text
    assert r.json()["error"]["code"] == "not_found"
    contract.check("post", f"/admin/users/{{username}}/{action}", 404, r.json())
    engine = c.app.state.engine
    with engine.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(audit)).scalar() == 0
        assert revocations.load_all(conn) == {}


def test_create_app_rejects_mode_directory_mismatch(issuer, tmp_path):
    url = f"sqlite:///{tmp_path / 'x.db'}"
    cognito = load_settings({"AUTH_MODE": "cognito", "COGNITO_USER_POOL_ID": issuer.pool_id,
                             "COGNITO_APP_CLIENT_ID": issuer.client_id, "COGNITO_REGION": issuer.region,
                             "DATABASE_URL": url})
    local = load_settings({"DATABASE_URL": url, "DBOPS_USERS_FILE": str(tmp_path / "u.yaml")})
    directory = CognitoDirectory(FakeCognito(), POOL_ID)
    with pytest.raises(RuntimeError, match="needs a user directory"):
        create_app(cognito, None, rds_view=None, scope=None, clock=None)
    with pytest.raises(RuntimeError, match="only valid with AUTH_MODE=cognito"):
        create_app(local, None, rds_view=None, scope=None, clock=None, directory=directory)


def test_cognito_list_never_reads_users_file(cognito_client):
    c = cognito_client("lakhan", "PRIVILEGED")
    users_file = c.app.state.settings.users_file
    assert not users_file.exists()  # reading it would raise
    r = c.get("/admin/users")
    assert r.status_code == 200 and len(r.json()) == 4
