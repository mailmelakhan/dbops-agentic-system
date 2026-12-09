import pytest
from health_analytics.model import CheckResult
from health_analytics.scoring import panel_status, reason, rescore_row, score


def _c(name, level, ev=None):
    return CheckResult(name, level, ev)


def test_score():
    assert score([_c("cpu", "ok"), _c("memory", "unknown")]) == 100
    assert score([_c("cpu", "ok"), _c("memory", "warning")]) == 65
    assert score([_c("cpu", "critical"), _c("memory", "unknown")]) == 25
    assert score([]) == 100


@pytest.mark.parametrize("sc,days,alarms,want", [
    (100, None, 0, "OK"), (80, 31, 0, "OK"), (79, None, 0, "WARNING"), (50, None, 0, "WARNING"),
    (49, None, 0, "CRITICAL"), (100, 14, 0, "CRITICAL"), (100, 15, 0, "WARNING"), (100, 30, 0, "WARNING"),
    (100, None, 2, "WARNING"), (100, 0, 0, "CRITICAL"), (30, 5, 3, "CRITICAL")])
def test_panel_status(sc, days, alarms, want):
    assert panel_status(sc, days, alarms) == want


def test_panel_status_matches_frontend():
    fs = pytest.importorskip("dbops_frontend.fleet_status")
    for sc in (0, 49, 50, 79, 80, 100):
        for days in (None, 0, 14, 15, 30, 31):
            for alarms in (0, 1):
                db = {"health_score": sc, "storage": {"days_to_full": days}, "open_alarms": alarms}
                assert panel_status(sc, days, alarms) == fs.db_status(db).value


def test_reason():
    checks = [_c("cpu", "warning", "CPU w"), _c("memory", "critical", "Mem c"), _c("latency", "critical", "Lat c")]
    assert reason(checks, "CRITICAL") == "Mem c"
    assert reason(checks[:1], "WARNING") == "CPU w"
    assert reason(checks, "OK") is None


def test_rescore_row_alarm_flips_to_critical():
    row = {"identifier": "d", "storage": {"days_to_full": None}, "health_score": 100, "status": "OK",
           "reason": None, "open_alarms": 0}
    checks = [_c("cpu", "ok"), _c("alarms", "critical", "Alarm dbops-d-cpu-critical in ALARM")]
    out = rescore_row(row, checks, 1)
    assert (out["health_score"], out["status"], out["open_alarms"]) == (25, "CRITICAL", 1)
    assert out["reason"] == "Alarm dbops-d-cpu-critical in ALARM" and row["status"] == "OK"


def test_reason_for_days_band_without_failing_check():
    checks = [_c("cpu", "ok"), _c("storage", "ok")]
    out = rescore_row({"storage": {"days_to_full": 20}}, checks, 0)
    assert out["status"] == "WARNING" and out["reason"] == "Storage full in 20 days"
    assert reason(checks, "WARNING", 1, 0) == "Storage full in 1 day"
    assert reason(checks, "CRITICAL", 0, 0) == "Storage full"


def test_reason_for_open_alarms_only():
    checks = [_c("cpu", "ok"), _c("alarms", "ok")]
    out = rescore_row({"storage": {"days_to_full": None}}, checks, 2)
    assert out["status"] == "WARNING" and out["reason"] == "2 alarms open"
    assert rescore_row({}, checks, 1)["reason"] == "1 alarm open"


def test_reason_none_when_ok_and_score_fallback():
    assert rescore_row({}, [_c("cpu", "ok")], 0)["reason"] is None
    assert reason([_c("cpu", "unknown")], "WARNING") == "Score 100"
