"""Round-trip revision 0004 in an identity-checked private schema."""

from importlib import import_module
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, delete, insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from app.models import Document, InvoiceSegment
from tests.guard import checked_url, endpoint

base = import_module("migrations.versions.0002_document_ingestion")
revision3 = import_module("migrations.versions.0003_document_extraction")
revision = import_module("migrations.versions.0004_invoice_segments")


def test_invoice_segments_migration_round_trip():
    url = checked_url()
    schema = f"test_{uuid4().hex}"
    engine = create_engine(
        url,
        poolclass=NullPool,
        connect_args={"connect_timeout": 8, "options": f"-c search_path={schema},pg_catalog"},
    )
    created = False
    try:
        with engine.begin() as c:
            identity = c.execute(
                text(
                    "SELECT current_database(), current_user, "
                    "current_setting('neon.endpoint_id', true)"
                )
            ).one()
            assert identity == ("docuverify", "docuverify_test", endpoint(url))
            c.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            created = True
        with engine.begin() as c:
            with Operations.context(MigrationContext.configure(c)):
                base.upgrade()
                revision3.upgrade()
            c.execute(
                text("CREATE TABLE alembic_version(version_num varchar(32) primary key not null)")
            )
            c.execute(text("INSERT INTO alembic_version VALUES ('0003')"))
        with engine.begin() as c:
            with Operations.context(MigrationContext.configure(c)):
                revision.upgrade()
            c.execute(text("UPDATE alembic_version SET version_num='0004'"))
            assert c.scalar(text("SELECT to_regclass(:t)"), {"t": f"{schema}.invoice_segments"})
        with engine.begin() as c:
            with Operations.context(MigrationContext.configure(c)):
                revision.downgrade()
            c.execute(text("UPDATE alembic_version SET version_num='0003'"))
            assert (
                c.scalar(text("SELECT to_regclass(:t)"), {"t": f"{schema}.invoice_segments"})
                is None
            )
    finally:
        if created:
            with engine.begin() as c:
                c.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
                assert not c.scalar(
                    text("SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=:s)"),
                    {"s": schema},
                )
        engine.dispose()


def test_segment_constraints_and_document_cascade(schema_db):
    engine, _ = schema_db
    with engine.begin() as connection:
        doc_id = connection.scalar(
            insert(Document)
            .values(
                original_filename="test.pdf",
                file_type="pdf",
                mime_type="application/pdf",
                size_bytes=1,
                sha256=uuid4().hex * 2,
                storage_path=f"aa/{uuid4().hex}.pdf",
                page_count=1,
            )
            .returning(Document.id)
        )
        values = dict(
            document_id=doc_id,
            segment_index=1,
            page_start=1,
            page_end=1,
            status="confirmed",
            confidence="high",
            reasons=["header_and_number_found"],
        )
        seg_id = connection.scalar(
            insert(InvoiceSegment).values(**values).returning(InvoiceSegment.id)
        )
        for overrides in [
            {"segment_index": 1},
            {"page_start": 0},
            {"page_end": 0},
            {"status": "bad"},
            {"confidence": "bad"},
            {"source": "bad"},
        ]:
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(insert(InvoiceSegment).values(**(values | overrides)))
        for nullable in ["status", "confidence", "reasons", "source"]:
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    text(
                        "INSERT INTO invoice_segments "
                        "(document_id, segment_index, page_start, page_end, status, confidence, "
                        "reasons, source) VALUES (:doc, 2, 1, 1, :status, :confidence, "
                        ":reasons, :source)"
                    ),
                    {
                        "doc": doc_id,
                        "status": None if nullable == "status" else "confirmed",
                        "confidence": None if nullable == "confidence" else "high",
                        "reasons": None if nullable == "reasons" else ["x"],
                        "source": None if nullable == "source" else "automatic",
                    },
                )
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(insert(InvoiceSegment).values(**(values | {"reasons": []})))
        connection.execute(delete(Document).where(Document.id == doc_id))
        assert (
            connection.scalar(select(InvoiceSegment.id).where(InvoiceSegment.id == seg_id)) is None
        )
