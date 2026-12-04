import os

import pytest
import sqlalchemy as sa
from dbops_core.db import make_engine
from dbops_core.migrate import upgrade

PG_URL = os.environ.get("DBOPS_TEST_PG_URL")


@pytest.fixture(params=["sqlite", pytest.param("pg", marks=pytest.mark.skipif(
    not PG_URL, reason="DBOPS_TEST_PG_URL not set"))])
def conn(request, tmp_path):
    """An open transaction on a freshly migrated database; rolled back afterwards."""
    if request.param == "sqlite":
        engine = make_engine(f"sqlite:///{tmp_path / 'r.db'}")
        upgrade(f"sqlite:///{tmp_path / 'r.db'}")
    else:
        engine = make_engine(PG_URL)
        with engine.begin() as c:
            c.execute(sa.text("DROP SCHEMA public CASCADE"))
            c.execute(sa.text("CREATE SCHEMA public"))
        upgrade(PG_URL)
    with engine.connect() as c:
        tx = c.begin()
        yield c
        tx.rollback()
    if request.param == "pg":
        with engine.begin() as c:
            c.execute(sa.text("DROP SCHEMA public CASCADE"))
            c.execute(sa.text("CREATE SCHEMA public"))
    engine.dispose()
