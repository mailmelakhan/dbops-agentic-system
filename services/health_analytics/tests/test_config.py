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


def test_part5_thresholds_accepted(cfg):
    assert cfg.thresholds["longest_txn_seconds"] == Threshold(300, 900)
    assert cfg.thresholds["blocked_sessions"] == Threshold(5, 20)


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


def test_part5_thresholds_optional(tmp_path):
    doc = _doc()
    del doc["health"]["thresholds"]["longest_txn_seconds"]
    del doc["health"]["thresholds"]["blocked_sessions"]
    cfg = load_config(_write(tmp_path, doc))
    assert "longest_txn_seconds" not in cfg.thresholds and "cpu_pct" in cfg.thresholds
