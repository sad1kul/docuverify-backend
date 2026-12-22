"""Round-trip revision 0003 in a guarded, private Neon schema."""

from importlib import import_module
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from tests.guard import checked_url, endpoint

base_revision = import_module("migrations.versions.0002_document_ingestion")
revision = import_module("migrations.versions.0003_document_extraction")


def _identity(connection, url):
    actual = connection.execute(
        text("SELECT current_database(), current_user, current_setting('neon.endpoint_id', true)")
    ).one()
    assert actual == ("docuverify", "docuverify_test", endpoint(url))


def _revision(connection, direction):
    with Operations.context(MigrationContext.configure(connection)):
        getattr(revision, direction)()
    connection.execute(
        text("UPDATE alembic_version SET version_num=:revision"),
        {"revision": "0003" if direction == "upgrade" else "0002"},
    )


def test_extraction_migration_round_trip():
    url = checked_url()
    schema = f"test_{uuid4().hex}"
    engine = create_engine(
        url,
        poolclass=NullPool,
        connect_args={"connect_timeout": 8, "options": f"-c search_path={schema},pg_catalog"},
    )
    created = False
    try:
        with engine.begin() as connection:
            _identity(connection, url)
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            created = True
        with engine.begin() as connection:
            _identity(connection, url)
            with Operations.context(MigrationContext.configure(connection)):
                base_revision.upgrade()
            connection.execute(
                text("CREATE TABLE alembic_version (version_num varchar(32) NOT NULL PRIMARY KEY)")
            )
            connection.execute(text("INSERT INTO alembic_version VALUES ('0002')"))
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0002"
            assert connection.scalar(
                text("SELECT to_regclass(:name)"), {"name": f"{schema}.documents"}
            )
            assert connection.scalar(
                text("SELECT to_regclass(:name)"), {"name": f"{schema}.alembic_version"}
            )
            assert connection.scalar(text("SELECT to_regclass('public.alembic_version')")) is None
        document_id = uuid4()
        with engine.begin() as connection:
            _revision(connection, "upgrade")
            connection.execute(
                text("""INSERT INTO documents
                (id, original_filename, file_type, mime_type, size_bytes,
                 sha256, storage_path, status, page_count)
                VALUES (:id, 'synthetic.pdf', 'pdf', 'application/pdf', 1, :sha,
                :path, 'extracted', 1)"""),
                {"id": document_id, "sha": uuid4().hex * 2, "path": f"aa/{uuid4().hex}.pdf"},
            )
            connection.execute(
                text(
                    "INSERT INTO document_pages (document_id, page_number, status) "
                    "VALUES (:id, 1, 'extracted')"
                ),
                {"id": document_id},
            )
            assert connection.execute(
                text("SELECT attempts,max_attempts FROM document_pages")
            ).one() == (0, 3)
            columns = connection.execute(
                text("""SELECT column_name,is_nullable FROM information_schema.columns
                WHERE table_schema=:schema AND table_name='document_pages'
                AND column_name IN ('attempts','max_attempts')"""),
                {"schema": schema},
            ).all()
            assert len(columns) == 2 and all(nullable == "NO" for _, nullable in columns)
        for values in [(-1, 3), (4, 3), (0, 0)]:
            with pytest.raises(IntegrityError), engine.begin() as connection:
                connection.execute(
                    text("UPDATE document_pages SET attempts=:a,max_attempts=:m"),
                    {"a": values[0], "m": values[1]},
                )
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE documents SET status='partially_extracted' WHERE id=:id"),
                {"id": document_id},
            )
            connection.execute(
                text(
                    "INSERT INTO processing_jobs (document_id,job_type,status) "
                    "VALUES (:id,'extraction','queued')"
                ),
                {"id": document_id},
            )
        with (
            pytest.raises(RuntimeError, match="extraction jobs are active"),
            engine.begin() as connection,
        ):
            _revision(connection, "downgrade")
        with engine.begin() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0003"
            connection.execute(
                text("UPDATE processing_jobs SET status='completed' WHERE document_id=:id"),
                {"id": document_id},
            )
            _revision(connection, "downgrade")
            assert (
                connection.scalar(
                    text("SELECT status FROM documents WHERE id=:id"), {"id": document_id}
                )
                == "inspected"
            )
            assert (
                connection.scalar(
                    text("SELECT count(*) FROM processing_jobs WHERE job_type='extraction'")
                )
                == 1
            )
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0002"
            _revision(connection, "upgrade")
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0003"
            assert connection.execute(
                text("SELECT attempts,max_attempts FROM document_pages")
            ).one() == (0, 3)
            assert (
                connection.scalar(
                    text("SELECT count(*) FROM processing_jobs WHERE job_type='extraction'")
                )
                == 1
            )
    finally:
        if created:
            with engine.begin() as connection:
                _identity(connection, url)
                connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
                assert not connection.scalar(
                    text("SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=:name)"),
                    {"name": schema},
                )
        engine.dispose()
