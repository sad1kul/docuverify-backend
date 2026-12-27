"""Apply the checked-in migration chain to a fresh, explicitly local database."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env.dev"
VERSIONS_DIR = ROOT / "migrations" / "versions"
EXPECTED_PORT = 55432
EXPECTED_OWNER = "neondb_owner"
RESET_COMMAND = (
    "docker compose --env-file .env.dev -p docuverify-dev -f docker-compose.dev.yml down -v"
)


def read_owner_url() -> str:
    if not ENV_FILE.is_file():
        raise RuntimeError(".env.dev is missing; copy .env.dev.example first")
    owner_url = None
    for raw_line in ENV_FILE.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() == "DEV_DATABASE_URL_OWNER":
            owner_url = value.strip().strip("\"'")
            break
    value = owner_url
    if not value:
        raise RuntimeError(".env.dev must define DEV_DATABASE_URL_OWNER")
    return value


def validate_url(raw_url: str):
    try:
        url = make_url(raw_url)
    except Exception as error:
        raise RuntimeError("DEV_DATABASE_URL_OWNER is not a valid database URL") from error
    host = (url.host or "").lower()
    if host not in {"localhost", "127.0.0.1"}:
        raise RuntimeError("Migration owner URL must use localhost or 127.0.0.1")
    if url.port != EXPECTED_PORT:
        raise RuntimeError(f"Migration owner URL must use local dev port {EXPECTED_PORT}")
    if url.username != EXPECTED_OWNER:
        raise RuntimeError(f"Migration owner URL must use role {EXPECTED_OWNER}")
    if "neon.tech" in raw_url.lower() or "neon.tech" in host:
        raise RuntimeError("Neon endpoints are forbidden for local migrations")
    if url.database != "docuverify":
        raise RuntimeError("Migration owner URL must target database docuverify")
    return url


def load_chain():
    modules = []
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        if path.name.startswith("__"):
            continue
        spec = importlib.util.spec_from_file_location(f"dev_migration_{path.stem}", path)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        modules.append(module)
    by_revision = {module.revision: module for module in modules}
    if len(by_revision) != len(modules):
        raise RuntimeError("Migration files contain duplicate revision IDs")
    heads = [
        module for module in modules if not any(m.down_revision == module.revision for m in modules)
    ]
    bases = [module for module in modules if module.down_revision is None]
    if len(heads) != 1 or len(bases) != 1:
        raise RuntimeError("Migration files must form one linear chain")
    ordered = []
    current = bases[0]
    seen = set()
    while current:
        if current.revision in seen:
            raise RuntimeError("Migration chain contains a cycle")
        seen.add(current.revision)
        ordered.append(current)
        children = [m for m in modules if m.down_revision == current.revision]
        if len(children) > 1:
            raise RuntimeError("Migration chain branches")
        current = children[0] if children else None
    if len(ordered) != len(modules) or ordered[-1] is not heads[0]:
        raise RuntimeError("Migration files contain disconnected revisions")
    return ordered


def refusal(message: str) -> RuntimeError:
    return RuntimeError(f"{message}. Reset only this dev project with: {RESET_COMMAND}")


def check_fresh(connection) -> None:
    exists = connection.scalar(text("SELECT to_regclass('public.alembic_version') IS NOT NULL"))
    if exists:
        rows = (
            connection.execute(text("SELECT version_num FROM public.alembic_version"))
            .scalars()
            .all()
        )
        if len(rows) > 1:
            raise refusal("Multiple alembic_version rows exist")
        if rows:
            raise refusal(f"Database already has migration version {rows[0]}; no resume path")
    tables = [
        name
        for name in inspect(connection).get_table_names(schema="public")
        if name != "alembic_version"
    ]
    if tables:
        raise refusal("Application tables already exist: " + ", ".join(sorted(tables)))


def apply_chain(connection, revisions) -> str:
    with connection.begin():
        check_fresh(connection)
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS public.alembic_version "
                "(version_num varchar(32) PRIMARY KEY NOT NULL)"
            )
        )
    for index, revision in enumerate(revisions):
        with connection.begin():
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade()
            if index == 0:
                connection.execute(
                    text("INSERT INTO public.alembic_version(version_num) VALUES (:version)"),
                    {"version": revision.revision},
                )
            else:
                result = connection.execute(
                    text("UPDATE public.alembic_version SET version_num=:version"),
                    {"version": revision.revision},
                )
                if result.rowcount != 1:
                    raise refusal("Migration version row disappeared")
    stored = connection.scalar(text("SELECT version_num FROM public.alembic_version"))
    if stored != revisions[-1].revision:
        raise refusal(f"Expected migration head {revisions[-1].revision}, found {stored!r}")
    return stored


def verify_database(connection) -> None:
    tables = sorted(inspect(connection).get_table_names(schema="public"))
    stored = connection.scalar(text("SELECT version_num FROM public.alembic_version"))
    permissions = connection.execute(
        text(
            "SELECT "
            "has_table_privilege('docuverify_app', 'public.invoice_extractions', 'SELECT'), "
            "has_table_privilege('docuverify_app', 'public.invoice_extractions', 'UPDATE'), "
            "has_table_privilege('docuverify_app', "
            "'public.invoice_additional_field_labels', 'SELECT'), "
            "has_table_privilege('docuverify_app', "
            "'public.invoice_additional_field_labels', 'INSERT'), "
            "has_schema_privilege('docuverify_app', 'public', 'CREATE'), "
            "has_database_privilege('docuverify_app', current_database(), 'CREATE'), "
            "(SELECT rolsuper FROM pg_roles WHERE rolname='docuverify_app'), "
            "pg_has_role('docuverify_app', 'neondb_owner', 'USAGE'), "
            "EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "JOIN pg_roles owner_role ON owner_role.oid=c.relowner "
            "WHERE n.nspname='public' AND c.relname IN "
            "('invoice_extractions','invoice_additional_field_labels') "
            "AND pg_has_role('docuverify_app', owner_role.oid, 'USAGE')), "
            "EXISTS (SELECT 1 FROM pg_namespace n JOIN pg_roles owner_role "
            "ON owner_role.oid=n.nspowner WHERE n.nspname='public' "
            "AND pg_has_role('docuverify_app', owner_role.oid, 'USAGE')), "
            "EXISTS (SELECT 1 FROM pg_database d JOIN pg_roles owner_role "
            "ON owner_role.oid=d.datdba WHERE d.datname=current_database() "
            "AND pg_has_role('docuverify_app', owner_role.oid, 'USAGE'))"
        )
    ).one()
    extraction_select, extraction_update, labels_select, labels_insert = permissions[:4]
    (
        schema_create,
        database_create,
        is_superuser,
        owner_role,
        table_owner,
        schema_owner,
        database_owner,
    ) = permissions[4:]
    if not all((extraction_select, extraction_update, labels_select, labels_insert)):
        raise RuntimeError("docuverify_app is missing required extraction-table permissions")
    if any(
        (
            schema_create,
            database_create,
            is_superuser,
            owner_role,
            table_owner,
            schema_owner,
            database_owner,
        )
    ):
        raise RuntimeError("docuverify_app has DDL-capable ownership or create privileges")
    print("Application tables: " + ", ".join(t for t in tables if t != "alembic_version"))
    print(f"alembic_version: {stored}")
    print("docuverify_app: extraction SELECT/UPDATE and label-table SELECT/INSERT verified")
    print("docuverify_app: no schema/database CREATE, superuser, or object-owner privileges")


def main() -> int:
    verify_only = sys.argv[1:] == ["--verify"]
    if sys.argv[1:] and not verify_only:
        raise SystemExit("usage: scripts/dev_local_db.py [--verify]")
    url = validate_url(read_owner_url())
    revisions = load_chain()
    engine = create_engine(url.set(drivername="postgresql+psycopg"), pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            if verify_only:
                verify_database(connection)
                return 0
            try:
                stored = apply_chain(connection, revisions)
            except RuntimeError as error:
                print(f"Refusing to migrate: {error}", file=sys.stderr)
                return 1
            tables = sorted(inspect(connection).get_table_names(schema="public"))
            print("Applied migration chain: " + " -> ".join(m.revision for m in revisions))
            print("Application tables: " + ", ".join(t for t in tables if t != "alembic_version"))
            print(f"alembic_version: {stored}")
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
