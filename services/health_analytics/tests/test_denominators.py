import pytest
from health_analytics.denominators import class_memory_bytes, max_connections, storage_capacity_bytes
from health_analytics.model import CheckResult, PiReading

GIB = 1024**3
LEAST = "LEAST({DBInstanceClassMemory/9531392},5000)"


def test_known_class_memory():
    assert class_memory_bytes("db.t4g.micro") == GIB
    assert class_memory_bytes("db.r6g.large") == 16 * GIB


def test_unknown_class_is_none():
    assert class_memory_bytes("db.nope.huge") is None


def test_max_connections_plain():
    assert max_connections("100", None) == 100


def test_max_connections_formula():
    assert max_connections("{DBInstanceClassMemory/9531392}", GIB) == 112


def test_max_connections_formula_needs_memory():
    assert max_connections("{DBInstanceClassMemory/9531392}", None) is None


def test_max_connections_least():
    assert max_connections(LEAST, GIB) == 112
    assert max_connections(LEAST, 1024 * GIB) == 5000
    assert max_connections(LEAST, None) is None


@pytest.mark.parametrize("raw", [None, "", "abc", "{DBInstanceClassMemory/0}", "GREATEST({DBInstanceClassMemory/5},3)"])
def test_max_connections_unknown(raw):
    assert max_connections(raw, GIB) is None


def test_capacity_with_autoscaling():
    assert storage_capacity_bytes(100, 500) == 500 * GIB


def test_capacity_without():
    assert storage_capacity_bytes(100, None) == 100 * GIB
    assert storage_capacity_bytes(100, 50) == 100 * GIB


def test_model_roundtrip():
    r = CheckResult("cpu", "warning", "hot", 91.0, 80.0)
    assert CheckResult.from_dict(r.to_dict()) == r
    assert PiReading(True, []).max_share == 0.0
    assert PiReading(True, [("a", 0.6), ("b", 0.2)]).max_share == 0.6
