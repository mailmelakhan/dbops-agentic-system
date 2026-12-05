"""Maintenance-window arithmetic (UTC, "ddd:hh:mm-ddd:hh:mm")."""

from datetime import UTC, datetime, timedelta

_WEEK = 7 * 24 * 60
_DAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]


def _minute_of_week(spec: str) -> int:
    day, hh, mm = spec.strip().lower().split(":")
    return _DAYS.index(day) * 1440 + int(hh) * 60 + int(mm)


def window_state(window: str, now: datetime) -> tuple[bool, str]:
    """(inside_now, next_start ISO) for a "ddd:hh:mm-ddd:hh:mm" UTC window; may wrap past the week end.

    Raises ValueError when the window spec can't be parsed."""
    try:
        start_s, end_s = window.split("-")
        start, end = _minute_of_week(start_s), _minute_of_week(end_s)
    except (ValueError, IndexError) as exc:
        raise ValueError(f"Couldn't read the maintenance window {window!r}") from exc
    now = now.astimezone(UTC).replace(second=0, microsecond=0)
    now_mow = ((now.weekday() + 1) % 7) * 1440 + now.hour * 60 + now.minute
    length = (end - start) % _WEEK or _WEEK
    inside = (now_mow - start) % _WEEK < length
    delta = (start - now_mow) % _WEEK or _WEEK
    nxt = (now + timedelta(minutes=delta)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return inside, nxt
