import pytest
from dbops_frontend.api.health import HealthApi

ORDER = ["legacy-reports-db", "prod-orders-db", "prod-analytics-db", "dev-sandbox-db", "staging-legacy-db",
         "staging-users-db", "prod-search-db", "dev-mysql-db", "prod-inventory-db", "staging-orders-db",
         "prod-users-db", "staging-payments-db", "prod-payments-db", "dev-orders-db"]


@pytest.fixture
def panel(view_app):
    def make(**kw):
        kw.setdefault("logged_in", "amit")
        return view_app("fleet_panel", **kw)
    return make


PROD_ORDERS = "fleet_row_us-east-1_cluster_prod-orders-db"


def row_key(at, ident):
    """The fleet row button for a (unique in the mock) identifier."""
    return next(b.key for b in at.button if b.key.startswith("fleet_row_") and b.label == f"`{ident}`")


def rows(at):
    return [b.label.strip("`") for b in at.button if b.key.startswith("fleet_row_")]


def test_header_and_as_of(panel):
    at = panel(); at.run()
    assert not at.exception
    assert "6 of 14 need attention" in at.markdown[0].value and ">CRITICAL<" in at.markdown[0].value
    assert at.caption[0].value.startswith("Data as of ")


def test_rows_worst_first(panel):
    at = panel(); at.run()
    assert rows(at) == ORDER


def test_row_shows_badge_and_reason(panel):
    at = panel(); at.run()
    texts = [m.value for m in at.markdown]
    assert any(">CRITICAL<" in t and "CPU p95 over 1 h: 91% (CloudWatch)" in t for t in texts)


def test_row_click_toggles_alarms(panel):
    at = panel(); at.run()
    at.button(key=PROD_ORDERS).click().run()
    assert at.session_state["fleet_open"] == ("us-east-1", "cluster", "prod-orders-db")
    assert any(m.value.startswith("⛔ ALARM") for m in at.markdown)
    at.button(key=PROD_ORDERS).click().run()
    assert "fleet_open" not in at.session_state
    assert not any(m.value.startswith("⛔ ALARM") for m in at.markdown)


def test_unreachable(panel):
    at = panel(health_url="http://127.0.0.1:9"); at.run()
    assert not at.exception
    assert at.error[0].value == "health-analytics unavailable, showing nothing rather than stale data"
    assert rows(at) == []


def test_empty_fleet(panel, monkeypatch):
    monkeypatch.setattr(HealthApi, "fleet", lambda self, **k: {"as_of": "2026-11-16T10:00:00Z", "databases": []})
    at = panel(); at.run()
    assert at.info[0].value == "No databases yet." and rows(at) == []


def test_alarms_empty(panel):
    at = panel(func="render_alarms", args=("dev-orders-db",)); at.run()
    assert at.caption[0].value == "Alarms · dev-orders-db" and at.caption[1].value == "No open alarms."


# ---- Final review Important #1: a hung health-analytics must not stall every page ----

FLEET = {"as_of": "2026-11-16T10:00:00Z", "databases": []}


def test_panel_uses_short_timeout(panel, monkeypatch):
    seen = []
    monkeypatch.setattr(HealthApi, "fleet", lambda self, **k: seen.append(self._timeout) or FLEET)
    at = panel()
    at.run()
    assert seen == [1.0]


def test_backoff_after_unreachable(panel, monkeypatch):
    from dbops_frontend.api.base import ServiceUnavailable

    calls = []

    def down(self, **k):
        calls.append(1)
        raise ServiceUnavailable("health-analytics")

    monkeypatch.setattr(HealthApi, "fleet", down)
    at = panel()
    at.run()
    at.run()
    assert len(calls) == 1   # second rerun within the back-off makes no call
    assert at.error[0].value == "health-analytics unavailable, showing nothing rather than stale data"


def test_row_labels_are_monospace(panel):
    at = panel()
    at.run()
    labels = [b.label for b in at.button if b.key.startswith("fleet_row_")]
    assert labels and all(lbl.startswith("`") and lbl.endswith("`") for lbl in labels)


def test_alarm_fields_escaped(panel, monkeypatch):
    alarm = {"name": "a", "metric": "m", "state": "ALARM", "threshold": "*90*", "since": "[x](http://e.x)",
             "description": "d"}
    monkeypatch.setattr(HealthApi, "alarms", lambda self, ident, **k: [alarm])
    at = panel(func="render_alarms", args=("prod-orders-db",))
    at.run()
    line = next(m.value for m in at.markdown if m.value.startswith("⛔ ALARM"))
    assert r"\*90\*" in line and r"\[x\]" in line


# ---- health-analytics: recommendations, captions, nullable fields ----

REC = {"title": "Tune <b>CPU</b>", "severity": "critical", "evidence": ["CPU p95: 91% <i>x</i>", "Second line"],
       "suggested_action": "Look at *top* statements"}


def _open(panel, ident, monkeypatch, recs=None, db_patch=None):
    if recs is not None:
        monkeypatch.setattr(HealthApi, "recommendations", lambda self, i, **k: recs)
    if db_patch:
        orig = HealthApi.fleet

        def fleet(self, **k):
            f = orig(self, **k)
            for d in f["databases"]:
                if d["identifier"] == ident:
                    d.update(db_patch)
            return f

        monkeypatch.setattr(HealthApi, "fleet", fleet)
    at = panel()
    at.run()
    at.button(key=row_key(at, ident)).click().run()
    return at


def test_recommendation_card(panel, monkeypatch):
    at = _open(panel, "prod-orders-db", monkeypatch, recs=[REC])
    assert not at.exception
    texts = [m.value for m in at.markdown]
    card = next(t for t in texts if ">CRITICAL<" in t and "Tune" in t)
    assert "&lt;b&gt;CPU" in card and "<b>CPU" not in card
    assert any("CPU p95: 91%" in t and "&lt;i&gt;x" in t for t in texts)
    assert not any("<i>x</i>" in t for t in texts)
    assert any(r"\*top\*" in c.value for c in at.caption)


def test_no_recommendations(panel, monkeypatch):
    at = _open(panel, "prod-orders-db", monkeypatch, recs=[])
    assert "No recommendations." in [c.value for c in at.caption]


def test_recommendations_failure_is_contained(panel, monkeypatch):
    from dbops_frontend.api.base import ApiError

    def boom(self, i, **k):
        raise ApiError(500, "internal", "boom")

    monkeypatch.setattr(HealthApi, "recommendations", boom)
    at = panel()
    at.run()
    at.button(key=PROD_ORDERS).click().run()
    assert not at.exception and rows(at) == ORDER
    assert any(m.value.startswith("⛔ ALARM") for m in at.markdown)


def test_baseline_and_incomplete_captions(panel, monkeypatch):
    at = _open(panel, "prod-orders-db", monkeypatch, recs=[],
               db_patch={"baseline_hours": 12, "data_incomplete": True})
    caps = [c.value for c in at.caption]
    assert "baseline building (12 h of 24)" in caps and "some checks couldn't read AWS" in caps


def test_anomaly_alarm_has_no_numeric_threshold(panel, monkeypatch):
    alarm = {"name": "a", "metric": "CPUUtilization", "state": "ALARM", "threshold": None, "since": "s",
             "description": "outside the 3σ anomaly band"}
    monkeypatch.setattr(HealthApi, "alarms", lambda self, ident, **k: [alarm])
    at = panel(func="render_alarms", args=("prod-orders-db",))
    at.run()
    line = next(m.value for m in at.markdown if m.value.startswith("⛔ ALARM"))
    assert "anomaly band" in line and "None" not in line


def test_null_storage_row_renders(panel, monkeypatch):
    nul = {"free_gb": None, "trend_gb_per_day": None, "days_to_full": None, "days_to_90_pct": None,
           "used_pct": None}
    at = _open(panel, "prod-orders-db", monkeypatch, recs=[], db_patch={"storage": nul})
    assert not at.exception
    assert "no storage signal" in [c.value for c in at.caption]


# ---- fix round 1: escaping of the API reason; panel-level fallback ----

def _patch_fleet(monkeypatch, ident, patch, drop=()):
    orig = HealthApi.fleet

    def fleet(self, **k):
        f = orig(self, **k)
        for d in f["databases"]:
            if d["identifier"] == ident:
                d.update(patch)
                for key in drop:
                    d.pop(key, None)
        return f

    monkeypatch.setattr(HealthApi, "fleet", fleet)


def test_reason_and_evidence_escaped(panel, monkeypatch):
    nasty = "<script>alert(1)</script> *bold* [x](http://evil)\nline2"
    _patch_fleet(monkeypatch, "prod-orders-db", {"reason": nasty})
    rec = {"title": "t", "severity": "info", "evidence": [nasty], "suggested_action": "a"}
    at = _open(panel, "prod-orders-db", monkeypatch, recs=[rec])
    row = next(m.value for m in at.markdown if ">CRITICAL<" in m.value and "script" in m.value)
    card = next(m.value for m in at.markdown if ">INFO<" in m.value)
    for text in (row, card):
        assert "&lt;script&gt;" in text and r"\*bold\*" in text and r"\[x\]" in text
        assert "[x](" not in text and "*bold*" not in text.replace(r"\*bold\*", "")
    assert "\n" not in row


def test_panel_fallback_reason_null(panel, monkeypatch):
    _patch_fleet(monkeypatch, "prod-orders-db", {"reason": None})
    at = panel(); at.run()
    assert any(">CRITICAL<" in m.value and "Storage full in 9 days · Score 42 · 2 alarms" in m.value
               for m in at.markdown)


def test_panel_fallback_keys_absent(panel, monkeypatch):
    _patch_fleet(monkeypatch, "prod-orders-db", {}, drop=("reason", "status"))
    at = panel(); at.run()
    assert any(">CRITICAL<" in m.value and "Storage full in 9 days · Score 42 · 2 alarms" in m.value
               for m in at.markdown)


# ---- final review Important #2: rows sharing an identifier are told apart by (region, kind, identifier) ----

def _twin(region: str, status: str) -> dict:
    return {"identifier": "orders-db", "kind": "instance", "engine": "postgres", "instance_class": "db.r6g.large",
            "env": "prod", "region": region, "health_score": 40, "status": status, "reason": f"in {region}",
            "storage": {"free_gb": 10.0, "trend_gb_per_day": 0.0, "days_to_full": None, "days_to_90_pct": None,
                        "used_pct": 50.0},
            "open_alarms": 0, "data_incomplete": False, "baseline_hours": None}


def test_rows_sharing_an_identifier(panel, monkeypatch):
    fleet = {"as_of": "2026-11-16T10:00:00Z",
             "databases": [_twin("us-east-1", "CRITICAL"), _twin("eu-west-1", "WARNING")]}
    calls = []
    monkeypatch.setattr(HealthApi, "fleet", lambda self, **k: fleet)
    monkeypatch.setattr(HealthApi, "alarms",
                        lambda self, ident, **k: calls.append(("alarms", ident, k)) or [])
    monkeypatch.setattr(HealthApi, "recommendations",
                        lambda self, ident, **k: calls.append(("recs", ident, k)) or [])
    at = panel(); at.run()
    assert not at.exception
    keys = [b.key for b in at.button if b.key.startswith("fleet_row_")]
    assert len(keys) == 2 and len(set(keys)) == 2
    for region in ("us-east-1", "eu-west-1"):
        calls.clear()
        at.button(key=f"fleet_row_{region}_instance_orders-db").click().run()
        assert not at.exception
        want = {"region": region, "kind": "instance"}
        assert calls == [("alarms", "orders-db", want), ("recs", "orders-db", want)]


def test_health_client_passes_region_and_kind(monkeypatch):
    seen = []
    monkeypatch.setattr(HealthApi, "_get", lambda self, path, params=None: seen.append((path, params)) or [])
    h = HealthApi("http://x", "amit", "t")
    h.alarms("orders-db", region="eu-west-1", kind="instance")
    h.recommendations("orders-db", region="eu-west-1", kind="cluster")
    assert seen == [("/fleet/orders-db/alarms", {"region": "eu-west-1", "kind": "instance"}),
                    ("/fleet/orders-db/recommendations", {"region": "eu-west-1", "kind": "cluster"})]
