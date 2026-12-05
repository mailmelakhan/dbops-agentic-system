import os

from alembic import context
from dbops_core.db import make_engine

config = context.config


# target_metadata=None: autogenerate is deliberately off; migrations are written by hand (frozen DDL).
def _run(connection) -> None:
    context.configure(connection=connection, target_metadata=None,
                      render_as_batch=connection.dialect.name == "sqlite")
    with context.begin_transaction():
        context.run_migrations()


connection = config.attributes.get("connection")
if connection is not None:  # migrate.upgrade() hands us its connection and transaction
    _run(connection)
else:  # alembic CLI
    engine = make_engine(os.environ["DATABASE_URL"])
    with engine.begin() as conn:
        _run(conn)
    engine.dispose()
