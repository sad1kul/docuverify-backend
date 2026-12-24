"""Fenced, per-page extraction with bounded chunks."""

import logging
import time
from uuid import UUID

from sqlalchemy import Engine, create_engine, delete, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.core.config import Settings, postgres_url
from app.models import (
    DocumentPage,
    InvoiceExtraction,
    InvoiceSegment,
    ProcessingJob,
)
from app.services.extraction import extract_page
from app.services.field_records import initialize_records
from app.services.jobs import dispatch, locked_job, new_token, now
from app.services.ocr import OcrTimeout, OcrUnavailable
from app.services.segmentation import TEXT_WINDOW_CHARS, segment_pages, window_text
from app.services.storage import IngestionError, storage_path
from app.services.validation import repair_orphaned_duplicates
from app.workers.inspection import Heartbeat, LostAttempt, require_attempt

logger = logging.getLogger(__name__)
DETERMINISTIC = {
    "content_too_large",
    "page_too_large_for_safe_render",
    "unreadable_page",
    "invalid_csv",
}


def _claim_job(engine: Engine, job_id: UUID, token: str):
    with Session(engine, expire_on_commit=False) as session, session.begin():
        document, job = locked_job(session, job_id)
        if (
            not job
            or job.job_type != "extraction"
            or job.status != "queued"
            or job.rq_job_id != token
        ):
            return None
        if job.attempts >= job.max_attempts:
            job.status = document.status = "failed"
            job.error = document.error = "Extraction job attempt limit exhausted"
            job.finished_at = now()
            return None
        job.status = "running"
        job.started_at = job.heartbeat_at = now()
        document.status = "extracting"
        job.pages_total = document.page_count
        pages = list(
            session.scalars(
                select(DocumentPage)
                .where(
                    DocumentPage.document_id == document.id,
                    DocumentPage.status == "extracting",
                )
                .with_for_update()
            )
        )
        for page in pages:
            page.status = "pending" if page.attempts < page.max_attempts else "failed"
            page.error = (
                None
                if page.status == "pending"
                else "Page attempt limit exhausted after interruption"
            )
        return document, job.attempts


def _claim_page(engine: Engine, job_id: UUID, token: str, attempt: int):
    with Session(engine) as session, session.begin():
        document, job = locked_job(session, job_id)
        require_attempt(job, token, attempt)
        page = session.scalar(
            select(DocumentPage)
            .where(DocumentPage.document_id == document.id, DocumentPage.status == "pending")
            .order_by(DocumentPage.page_number)
            .limit(1)
            .with_for_update()
        )
        if page is None:
            return None
        if page.attempts >= page.max_attempts:
            page.status = "failed"
            page.error = "Page attempt limit exhausted"
            return page.id, None
        page.attempts += 1
        page.status = "extracting"
        job.heartbeat_at = now()
        return page.id, page.page_number


def _save_page(engine, job_id, token, attempt, page_id, result=None, error=None):
    with Session(engine) as session, session.begin():
        document, job = locked_job(session, job_id)
        require_attempt(job, token, attempt)
        page = session.scalar(
            select(DocumentPage).where(DocumentPage.id == page_id).with_for_update()
        )
        if page.status != "extracting":
            raise LostAttempt()
        if result is not None:
            page.text = result["text"]
            page.sheet_name = result["sheet_name"] or page.sheet_name
            page.extraction_method = result["method"]
            page.ocr_confidence = result["confidence"]
            page.status = "extracted"
            page.error = None
        else:
            deterministic = error in DETERMINISTIC
            page.status = (
                "failed" if deterministic or page.attempts >= page.max_attempts else "pending"
            )
            page.error = error if page.status == "failed" else None
        job.pages_done = session.scalar(
            select(func.count())
            .select_from(DocumentPage)
            .where(
                DocumentPage.document_id == document.id,
                DocumentPage.status.in_(["extracted", "failed"]),
            )
        )
        job.heartbeat_at = now()


def _finish_or_continue(engine, config, job_id, token, attempt):
    followup = None
    segmentation_replaced = False
    with Session(engine) as session, session.begin():
        document, job = locked_job(session, job_id)
        require_attempt(job, token, attempt)
        statuses = dict(
            session.execute(
                select(DocumentPage.status, func.count())
                .where(DocumentPage.document_id == document.id)
                .group_by(DocumentPage.status)
            ).all()
        )
        pending = statuses.get("pending", 0)
        if pending:
            job.status = "queued"
            job.rq_job_id = new_token(config)
            job.heartbeat_at = now()
            next_token = job.rq_job_id
        else:
            succeeded = statuses.get("extracted", 0)
            failed = statuses.get("failed", 0)
            document.status = (
                "extracted" if not failed else "partially_extracted" if succeeded else "failed"
            )
            document.error = None if not failed else "Some pages could not be extracted"
            job.status = "completed"
            job.finished_at = job.heartbeat_at = now()
            if not failed:
                try:
                    with session.begin_nested():
                        rewrote_segments = False
                        manual_segment = session.scalar(
                            select(InvoiceSegment.id)
                            .where(
                                InvoiceSegment.document_id == document.id,
                                InvoiceSegment.source == "manual",
                            )
                            .limit(1)
                        )
                        manual_extraction = session.scalar(
                            select(InvoiceExtraction.id)
                            .join(InvoiceSegment, InvoiceExtraction.segment_id == InvoiceSegment.id)
                            .where(
                                InvoiceSegment.document_id == document.id,
                                InvoiceExtraction.source == "manual",
                            )
                            .limit(1)
                        )
                        if manual_segment or manual_extraction:
                            logger.info("Segmentation skipped to preserve manual corrections")
                        else:
                            rows = session.execute(
                                select(
                                    DocumentPage.page_number,
                                    func.length(DocumentPage.text),
                                    func.left(DocumentPage.text, TEXT_WINDOW_CHARS),
                                    func.right(DocumentPage.text, TEXT_WINDOW_CHARS),
                                )
                                .where(DocumentPage.document_id == document.id)
                                .order_by(DocumentPage.page_number)
                            ).all()
                            pages = [
                                {
                                    "page_number": n,
                                    "text": window_text(length or 0, head or "", tail or ""),
                                }
                                for n, length, head, tail in rows
                            ]
                            drafts = segment_pages(pages, document.file_type)
                            session.execute(
                                delete(InvoiceSegment).where(
                                    InvoiceSegment.document_id == document.id,
                                    InvoiceSegment.source == "automatic",
                                )
                            )
                            for draft in drafts:
                                session.add(InvoiceSegment(document_id=document.id, **draft))
                            rewrote_segments = True
                        if session.scalar(
                            select(InvoiceSegment.id)
                            .where(InvoiceSegment.document_id == document.id)
                            .limit(1)
                        ) and initialize_records(session, document.id):
                            active = session.scalar(
                                select(ProcessingJob.id)
                                .where(
                                    ProcessingJob.document_id == document.id,
                                    ProcessingJob.job_type == "field_extraction",
                                    ProcessingJob.status.in_(["queued", "running"]),
                                )
                                .limit(1)
                            )
                            if not active:
                                field_job = ProcessingJob(
                                    document_id=document.id,
                                    job_type="field_extraction",
                                    max_attempts=config.max_job_attempts,
                                    rq_job_id=new_token(config),
                                )
                                session.add(field_job)
                                session.flush()
                                followup = (field_job.id, field_job.rq_job_id)
                    if rewrote_segments:
                        segmentation_replaced = True
                except Exception as error:
                    logger.warning("Segmentation failed (error_type=%s)", type(error).__name__)
            next_token = None
    if followup:
        dispatch(engine, config, *followup)
    if segmentation_replaced:
        try:
            repair_orphaned_duplicates(engine)
        except Exception as error:
            logger.warning("Duplicate repair failed (error_type=%s)", type(error).__name__)
    if next_token:
        dispatch(engine, config, job_id, next_token)


def run_extraction(engine: Engine, config: Settings, job_id: UUID, token: str):
    claimed = _claim_job(engine, job_id, token)
    if claimed is None:
        return
    document, attempt = claimed
    path = storage_path(config.storage_root, document.storage_path)
    deadline = time.monotonic() + config.chunk_time_budget_seconds
    try:
        with Heartbeat(engine, config, job_id, token, attempt) as heartbeat:
            while time.monotonic() < deadline:
                if heartbeat.lost.is_set():
                    raise LostAttempt()
                claim = _claim_page(engine, job_id, token, attempt)
                if claim is None:
                    break
                page_id, number = claim
                if number is None:
                    continue
                try:
                    result = extract_page(path, document.file_type, number, config)
                except OcrUnavailable:
                    with Session(engine) as session, session.begin():
                        document, job = locked_job(session, job_id)
                        require_attempt(job, token, attempt)
                        page = session.scalar(
                            select(DocumentPage).where(DocumentPage.id == page_id).with_for_update()
                        )
                        if page.status != "extracting":
                            raise LostAttempt() from None
                        page.status = "pending"
                        page.attempts = max(0, page.attempts - 1)
                        page.error = None
                        job.status = "failed"
                        job.error = "ocr_engine_unavailable"
                        job.finished_at = job.heartbeat_at = now()
                        document.status = "failed"
                        document.error = "ocr_engine_unavailable"
                    return
                except (IngestionError, ValueError, OcrTimeout) as error:
                    if isinstance(error, IngestionError):
                        reason = error.message
                    elif isinstance(error, OcrTimeout):
                        reason = "ocr_timeout"
                    else:
                        reason = (
                            str(error)
                            if str(error) in DETERMINISTIC
                            else "transient_extraction_error"
                        )
                    logger.warning("Page extraction failed (page=%s reason=%s)", number, reason)
                    _save_page(engine, job_id, token, attempt, page_id, error=reason)
                except Exception as error:
                    error_type = type(error).__name__
                    logger.error(
                        "Page extraction failed (page=%s error_type=%s)", number, error_type
                    )
                    _save_page(
                        engine,
                        job_id,
                        token,
                        attempt,
                        page_id,
                        error="transient_extraction_error",
                    )
                else:
                    _save_page(engine, job_id, token, attempt, page_id, result=result)
            _finish_or_continue(engine, config, job_id, token, attempt)
    except LostAttempt:
        logger.info("Extraction attempt superseded")


def extract_document(job_id: str, token: str):
    config = Settings()
    engine = create_engine(
        postgres_url(config.database_url), poolclass=NullPool, connect_args={"connect_timeout": 8}
    )
    try:
        run_extraction(engine, config, UUID(job_id), token)
    finally:
        engine.dispose()
