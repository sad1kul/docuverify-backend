"""Idempotent initialization and deterministic row writes for field extraction."""

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import Document, DocumentPage, InvoiceExtraction, InvoiceSegment, ProcessingJob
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


def aggregate_field_record_statuses(
    document, status_counts: dict[str, int], active_jobs: int
) -> bool:
    """Apply document outcomes only when field records exist and no sibling job is active."""
    total = sum(status_counts.values())
    if total == 0:
        return False
    if active_jobs or status_counts.get("pending", 0):
        document.active_stage = "extracting"
        document.processing_outcome = None
        return False

    completed = status_counts.get("completed", 0)
    failures = status_counts.get("failed", 0) + status_counts.get("skipped", 0)
    if completed == total:
        document.status = "extracted"
        document.processing_outcome = "extracted"
        document.error = None
    elif completed:
        document.status = "partially_extracted"
        document.processing_outcome = "partially_extracted"
        document.error = "Some invoice records could not be extracted"
    elif failures == total:
        document.status = "failed"
        document.processing_outcome = "failed"
        document.error = "Invoice field extraction failed"
    else:
        # Database constraints currently make this unreachable; avoid inventing a terminal result.
        document.active_stage = "extracting"
        document.processing_outcome = None
        return False
    document.active_stage = None
    return True


def reconcile_field_extractions(session: Session, document_id) -> bool:
    """Reconcile terminal record results while the caller holds the document transaction."""
    document = session.scalar(select(Document).where(Document.id == document_id).with_for_update())
    if document is None:
        return False
    status_counts = dict(
        session.execute(
            select(InvoiceExtraction.status, func.count())
            .join(InvoiceSegment, InvoiceExtraction.segment_id == InvoiceSegment.id)
            .where(InvoiceSegment.document_id == document_id)
            .group_by(InvoiceExtraction.status)
        ).all()
    )
    active_jobs = (
        session.scalar(
            select(func.count())
            .select_from(ProcessingJob)
            .where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "field_extraction",
                ProcessingJob.status.in_(["queued", "running"]),
            )
        )
        or 0
    )
    if active_jobs:
        if status_counts:
            return aggregate_field_record_statuses(document, status_counts, active_jobs)
        document.active_stage = "extracting"
        return False
    if not status_counts:
        # In particular, preserve no_invoice_detected for documents with no invoice records.
        document.active_stage = None
        return False

    if status_counts.get("pending", 0):
        # No worker remains to claim these rows. Close them through the same persisted failure
        # contract used for provider failures, then aggregate the now-terminal record set.
        session.execute(
            update(InvoiceExtraction)
            .where(
                InvoiceExtraction.segment_id == InvoiceSegment.id,
                InvoiceSegment.document_id == document_id,
                InvoiceExtraction.source == "llm",
                InvoiceExtraction.status == "pending",
            )
            .values(status="failed", error_code="llm_unavailable", review_status="needs_review")
        )
        status_counts = dict(
            session.execute(
                select(InvoiceExtraction.status, func.count())
                .join(InvoiceSegment, InvoiceExtraction.segment_id == InvoiceSegment.id)
                .where(InvoiceSegment.document_id == document_id)
                .group_by(InvoiceExtraction.status)
            ).all()
        )
    return aggregate_field_record_statuses(document, status_counts, 0)
