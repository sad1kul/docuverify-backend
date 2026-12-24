from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from redis.exceptions import ConnectionError
from rq.utils import utcformat

from app.services import jobs


@pytest.mark.parametrize(
    "status,exists,position,handoff,heartbeat,expected",
    [
        (b"queued", 1, 0, None, None, (True, True)),
        (b"queued", 1, None, 0, None, (True, True)),
        (b"queued", 1, None, None, None, (False, True)),
        (b"started", 1, None, None, 0, (True, True)),
        (b"started", 1, None, None, 301, (False, True)),
        (b"failed", 1, None, None, None, (False, True)),
        (None, 0, None, None, None, (False, False)),
        (None, 0, 0, None, None, (False, True)),
    ],
)
def test_queue_state(status, exists, position, handoff, heartbeat, expected):
    queue = MagicMock()
    queue.name = "test-queue"
    pipe = queue.connection.pipeline.return_value.__enter__.return_value
    timestamp = jobs.now()
    heartbeat_value = (
        utcformat(timestamp - timedelta(seconds=heartbeat)).encode()
        if heartbeat is not None
        else None
    )
    pipe.execute.return_value = (
        [status, b"test-queue" if exists else None, heartbeat_value],
        exists,
        position,
        handoff,
    )
    assert jobs.queue_state(queue, "token", timestamp - timedelta(seconds=300)) == expected


@pytest.fixture
def dispatch_case(monkeypatch):
    config = SimpleNamespace(
        rq_queue="test-queue",
        stale_job_seconds=300,
        redis_url=MagicMock(),
    )
    job = SimpleNamespace(status="queued", rq_job_id="original", error=None)
    queue = MagicMock()
    queue.name = config.rq_queue
    monkeypatch.setattr(jobs, "Session", MagicMock())
    monkeypatch.setattr(jobs, "locked_job", lambda *args: (None, job))
    monkeypatch.setattr(jobs.Redis, "from_url", MagicMock())
    monkeypatch.setattr(jobs, "Queue", lambda *args, **kwargs: queue)
    return config, job, queue


@pytest.mark.parametrize("present", [True, False])
def test_dispatch_recovers_missing_or_orphaned_job(dispatch_case, monkeypatch, present):
    config, job, queue = dispatch_case
    monkeypatch.setattr(jobs, "queue_state", lambda *args: (False, present))
    job_id = uuid4()
    assert jobs.dispatch(None, config, job_id, "original")
    assert (job.rq_job_id != "original") == present
    queue.enqueue.assert_called_once_with(
        "app.workers.inspection.inspect_document",
        str(job_id),
        job.rq_job_id,
        job_id=job.rq_job_id,
        job_timeout=3600,
        result_ttl=60,
        failure_ttl=86400,
        unique=True,
    )
    monkeypatch.setattr(jobs, "queue_state", lambda *args: (True, True))
    assert not jobs.dispatch(None, config, job_id, job.rq_job_id)
    assert queue.enqueue.call_count == 1


def test_dispatch_preserves_healthy_job_and_rejects_superseded_token(dispatch_case, monkeypatch):
    config, job, queue = dispatch_case
    monkeypatch.setattr(jobs, "queue_state", lambda *args: (True, True))
    assert not jobs.dispatch(None, config, uuid4(), "original")
    assert not jobs.dispatch(None, config, uuid4(), "superseded")
    assert job.rq_job_id == "original"
    queue.enqueue.assert_not_called()


def test_dispatch_uses_field_extraction_worker(dispatch_case, monkeypatch):
    config, job, queue = dispatch_case
    job.job_type = "field_extraction"
    monkeypatch.setattr(jobs, "queue_state", lambda *args: (False, False))
    job_id = uuid4()
    assert jobs.dispatch(None, config, job_id, "original")
    assert queue.enqueue.call_args.args[0] == "app.workers.fields.extract_fields"


def test_default_stale_threshold_exceeds_ocr_timeout_with_margin():
    from pydantic import SecretStr

    from app.core.config import Settings

    config = Settings(_env_file=None, database_url=SecretStr("postgresql://localhost/test"))
    assert config.stale_job_seconds > config.ocr_timeout_seconds + config.job_heartbeat_seconds
    assert config.stale_job_seconds == 120


def test_dispatch_redis_outage_preserves_queued_job(dispatch_case, monkeypatch):
    config, job, queue = dispatch_case

    def unavailable(*args):
        raise ConnectionError("synthetic Redis outage")

    monkeypatch.setattr(jobs, "queue_state", unavailable)
    assert not jobs.dispatch(None, config, uuid4(), "original")
    assert job.status == "queued"
    assert job.rq_job_id == "original"
    assert "Queue unavailable" in job.error
    queue.enqueue.assert_not_called()
