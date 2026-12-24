"""Idempotent initialization and deterministic row writes for field extraction."""

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import Document, DocumentPage, InvoiceExtraction, InvoiceSegment
from app.services.records import MAX_RECORDS_PER_SEGMENT, plan_records
from app.services.structured_extraction import ModelFailure


def initialize_records(session: Session, document_id):
    """Initialize missing records. Caller holds (or acquires) the document lock."""
    document = session.scalar(select(Document).where(Document.id == document_id).with_for_update())
    if document is None or document.status != "extracted":
        return 0
    pages = [
        {"page_number": page.page_number, "text": page.text or ""}
        for page in session.scalars(
            select(DocumentPage)
            .where(DocumentPage.document_id == document_id)
            .order_by(DocumentPage.page_number)
        )
    ]
    for segment in session.scalars(
        select(InvoiceSegment)
        .where(InvoiceSegment.document_id == document_id)
        .order_by(InvoiceSegment.segment_index)
    ):
        try:
            records = plan_records(pages, document.file_type, segment.page_start, segment.page_end)
            if document.file_type == "pdf" and segment.page_end - segment.page_start + 1 > 40:
                raise ModelFailure("segment_too_large")
        except ModelFailure as failure:
            values = [
                {
                    "segment_id": segment.id,
                    "record_index": 0,
                    "status": "skipped",
                    "error_code": failure.code,
                    "source": "llm",
                    "fields": {},
                    "review_status": "needs_review",
                }
            ]
        else:
            if len(records) > MAX_RECORDS_PER_SEGMENT:
                values = [
                    {
                        "segment_id": segment.id,
                        "record_index": 0,
                        "status": "skipped",
                        "error_code": "too_many_records",
                        "source": "llm",
                        "fields": {},
                        "review_status": "needs_review",
                    }
                ]
            else:
                values = [
                    {
                        "segment_id": segment.id,
                        "record_index": record.record_index,
                        "status": "pending",
                        "source": "llm",
                        "fields": {},
                        "review_status": "needs_review",
                    }
                    for record in records
                ]
        if values:
            statement = (
                insert(InvoiceExtraction)
                .values(values)
                .on_conflict_do_nothing(index_elements=["segment_id", "record_index"])
            )
            session.execute(statement)
    return (
        session.scalar(
            select(InvoiceExtraction.id)
            .join(InvoiceSegment, InvoiceExtraction.segment_id == InvoiceSegment.id)
            .where(
                InvoiceSegment.document_id == document_id,
                InvoiceExtraction.status == "pending",
            )
            .limit(1)
        )
        is not None
    )


def reset_failed_llm_records(session: Session, document_id) -> int:
    result = session.execute(
        update(InvoiceExtraction)
        .where(
            InvoiceExtraction.segment_id == InvoiceSegment.id,
            InvoiceSegment.document_id == document_id,
            InvoiceExtraction.source == "llm",
            InvoiceExtraction.status == "failed",
        )
        .values(status="pending", error_code=None, review_status="needs_review")
    )
    return result.rowcount
