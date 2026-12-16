from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

THRESHOLD_NAMES = ("cpu_pct", "storage_used_pct", "connections_pct", "freeable_mem_pct", "latency_ms",
                   "longest_txn_seconds", "blocked_sessions", "slow_query_ms")


REQUIRED_THRESHOLDS = THRESHOLD_NAMES


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Threshold:
    warning: float
    critical: float
    direction: Literal["above", "below"] = "above"
    anomaly_band: float | None = None


@dataclass(frozen=True)
class HealthConfig:
    thresholds: dict[str, Threshold]
    window_days: int
    min_hours: int
    sigma: float
    fit_days: int
    alert_days_to_full: int
    period_seconds: int
    datapoints_to_alarm: int
    evaluation_periods: int
    cooldown_minutes: int
    min_calls_per_hour: int
    list_limit: int
    idle_share_min: float
    # CPU, memory, connections and latency judge only this many latest minutes of the hour read each poll, so a
    # problem clears once that many minutes are fine again
    recent_minutes: int = 10


def _section(parent: dict, key: str, path: str, allowed: tuple[str, ...]) -> dict:
    if key not in parent:
        raise ConfigError(f"{path}: missing")
    node = parent[key]
    if not isinstance(node, dict):
        raise ConfigError(f"{path}: expected a mapping")
    _no_unknown(node, path, allowed)
    return node


def _no_unknown(node: dict, path: str, allowed: tuple[str, ...]) -> None:
    for k in node:
        if k not in allowed:
            raise ConfigError(f"{path}.{k}: unknown key")


def _num(node: dict, key: str, path: str, *, integer: bool = False) -> float:
    full = f"{path}.{key}"
    if key not in node:
        raise ConfigError(f"{full}: missing")
    v = node[key]
    if isinstance(v, bool) or not isinstance(v, int if integer else (int, float)):
        raise ConfigError(f"{full}: expected {'an integer' if integer else 'a number'}, got {v!r}")
    return v


def _threshold(node: object, path: str) -> Threshold:
    if not isinstance(node, dict):
        raise ConfigError(f"{path}: expected a mapping")
    _no_unknown(node, path, ("warning", "critical", "direction", "anomaly_band"))
    warning, critical = _num(node, "warning", path), _num(node, "critical", path)
    direction = node.get("direction", "above")
    if direction not in ("above", "below"):
        raise ConfigError(f"{path}.direction: must be 'above' or 'below', got {direction!r}")
    if (direction == "above" and warning > critical) or (direction == "below" and warning < critical):
        raise ConfigError(f"{path}: warning {warning} and critical {critical} are in the wrong order "
                          f"for direction {direction!r}")
    band = _num(node, "anomaly_band", path) if "anomaly_band" in node else None
    return Threshold(warning, critical, direction, band)


def load_config(path: Path) -> HealthConfig:
    try:
        doc = yaml.safe_load(Path(path).read_text())
    except (OSError, yaml.YAMLError) as e:
        raise ConfigError(f"{path}: cannot read: {e}") from e
    if not isinstance(doc, dict):
        raise ConfigError("config must be a mapping")
    _no_unknown(doc, "", ("health", "alarms", "alert_worker"))
    health = _section(doc, "health", "health", ("thresholds", "baseline", "storage_forecast", "slow_queries", "pooler",
                                                        "recent_window"))
    raw = _section(health, "thresholds", "health.thresholds", THRESHOLD_NAMES)
    for name in REQUIRED_THRESHOLDS:
        if name not in raw:
            raise ConfigError(f"health.thresholds.{name}: missing")
    thresholds = {name: _threshold(raw[name], f"health.thresholds.{name}") for name in raw}
    base = _section(health, "baseline", "health.baseline", ("window_days", "min_hours", "sigma"))
    fc = _section(health, "storage_forecast", "health.storage_forecast", ("fit_days", "alert_days_to_full"))
    sq = _section(health, "slow_queries", "health.slow_queries", ("min_calls_per_hour", "list_limit"))
    pooler = _section(health, "pooler", "health.pooler", ("idle_share_min",))
    idle_share_min = _num(pooler, "idle_share_min", "health.pooler")
    if not 0 < idle_share_min <= 1:
        raise ConfigError(f"health.pooler.idle_share_min: must be > 0 and <= 1, got {idle_share_min!r}")
    min_calls_per_hour = _num(sq, "min_calls_per_hour", "health.slow_queries", integer=True)
    if min_calls_per_hour < 0:
        raise ConfigError(f"health.slow_queries.min_calls_per_hour: must be >= 0, got {min_calls_per_hour!r}")
    list_limit = _num(sq, "list_limit", "health.slow_queries", integer=True)
    if list_limit < 1:
        raise ConfigError(f"health.slow_queries.list_limit: must be >= 1, got {list_limit!r}")
    recent = _section(health, "recent_window", "health.recent_window", ("minutes",))
    recent_minutes = _num(recent, "minutes", "health.recent_window", integer=True)
    if not 1 <= recent_minutes <= 60:  # the poll reads one hour of 1-minute points
        raise ConfigError(f"health.recent_window.minutes: must be 1-60, got {recent_minutes!r}")
    alarms = _section(doc, "alarms", "alarms", ("period_seconds", "datapoints_to_alarm", "evaluation_periods"))
    worker = _section(doc, "alert_worker", "alert_worker", ("cooldown_minutes",))
    return HealthConfig(
        thresholds=thresholds,
        window_days=_num(base, "window_days", "health.baseline", integer=True),
        min_hours=_num(base, "min_hours", "health.baseline", integer=True),
        sigma=_num(base, "sigma", "health.baseline"),
        fit_days=_num(fc, "fit_days", "health.storage_forecast", integer=True),
        alert_days_to_full=_num(fc, "alert_days_to_full", "health.storage_forecast", integer=True),
        period_seconds=_num(alarms, "period_seconds", "alarms", integer=True),
        datapoints_to_alarm=_num(alarms, "datapoints_to_alarm", "alarms", integer=True),
        evaluation_periods=_num(alarms, "evaluation_periods", "alarms", integer=True),
        cooldown_minutes=_num(worker, "cooldown_minutes", "alert_worker", integer=True),
        min_calls_per_hour=min_calls_per_hour,
        list_limit=list_limit,
        idle_share_min=idle_share_min,
        recent_minutes=recent_minutes,
    )
