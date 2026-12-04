import pytest

INTERNAL = {"X-DBOps-Internal": "agent-api"}


@pytest.mark.parametrize("path", ["/internal/change-requests", "/internal/audit"])
def test_internal_routes_removed(client, path):
    """Part 3: agent-api writes CRs and audit rows to Postgres itself, so the mock's /internal/* bridge is gone."""
    r = client("geeta").post(path, json={}, headers=INTERNAL)
    assert r.status_code == 404
