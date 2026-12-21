import logging
from uuid import uuid4

from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models import Document, ProcessingJob
from app.schemas.documents import UploadOutcome
from app.services.jobs import dispatch
from app.services.storage import MIME_TYPES, IncomingFile, promote, storage_path

logger = logging.getLogger(__name__)


def ingest(engine: Engine, config: Settings, file: IncomingFile) -> UploadOutcome:
    if file.error:
        return UploadOutcome(
            filename=file.filename,
            outcome="rejected",
            error=file.error,
            http_status=413 if file.size > config.max_upload_bytes else 422,
        )
    relative = promote(file, config.storage_root)
    path = storage_path(config.storage_root, relative)
    commit_started = False
    try:
        with Session(engine, expire_on_commit=False) as session, session.begin():
            document = Document(
                original_filename=file.filename,
                file_type=file.kind,
                mime_type=MIME_TYPES[file.kind],
                size_bytes=file.size,
                sha256=file.sha256,
                storage_path=relative,
            )
            session.add(document)
            session.flush()
            job = ProcessingJob(
                document_id=document.id,
                job_type="inspection",
                max_attempts=config.max_job_attempts,
                rq_job_id=f"{config.rq_queue}-{uuid4().hex}",
            )
            session.add(job)
            document.status = "queued"
            session.flush()
            commit_started = True
    except IntegrityError as error:
        path.unlink(missing_ok=True)
        if getattr(error.orig.diag, "constraint_name", None) != "uq_documents_sha256":
            raise
        with Session(engine) as session:
            existing = session.scalar(select(Document).where(Document.sha256 == file.sha256))
            return UploadOutcome(
                filename=file.filename,
                outcome="duplicate",
                http_status=409,
                document_id=existing.id,
                status=existing.status,
                error="Identical document already exists",
            )
    except Exception:
        if not commit_started:
            path.unlink(missing_ok=True)
            raise
        # A lost commit acknowledgement is ambiguous. Never delete a committed file.
        try:
            with Session(engine) as session:
                if (
                    session.scalar(select(Document.id).where(Document.storage_path == relative))
                    is None
                ):
                    path.unlink(missing_ok=True)
        except SQLAlchemyError:
            logger.warning("Stored upload retained pending database availability")
        raise
    try:
        dispatch(engine, config, job.id, job.rq_job_id)
    except SQLAlchemyError:
        logger.warning("Inspection dispatch deferred; committed job remains recoverable")
    return UploadOutcome(
        filename=file.filename,
        outcome="accepted",
        document_id=document.id,
        processing_job_id=job.id,
        status="queued",
    )
