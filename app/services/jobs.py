import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from redis import Redis
from redis.exceptions import RedisError
from rq import Queue
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models import Document, DocumentPage, ProcessingJob
from app.services.storage import IngestionError

logger = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(UTC)


def locked_job(session: Session, job_id: UUID):
    document_id = session.scalar(
        select(ProcessingJob.document_id).where(ProcessingJob.id == job_id)
    )
    if document_id is None:
        return None, None
    document = session.scalar(select(Document).where(Document.id == document_id).with_for_update())
    job = session.scalar(select(ProcessingJob).where(ProcessingJob.id == job_id).with_for_update())
    return document, job


def dispatch(engine: Engine, config: Settings, job_id: UUID, token: str) -> bool:
    try:
        with Redis.from_url(
            config.redis_url.get_secret_value(), socket_connect_timeout=3, socket_timeout=3
        ) as redis:
            Queue(config.rq_queue, connection=redis).enqueue(
                "app.workers.inspection.inspect_document",
                str(job_id),
                token,
                job_id=token,
                job_timeout=3600,
                result_ttl=60,
                failure_ttl=86400,
            )
        return True
    except RedisError:
        with Session(engine) as session, session.begin():
            document, job = locked_job(session, job_id)
            if job and job.status == "queued" and job.rq_job_id == token:
                job.error = "Queue unavailable; retry to enqueue inspection"
        logger.warning("Inspection dispatch deferred: Redis unavailable")
        return False


def recover_job(engine: Engine, config: Settings, job_id: UUID, cutoff: datetime):
    with Session(engine) as session, session.begin():
        document, job = locked_job(session, job_id)
        if not job or job.status not in {"queued", "running"}:
            return None
        heartbeat = job.heartbeat_at or job.started_at or job.created_at
        if job.status == "running" and heartbeat > cutoff:
            return None
        if job.attempts >= job.max_attempts:
            job.status = document.status = "failed"
            job.error = document.error = "Inspection attempt limit exhausted"
            job.finished_at = now()
            return None
        job.status = document.status = "queued"
        job.rq_job_id = f"{config.rq_queue}-{uuid4().hex}"
        job.heartbeat_at = None
        job.finished_at = None
        job.error = document.error = None
        return job.rq_job_id


def requeue_stale(engine: Engine, config: Settings, document_id: UUID | None = None) -> int:
    cutoff = now() - timedelta(seconds=config.stale_job_seconds)
    query = select(ProcessingJob.id).where(
        ProcessingJob.status.in_(["queued", "running"]),
        ProcessingJob.job_type == "inspection",
    )
    if document_id:
        query = query.where(ProcessingJob.document_id == document_id)
    with Session(engine) as session:
        upper = session.scalar(query.order_by(ProcessingJob.id.desc()).limit(1))
    if upper is None:
        return 0
    last_id = None
    count = 0
    while True:
        page = query.where(ProcessingJob.id <= upper).order_by(ProcessingJob.id).limit(100)
        if last_id:
            page = page.where(ProcessingJob.id > last_id)
        with Session(engine) as session:
            candidates = list(session.scalars(page))
        if not candidates:
            return count
        for job_id in candidates:
            token = recover_job(engine, config, job_id, cutoff)
            if token:
                dispatch(engine, config, job_id, token)
                count += 1
        last_id = candidates[-1]


def retry_document(engine: Engine, config: Settings, document_id: UUID):
    with Session(engine, expire_on_commit=False) as session, session.begin():
        document = session.scalar(
            select(Document).where(Document.id == document_id).with_for_update()
        )
        if document is None:
            raise IngestionError("Document not found", 404)
        job = session.scalar(
            select(ProcessingJob)
            .where(ProcessingJob.document_id == document_id, ProcessingJob.job_type == "inspection")
            .order_by(ProcessingJob.created_at.desc(), ProcessingJob.id.desc())
            .limit(1)
            .with_for_update()
        )
        if job is None:
            raise IngestionError("No inspection job to retry", 409)
        cutoff = now() - timedelta(seconds=config.stale_job_seconds)
        if job.status == "completed":
            raise IngestionError("Document inspection already completed", 409)
        if (
            job.status == "running"
            and (job.heartbeat_at or job.started_at or job.created_at) > cutoff
        ):
            raise IngestionError("Inspection is still running", 409)
        exhausted = job.attempts >= job.max_attempts
        if exhausted:
            job.status = document.status = "failed"
            job.error = document.error = "Inspection attempt limit exhausted"
            job.finished_at = now()
        elif job.status == "failed":
            job.status = "queued"
            document.status = "queued"
            job.error = document.error = None
            job.finished_at = None
    requeue_stale(engine, config, document_id)
    if exhausted:
        raise IngestionError("Inspection attempt limit exhausted", 409)
    with Session(engine) as session:
        return session.get(ProcessingJob, job.id)


def claim(engine: Engine, job_id: UUID, token: str):
    with Session(engine, expire_on_commit=False) as session, session.begin():
        document, job = locked_job(session, job_id)
        if not job or job.status != "queued" or job.rq_job_id != token:
            return None
        if job.attempts >= job.max_attempts:
            job.status = document.status = "failed"
            job.error = document.error = "Inspection attempt limit exhausted"
            job.finished_at = now()
            return None
        job.status = "running"
        job.attempts += 1
        job.started_at = job.heartbeat_at = now()
        job.finished_at = None
        job.pages_done = 0
        job.pages_total = None
        job.error = None
        document.status = "inspecting"
        document.page_count = None
        document.error = None
        session.execute(delete(DocumentPage).where(DocumentPage.document_id == document.id))
        return document, job.attempts
