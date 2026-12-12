"""Shared SQLAlchemy helpers."""

from collections.abc import Mapping
from datetime import UTC, datetime
from urllib.parse import quote

import sqlalchemy as sa

_DB_PARTS = ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD")


def database_url_from_env(env: Mapping[str, str], *, required: bool = True) -> str:
    """DATABASE_URL when set; otherwise built from DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD (ECS injects the
    password from a Secrets Manager field). With required=False and nothing set at all, returns ""."""
    url = env.get("DATABASE_URL", "")
    if url:
        return url
    if not required and not any(env.get(k) for k in (*_DB_PARTS, "DB_PORT")):
        return ""
    missing = [k for k in _DB_PARTS if not env.get(k)]
    if missing:
        raise RuntimeError(f"database settings: set DATABASE_URL or the missing {', '.join(missing)}")
    port = env.get("DB_PORT") or "5432"
    return (f"postgresql+psycopg://{quote(env['DB_USER'], safe='')}:{quote(env['DB_PASSWORD'], safe='')}"
            f"@{env['DB_HOST']}:{port}/{env['DB_NAME']}")


def _normalize_url(url: str) -> str:
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def make_engine(url: str) -> sa.Engine:
    url = _normalize_url(url)
    if url.startswith("sqlite"):
        kwargs = {"connect_args": {"timeout": 30}}
    else:  # bound every wait: a hanging connect or an exhausted pool must fail, not stall the service
        kwargs = {"pool_pre_ping": True, "pool_timeout": 30, "connect_args": {"connect_timeout": 10}}
    return sa.create_engine(url, **kwargs)


def now() -> datetime:
    return datetime.now(UTC)


def iso(ts: datetime) -> str:
    if ts.tzinfo is None:  # sqlite drops the zone
        ts = ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
