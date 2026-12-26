"""Resumable, per-record structured extraction worker."""

import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, postgres_url
from app.models import Document, DocumentPage, InvoiceExtraction, InvoiceSegment, ProcessingJob
from app.services.field_records import initialize_records, reconcile_field_extractions
from app.services.jobs import now
from app.services.records import LEDGER_CHUNK_ROWS, plan_records
from app.services.structured_extraction import (
    PAGE_TEXT_CHAR_LIMIT,
    PROMPT_VERSION,
    ModelFailure,
    model_response,
    send_pages,
    validate_response,
)
from app.services.validation import (
    fail_llm_row,
    persist_completed_llm_row,
    repair_orphaned_duplicates,
)
from app.workers.extraction import LostAttempt
from app.workers.inspection import Heartbeat, require_attempt

logger = logging.getLogger(__name__)


def _claim(engine, job_id: UUID, token: str):
    with Session(engine) as session, session.begin():
        job = session.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id))
        if job is None:
            return None
        document = session.scalar(
            select(Document).where(Document.id == job.document_id).with_for_update()
        )
        job = session.scalar(
            select(ProcessingJob).where(ProcessingJob.id == job_id).with_for_update()
        )
        if (
            job is None
            or job.job_type != "field_extraction"
            or job.status != "queued"
            or job.rq_job_id != token
        ):
            return None
        if document.status != "extracted":
            job.status = "failed"
            job.error = "Document is not extracted"
            job.finished_at = now()
            return None
        if job.attempts >= job.max_attempts:
            job.status = "failed"
            job.error = "Field extraction attempt limit exhausted"
            job.finished_at = now()
            reconcile_field_extractions(session, document.id)
            return None
        job.status = "running"
        job.started_at = job.heartbeat_at = now()
        document.active_stage = "extracting"
        document.processing_outcome = None
        initialize_records(session, document.id)
        return job.attempts, document.id


def _pending_groups(engine, document_id):
    with Session(engine) as session:
        segments = list(
            session.scalars(
                select(InvoiceSegment)
                .where(InvoiceSegment.document_id == document_id)
                .order_by(InvoiceSegment.segment_index)
            )
        )
        pages = list(
            session.execute(
                select(
                    DocumentPage.page_number,
                    DocumentPage.text,
                    DocumentPage.ocr_confidence,
                )
                .where(DocumentPage.document_id == document_id)
                .order_by(DocumentPage.page_number)
            ).all()
        )
        document = session.get(Document, document_id)
        page_map = {
            n: {"page_number": n, "text": text or "", "ocr_confidence": confidence}
            for n, text, confidence in pages
        }
        groups = []
        for segment in segments:
            records = plan_records(
                [{"page_number": n, "text": page["text"]} for n, page in page_map.items()],
                document.file_type,
                segment.page_start,
                segment.page_end,
            )
            pending = list(
                session.scalars(
                    select(InvoiceExtraction)
                    .where(
                        InvoiceExtraction.segment_id == segment.id,
                        InvoiceExtraction.status == "pending",
                        InvoiceExtraction.source == "llm",
                    )
                    .order_by(InvoiceExtraction.record_index)
                )
            )
            by_index = {row.record_index: row for row in pending}
            for record in records:
                if record.record_index in by_index:
                    groups.append((segment, record, by_index[record.record_index]))
        return document.file_type, segments, page_map, groups


def _validate_and_save(
    engine, extraction_id, raw, sent, partial, truncated, total_pages, confidences, model
):
    with Session(engine) as session, session.begin():
        extraction = session.get(InvoiceExtraction, extraction_id)
        if extraction is None or extraction.source != "llm" or extraction.status != "pending":
            return
        segment = session.get(InvoiceSegment, extraction.segment_id)
        if segment is None:
            return
        fields, issues, _review, _key = validate_response(
            raw,
            sent,
            segment.status == "needs_review",
            partial,
            truncated,
            confidences,
            pages_total=total_pages,
        )
        persist_completed_llm_row(session, extraction_id, fields, issues, model, PROMPT_VERSION)


def _fail(engine, extraction_id, failure):
    with Session(engine) as session, session.begin():
        fail_llm_row(session, extraction_id, failure.code)
    logger.warning("Invoice record failed (extraction_id=%s code=%s)", extraction_id, failure.code)


def _process(engine, config, document_id, heartbeat, job_id, token, attempt):
    file_type, _segments, page_map, groups = _pending_groups(engine, document_id)
    index = 0
    while index < len(groups):
        if heartbeat.lost.is_set():
            raise LostAttempt()
        segment, record, extraction = groups[index]
        try:
            if record.ledger:
                chunk = []
                while (
                    index < len(groups)
                    and groups[index][0].id == segment.id
                    and groups[index][1].ledger
                ):
                    chunk.append(groups[index])
                    index += 1
                    if len(chunk) == LEDGER_CHUNK_ROWS:
                        break
                page = page_map[record.evidence_page]
                row_inputs = []
                row_windows = {}
                for _seg, item, _row in chunk:
                    truncated = len(item.text) > PAGE_TEXT_CHAR_LIMIT
                    row_text = item.text[:3000] + item.text[-3000:] if truncated else item.text
                    row_windows[item.record_index] = (row_text, truncated)
                    row_inputs.append(
                        {
                            "record_index": item.record_index,
                            "evidence_page": item.evidence_page,
                            "row_text": row_text,
                        }
                    )
                response = model_response(
                    config,
                    row_inputs,
                    expected_ordinals=[item.record_index for _seg, item, _row in chunk],
                )
                for _seg, item, row in chunk:
                    try:
                        row_text, truncated = row_windows[item.record_index]
                        _validate_and_save(
                            engine,
                            row.id,
                            response[item.record_index],
                            [{"page_number": item.evidence_page, "text": row_text}],
                            truncated,
                            int(truncated),
                            1,
                            [page["ocr_confidence"]],
                            config.groq_model,
                        )
                    except ModelFailure as failure:
                        _fail(engine, row.id, failure)
                continue
            segment_pages = [
                page
                for number, page in page_map.items()
                if segment.page_start <= number <= segment.page_end
            ]
            sent, partial, truncated = send_pages(segment_pages, file_type)
            response = model_response(
                config,
                [
                    {
                        "record_index": record.record_index,
                        "evidence_page": record.evidence_page,
                        "record_text": record.text,
                        "pages": sent,
                    }
                ],
            )
            _validate_and_save(
                engine,
                extraction.id,
                response,
                sent,
                partial,
                truncated,
                len(segment_pages),
                [page["ocr_confidence"] for page in segment_pages],
                config.groq_model,
            )
            index += 1
        except ModelFailure as failure:
            if record.ledger:
                # A bad ledger chunk invalidates every requested ordinal.
                for _seg, _item, row in chunk:
                    _fail(engine, row.id, failure)
            else:
                _fail(engine, extraction.id, failure)
                index += 1
        with Session(engine) as session, session.begin():
            current = session.scalar(
                select(ProcessingJob).where(ProcessingJob.id == job_id).with_for_update()
            )
            require_attempt(current, token, attempt)
            current.heartbeat_at = now()


def _finish(engine, job_id, document_id, token, attempt):
    with Session(engine) as session, session.begin():
        session.scalar(select(Document).where(Document.id == document_id).with_for_update())
        job = session.scalar(
            select(ProcessingJob).where(ProcessingJob.id == job_id).with_for_update()
        )
        require_attempt(job, token, attempt)
        pending = initialize_records(session, document_id)
        if pending:
            document = session.get(Document, document_id)
            if document is not None:
                document.active_stage = "extracting"
                document.processing_outcome = None
            return False
        job.status = "completed"
        job.error = None
        job.finished_at = job.heartbeat_at = now()
        reconcile_field_extractions(session, document_id)
        return True


def run_field_extraction(engine, config, job_id: UUID, token: str):
    claimed = _claim(engine, job_id, token)
    if claimed is None:
        return
    attempt, document_id = claimed
    try:
        try:
            repair_orphaned_duplicates(engine)
        except Exception as error:
            logger.warning("Duplicate repair failed (error_type=%s)", type(error).__name__)
        with Heartbeat(engine, config, job_id, token, attempt) as heartbeat:
            completed = False
            while not completed:
                _process(engine, config, document_id, heartbeat, job_id, token, attempt)
                if heartbeat.lost.is_set():
                    raise LostAttempt()
                completed = _finish(engine, job_id, document_id, token, attempt)
                try:
                    repair_orphaned_duplicates(engine)
                except Exception as error:
                    logger.warning("Duplicate repair failed (error_type=%s)", type(error).__name__)
    except LostAttempt:
        logger.info("Field extraction attempt superseded")
    except Exception as error:
        # Leave the attempt running so stale-job recovery applies its bounded retry policy.
        logger.error("Field extraction failed (error_type=%s)", type(error).__name__)


def extract_fields(job_id: str, token: str):
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    config = Settings()
    engine = create_engine(
        postgres_url(config.database_url),
        poolclass=NullPool,
        connect_args={"connect_timeout": 8},
    )
    try:
        run_field_extraction(engine, config, UUID(job_id), token)
    finally:
        engine.dispose()
