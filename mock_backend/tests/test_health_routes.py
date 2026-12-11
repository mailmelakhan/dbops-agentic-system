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
