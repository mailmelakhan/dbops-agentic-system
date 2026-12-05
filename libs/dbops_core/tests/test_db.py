from datetime import UTC, datetime

from dbops_core.db import iso, make_engine, now


def test_make_engine_normalises_postgres_url():
    assert make_engine("postgres://u:p@localhost/db").url.drivername == "postgresql+psycopg"
    assert make_engine("postgresql://u:p@localhost/db").url.drivername == "postgresql+psycopg"


def test_make_engine_sqlite_works():
    with make_engine("sqlite://").connect() as c:
        assert c.exec_driver_sql("select 1").scalar() == 1


def test_iso_and_now():
    assert iso(datetime(2026, 1, 2, 3, 4, 5, 678000)) == "2026-01-02T03:04:05.678Z"
    assert now().tzinfo is UTC
