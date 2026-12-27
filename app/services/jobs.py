import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from redis import Redis
from redis.exceptions import RedisError
from rq import Queue
from rq.exceptions import DuplicateJobError
from rq.utils import utcparse
from sqlalchemy import Engine, delete, select, update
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


def new_token(config: Settings) -> str:
    return f"{config.rq_queue}-{uuid4().hex}"


def queue_state(queue: Queue, token: str, cutoff: datetime) -> tuple[bool, bool]:
    key = queue.job_class.key_for(token)
    # Read queue membership and status together, including RQ's dequeue handoff.
    with queue.connection.pipeline() as pipe:
        pipe.hmget(key, ["status", "origin", "last_heartbeat"])
        pipe.exists(key)
        pipe.lpos(queue.key, token)
        pipe.lpos(queue.intermediate_queue_key, token)
        fields, exists, position, handoff = pipe.execute()
    status, origin, heartbeat = fields
    present = bool(exists or position is not None or handoff is not None)
    if origin != queue.name.encode():
        return False, present
    if status == b"queued" and (position is not None or handoff is not None):
        return True, present
    if status == b"started" and heartbeat:
        return utcparse(heartbeat.decode()) > cutoff, present
    return False, present


def dispatch(engine: Engine, config: Settings, job_id: UUID, token: str) -> bool:
    with Session(engine) as session, session.begin():
        _, job = locked_job(session, job_id)
        if not job or job.status != "queued" or job.rq_job_id != token:
            return False
        try:
            with Redis.from_url(
                config.redis_url.get_secret_value(), socket_connect_timeout=3, socket_timeout=3
            ) as redis:
                queue = Queue(config.rq_queue, connection=redis)
                healthy, present = queue_state(
                    queue, token, now() - timedelta(seconds=config.stale_job_seconds)
                )
                if healthy:
                    job.error = None
                    return False
                if present:
                    # Fence an orphaned or terminal RQ entry before redispatching.
                    redis.lrem(queue.key, 0, token)
                    token = job.rq_job_id = new_token(config)
                worker_path = {
                    "extraction": "app.workers.extraction.extract_document",
                    "field_extraction": "app.workers.fields.extract_fields",
                }.get(
                    getattr(job, "job_type", "inspection"),
                    "app.workers.inspection.inspect_document",
                )
                queue.enqueue(
                    worker_path,
                    str(job_id),
                    token,
                    job_id=token,
                    job_timeout=3600,
                    result_ttl=60,
                    failure_ttl=86400,
                    unique=True,
                )
                job.error = None
                return True
        except (RedisError, DuplicateJobError):
            job.error = "Queue unavailable; retry to enqueue processing"
            logger.warning("Processing dispatch deferred")
            return False


def recover_job(engine: Engine, config: Settings, job_id: UUID, cutoff: datetime):
    with Session(engine) as session, session.begin():
        document, job = locked_job(session, job_id)
        if not job or job.status not in {"queued", "running"}:
            return None
        heartbeat = job.heartbeat_at or job.started_at or job.created_at
        if job.status == "running" and heartbeat > cutoff:
            if job.job_type == "field_extraction":
                from app.services.field_records import reconcile_field_extractions

                reconcile_field_extractions(session, document.id)
            return None
        if job.job_type == "field_extraction" and job.status == "running":
            job.attempts = min(job.max_attempts, job.attempts + 1)
        if job.job_type == "extraction" and job.status == "running":
            job.attempts = min(job.max_attempts, job.attempts + 1)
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
        if job.attempts >= job.max_attempts:
            job.status = "failed"
            job.error = f"{job.job_type.capitalize()} attempt limit exhausted"
            if job.job_type != "field_extraction":
                document.status = "failed"
                document.error = job.error
                document.processing_outcome = "failed"
                document.active_stage = None
            job.finished_at = now()
            if job.job_type == "extraction":
                session.execute(
                    update(DocumentPage)
                    .where(
                        DocumentPage.document_id == document.id,
                        DocumentPage.status.in_(["pending", "extracting"]),
                    )
                    .values(status="failed", error="Extraction job attempt limit exhausted")
                )
                document.status = "failed"
                document.error = job.error
                document.processing_outcome = "failed"
                document.active_stage = None
            elif job.job_type == "field_extraction":
                from app.services.field_records import reconcile_field_extractions

                reconcile_field_extractions(session, document.id)
            return None
        if job.status == "running" or not job.rq_job_id:
            job.rq_job_id = new_token(config)
            job.status = "queued"
            if job.job_type != "field_extraction":
                document.status = "queued" if job.job_type == "inspection" else "extracting"
                document.processing_outcome = None
                document.active_stage = None
            job.heartbeat_at = None
            job.finished_at = None
            job.error = None
            if job.job_type != "field_extraction":
                document.error = None
            else:
                document.active_stage = "extracting"
                document.processing_outcome = None
        if job.job_type == "field_extraction":
            from app.services.field_records import reconcile_field_extractions

            reconcile_field_extractions(session, document.id)
        return job.rq_job_id


def requeue_stale(engine: Engine, config: Settings, document_id: UUID | None = None) -> int:
    cutoff = now() - timedelta(seconds=config.stale_job_seconds)
    query = select(ProcessingJob.id).where(
        ProcessingJob.status.in_(["queued", "running"]),
        ProcessingJob.job_type.in_(["inspection", "extraction", "field_extraction"]),
    )
    if document_id:
        query = query.where(ProcessingJob.document_id == document_id)
    with Session(engine) as session:
        upper = session.scalar(query.order_by(ProcessingJob.id.desc()).limit(1))
    if upper is None:
        _repair_duplicate_markers(engine)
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
            _repair_duplicate_markers(engine)
            return count
        for job_id in candidates:
            token = recover_job(engine, config, job_id, cutoff)
            if token and dispatch(engine, config, job_id, token):
                count += 1
        last_id = candidates[-1]


def _repair_duplicate_markers(engine: Engine) -> None:
    from app.services.validation import repair_orphaned_duplicates

    try:
        repair_orphaned_duplicates(engine)
    except Exception as error:
        logger.warning("Duplicate repair failed (error_type=%s)", type(error).__name__)


def retry_document(engine: Engine, config: Settings, document_id: UUID):
    with Session(engine, expire_on_commit=False) as session, session.begin():
        document = session.scalar(
            select(Document).where(Document.id == document_id).with_for_update()
        )
        if document is None:
            raise IngestionError("Document not found", 404)
        job = session.scalar(
            select(ProcessingJob)
            .where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type.in_(["inspection", "extraction"]),
            )
            .order_by(ProcessingJob.created_at.desc(), ProcessingJob.id.desc())
            .limit(1)
            .with_for_update()
        )
        if job is None:
            raise IngestionError("No processing job to retry", 409)
        cutoff = now() - timedelta(seconds=config.stale_job_seconds)
        if job.status == "completed":
            if job.job_type == "inspection" and document.status == "inspected":
                job = ProcessingJob(
                    document_id=document_id,
                    job_type="extraction",
                    max_attempts=config.max_job_attempts,
                    rq_job_id=new_token(config),
                )
                session.add(job)
                session.flush()
                document.status = "extracting"
            elif job.job_type == "extraction" and document.status in {
                "partially_extracted",
                "failed",
            }:
                job = ProcessingJob(
                    document_id=document_id,
                    job_type="extraction",
                    max_attempts=config.max_job_attempts,
                    rq_job_id=new_token(config),
                    pages_total=document.page_count,
                )
                session.add(job)
                session.flush()
                document.status = "extracting"
            else:
                raise IngestionError("Document processing already completed", 409)
        if (
            job.status == "running"
            and (job.heartbeat_at or job.started_at or job.created_at) > cutoff
        ):
            raise IngestionError("Processing is still running", 409)
        document.processing_outcome = None
        document.active_stage = None
        if job.status in {"failed", "running"}:
            job.attempts = 0
            job.rq_job_id = new_token(config)
            job.status = "queued"
            document.status = "queued" if job.job_type == "inspection" else "extracting"
            job.error = document.error = None
            job.finished_at = None
            job.heartbeat_at = None
            if job.job_type == "extraction":
                pages = list(
                    session.scalars(
                        select(DocumentPage)
                        .where(
                            DocumentPage.document_id == document_id,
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
        if job.job_type == "extraction":
            session.execute(
                update(DocumentPage)
                .where(
                    DocumentPage.document_id == document_id,
                    DocumentPage.status == "failed",
                )
                .values(status="pending", attempts=0, error=None)
            )
    requeue_stale(engine, config, document_id)
    with Session(engine) as session:
        return session.get(ProcessingJob, job.id)


def rescan_document(engine: Engine, config: Settings, document_id: UUID):
    """Queue a deliberate full inspection and extraction pass under the document lock."""
    with Session(engine, expire_on_commit=False) as session, session.begin():
        document = session.scalar(
            select(Document).where(Document.id == document_id).with_for_update()
        )
        if document is None:
            raise IngestionError("Document not found", 404)
        active = session.scalar(
            select(ProcessingJob.id)
            .where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type.in_(["inspection", "extraction", "field_extraction"]),
                ProcessingJob.status.in_(["queued", "running"]),
            )
            .limit(1)
        )
        if active is not None:
            raise IngestionError("Processing is already in progress", 409)
        job = ProcessingJob(
            document_id=document_id,
            job_type="inspection",
            max_attempts=config.max_job_attempts,
            rq_job_id=new_token(config),
        )
        session.add(job)
        session.flush()
        document.status = "queued"
        document.processing_outcome = None
        document.active_stage = None
        document.error = None
    dispatch(engine, config, job.id, job.rq_job_id)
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
            document.processing_outcome = "failed"
            document.active_stage = None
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
        document.processing_outcome = None
        document.active_stage = "inspecting"
        document.page_count = None
        document.error = None
        session.execute(delete(DocumentPage).where(DocumentPage.document_id == document.id))
        return document, job.attempts
