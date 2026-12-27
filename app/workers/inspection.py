import logging
import threading
from uuid import UUID

from sqlalchemy import Engine, create_engine, insert, select, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.core.config import Settings, postgres_url
from app.models import DocumentPage, ProcessingJob
from app.services.inspection import inspect_file
from app.services.jobs import claim, dispatch, locked_job, now
from app.services.storage import IngestionError, storage_path

logger = logging.getLogger(__name__)


class LostAttempt(Exception):
    pass


class Heartbeat:
    def __init__(self, engine: Engine, config: Settings, job_id: UUID, token: str, attempt: int):
        self.engine, self.config = engine, config
        self.job_id, self.token, self.attempt = job_id, token, attempt
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def pulse(self):
        with self.engine.begin() as conn:
            result = conn.execute(
                update(ProcessingJob)
                .where(
                    ProcessingJob.id == self.job_id,
                    ProcessingJob.rq_job_id == self.token,
                    ProcessingJob.attempts == self.attempt,
                    ProcessingJob.status == "running",
                )
                .values(heartbeat_at=now())
            )
            if result.rowcount != 1:
                raise LostAttempt()

    def run(self):
        while not self.stop.wait(self.config.job_heartbeat_seconds):
            try:
                self.pulse()
            except Exception:
                self.lost.set()
                return

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stop.set()
        self.thread.join(timeout=15)


def require_attempt(job, token: str, attempt: int):
    if not job or job.status != "running" or job.rq_job_id != token or job.attempts != attempt:
        raise LostAttempt()


def run_inspection(engine: Engine, config: Settings, job_id: UUID, token: str) -> None:
    claimed = claim(engine, job_id, token)
    if claimed is None:
        return
    document, attempt = claimed
    try:
        with Heartbeat(engine, config, job_id, token, attempt) as heartbeat:
            names = inspect_file(
                storage_path(config.storage_root, document.storage_path), document.file_type, config
            )
            if heartbeat.lost.is_set():
                raise LostAttempt()
            for offset in range(0, len(names), 100):
                with Session(engine) as session, session.begin():
                    current, job = locked_job(session, job_id)
                    require_attempt(job, token, attempt)
                    batch = names[offset : offset + 100]
                    session.execute(
                        insert(DocumentPage),
                        [
                            {
                                "document_id": document.id,
                                "page_number": offset + i + 1,
                                "sheet_name": name,
                            }
                            for i, name in enumerate(batch)
                        ],
                    )
                    job.pages_total = len(names)
                    job.pages_done = offset + len(batch)
                    job.heartbeat_at = now()
            with Session(engine) as session, session.begin():
                current, job = locked_job(session, job_id)
                require_attempt(job, token, attempt)
                current.page_count = len(names)
                current.status = "inspected"
                current.error = None
                current.active_stage = None
                current.processing_outcome = None
                job.status = "completed"
                job.finished_at = job.heartbeat_at = now()
                job.error = None
                extraction = session.scalar(
                    select(ProcessingJob).where(
                        ProcessingJob.document_id == current.id,
                        ProcessingJob.job_type == "extraction",
                        ProcessingJob.status.in_(["queued", "running"]),
                    )
                )
                if extraction is None:
                    from uuid import uuid4

                    extraction = ProcessingJob(
                        document_id=current.id,
                        job_type="extraction",
                        max_attempts=config.max_job_attempts,
                        rq_job_id=f"{config.rq_queue}-{uuid4().hex}",
                    )
                    session.add(extraction)
                    session.flush()
                current.status = "extracting"
                current.active_stage = None
                extraction_id, extraction_token = extraction.id, extraction.rq_job_id
    except LostAttempt:
        logger.info("Inspection attempt superseded")
    except Exception as error:
        message = (
            error.message
            if isinstance(error, IngestionError)
            else "Inspection failed; retry available"
        )
        with Session(engine) as session, session.begin():
            current, job = locked_job(session, job_id)
            try:
                require_attempt(job, token, attempt)
            except LostAttempt:
                return
            job.status = current.status = "failed"
            job.error = current.error = message
            current.processing_outcome = "failed"
            current.active_stage = None
            job.finished_at = now()
        logger.warning("Inspection failed (%s)", type(error).__name__)
        return
    try:
        dispatch(engine, config, extraction_id, extraction_token)
    except Exception:
        logger.warning("Extraction dispatch deferred; committed job remains recoverable")


def inspect_document(job_id: str, token: str) -> None:
    config = Settings()
    engine = create_engine(
        postgres_url(config.database_url), poolclass=NullPool, connect_args={"connect_timeout": 8}
    )
    try:
        run_inspection(engine, config, UUID(job_id), token)
    finally:
        engine.dispose()
