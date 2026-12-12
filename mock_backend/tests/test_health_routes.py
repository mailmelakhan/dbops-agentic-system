def test_fleet_matches_contract_and_seed(client, contract):
    body = client("amit").get("/fleet").json()
    contract.check("health-analytics", "get", "/fleet", 200, body)
    assert len(body["databases"]) == 14
    unhealthy = sorted(d["identifier"] for d in body["databases"] if d["health_score"] < 50)
    assert unhealthy == ["legacy-reports-db", "prod-orders-db"]


def test_fleet_filters_by_env_and_engine(client):
    dbs = client("amit").get("/fleet", params={"env": "prod", "engine": "aurora-postgresql"}).json()["databases"]
    assert dbs and all(d["env"] == "prod" and d["engine"] == "aurora-postgresql" for d in dbs)


def test_summary_counts(client, contract):
    body = client("amit").get("/fleet/summary").json()
    contract.check("health-analytics", "get", "/fleet/summary", 200, body)
    assert (body["total"], body["unhealthy"], body["under_30_days_to_full"]) == (14, 2, 3)


def test_alarms_for_known_and_unknown_db(client, contract):
    body = client("amit").get("/fleet/prod-orders-db/alarms").json()
    contract.check("health-analytics", "get", "/fleet/{identifier}/alarms", 200, body)
    assert len(body) == 2
    r = client("amit").get("/fleet/nope/alarms")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_refresh_is_rate_limited_to_once_a_minute(client, clock):
    c = client("amit")
    assert c.post("/refresh").status_code == 202
    r = c.post("/refresh")
    assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limited"
    clock.advance(61)
    assert c.post("/refresh").status_code == 202


def test_fleet_rows_carry_status_reason_and_nullable_storage(client):
    from mock_backend.seed import panel_status

    dbs = {d["identifier"]: d for d in client("amit").get("/fleet").json()["databases"]}
    for d in dbs.values():
        assert d["status"] == panel_status(d["health_score"], d["storage"]["days_to_full"], d["open_alarms"])
        assert (d["reason"] is None) == (d["status"] == "OK")
        assert d["data_incomplete"] is False
    assert {k for k, d in dbs.items() if d["storage"]["free_gb"] is None} == {"dev-orders-db"}
    assert dbs["dev-orders-db"]["storage"] == {"free_gb": None, "trend_gb_per_day": None, "days_to_full": None,
                                               "days_to_90_pct": None, "used_pct": None}
    assert dbs["prod-orders-db"]["status"] == "CRITICAL" and dbs["prod-orders-db"]["reason"]


def test_anomaly_alarm_has_null_threshold(client, contract):
    body = client("amit").get("/fleet/prod-payments-db/alarms").json()
    contract.check("health-analytics", "get", "/fleet/{identifier}/alarms", 200, body)
    assert [(a["state"], a["threshold"]) for a in body] == [("OK", None)]


def test_recommendations_match_contract(client, contract):
    c = client("amit")
    for ident in ("prod-orders-db", "legacy-reports-db"):
        body = c.get(f"/fleet/{ident}/recommendations").json()
        contract.check("health-analytics", "get", "/fleet/{identifier}/recommendations", 200, body)
        assert body
        ranks = [{"critical": 0, "warning": 1, "info": 2}[r["severity"]] for r in body]
        assert ranks == sorted(ranks)
    assert c.get("/fleet/dev-mysql-db/recommendations").json() == []
    r = c.get("/fleet/nope/recommendations")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_mock_slow_queries_conform(client, contract):
    c = client("amit")
    body = c.get("/slow-queries").json()
    contract.check("health-analytics", "get", "/slow-queries", 200, body)
    assert body["rows"] and body["unavailable"]
    assert any(r["shortened"] for r in body["rows"]) and not all(r["shortened"] for r in body["rows"])
    avgs = [r["avg_ms_per_call"] for r in body["rows"]]
    assert avgs == sorted(avgs, reverse=True)
    by_load = c.get("/slow-queries", params={"sort": "load_share", "window": "1h", "env": "prod"}).json()
    contract.check("health-analytics", "get", "/slow-queries", 200, by_load)
    assert by_load["rows"] and all(r["env"] == "prod" for r in by_load["rows"])
    shares = [r["load_share"] for r in by_load["rows"]]
    assert shares == sorted(shares, reverse=True)
    r = c.get("/slow-queries", params={"window": "2h"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"

    cluster = c.get("/fleet/prod-orders-db/slow-queries").json()
    contract.check("health-analytics", "get", "/fleet/{identifier}/slow-queries", 200, cluster)
    assert len({r["identifier"] for r in cluster["rows"]}) > 1  # one row per member
    assert all(r["cluster"] == "prod-orders-db" for r in cluster["rows"])
    r = c.get("/fleet/nope/slow-queries")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"

    started = c.post("/reports/slow-queries", json={"identifier": "prod-orders-db", "window": "24h"})
    assert started.status_code == 202
    contract.check("health-analytics", "post", "/reports/slow-queries", 202, started.json())
    report = c.get(f"/reports/{started.json()['report_id']}").json()
    assert report["kind"] == "slow_queries"
    r = c.post("/reports/slow-queries", json={"window": "24h"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"


def test_mock_fleet_sessions_conform(client, contract):
    body = client("amit").get("/fleet").json()
    contract.check("health-analytics", "get", "/fleet", 200, body)
    with_sessions = {d["identifier"]: d["sessions"] for d in body["databases"] if d.get("sessions")}
    assert len(with_sessions) == 2
    cluster = next(d for d in body["databases"] if d.get("sessions") and d["kind"] == "cluster")
    assert len(cluster["sessions"]) > 1  # one entry per member


def test_mock_slow_routes_422_like_the_contract(client, contract):
    c = client("amit")
    for path, spec in (("/slow-queries", "/slow-queries"),
                       ("/fleet/prod-orders-db/slow-queries", "/fleet/{identifier}/slow-queries")):
        r = c.get(path, params={"min_calls": -1})
        assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
        contract.check("health-analytics", "get", spec, 422, r.json())
    r = c.post("/reports/slow-queries", json={"identifier": ["prod-orders-db"], "window": "24h"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    contract.check("health-analytics", "post", "/reports/slow-queries", 422, r.json())
