"""Baseline anomaly test over hourly means (spec 7.5)."""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Literal

from health_analytics.config import HealthConfig


@dataclass(frozen=True)
class BaselineResult:
    state: Literal["normal", "anomaly", "building"]
    hours: int
    mean: float | None = None
    std: float | None = None
    latest: float | None = None


def baseline(hourly: list[float], cfg: HealthConfig) -> BaselineResult:
    hours = len(hourly)
    if hours < cfg.min_hours or hours < 2:
        return BaselineResult("building", hours)
    window = hourly[:-1][-cfg.window_days * 24:]
    latest = hourly[-1]
    mean = statistics.fmean(window)
    std = statistics.pstdev(window)
    if std == 0:
        return BaselineResult("normal", hours, mean, std, latest)
    state = "anomaly" if abs(latest - mean) > cfg.sigma * std else "normal"
    return BaselineResult(state, hours, mean, std, latest)
