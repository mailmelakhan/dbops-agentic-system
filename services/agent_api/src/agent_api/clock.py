"""Current time and CloudWatch-ready time windows for the agent.

The model has no clock of its own, and the AWS CLI only takes absolute timestamps, so "the past 3 days"
has to be turned into real UTC times here rather than guessed by the model.
"""

import math
from datetime import UTC, datetime, timedelta

# CloudWatch returns at most 1,440 datapoints per get-metric-statistics call.
MAX_DATAPOINTS = 1440
# CloudWatch keeps 1-minute data for 15 days, 5-minute data for 63 days and 1-hour data for 455 days.
MAX_LOOKBACK_HOURS = 455 * 24


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def metric_period(start: datetime, end: datetime, now: datetime) -> int:
    """The smallest period (seconds) that keeps the window under the datapoint cap and matches the
    resolution CloudWatch still holds for data as old as `start`."""
    seconds = (end - start).total_seconds()
    period = max(60, math.ceil(seconds / MAX_DATAPOINTS / 60) * 60)
    age = now - start
    step = 3600 if age > timedelta(days=63) else 300 if age > timedelta(days=15) else 60
    return math.ceil(period / step) * step


def time_range(lookback_hours: float, now: datetime) -> dict:
    """A window ending now and starting `lookback_hours` earlier, with a CloudWatch period for it."""
    if not 0 < lookback_hours <= MAX_LOOKBACK_HOURS:
        raise ValueError(f"lookback_hours must be greater than 0 and at most {MAX_LOOKBACK_HOURS}")
    end = now.replace(microsecond=0)
    start = end - timedelta(hours=lookback_hours)
    return {"now": iso(end), "start_time": iso(start), "end_time": iso(end),
            "period": metric_period(start, end, end)}
