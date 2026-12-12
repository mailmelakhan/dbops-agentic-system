from dbops_frontend.api.base import ServiceClient


class HealthApi(ServiceClient):
    service = "health-analytics"

    def fleet(self, env: str | None = None, engine: str | None = None) -> dict:
        return self._get("/fleet", {"env": env, "engine": engine})

    def summary(self) -> dict:
        return self._get("/fleet/summary")

    def alarms(self, identifier: str, region: str | None = None, kind: str | None = None) -> list[dict]:
        return self._get(f"/fleet/{identifier}/alarms", {"region": region, "kind": kind})

    def recommendations(self, identifier: str, region: str | None = None, kind: str | None = None) -> list[dict]:
        return self._get(f"/fleet/{identifier}/recommendations", {"region": region, "kind": kind})

    def refresh(self) -> None:
        self._post("/refresh")

    def start_fleet_report(self, env: str | None = None) -> str:
        return self._post("/reports/fleet-health", {"env": env})["report_id"]

    def slow_queries(self, window: str = "24h", sort: str = "avg_ms_per_call", **filters) -> dict:
        """filters: env, engine, region, identifier, min_calls (None values are dropped)."""
        return self._get("/slow-queries", {"window": window, "sort": sort, **filters})

    def fleet_slow_queries(self, identifier: str, region: str | None = None, kind: str | None = None,
                           window: str = "1h") -> dict:
        return self._get(f"/fleet/{identifier}/slow-queries", {"region": region, "kind": kind, "window": window})

    def start_slow_query_report(self, *, identifier: str | None = None, region: str | None = None,
                                kind: str | None = None, env: str | None = None, window: str = "24h") -> str:
        body = {"identifier": identifier, "region": region, "kind": kind, "env": env, "window": window}
        return self._post("/reports/slow-queries", body)["report_id"]
