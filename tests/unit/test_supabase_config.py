from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from patient_ops_agent.db import (
    connect_args_for_url,
    create_database_engine,
    is_supabase_url,
    normalize_database_url,
    uses_transaction_pooler,
)
from patient_ops_agent.settings import Settings
from patient_ops_agent.supabase_setup import (
    MIGRATION_FILES,
    ROLE_BINDINGS,
    find_migrations_dir,
    role_credentials,
)

SUPABASE_SESSION_URL = (
    "postgresql://agent_app.abcdefgh:pa%24%24word@"
    "aws-0-ap-southeast-1.pooler.supabase.com:5432/postgres"
)
SUPABASE_TRANSACTION_URL = (
    "postgresql://agent_app.abcdefgh:pa%24%24word@"
    "aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres"
)
SUPABASE_DIRECT_URL = "postgresql://agent_app:secret@db.abcdefgh.supabase.co:5432/postgres"
GENERIC_POSTGRES_URL = "postgresql://agent_app:secret@localhost:5432/patient_ops"


def test_plain_postgres_url_uses_psycopg_driver():
    normalized = normalize_database_url(GENERIC_POSTGRES_URL)

    url = make_url(normalized)
    assert url.drivername == "postgresql+psycopg"
    assert "sslmode" not in url.query


def test_postgres_scheme_alias_is_upgraded_to_psycopg():
    assert normalize_database_url("postgres://user:pass@localhost:5432/db").startswith(
        "postgresql+psycopg://"
    )


def test_supabase_urls_get_sslmode_require_without_dropping_driver():
    for database_url in (SUPABASE_SESSION_URL, SUPABASE_TRANSACTION_URL, SUPABASE_DIRECT_URL):
        url = make_url(normalize_database_url(database_url))
        assert url.drivername == "postgresql+psycopg"
        assert url.query["sslmode"] == "require"
        assert is_supabase_url(database_url) is True


def test_explicit_ssl_mode_is_preserved_for_supabase():
    explicit = SUPABASE_SESSION_URL + "?sslmode=verify-full"

    assert make_url(normalize_database_url(explicit)).query["sslmode"] == "verify-full"


def test_sqlite_url_is_left_unchanged():
    sqlite_url = "sqlite:///./var/patient_ops/agent_ops.db"

    assert normalize_database_url(sqlite_url) == sqlite_url
    assert is_supabase_url(sqlite_url) is False


def test_empty_or_unsupported_database_url_is_rejected():
    with pytest.raises(ValueError):
        normalize_database_url("")
    with pytest.raises(ValueError):
        normalize_database_url("mysql://user:pass@localhost/db")


def test_transaction_pooler_disables_prepared_statements():
    assert uses_transaction_pooler(SUPABASE_TRANSACTION_URL) is True
    assert connect_args_for_url(SUPABASE_TRANSACTION_URL) == {"prepare_threshold": None}
    assert uses_transaction_pooler(SUPABASE_SESSION_URL) is False
    assert connect_args_for_url(SUPABASE_SESSION_URL) == {}
    assert uses_transaction_pooler(GENERIC_POSTGRES_URL) is False


def test_sqlite_connect_args_are_preserved():
    args = connect_args_for_url("sqlite:///./var/patient_ops/agent_ops.db")

    assert args["check_same_thread"] is False
    assert args["timeout"] == 10


def test_supabase_profile_is_accepted_by_settings():
    settings = Settings(
        _env_file=None,
        agent_database_url=SUPABASE_SESSION_URL,
        patient_ops_database_url=SUPABASE_SESSION_URL.replace("agent_app", "patient_ops_app"),
        clinic_core_database_url=SUPABASE_SESSION_URL.replace("agent_app", "clinic_core_app"),
    )

    settings.validate_storage_configuration()

    assert settings.uses_supabase is True
    assert settings.uses_sqlite is False


def test_mixed_supabase_and_generic_postgres_urls_are_rejected():
    settings = Settings(
        _env_file=None,
        agent_database_url=SUPABASE_SESSION_URL,
        patient_ops_database_url=SUPABASE_SESSION_URL,
        clinic_core_database_url=GENERIC_POSTGRES_URL,
    )

    with pytest.raises(ValueError, match="Supabase"):
        settings.validate_storage_configuration()


def test_mixed_sqlite_and_supabase_urls_are_rejected():
    settings = Settings(
        _env_file=None,
        agent_database_url="sqlite:///./var/patient_ops/agent_ops.db",
        patient_ops_database_url=SUPABASE_SESSION_URL,
        clinic_core_database_url=SUPABASE_SESSION_URL,
    )

    with pytest.raises(ValueError, match="SQLite"):
        settings.validate_storage_configuration()


def test_role_credentials_strip_supabase_project_suffix_and_decode_password():
    assert role_credentials(SUPABASE_SESSION_URL, "agent_app") == ("agent_app", "pa$$word")
    assert role_credentials(SUPABASE_DIRECT_URL, "agent_app") == ("agent_app", "secret")


def test_role_credentials_reject_wrong_role_or_missing_password():
    with pytest.raises(ValueError, match="expected database username"):
        role_credentials(SUPABASE_SESSION_URL, "patient_ops_app")
    with pytest.raises(ValueError, match="password"):
        role_credentials("postgresql://agent_app@localhost:5432/postgres", "agent_app")


def test_migrations_dir_contains_all_supabase_scripts(monkeypatch):
    repo_migrations = Path(__file__).resolve().parents[2] / "infra" / "postgres"
    monkeypatch.setenv("PATIENT_OPS_MIGRATIONS_DIR", str(repo_migrations))

    directory = find_migrations_dir()

    assert directory == repo_migrations
    for filename in MIGRATION_FILES:
        assert (directory / filename).is_file()
    grants = (directory / "002_grants.sql").read_text(encoding="utf-8")
    for role, _attribute in ROLE_BINDINGS:
        assert role in grants
    assert len(ROLE_BINDINGS) == 3


def test_engine_factory_normalizes_supabase_url_and_does_not_connect():
    pytest.importorskip("psycopg")

    engine = create_database_engine(SUPABASE_TRANSACTION_URL)
    try:
        assert engine.dialect.name == "postgresql"
        assert engine.url.drivername == "postgresql+psycopg"
        assert engine.url.query["sslmode"] == "require"
    finally:
        engine.dispose()
