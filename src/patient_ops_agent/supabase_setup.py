"""One-off provisioning for running the three logical stores on Supabase.

Supabase provides a managed PostgreSQL database. This command creates the three
least-privilege runtime roles (using the passwords embedded in the app database
URLs) and applies the existing PostgreSQL migrations from ``infra/postgres``.
It is idempotent and safe to re-run after password rotation.
"""

import os
from pathlib import Path
from typing import Dict, Tuple

from sqlalchemy.engine import make_url

from patient_ops_agent.db import is_sqlite_url, normalize_database_url
from patient_ops_agent.settings import Settings

ROLE_BINDINGS = (
    ("agent_app", "agent_database_url"),
    ("patient_ops_app", "patient_ops_database_url"),
    ("clinic_core_app", "clinic_core_database_url"),
)
MIGRATION_FILES = (
    "001_create_schemas.sql",
    "002_grants.sql",
    "003_agent_ops_tables.sql",
    "004_mock_state_tables.sql",
)


def role_credentials(database_url: str, expected_role: str) -> Tuple[str, str]:
    """Extract the runtime role name and password from an app database URL.

    Supabase pooler URLs use ``<role>.<project-ref>`` as the username, so the
    part before the first dot is the PostgreSQL role name.
    """
    url = make_url(normalize_database_url(database_url))
    username = url.username or ""
    role = username.split(".", 1)[0]
    if role != expected_role:
        raise ValueError(
            f"expected database username '{expected_role}' or '{expected_role}.<project-ref>', "
            f"got '{username}'"
        )
    password = url.password or ""
    if not password:
        raise ValueError(f"database URL for role '{expected_role}' must include a password")
    return role, password


def find_migrations_dir() -> Path:
    override = os.getenv("PATIENT_OPS_MIGRATIONS_DIR")
    candidates = [Path(override)] if override else []
    candidates.extend(
        [
            Path.cwd() / "infra" / "postgres",
            Path(__file__).resolve().parents[2] / "infra" / "postgres",
        ]
    )
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError(
        "cannot locate infra/postgres migrations; run from the repository root "
        "or set PATIENT_OPS_MIGRATIONS_DIR"
    )


def _psycopg_dsn(database_url: str) -> str:
    url = make_url(normalize_database_url(database_url))
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


def provision(admin_database_url: str, role_passwords: Dict[str, str], directory: Path) -> None:
    import psycopg
    from psycopg import sql

    with psycopg.connect(_psycopg_dsn(admin_database_url), autocommit=True) as conn:
        for role, password in role_passwords.items():
            exists = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
            ).fetchone()
            if exists:
                statement = sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)
                )
            else:
                statement = sql.SQL(
                    "CREATE ROLE {} WITH LOGIN PASSWORD {} "
                    "NOSUPERUSER NOCREATEDB NOCREATEROLE"
                ).format(sql.Identifier(role), sql.Literal(password))
            conn.execute(statement)
        for filename in MIGRATION_FILES:
            script = (directory / filename).read_text(encoding="utf-8")
            with conn.cursor() as cursor:
                cursor.execute(script)


def run() -> None:
    settings = Settings()
    settings.validate_storage_configuration()
    admin_url = (settings.supabase_admin_database_url or "").strip()
    if not admin_url:
        raise SystemExit(
            "SUPABASE_ADMIN_DATABASE_URL is required: use the Supabase postgres role connection string"
        )
    if is_sqlite_url(admin_url):
        raise SystemExit("SUPABASE_ADMIN_DATABASE_URL must be a PostgreSQL connection string")

    role_passwords: Dict[str, str] = {}
    for role, attribute in ROLE_BINDINGS:
        _role, password = role_credentials(getattr(settings, attribute), role)
        role_passwords[role] = password

    provision(admin_url, role_passwords, find_migrations_dir())
    print("Supabase schema ready: agent_ops, patient_ops, clinic_core")
    print("Roles ready: agent_app, patient_ops_app, clinic_core_app")
    print("Next: start patient-ops-agent, patient-ops-worker, and the two mock services with the same .env")


if __name__ == "__main__":
    run()
