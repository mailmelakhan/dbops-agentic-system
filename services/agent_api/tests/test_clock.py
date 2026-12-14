from datetime import UTC, datetime, timedelta

import pytest
from agent_api.clock import MAX_DATAPOINTS, metric_period, time_range
from agent_api.prompt import system_prompt
from agent_api.tools import build_tools
from dbops_core.identity import Caller, Role
from dbops_core.scope import ScopeSet

NOW = datetime(2026, 12, 14, 9, 30, 15, 123456, tzinfo=UTC)


def test_time_range_ends_now_in_utc():
    r = time_range(72, NOW)
    assert r == {"now": "2026-12-14T09:30:15Z", "start_time": "2026-12-11T09:30:15Z",
                 "end_time": "2026-12-14T09:30:15Z", "period": 180}


@pytest.mark.parametrize(("hours", "period"), [
    (1, 60), (24, 60), (72, 180), (24 * 14, 840), (24 * 30, 1800), (24 * 90, 7200), (24 * 455, 28800),
])
def test_period_respects_datapoint_cap_and_retention(hours, period):
    r = time_range(hours, NOW)
    assert r["period"] == period
    assert hours * 3600 / r["period"] <= MAX_DATAPOINTS


def test_period_steps_up_for_old_data():
    assert metric_period(NOW - timedelta(days=16), NOW - timedelta(days=15, hours=23), NOW) == 300
    assert metric_period(NOW - timedelta(days=64), NOW - timedelta(days=63, hours=23), NOW) == 3600


@pytest.mark.parametrize("hours", [0, -1, 455 * 24 + 1])
def test_time_range_rejects_bad_lookback(hours):
    with pytest.raises(ValueError):
        time_range(hours, NOW)


class Scope:
    def current(self):
        return ScopeSet([])


def test_get_time_range_tool_uses_clock():
    tools = {t.tool_name: t for t in build_tools(Caller("amit", Role.READ), "c1", Scope(), None, lambda e: None,
                                                 None, clock=lambda: NOW)}
    assert tools["get_time_range"](lookback_hours=6)["start_time"] == "2026-12-14T03:30:15Z"
    assert "lookback_hours" in tools["get_time_range"](lookback_hours=0)["content"][0]["text"]


def test_prompt_states_current_time():
    for role in Role:
        p = system_prompt(role, ScopeSet([]), now=NOW)
        assert "2026-12-14T09:30:15Z (Monday, UTC)" in p and "get_time_range" in p


def test_prompt_defaults_to_real_now():
    assert datetime.now(UTC).strftime("%Y-%m-%d") in system_prompt(Role.READ, ScopeSet([]))
