import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from tests.guard import checked_url, endpoint

# Keep the guard from loading .env.migrate during test runs. Its test target,
# runtime URL, TLS, role, database, endpoint pin, and schema checks still run.
os.environ.setdefault("DATABASE_URL_DIRECT", "postgresql://guard-only.invalid/docuverify")


@pytest.fixture(scope="session")
def test_url():
    try:
        return checked_url()
    except ValueError as error:
        pytest.fail(str(error), pytrace=False)


@pytest.fixture
def isolated_db(test_url):
    schema = f"test_{uuid4().hex}"
    engine = create_engine(
        test_url,
        poolclass=NullPool,
        connect_args={"connect_timeout": 8, "options": "-c search_path=pg_catalog"},
    )
    with engine.connect() as conn:
        with conn.begin():
            identity = conn.execute(
                text(
                    "SELECT current_database(), current_user, "
                    "current_setting('neon.endpoint_id', true)"
                )
            ).one()
            if identity != ("docuverify", "docuverify_test", endpoint(test_url)):
                pytest.fail("Unexpected test database, user or Neon endpoint")
            conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        try:
            with conn.begin():
                conn.exec_driver_sql(f'SET LOCAL search_path TO "{schema}", pg_catalog')
                yield conn, schema
        finally:
            with conn.begin():
                conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def schema_db(test_url):
    """Commit the real revision in a private schema shared by parallel connections."""
    from tests.migrations import migrate

    schema = f"test_{uuid4().hex}"
    engine = create_engine(
        test_url,
        poolclass=NullPool,
        connect_args={"connect_timeout": 8, "options": f"-c search_path={schema},pg_catalog"},
    )
    with engine.begin() as conn:
        identity = conn.execute(
            text(
                "SELECT current_database(), current_user, current_setting('neon.endpoint_id', true)"
            )
        ).one()
        if identity != ("docuverify", "docuverify_test", endpoint(test_url)):
            pytest.fail("Unexpected test database, user or Neon endpoint")
        conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    try:
        with engine.begin() as conn:
            migrate(conn)
        yield engine, schema
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
            assert not conn.scalar(
                text("SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=:name)"),
                {"name": schema},
            )
        engine.dispose()
