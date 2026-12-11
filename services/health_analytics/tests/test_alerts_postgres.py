"""The alert worker on real Postgres (skipped unless DBOPS_TEST_PG_URL is set): redelivery idempotency and
cross-replica flushes."""

import os
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from dbops_core.db import make_engine
from dbops_core.migrate import upgrade
from dbops_core_testing.fakes_aws import FakeSNS

sys.path.insert(0, str(Path(__file__).resolve().parent))
from health_analytics.alarms import alarm_name
from test_alerts import CPU_CRIT, CPU_WARN, DB, QUEUE, REGION, T0, World, alarm_entry, event

PG_URL = os.environ.get("DBOPS_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="DBOPS_TEST_PG_URL not set")


def _reset(engine):
    with engine.begin() as c:
        c.execute(sa.text("DROP SCHEMA public CASCADE"))
        c.execute(sa.text("CREATE SCHEMA public"))


@pytest.fixture
def pg():
    eng = make_engine(PG_URL)
    _reset(eng)
    upgrade(PG_URL)
    yield eng
    _reset(eng)
    eng.dispose()


class SlowSNS(FakeSNS):
    """Blocks inside publish until released, so a second replica runs while the first holds its locks."""

    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def publish(self, **kw):
        self.entered.set()
        assert self.release.wait(10)
        return super().publish(**kw)


@pytest.fixture
def w(pg):
    world = World(pg)
    world.row(DB, [alarm_entry(CPU_CRIT, "critical"), alarm_entry(CPU_WARN, "warning")])
    return world


def test_redelivery_is_idempotent_on_postgres(w):
    w.send(event(CPU_CRIT, "ALARM", T0))
    message = w.sqs.receive_message(QueueUrl=QUEUE, MaxNumberOfMessages=10, WaitTimeSeconds=20)["Messages"][0]
    assert w.worker.handle(REGION, message) is True
    assert w.worker.handle(REGION, message) is True
    assert len(w.alerts()) == 1 and len(w.sns.published) == 1 and len(w.audits()) == 1
    assert w.get(DB)["payload"]["status"] == "CRITICAL"


def test_concurrent_redelivery_records_once(w):
    """Replica B receives the same message while A is still inside its transaction: B waits, then does nothing."""
    slow = SlowSNS()
    w.worker.sns = slow
    w.send(event(CPU_CRIT, "ALARM", T0))
    message = w.sqs.receive_message(QueueUrl=QUEUE, MaxNumberOfMessages=10, WaitTimeSeconds=20)["Messages"][0]
    results = {}
    a = threading.Thread(target=lambda: results.__setitem__("a", w.worker.handle(REGION, message)))
    a.start()
    assert slow.entered.wait(10)
    b = threading.Thread(target=lambda: results.__setitem__("b", w.worker.handle(REGION, message)))
    b.start()
    time.sleep(0.3)  # B is now blocked on A's uncommitted insert
    slow.release.set()
    a.join(10)
    b.join(10)
    assert results == {"a": True, "b": True}
    assert len(w.alerts()) == 1 and len(slow.published) == 1 and len(w.audits()) == 1


def test_two_concurrent_flushes_publish_a_pending_key_once(w):
    w.deliver(event(CPU_CRIT, "ALARM", T0), at=T0)
    w.deliver(event(CPU_CRIT, "OK", T0 + timedelta(minutes=2)), at=T0 + timedelta(minutes=2))
    w.now = T0 + timedelta(minutes=11)
    slow = SlowSNS()
    w.worker.sns = slow
    other = World(w.engine)  # a second replica: its own worker, same database
    other.now = w.now
    other.worker.sns = slow
    counts = {}
    a = threading.Thread(target=lambda: counts.__setitem__("a", w.worker.flush_pending()))
    a.start()
    assert slow.entered.wait(10)
    counts["b"] = other.worker.flush_pending()  # A holds the key: B skips it without blocking
    slow.release.set()
    a.join(10)
    assert counts == {"a": 1, "b": 0}
    assert [m["Subject"].split()[0] for m in slow.published] == ["[RESOLVED]"]
    assert all(r.published for r in w.alerts())
    assert w.worker.flush_pending() == 0 and other.worker.flush_pending() == 0


GHOST = "ghost-db"  # no health_current row: no panel row lock, so only the per-key lock serialises handles
GHOST_CPU = alarm_name(REGION, "instance", GHOST, "cpu", "critical")


def _receive(world, body):
    world.send(body)
    return world.sqs.receive_message(QueueUrl=QUEUE, MaxNumberOfMessages=10, WaitTimeSeconds=20)["Messages"][0]


def _row(world, state):
    return next(r for r in world.alerts() if r.state == state)


def test_concurrent_handles_for_one_key_publish_once(pg):
    """B (OK) arrives while A (ALARM) is inside publish: B waits on the key lock, then sees A's send and is
    suppressed (left for flush). Without the lock B would read "nothing sent", settle itself and lose its place."""
    w = World(pg)
    slow = SlowSNS()
    w.worker.sns = slow
    a_msg = _receive(w, event(GHOST_CPU, "ALARM", T0, ident=GHOST))
    b_msg = _receive(w, event(GHOST_CPU, "OK", T0 + timedelta(minutes=1), ident=GHOST))
    results = {}
    a = threading.Thread(target=lambda: results.__setitem__("a", w.worker.handle(REGION, a_msg)))
    a.start()
    assert slow.entered.wait(10)
    b = threading.Thread(target=lambda: results.__setitem__("b", w.worker.handle(REGION, b_msg)))
    b.start()
    b.join(0.5)
    assert b.is_alive()  # blocked on the per-key lock
    slow.release.set()
    a.join(10)
    b.join(10)
    assert results == {"a": True, "b": True}
    assert [m["Subject"].split()[0] for m in slow.published] == ["[CRITICAL]"]
    assert (_row(w, "ALARM").published_at is not None, _row(w, "OK").published) == (True, False)
    w.now = T0 + timedelta(minutes=11)
    assert w.worker.flush_pending() == 1
    assert slow.published[-1]["Subject"].startswith("[RESOLVED]")


def test_handle_waits_for_a_flush_of_its_key(pg):
    """A flush is publishing the key's suppressed OK when a new ALARM arrives: the handle waits, then is suppressed
    by the flush's send (left for the next flush) instead of comparing against the stale earlier send."""
    w = World(pg)
    w.deliver(event(GHOST_CPU, "ALARM", T0, ident=GHOST), at=T0)
    w.deliver(event(GHOST_CPU, "OK", T0 + timedelta(minutes=2), ident=GHOST), at=T0 + timedelta(minutes=2))
    w.now = T0 + timedelta(minutes=11)
    slow = SlowSNS()
    w.worker.sns = slow
    msg = _receive(w, event(GHOST_CPU, "ALARM", T0 + timedelta(minutes=11), ident=GHOST))
    counts = {}
    f = threading.Thread(target=lambda: counts.__setitem__("flush", w.worker.flush_pending()))
    f.start()
    assert slow.entered.wait(10)
    h = threading.Thread(target=lambda: counts.__setitem__("handle", w.worker.handle(REGION, msg)))
    h.start()
    h.join(0.5)
    assert h.is_alive()
    slow.release.set()
    f.join(10)
    h.join(10)
    assert counts == {"flush": 1, "handle": True}
    assert [m["Subject"].split()[0] for m in slow.published] == ["[RESOLVED]"]
    latest = max(w.alerts(), key=lambda r: r.at)
    assert (latest.state, latest.published) == ("ALARM", False)
