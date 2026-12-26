"""Field extraction retry operation with document-scoped serialization."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models import Document, InvoiceSegment, ProcessingJob
from app.services.field_records import initialize_records, reset_failed_llm_records
from app.services.jobs import dispatch, new_token
from app.services.storage import IngestionError


def retry_field_extraction(engine, config: Settings, document_id):
    job_id = token = None
    with Session(engine, expire_on_commit=False) as session, session.begin():
        document = session.scalar(
            select(Document).where(Document.id == document_id).with_for_update()
        )
        if document is None:
            raise IngestionError("Document not found", 404)
        if document.status != "extracted":
            raise IngestionError("not_extracted", 409)
        if not session.scalar(
            select(InvoiceSegment.id).where(InvoiceSegment.document_id == document_id).limit(1)
        ):
            raise IngestionError("no_segments", 409)
        active = session.scalar(
            select(ProcessingJob.id)
            .where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "field_extraction",
                ProcessingJob.status.in_(["queued", "running"]),
            )
            .limit(1)
        )
        if active:
            raise IngestionError("extraction_active", 409)
        reset_failed_llm_records(session, document_id)
        has_pending = initialize_records(session, document_id)
        if not has_pending:
            raise IngestionError("nothing_to_retry", 409)
        token = new_token(config)
        job = ProcessingJob(
            document_id=document_id,
            job_type="field_extraction",
            max_attempts=config.max_job_attempts,
            rq_job_id=token,
        )
        session.add(job)
        session.flush()
        document.active_stage = "extracting"
        document.processing_outcome = None
        job_id = job.id
    dispatch(engine, config, job_id, token)
    with Session(engine) as session:
        return session.get(ProcessingJob, job_id)
