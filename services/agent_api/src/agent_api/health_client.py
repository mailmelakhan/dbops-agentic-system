"""A small client for health-analytics' /fleet routes (spec §11), used by the get_database_health tool."""

import httpx
from dbops_core.scope import ScopedDb


class HealthUnavailable(Exception):
    """health-analytics can't answer: unreachable, erroring (including stale data), or has no row."""


class HealthClient:
    def __init__(self, base_url: str, service_token: str, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(base_url=base_url, transport=transport, timeout=5.0,
                                  headers={"X-DBOps-Service-Token": service_token})

    def _get(self, username: str, path: str, params: dict | None = None):
        try:
            resp = self._http.get(path, params=params, headers={"X-DBOps-User": username})
        except httpx.HTTPError as exc:
            raise HealthUnavailable("health-analytics unavailable") from exc
        if resp.status_code != 200:
            message = ""
            try:
                message = resp.json()["error"]["message"]
            except (ValueError, KeyError, TypeError):
                pass
            if resp.status_code >= 500:
                raise HealthUnavailable(f"health-analytics unavailable: {message or resp.status_code}")
            raise HealthUnavailable(message or f"health-analytics refused the request ({resp.status_code})")
        try:
            return resp.json()
        except ValueError as exc:
            raise HealthUnavailable("health-analytics unavailable: unreadable response") from exc

    def database_health(self, username: str, db: ScopedDb, *, cluster_managed: bool) -> dict:
        """The fleet row (with its sessions), recommendations and top 5 slow statements for a database. An Aurora member answers with its cluster's when the
        cluster is itself managed (`cluster_managed`); a member tagged on its own has its own row."""
        kind, identifier = ("cluster", db.cluster) if db.cluster and cluster_managed else (db.kind, db.identifier)
        fleet = self._get(username, "/fleet")
        row = next((d for d in fleet["databases"] if (d.get("region"), d.get("kind"), d.get("identifier"))
                    == (db.region, kind, identifier)), None)
        if row is None:
            raise HealthUnavailable(f"health-analytics has no data for {identifier} yet")
        recs = self._get(username, f"/fleet/{identifier}/recommendations", {"region": db.region, "kind": kind})
        try:
            slow = self._get(username, f"/fleet/{identifier}/slow-queries",
                             {"window": "1h", "region": db.region, "kind": kind})
            slow_statements = list(slow["rows"])[:5]
        except (HealthUnavailable, KeyError, TypeError):
            slow_statements = []  # health still answers without them
        return {"database": row, "recommendations": recs, "slow_statements": slow_statements}
