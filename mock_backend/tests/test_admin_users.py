"""The mock's /admin/users* conform to contracts/executor.yaml and keep the real rules."""

import pytest


def test_mock_admin_routes_conform(client, contract):
    c = client("lakhan")
    r = c.get("/admin/users")
    assert r.status_code == 200
    contract.check("executor", "get", "/admin/users", 200, r.json())
    assert {u["username"] for u in r.json()} == {"lakhan", "ankit", "geeta", "amit"}

    r = c.post("/admin/users", json={"username": "newbie", "email": "newbie@example.com", "role": "READ"})
    assert r.status_code == 200
    contract.check("executor", "post", "/admin/users", 200, r.json())

    r = c.post("/admin/users/newbie/role", json={"role": "SAFE-WRITE"})
    contract.check("executor", "post", "/admin/users/{username}/role", 200, r.json())
    assert r.json()["role"] == "SAFE-WRITE"
    r = c.post("/admin/users/newbie/disable")
    contract.check("executor", "post", "/admin/users/{username}/disable", 200, r.json())
    assert r.json()["status"] == "disabled"
    r = c.post("/admin/users/newbie/enable")
    contract.check("executor", "post", "/admin/users/{username}/enable", 200, r.json())
    for action in ("reset-password", "reset-mfa", "resend-invite"):
        r = c.post(f"/admin/users/newbie/{action}")
        assert r.status_code == 200
        contract.check("executor", "post", f"/admin/users/{{username}}/{action}", 200, r.json())


def test_mock_admin_errors_conform(client, contract):
    c = client("lakhan")
    cases = [
        ("/admin/users", {"username": "No Good", "email": "a@b.co", "role": "READ"}, 400),
        ("/admin/users", {"username": "amit", "email": "x@b.co", "role": "READ"}, 409),
        ("/admin/users/ghost/role", {"role": "READ"}, 404),
        ("/admin/users/lakhan/role", {"role": "READ"}, 409),
        ("/admin/users/lakhan/disable", None, 409),
        ("/admin/users/ghost/disable", None, 404),
        ("/admin/users/ghost/enable", None, 404),
        ("/admin/users/ghost/reset-password", None, 404),
        ("/admin/users/ghost/reset-mfa", None, 404),
        ("/admin/users/ghost/resend-invite", None, 404),
    ]
    for path, body, status in cases:
        r = c.post(path, json=body)
        assert r.status_code == status, (path, r.text)
        key = path if path == "/admin/users" else "/admin/users/{username}/" + path.rsplit("/", 1)[1]
        contract.check("executor", "post", key, status, r.json())


def test_mock_last_admin(client):
    c = client("lakhan")
    assert c.post("/admin/users/ankit/disable").status_code == 200
    c2 = client("ankit")  # still known to users.yaml; disabling lakhan would leave zero admins
    assert c2.post("/admin/users/lakhan/disable").json()["error"]["code"] == "last_admin"


@pytest.mark.parametrize("who", ["geeta", "amit"])
def test_mock_non_privileged_403(client, who):
    c = client(who)
    assert c.get("/admin/users").status_code == 403
    assert c.post("/admin/users/amit/disable").status_code == 403
