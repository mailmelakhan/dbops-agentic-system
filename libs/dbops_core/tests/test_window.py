from datetime import UTC, datetime

import pytest
from dbops_core.window import window_state


def test_window_wraps_sunday_to_monday():
    w = "sun:23:30-mon:00:30"
    sun_2345 = datetime(2026, 11, 22, 23, 45, tzinfo=UTC)
    mon_0015 = datetime(2026, 11, 23, 0, 15, tzinfo=UTC)
    mon_0100 = datetime(2026, 11, 23, 1, 0, tzinfo=UTC)
    assert window_state(w, sun_2345) == (True, "2026-11-29T23:30:00Z")
    assert window_state(w, mon_0015) == (True, "2026-11-29T23:30:00Z")
    assert window_state(w, mon_0100) == (False, "2026-11-29T23:30:00Z")


def test_window_wraps_week_end():
    w = "sat:23:00-sun:01:00"
    assert window_state(w, datetime(2026, 11, 22, 0, 30, tzinfo=UTC)) == (True, "2026-11-28T23:00:00Z")
    assert window_state(w, datetime(2026, 11, 22, 2, 0, tzinfo=UTC)) == (False, "2026-11-28T23:00:00Z")


def test_window_state_bad_spec_raises_value_error():
    with pytest.raises(ValueError):
        window_state("garbage", datetime(2026, 11, 22, tzinfo=UTC))
