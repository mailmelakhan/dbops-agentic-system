from dbops_core.scope import ScopedDb
from health_analytics.forecast import forecast
from health_analytics.model import DbReading

GIB = 1024**3


def _db(engine="postgres", kind="instance"):
    return ScopedDb("us-east-1", "d", kind, engine, "db.t3.micro", "available", None, (), "arn", True)


def _r(daily=(), hourly=(), allocated=100, max_alloc=None, free=20, engine="postgres"):
    return DbReading(db=_db(engine), status="available", instance_class="db.t3.micro", engine=engine, env="prod",
                     allocated_gib=allocated, max_allocated_gib=max_alloc,
                     minute={"free_storage_bytes": [free * GIB]},
                     daily_used_bytes=[d * GIB for d in daily], hourly_used_bytes=[h * GIB for h in hourly])


def test_rising(cfg):
    f = forecast(_r(daily=[70 + i for i in range(11)]), cfg)  # 70..80 used, 1 GiB/day
    assert (f.days_to_90_pct, f.days_to_full) == (10, 20)
    assert round(f.trend_gb_per_day, 6) == 1.0 and round(f.used_pct) == 80 and f.free_gb == 20


def test_flat_and_falling(cfg):
    for series in ([80] * 5, [80, 79, 78]):
        f = forecast(_r(daily=series), cfg)
        assert f.days_to_full is None and f.days_to_90_pct is None
    assert forecast(_r(daily=[80, 79, 78]), cfg).trend_gb_per_day < 0


def test_under_24h(cfg):
    f = forecast(_r(hourly=[80.0] * 10), cfg)
    assert f.days_to_full is None and f.trend_gb_per_day is None and f.used_pct is not None


def test_hourly_fit(cfg):
    f = forecast(_r(daily=[80], hourly=[80 - 30 / 24 + i / 24 for i in range(31)]), cfg)
    assert f.days_to_full == 20


def test_autoscaling_uses_max(cfg):
    f = forecast(_r(daily=[78, 79, 80], allocated=100, max_alloc=500), cfg)
    assert round(f.used_pct) == 80 * 100 // 500 and f.days_to_full == 420


def test_aurora_all_none(cfg):
    f = forecast(_r(daily=[1, 2, 3], engine="aurora-postgresql"), cfg)
    assert f == forecast(_r(engine="aurora-mysql", daily=[]), cfg)
    assert (f.used_pct, f.days_to_full, f.trend_gb_per_day, f.free_gb) == (None,) * 4
