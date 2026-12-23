"""Round-trip revision 0005 in an identity-checked private schema."""

from importlib import import_module
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, insert, text
from sqlalchemy.pool import NullPool

from app.models import Document, InvoiceSegment, ProcessingJob
from tests.guard import checked_url, endpoint

base = import_module("migrations.versions.0002_document_ingestion")
revision3 = import_module("migrations.versions.0003_document_extraction")
revision4 = import_module("migrations.versions.0004_invoice_segments")
revision = import_module("migrations.versions.0005_structured_extraction")


def test_structured_extraction_migration_round_trip_and_active_downgrade_refusal():
    url = checked_url()
    schema = f"test_{uuid4().hex}"
    engine = create_engine(
        url,
        poolclass=NullPool,
        connect_args={"connect_timeout": 8, "options": f"-c search_path={schema},pg_catalog"},
    )
    created = False
    try:
        with engine.begin() as conn:
            identity = conn.execute(
                text(
                    "SELECT current_database(), current_user, "
                    "current_setting('neon.endpoint_id', true)"
                )
            ).one()
            assert identity == ("docuverify", "docuverify_test", endpoint(url))
            conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            created = True
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                base.upgrade()
                revision3.upgrade()
                revision4.upgrade()
                revision.upgrade()
            conn.execute(
                text("CREATE TABLE alembic_version(version_num varchar(32) primary key not null)")
            )
            conn.execute(text("INSERT INTO alembic_version VALUES ('0005')"))
            assert conn.scalar(
                text("SELECT to_regclass(:t)"), {"t": f"{schema}.invoice_extractions"}
            )
            check_before = conn.execute(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid='processing_jobs'::regclass "
                    "AND conname='ck_processing_jobs_type'"
                )
            ).scalar_one()
            assert "field_extraction" in check_before
            doc = conn.scalar(
                insert(Document)
                .values(
                    original_filename="x.pdf",
                    file_type="pdf",
                    mime_type="application/pdf",
                    size_bytes=1,
                    sha256=uuid4().hex * 2,
                    storage_path=f"aa/{uuid4().hex}.pdf",
                    page_count=1,
                )
                .returning(Document.id)
            )
            conn.scalar(
                insert(InvoiceSegment)
                .values(
                    document_id=doc,
                    segment_index=1,
                    page_start=1,
                    page_end=1,
                    status="confirmed",
                    confidence="high",
                    reasons=["header_and_number_found"],
                )
                .returning(InvoiceSegment.id)
            )
            conn.execute(insert(ProcessingJob).values(document_id=doc, job_type="field_extraction"))
        with engine.begin() as conn:
            with pytest.raises(RuntimeError, match="field_extraction job is queued or running"):
                with conn.begin_nested(), Operations.context(MigrationContext.configure(conn)):
                    revision.downgrade()
            count = conn.scalar(
                text("SELECT count(*) FROM processing_jobs WHERE job_type='field_extraction'")
            )
            queued = conn.scalar(
                text("SELECT status FROM processing_jobs WHERE job_type='field_extraction'")
            )
            assert count == 1 and queued == "queued"
            assert conn.scalar(
                text("SELECT to_regclass(:t)"), {"t": f"{schema}.invoice_extractions"}
            )
            assert conn.scalar(text("SELECT to_regclass(:t)"), {"t": f"{schema}.validation_issues"})
            check_after_queued_refusal = conn.execute(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid='processing_jobs'::regclass "
                    "AND conname='ck_processing_jobs_type'"
                )
            ).scalar_one()
            assert check_after_queued_refusal == check_before
            conn.execute(
                text(
                    "UPDATE processing_jobs SET status='running' WHERE job_type='field_extraction'"
                )
            )
            with pytest.raises(RuntimeError, match="field_extraction job is queued or running"):
                with conn.begin_nested(), Operations.context(MigrationContext.configure(conn)):
                    revision.downgrade()
            running = conn.execute(
                text("SELECT status FROM processing_jobs WHERE job_type='field_extraction'")
            ).scalar_one()
            assert running == "running"
            check_after_running_refusal = conn.execute(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid='processing_jobs'::regclass "
                    "AND conname='ck_processing_jobs_type'"
                )
            ).scalar_one()
            assert check_after_running_refusal == check_before
            assert conn.scalar(
                text("SELECT to_regclass(:t)"), {"t": f"{schema}.invoice_extractions"}
            )
            assert conn.scalar(text("SELECT to_regclass(:t)"), {"t": f"{schema}.validation_issues"})
            conn.execute(
                text(
                    "UPDATE processing_jobs SET status='completed' "
                    "WHERE job_type='field_extraction'"
                )
            )
            with Operations.context(MigrationContext.configure(conn)):
                revision.downgrade()
            count = conn.scalar(
                text("SELECT count(*) FROM processing_jobs WHERE job_type='field_extraction'")
            )
            assert count == 0
            check = conn.execute(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid='processing_jobs'::regclass "
                    "AND conname='ck_processing_jobs_type'"
                )
            ).scalar_one()
            assert "field_extraction" not in check
            assert (
                conn.scalar(text("SELECT to_regclass(:t)"), {"t": f"{schema}.invoice_extractions"})
                is None
            )
            with Operations.context(MigrationContext.configure(conn)):
                revision4.downgrade()
                revision3.downgrade()
                base.downgrade()
    finally:
        if created:
            with engine.begin() as conn:
                conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
                assert not conn.scalar(
                    text("SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=:s)"),
                    {"s": schema},
                )
        engine.dispose()
