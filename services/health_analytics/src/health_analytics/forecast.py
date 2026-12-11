"""Storage forecast: least-squares fit of used bytes (spec 7.6)."""

from __future__ import annotations

import math
from dataclasses import dataclass

from health_analytics.config import HealthConfig
from health_analytics.denominators import GIB, storage_capacity_bytes
from health_analytics.model import DbReading


@dataclass(frozen=True)
class ForecastResult:
    days_to_90_pct: int | None = None
    days_to_full: int | None = None
    trend_gb_per_day: float | None = None
    used_pct: float | None = None
    free_gb: float | None = None


def _slope(ys: list[float]) -> float:
    n = len(ys)
    mx, my = (n - 1) / 2, sum(ys) / n
    den = sum((i - mx) ** 2 for i in range(n))
    return sum((i - mx) * (y - my) for i, y in enumerate(ys)) / den


def _latest_free(reading: DbReading) -> float | None:
    for series in (reading.minute, reading.hourly):
        values = series.get("free_storage_bytes")
        if values:
            return values[-1]
    return None


def forecast(reading: DbReading, cfg: HealthConfig) -> ForecastResult:
    if reading.db.kind == "cluster" or reading.engine.startswith("aurora") or not reading.allocated_gib:
        return ForecastResult()
    free = _latest_free(reading)
    if free is None:
        return ForecastResult()
    capacity = storage_capacity_bytes(reading.allocated_gib, reading.max_allocated_gib)
    used = reading.allocated_gib * GIB - free
    result = {"used_pct": used / capacity * 100, "free_gb": free / GIB}
    daily = reading.daily_used_bytes[-cfg.fit_days:]
    if len(daily) >= 2:
        slope = _slope(daily)
    elif len(reading.hourly_used_bytes) >= 24:
        slope = _slope(reading.hourly_used_bytes) * 24
    else:
        return ForecastResult(**result)
    result["trend_gb_per_day"] = slope / GIB
    if slope > 0:
        result["days_to_90_pct"] = max(0, math.floor((0.9 * capacity - used) / slope))
        result["days_to_full"] = max(0, math.floor((capacity - used) / slope))
    return ForecastResult(**result)
