from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import delete, func, insert, inspect, select, text
from sqlalchemy.exc import IntegrityError

from app.db.base import Base
from app.models import (
    Document,
    DocumentPage,
    InvoiceExtraction,
    InvoiceSegment,
    ProcessingJob,
    ValidationIssue,
)
from tests.migrations import migrate


def document(**changes):
    return (
        dict(
            original_filename="fixture.pdf",
            file_type="pdf",
            mime_type="application/pdf",
            size_bytes=100,
            sha256=uuid4().hex * 2,
            storage_path=f"ab/{uuid4().hex}.pdf",
        )
        | changes
    )


def add_document(conn, **changes):
    return conn.scalar(insert(Document).values(**document(**changes)).returning(Document.id))


def rejects(conn, table, values, constraint):
    with pytest.raises(IntegrityError) as error, conn.begin_nested():
        conn.execute(insert(table).values(**values))
    assert error.value.orig.diag.constraint_name == constraint


def test_documents_and_constraints(schema_db):
    engine, _ = schema_db
    with engine.begin() as conn:
        doc_id = add_document(conn, sha256="a" * 64)
        row = conn.execute(select(Document).where(Document.id == doc_id)).one()
        assert row.status == "uploaded" and row.page_count is None
        assert row.created_at.tzinfo and row.updated_at.tzinfo
        for changes, constraint in [
            ({"sha256": "a" * 64}, "uq_documents_sha256"),
            ({"sha256": "A" * 64}, "ck_documents_sha256"),
            ({"sha256": "0" * 63}, "ck_documents_sha256"),
            ({"size_bytes": 0}, "ck_documents_size_bytes"),
            ({"size_bytes": -1}, "ck_documents_size_bytes"),
            ({"status": "bad"}, "ck_documents_status"),
            ({"page_count": 0}, "ck_documents_page_count"),
            ({"storage_path": "../../secret"}, "ck_documents_storage_path"),
        ]:
            rejects(conn, Document, document(**changes), constraint)


def test_pages_and_cascade(schema_db):
    engine, _ = schema_db
    with engine.begin() as conn:
        doc = add_document(conn)
        for n, confidence in [(1, None), (2, 0), (3, 1)]:
            conn.execute(
                insert(DocumentPage).values(
                    document_id=doc, page_number=n, ocr_confidence=confidence
                )
            )
        for changes, constraint in [
            ({"page_number": 1}, "uq_document_pages_number"),
            ({"page_number": 0}, "ck_document_pages_number"),
            ({"ocr_confidence": -0.1}, "ck_document_pages_confidence"),
            ({"ocr_confidence": 1.1}, "ck_document_pages_confidence"),
            ({"extraction_method": "bad"}, "ck_document_pages_extraction_method"),
            ({"document_id": uuid4()}, "fk_document_pages_document"),
        ]:
            rejects(
                conn, DocumentPage, {"document_id": doc, "page_number": 4} | changes, constraint
            )
        conn.execute(insert(ProcessingJob).values(document_id=doc, job_type="inspection"))
        conn.execute(delete(Document).where(Document.id == doc))
        assert conn.scalar(select(func.count()).select_from(DocumentPage)) == 0
        assert conn.scalar(select(func.count()).select_from(ProcessingJob)) == 0


def test_job_constraints(schema_db):
    engine, _ = schema_db
    with engine.begin() as conn:
        doc = add_document(conn)
        base = {"document_id": doc, "job_type": "inspection"}
        conn.execute(insert(ProcessingJob).values(**base, rq_job_id="first"))
        rejects(conn, ProcessingJob, base, "uq_processing_jobs_active")
        rejects(conn, ProcessingJob, base | {"status": "running"}, "uq_processing_jobs_active")
        for _ in range(2):
            conn.execute(insert(ProcessingJob).values(**base, status="completed"))
        for changes, constraint in [
            ({"pages_done": -1}, "ck_processing_jobs_progress"),
            ({"pages_total": 1, "pages_done": 2}, "ck_processing_jobs_progress"),
            ({"pages_total": -1}, "ck_processing_jobs_progress"),
            ({"attempts": -1}, "ck_processing_jobs_attempts"),
            ({"attempts": 4}, "ck_processing_jobs_attempts"),
            ({"max_attempts": 0}, "ck_processing_jobs_attempts"),
            ({"rq_job_id": "first"}, "uq_processing_jobs_rq_job_id"),
            ({"document_id": uuid4()}, "fk_processing_jobs_document"),
        ]:
            rejects(conn, ProcessingJob, base | {"status": "completed"} | changes, constraint)


def test_actual_migration_and_metadata(schema_db):
    engine, schema = schema_db
    with engine.begin() as conn:
        assert set(inspect(conn).get_table_names(schema=schema)) == {
            "documents",
            "document_pages",
            "processing_jobs",
            "invoice_segments",
            "invoice_extractions",
            "invoice_additional_field_labels",
            "validation_issues",
        }
        assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []
        for table in Base.metadata.sorted_tables:
            actual = {c["name"] for c in inspect(conn).get_check_constraints(table.name)}
            expected = {
                c.name for c in table.constraints if c.__class__.__name__ == "CheckConstraint"
            }
            assert actual == expected
        migrate(conn, "downgrade")
        assert inspect(conn).get_table_names(schema=schema) == []
        migrate(conn)
        assert conn.scalar(text("SELECT count(*) FROM documents")) == 0


def test_invoice_extraction_and_issue_constraints(schema_db):
    engine, _ = schema_db
    with engine.begin() as conn:
        doc = add_document(conn)
        segment = conn.scalar(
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
        base = {"segment_id": segment, "record_index": 0}
        extraction = conn.scalar(
            insert(InvoiceExtraction).values(**base).returning(InvoiceExtraction.id)
        )
        row = conn.execute(
            select(InvoiceExtraction).where(InvoiceExtraction.id == extraction)
        ).one()
        assert row.status == "pending" and row.source == "llm" and row.fields == {}
        assert row.review_status == "needs_review" and row.error_code is None
        for changes in [
            {"record_index": -1},
            {"status": "bad"},
            {"source": "bad"},
            {"review_status": "bad"},
            {"status": "completed"},
            {"status": "failed"},
            {"status": "skipped"},
            {"status": "failed", "error_code": "unknown"},
            {
                "status": "completed",
                "error_code": "llm_timeout",
                "model": "fake-model",
                "prompt_version": "test-v1",
            },
            {"status": "pending", "error_code": "llm_timeout"},
            {"segment_id": uuid4()},
        ]:
            with pytest.raises(IntegrityError), conn.begin_nested():
                conn.execute(insert(InvoiceExtraction).values(**(base | changes)))
        for key in ("segment_id", "record_index", "status", "source", "fields", "review_status"):
            values = base | {
                "status": "pending",
                "source": "llm",
                "fields": {},
                "review_status": "needs_review",
            }
            values[key] = None
            with pytest.raises(IntegrityError), conn.begin_nested():
                if key == "fields":
                    conn.execute(
                        text(
                            "INSERT INTO invoice_extractions "
                            "(segment_id,record_index,status,source,fields,review_status) "
                            "VALUES (:segment,2,'pending','llm',NULL,'needs_review')"
                        ),
                        {"segment": segment},
                    )
                else:
                    conn.execute(insert(InvoiceExtraction).values(**values))
        completed = conn.scalar(
            insert(InvoiceExtraction)
            .values(
                **(base | {"record_index": 1}),
                status="completed",
                model="fake",
                prompt_version="test",
            )
            .returning(InvoiceExtraction.id)
        )
        issue_values = {
            "extraction_id": extraction,
            "code": "missing_required_field",
            "severity": "error",
            "detail": {},
        }
        issue = conn.scalar(
            insert(ValidationIssue).values(**issue_values).returning(ValidationIssue.id)
        )
        peer_issue = conn.scalar(
            insert(ValidationIssue)
            .values(**(issue_values | {"related_extraction_id": completed}))
            .returning(ValidationIssue.id)
        )
        for changes in [
            {"code": "unknown"},
            {"severity": "bad"},
            {"extraction_id": uuid4()},
        ]:
            with pytest.raises(IntegrityError), conn.begin_nested():
                conn.execute(insert(ValidationIssue).values(**(issue_values | changes)))
        for key in ("extraction_id", "code", "severity", "detail"):
            values = issue_values | {key: None}
            try:
                with conn.begin_nested():
                    if key == "detail":
                        conn.execute(
                            text(
                                "INSERT INTO validation_issues "
                                "(extraction_id,code,severity,detail) "
                                "VALUES (:id,'missing_required_field','error',NULL)"
                            ),
                            {"id": extraction},
                        )
                    else:
                        conn.execute(insert(ValidationIssue).values(**values))
            except IntegrityError:
                pass
            else:
                pytest.fail(f"validation_issues.{key} accepted NULL")
        failed_id = conn.scalar(
            insert(InvoiceExtraction)
            .values(
                segment_id=segment,
                record_index=2,
                status="failed",
                error_code="llm_timeout",
                review_status="needs_review",
            )
            .returning(InvoiceExtraction.id)
        )
        skipped_id = conn.scalar(
            insert(InvoiceExtraction)
            .values(
                segment_id=segment,
                record_index=3,
                status="skipped",
                error_code="too_many_records",
                review_status="needs_review",
            )
            .returning(InvoiceExtraction.id)
        )
        assert failed_id is not None and skipped_id is not None
        conn.execute(delete(InvoiceExtraction).where(InvoiceExtraction.id == completed))
        assert (
            conn.scalar(
                select(ValidationIssue.related_extraction_id).where(
                    ValidationIssue.id == peer_issue
                )
            )
            is None
        )
        conn.execute(delete(InvoiceExtraction).where(InvoiceExtraction.id == extraction))
        assert conn.scalar(select(ValidationIssue.id).where(ValidationIssue.id == issue)) is None
        conn.execute(delete(Document).where(Document.id == doc))
        assert conn.scalar(select(InvoiceSegment.id).where(InvoiceSegment.id == segment)) is None
