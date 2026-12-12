from datetime import UTC, datetime, timedelta

import pytest
from dbops_core.schema import slow_query_samples, slow_query_statements, slow_query_windows
from dbops_core.scope import ScopedDb
from health_analytics.model import DbReading, StatementSample
from health_analytics.slowq_store import (
    aggregate,
    instances_without_data,
    last_window_ends,
    merge_by_text,
    prune,
    write_window,
)

T0 = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
S300 = timedelta(seconds=300)


def _reading(rid, start, total=2.0, samples=(), stats=True, ident=None):
    db = ScopedDb(region="eu-west-1", identifier=ident or rid, kind="instance", engine="postgres",
                  instance_class="db.m5.large", status="available", cluster=None, members=(), arn="arn:x", tagged=True)
    return DbReading(db=db, status="available", instance_class="db.m5.large", engine="postgres", env="prod",
                     resource_id=rid, pi_window=(start, start + S300), pi_samples=list(samples),
                     pi_total_load=total, stats_available=stats)


def _s(sid="a", text="SELECT 1", calls=100.0, ms=10_000.0, rows=200.0, load=0.5, users=(), waits=(), shortened=False):
    return StatementSample(statement_id=sid, text=text, shortened=shortened, calls=calls, total_ms=ms, rows=rows,
                           load_aas=load, users=list(users), waits=list(waits))


def _put(engine, reading, poll=1):
    with engine.begin() as c:
        write_window(c, reading, poll)


def test_aggregate_two_windows(engine):
    _put(engine, _reading("db-A", T0, samples=[_s(calls=100, ms=10_000, rows=200, load=0.5)]))
    _put(engine, _reading("db-A", T0 + S300, samples=[_s(calls=300, ms=90_000, rows=300, load=1.5)]))
    with engine.connect() as c:
        s = aggregate(c, start=T0, end=T0 + timedelta(seconds=600))["db-A"][0]
        assert last_window_ends(c) == {"db-A": T0 + 2 * S300}
    assert s.avg_ms_per_call == pytest.approx(100_000 / 400)
    assert s.calls_per_sec == pytest.approx(400 / 600)
    assert s.rows_per_call == pytest.approx(500 / 400)
    assert s.load_share == pytest.approx((0.5 * 300 + 1.5 * 300) / (2.0 * 300 + 2.0 * 300))


def test_aggregate_zero_calls_and_zero_load(engine):
    _put(engine, _reading("db-A", T0, total=0.0, samples=[_s(calls=0, ms=0, rows=0, load=0.1)]))
    with engine.connect() as c:
        s = aggregate(c, start=T0, end=T0 + S300)["db-A"][0]
    assert s.avg_ms_per_call is None and s.rows_per_call is None and s.load_share is None
    assert s.calls == 0 and s.calls_per_sec == 0


def test_aggregate_null_stats(engine):
    _put(engine, _reading("db-A", T0, total=None, stats=False,
                          samples=[_s(calls=None, ms=None, rows=None, load=0.1)]))
    with engine.connect() as c:
        s = aggregate(c, start=T0, end=T0 + S300)["db-A"][0]
    assert s.avg_ms_per_call is None and s.calls is None and s.calls_per_sec is None and s.load_share is None


def test_users_and_waits_combined_top5_with_shares(engine):
    users = [{"user": f"u{i}", "aas": 0.1 * (7 - i)} for i in range(7)][:5]
    _put(engine, _reading("db-A", T0, samples=[_s(load=1.0, users=users, waits=[{"wait_event": "Lock:tuple", "aas": 0.5}])]))
    _put(engine, _reading("db-A", T0 + S300, samples=[_s(load=1.0, users=[{"user": "u9", "aas": 0.8}],
                                                        waits=[{"wait_event": "CPU", "aas": 0.5}])]))
    with engine.connect() as c:
        s = aggregate(c, start=T0, end=T0 + 2 * S300)["db-A"][0]
    assert len(s.users) == 5
    assert s.users[0] == {"user": "u9", "share": pytest.approx(0.8 * 300 / 600)}
    assert {w["wait_event"] for w in s.waits} == {"Lock:tuple", "CPU"}
    assert s.waits[0]["share"] == pytest.approx(0.25)


def test_statement_text_kept_from_first_sighting(engine):
    _put(engine, _reading("db-A", T0, samples=[_s(text="SELECT a", shortened=False)]))
    _put(engine, _reading("db-A", T0 + S300, samples=[_s(text="SELECT a ... cut", shortened=True)]))
    with engine.connect() as c:
        row = c.execute(slow_query_statements.select()).one()
    assert row.text == "SELECT a" and row.shortened is False
    assert row.first_seen.replace(tzinfo=UTC) == T0 + S300 and row.last_seen.replace(tzinfo=UTC) == T0 + 2 * S300


def test_write_window_none_is_noop(engine):
    r = _reading("db-A", T0, samples=[_s()])
    r.pi_window = None
    _put(engine, r)
    with engine.connect() as c:
        assert c.execute(slow_query_windows.select()).all() == []


def test_merge_by_text_sums_members(engine):
    # writer: total load 10, statement load 1.0; reader: total load 0.1, statement load 0 -> true share 1.0/10.1
    _put(engine, _reading("db-A", T0, total=10.0, samples=[
        _s(sid="x1", calls=100, ms=10_000, rows=100, load=1.0, users=[{"user": "app", "aas": 1.0}],
           waits=[{"wait_event": "CPU", "aas": 0.6}])]))
    _put(engine, _reading("db-B", T0, total=0.1, samples=[
        _s(sid="y9", calls=300, ms=90_000, rows=300, load=0.0, users=[{"user": "ro", "aas": 0.0}]),
        _s(sid="z", text="SELECT 2")]))
    with engine.connect() as c:
        stats = aggregate(c, start=T0, end=T0 + S300)
    merged = merge_by_text(stats, {"db-A": "inst-a", "db-B": "inst-b"})
    by_text = {s.text: (s, names) for s, names in merged}
    s, names = by_text["SELECT 1"]
    assert names == ["inst-a", "inst-b"]
    assert s.calls == 400 and s.avg_ms_per_call == pytest.approx(100_000 / 400)
    assert s.calls_per_sec == pytest.approx(400 / 300) and s.rows_per_call == pytest.approx(1.0)
    assert s.load_share == pytest.approx(1.0 / 10.1)
    assert s.users[0] == {"user": "app", "share": pytest.approx(1.0)}
    assert s.waits == [{"wait_event": "CPU", "share": pytest.approx(0.6)}]
    assert by_text["SELECT 2"][1] == ["inst-b"]


def test_instances_without_data_reasons(engine):
    _put(engine, _reading("db-A", T0, samples=[_s()]))
    _put(engine, _reading("db-B", T0, stats=False, samples=[_s(calls=None, ms=None, rows=None)]))
    _put(engine, _reading("db-I", T0, stats=False, samples=[]))  # PI on, but the instance ran nothing
    with engine.connect() as c:
        got = instances_without_data(c, start=T0, end=T0 + S300, resource_ids=["db-A", "db-B", "db-C", "db-I"])
    assert got == {"db-B": "statement statistics unavailable", "db-C": "no samples in window"}


def test_prune_keeps_seven_days(engine):
    now = T0 + timedelta(days=10)
    old_end = now - timedelta(days=7, seconds=1)
    new_end = now - timedelta(days=7) + timedelta(seconds=1)
    _put(engine, _reading("db-A", old_end - S300, samples=[_s(sid="old")]))
    _put(engine, _reading("db-A", new_end - S300, samples=[_s(sid="new")]))
    with engine.begin() as c:
        assert prune(c, now) == 3  # window + sample + statement "old"
    with engine.connect() as c:
        assert [r.statement_id for r in c.execute(slow_query_samples.select())] == ["new"]
        assert len(c.execute(slow_query_windows.select()).all()) == 1
        assert [r.statement_id for r in c.execute(slow_query_statements.select())] == ["new"]


def test_window_touching_only_the_start_boundary_is_excluded(engine):
    _put(engine, _reading("db-A", T0 - S300, samples=[_s(sid="before")]))  # ends exactly at T0
    _put(engine, _reading("db-A", T0, samples=[_s(sid="inside")]))
    _put(engine, _reading("db-A", T0 + S300, samples=[_s(sid="after")]))  # starts exactly at T0 + 300 s
    with engine.connect() as c:
        got = aggregate(c, start=T0, end=T0 + S300)
        assert instances_without_data(c, start=T0 + 2 * S300, end=T0 + 3 * S300, resource_ids=["db-A"]) == {
            "db-A": "no samples in window"}
    assert [s.statement_id for s in got["db-A"]] == ["inside"]


def test_backfill_window_then_five_minute_windows_counts_calls_per_hour(engine, cfg):
    """A 1 h first-poll backfill window, then 5-minute windows, all at 1 call/s. At T0 + 55 min the last hour
    overlaps the backfill window, so the summed calls are 6900; the per-hour figure is 3600."""
    from dataclasses import replace

    from health_analytics.checks import slow_queries_check
    from health_analytics.model import PiReading

    hour = timedelta(hours=1)
    first = _reading("db-A", T0 - hour, samples=[_s(calls=3600, ms=3600 * 2000.0)])
    _put(engine, replace(first, pi_window=(T0 - hour, T0)))
    for i in range(11):
        _put(engine, _reading("db-A", T0 + i * S300, samples=[_s(calls=300, ms=300 * 2000.0)]))
    now = T0 + timedelta(minutes=55)
    with engine.connect() as c:
        [s] = aggregate(c, start=now - hour, end=now)["db-A"]
    assert s.calls == 6900 and s.calls_per_hour == pytest.approx(3600)
    r = replace(first, pi=PiReading(enabled=True), slow_hour=[s])
    c = slow_queries_check(r, cfg)
    assert c.level == "warning" and "3600 calls in the last hour" in c.evidence
    # the min-calls filter uses the per-hour figure: 5000 calls/hour is above 3600, though the summed calls aren't
    assert slow_queries_check(r, replace(cfg, min_calls_per_hour=5000)).level == "ok"


def test_load_share_skips_windows_without_total_load(engine):
    """A window whose total load PI didn't report adds to neither side of load_share (nor to users/waits)."""
    u = [{"user": "app", "aas": 0.5}]
    _put(engine, _reading("db-A", T0, total=2.0, samples=[_s(load=0.5, users=u)]))
    _put(engine, _reading("db-A", T0 + S300, total=None, samples=[_s(load=1.5, users=[{"user": "etl", "aas": 1.5}])]))
    with engine.connect() as c:
        s = aggregate(c, start=T0, end=T0 + 2 * S300)["db-A"][0]
    assert s.load_share == pytest.approx(0.5 * 300 / (2.0 * 300))
    assert s.users == [{"user": "app", "share": pytest.approx(1.0)}]
    assert s.calls == 200  # calls and times still count both windows
