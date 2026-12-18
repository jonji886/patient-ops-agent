"""Database URL normalization and engine construction shared by every service.

Supabase exposes plain PostgreSQL URLs (``postgresql://...``). SQLAlchemy would
default to the psycopg2 driver, which this project does not install, and hosted
Supabase requires TLS. This module upgrades the driver to ``psycopg`` (v3),
adds ``sslmode=require`` for Supabase hosts, and disables server-side prepared
statements when connecting through the transaction pooler (port 6543).
"""

from typing import Dict

from sqlalchemy import create_engine
from sqlalchemy.engine import URL, Engine, make_url

_SUPABASE_HOST_SUFFIXES = (".supabase.co", ".supabase.com")
_TRANSACTION_POOLER_PORT = 6543


def is_sqlite_url(database_url: str) -> bool:
    return (database_url or "").strip().startswith("sqlite")


def _is_supabase_host(host: str) -> bool:
    return bool(host) and host.lower().endswith(_SUPABASE_HOST_SUFFIXES)


def _prepare_postgres_url(database_url: str) -> URL:
    raw = (database_url or "").strip()
    if not raw:
        raise ValueError("database URL must not be empty")
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://") :]
    try:
        url = make_url(raw)
    except Exception as exc:  # SQLAlchemy raises its own ArgumentError types
        raise ValueError("invalid database URL") from exc
    backend = url.get_backend_name()
    if backend != "postgresql":
        raise ValueError(f"unsupported database backend: {backend}")
    url = url.set(drivername="postgresql+psycopg")
    query_keys = {key.lower() for key in url.query}
    if _is_supabase_host(url.host) and "sslmode" not in query_keys:
        url = url.update_query_dict({"sslmode": "require"})
    return url


def normalize_database_url(database_url: str) -> str:
    raw = (database_url or "").strip()
    if not raw:
        raise ValueError("database URL must not be empty")
    if is_sqlite_url(raw):
        return raw
    return _prepare_postgres_url(raw).render_as_string(hide_password=False)


def is_supabase_url(database_url: str) -> bool:
    raw = (database_url or "").strip()
    if not raw or is_sqlite_url(raw):
        return False
    try:
        return _is_supabase_host(_prepare_postgres_url(raw).host)
    except ValueError:
        return False


def uses_transaction_pooler(database_url: str) -> bool:
    if is_sqlite_url(database_url):
        return False
    url = _prepare_postgres_url(database_url)
    return _is_supabase_host(url.host) and url.port == _TRANSACTION_POOLER_PORT


def connect_args_for_url(database_url: str) -> Dict[str, object]:
    if is_sqlite_url(database_url):
        return {"check_same_thread": False, "timeout": 10}
    if uses_transaction_pooler(database_url):
        return {"prepare_threshold": None}
    return {}


def create_database_engine(database_url: str) -> Engine:
    normalized = normalize_database_url(database_url)
    return create_engine(
        normalized,
        pool_pre_ping=not is_sqlite_url(normalized),
        connect_args=connect_args_for_url(normalized),
    )
