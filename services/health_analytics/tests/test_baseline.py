import random

from health_analytics.baseline import baseline


def test_under_24h_is_building(cfg):
    r = baseline([50.0] * 23, cfg)
    assert (r.state, r.hours) == ("building", 23)


def test_24h_uses_available(cfg):
    r = baseline([50.0] * 24, cfg)
    assert r.state == "normal" and r.hours == 24 and r.mean == 50.0


def test_7d_window_caps_at_168(cfg):
    series = [1000.0] * 50 + [50.0] * 168 + [50.0]
    r = baseline(series, cfg)
    assert r.mean == 50.0 and r.hours == 219


def test_spike_flags_anomaly(cfg):
    rng = random.Random(1)
    series = [50 + rng.uniform(-1, 1) for _ in range(48)] + [80.0]
    assert baseline(series, cfg).state == "anomaly"


def test_zero_std_never_flags(cfg):
    assert baseline([50.0] * 30 + [99.0], cfg).state == "normal"
