from pathlib import Path

import pytest
import yaml
from health_analytics.config import ConfigError, Threshold, load_config


def test_shipped_config_loads(cfg):
    assert cfg.thresholds["cpu_pct"] == Threshold(70, 85, "above", 3)
    assert cfg.thresholds["freeable_mem_pct"].direction == "below"
    assert (cfg.cooldown_minutes, cfg.datapoints_to_alarm) == (10, 3)
    assert (cfg.window_days, cfg.min_hours, cfg.sigma, cfg.fit_days, cfg.alert_days_to_full) == (7, 24, 3, 14, 14)
    assert (cfg.period_seconds, cfg.evaluation_periods) == (60, 5)


def test_shipped_config_has_part5_values(cfg):
    assert cfg.thresholds["slow_query_ms"] == Threshold(1000, 5000)
    assert cfg.thresholds["blocked_sessions"] == Threshold(5, 20)
    assert cfg.thresholds["longest_txn_seconds"] == Threshold(300, 900)
    assert (cfg.min_calls_per_hour, cfg.list_limit, cfg.idle_share_min) == (5, 100, 0.5)


def _load(tmp_path, cpu):
    doc = yaml.safe_load((Path(__file__).resolve().parents[3] / "config" / "health.yaml").read_text())
    doc["health"]["thresholds"]["cpu_pct"] = cpu
    p = tmp_path / "h.yaml"
    p.write_text(yaml.safe_dump(doc))
    return load_config(p)


def test_unknown_key_rejected(tmp_path):
    with pytest.raises(ConfigError, match=r"health\.thresholds\.cpu_pct\.warnng"):
        _load(tmp_path, {"warnng": 70, "warning": 70, "critical": 85})


def test_missing_level_rejected(tmp_path):
    with pytest.raises(ConfigError, match=r"health\.thresholds\.cpu_pct\.critical"):
        _load(tmp_path, {"warning": 70})


@pytest.mark.parametrize("cpu", [{"warning": 90, "critical": 85}, {"warning": 10, "critical": 20, "direction": "below"}])
def test_wrong_order_rejected(tmp_path, cpu):
    with pytest.raises(ConfigError, match=r"health\.thresholds\.cpu_pct"):
        _load(tmp_path, cpu)


def _doc():
    return yaml.safe_load((Path(__file__).resolve().parents[3] / "config" / "health.yaml").read_text())


def _write(tmp_path, doc):
    p = tmp_path / "h.yaml"
    p.write_text(yaml.safe_dump(doc))
    return p


def test_missing_threshold_rejected(tmp_path):
    doc = _doc()
    del doc["health"]["thresholds"]["cpu_pct"]
    with pytest.raises(ConfigError, match=r"health\.thresholds\.cpu_pct"):
        load_config(_write(tmp_path, doc))


def test_missing_section_key_rejected(tmp_path):
    doc = _doc()
    del doc["alarms"]["evaluation_periods"]
    with pytest.raises(ConfigError, match=r"alarms\.evaluation_periods"):
        load_config(_write(tmp_path, doc))


@pytest.mark.parametrize("name", ["slow_query_ms", "blocked_sessions", "longest_txn_seconds"])
def test_part5_thresholds_required(tmp_path, name):
    doc = _doc()
    del doc["health"]["thresholds"][name]
    with pytest.raises(ConfigError, match=rf"health\.thresholds\.{name}: missing"):
        load_config(_write(tmp_path, doc))


@pytest.mark.parametrize("value", [1.5, 0, -0.1])
def test_idle_share_min_must_be_between_0_and_1(tmp_path, value):
    doc = _doc()
    doc["health"]["pooler"]["idle_share_min"] = value
    with pytest.raises(ConfigError, match=r"health\.pooler\.idle_share_min"):
        load_config(_write(tmp_path, doc))


def test_unknown_key_in_slow_queries_rejected(tmp_path):
    doc = _doc()
    doc["health"]["slow_queries"]["foo"] = 1
    with pytest.raises(ConfigError, match=r"health\.slow_queries\.foo: unknown key"):
        load_config(_write(tmp_path, doc))


@pytest.mark.parametrize("section", ["slow_queries", "pooler"])
def test_part5_sections_required(tmp_path, section):
    doc = _doc()
    del doc["health"][section]
    with pytest.raises(ConfigError, match=rf"health\.{section}: missing"):
        load_config(_write(tmp_path, doc))


@pytest.mark.parametrize(("key", "value", "message"), [
    ("min_calls_per_hour", -1, "must be >= 0"), ("list_limit", 0, "must be >= 1"), ("list_limit", -5, "must be >= 1")])
def test_slow_queries_values_in_range(tmp_path, key, value, message):
    doc = _doc()
    doc["health"]["slow_queries"][key] = value
    with pytest.raises(ConfigError, match=rf"health\.slow_queries\.{key}: {message}"):
        load_config(_write(tmp_path, doc))


def test_slow_queries_min_calls_zero_allowed(tmp_path):
    doc = _doc()
    doc["health"]["slow_queries"]["min_calls_per_hour"] = 0
    assert load_config(_write(tmp_path, doc)).min_calls_per_hour == 0


def test_recent_window_is_read(cfg):
    assert cfg.recent_minutes == 10


@pytest.mark.parametrize("minutes", [0, 61, 2.5])
def test_recent_window_out_of_range_rejected(tmp_path, minutes):
    doc = _doc()
    doc["health"]["recent_window"] = {"minutes": minutes}
    with pytest.raises(ConfigError, match=r"health\.recent_window\.minutes"):
        load_config(_write(tmp_path, doc))


def test_recent_window_missing_rejected(tmp_path):
    doc = _doc()
    del doc["health"]["recent_window"]
    with pytest.raises(ConfigError, match=r"health\.recent_window"):
        load_config(_write(tmp_path, doc))
