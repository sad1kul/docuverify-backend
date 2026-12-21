import os
import subprocess
import sys
from uuid import UUID

import pytest
from redis import Redis
from redis.exceptions import ConnectionError
from rq import Queue
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import DocumentPage
from app.services.jobs import dispatch as real_dispatch
from app.services.jobs import requeue_stale
from tests.integration.test_ingestion import job_for, upload


@pytest.fixture
def isolated_queue(runtime):
    engine, config, client = runtime
    redis = Redis.from_url(config.redis_url.get_secret_value(), socket_connect_timeout=3)
    redis.ping()
    queue = Queue(config.rq_queue, connection=redis)
    try:
        yield engine, config, client, redis, queue
    finally:
        keys = list(redis.scan_iter(match=f"*{config.rq_queue}*"))
        if keys:
            redis.delete(*keys)
        redis.srem("rq:queues", queue.key)
        redis.srem("rq:workers", f"rq:worker:{config.rq_queue}")
        assert not list(redis.scan_iter(match=f"*{config.rq_queue}*"))
        redis.close()


def test_enqueue_failure_and_real_spawn_worker(isolated_queue, monkeypatch):
    engine, config, client, redis, queue = isolated_queue
    monkeypatch.setattr("app.services.documents.dispatch", real_dispatch)
    monkeypatch.setattr("app.services.jobs.dispatch", real_dispatch)
    enqueue = Queue.enqueue

    def unavailable(*args, **kwargs):
        raise ConnectionError("synthetic Redis outage")

    monkeypatch.setattr(Queue, "enqueue", unavailable)
    response = upload(client)
    assert response.status_code == 202
    doc = UUID(response.json()["results"][0]["document_id"])
    job = job_for(engine, doc)
    assert job.status == "queued" and job.attempts == 0 and "Queue unavailable" in job.error
    monkeypatch.setattr(Queue, "enqueue", enqueue)
    assert client.post(f"/api/v1/documents/{doc}/retry").status_code == 202
    assert queue.count == 1
    # Simulate lost queued work, deleting only this test queue's contents.
    queue.empty()
    assert requeue_stale(engine, config) == 1
    assert queue.count == 1
    environment = dict(os.environ) | {
        "DATABASE_URL": config.database_url.get_secret_value(),
        "REDIS_URL": config.redis_url.get_secret_value(),
        "STORAGE_ROOT": str(config.storage_root),
        "RQ_QUEUE": config.rq_queue,
    }
    script = """
from redis import Redis
from rq import SpawnWorker
from app.core.config import Settings
config = Settings()
with Redis.from_url(config.redis_url.get_secret_value()) as redis:
    SpawnWorker([config.rq_queue], connection=redis, name=config.rq_queue).work(
        burst=True, logging_level="WARNING")
"""
    result = subprocess.run(
        [sys.executable, "-c", script], env=environment, capture_output=True, text=True, timeout=90
    )
    assert result.returncode == 0, "Isolated SpawnWorker process failed"
    job = job_for(engine, doc)
    assert job.status == "completed" and job.attempts == 1
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(DocumentPage)) == 1
