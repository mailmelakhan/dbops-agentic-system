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


def test_url_wins():
    from dbops_core.db import database_url_from_env

    env = {"DATABASE_URL": "postgresql://a:b@h/d", "DB_HOST": "x", "DB_NAME": "x", "DB_USER": "x", "DB_PASSWORD": "x"}
    assert database_url_from_env(env) == "postgresql://a:b@h/d"


def test_built_from_parts_quotes_password():
    import sqlalchemy as sa
    from dbops_core.db import database_url_from_env

    env = {"DB_HOST": "db.internal", "DB_NAME": "dbops", "DB_USER": "us er", "DB_PASSWORD": "p@s:s/w%"}
    url = database_url_from_env(env)
    assert url == "postgresql+psycopg://us%20er:p%40s%3As%2Fw%25@db.internal:5432/dbops"
    parsed = sa.engine.make_url(url)  # round-trips through SQLAlchemy (the executor lock engine reuses engine.url)
    assert (parsed.username, parsed.password, parsed.host, parsed.port) == ("us er", "p@s:s/w%", "db.internal", 5432)
    assert ":6543/" in database_url_from_env({**env, "DB_PORT": "6543"})


def test_missing_part_named():
    import pytest
    from dbops_core.db import database_url_from_env

    with pytest.raises(RuntimeError, match="DB_PASSWORD") as e:
        database_url_from_env({"DB_HOST": "h", "DB_NAME": "n", "DB_USER": "u"})
    assert "DB_HOST" not in str(e.value)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        database_url_from_env({})
    assert database_url_from_env({}, required=False) == ""


def test_migrate_uses_parts(monkeypatch):
    from dbops_core import migrate

    seen = []
    monkeypatch.setattr(migrate, "upgrade", seen.append)
    for k, v in {"DB_HOST": "h", "DB_NAME": "n", "DB_USER": "u", "DB_PASSWORD": "p@x"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    migrate.main()
    assert seen == ["postgresql+psycopg://u:p%40x@h:5432/n"]


def test_postgres_engine_bounds_waits(monkeypatch):
    import sqlalchemy as sa

    seen = {}
    monkeypatch.setattr(sa, "create_engine", lambda url, **kw: seen.update(url=url, **kw))
    make_engine("postgresql://u:p@h/d")
    assert seen["connect_args"] == {"connect_timeout": 10}
    assert seen["pool_timeout"] == 30
    seen.clear()
    make_engine("sqlite://")
    assert seen["connect_args"] == {"timeout": 30} and "pool_timeout" not in seen
