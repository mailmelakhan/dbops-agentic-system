"""Run Alembic migrations. `dbops-migrate` reads DATABASE_URL or DB_*, upgrades to head and exits non-zero on failure."""

import os
import sys

from alembic import command
from alembic.config import Config

from dbops_core.db import database_url_from_env, make_engine


def _config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", "dbops_core:migrations")  # package resource: ships in the wheel
    return cfg


def upgrade(url: str) -> None:
    engine = make_engine(url)
    try:
        with engine.begin() as conn:
            cfg = _config()
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def main() -> None:
    try:
        url = database_url_from_env(os.environ)
    except RuntimeError as exc:
        print(f"dbops-migrate: {exc}", file=sys.stderr)
        sys.exit(2)
    try:
        upgrade(url)
    except Exception as exc:  # noqa: BLE001 - any failure must exit non-zero
        print(f"dbops-migrate: failed: {exc}", file=sys.stderr)
        sys.exit(1)
    print("dbops-migrate: database is at head")


if __name__ == "__main__":
    main()
