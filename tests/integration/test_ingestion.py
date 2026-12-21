from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models import Document, ProcessingJob
from app.services.jobs import claim, now, requeue_stale
from app.workers.inspection import Heartbeat, run_inspection
from tests.synthetic import formats, pdf_bytes


def upload(client, data=b"a,b\n1,2\n", filename="synthetic.csv"):
    return client.post(
        "/api/v1/documents", files={"files": (filename, data, "application/unknown")}
    )


def job_for(engine, document_id):
    with Session(engine) as session:
        return session.scalar(select(ProcessingJob).where(ProcessingJob.document_id == document_id))


def execute(engine, config, document_id):
    job = job_for(engine, document_id)
    run_inspection(engine, config, job.id, job.rq_job_id)
    return job_for(engine, document_id)


def test_all_formats_pipeline(runtime):
    engine, config, client = runtime
    for kind, (data, expected) in formats().items():
        name = {"jpg": "alias.JPEG", "tiff": "alias.TIF"}.get(kind, "misleading.exe")
        response = upload(client, data, name)
        assert response.status_code == 202, response.text
        result = response.json()["results"][0]
        doc = result["document_id"]
        assert result["status"] == "queued" and result["processing_job_id"]
        job = execute(engine, config, UUID(doc))
        assert job.status == "completed" and job.pages_done == job.pages_total == expected
        assert job.attempts == 1 and job.heartbeat_at and job.finished_at
        detail = client.get(f"/api/v1/documents/{doc}").json()
        assert detail["status"] == "inspected" and detail["file_type"] == kind
        assert "storage_path" not in detail
        pages = client.get(f"/api/v1/documents/{doc}/pages").json()
        assert pages["total"] == expected
        assert all(
            p["text"] is p["extraction_method"] is p["ocr_confidence"] is None
            for p in pages["items"]
        )
        if kind in {"xlsx", "xls"}:
            assert [p["sheet_name"] for p in pages["items"]] == ["First", "Second"]
        run_inspection(engine, config, job.id, job.rq_job_id)
        assert job_for(engine, UUID(doc)).attempts == 1
    assert len([p for p in config.storage_root.rglob("*.*") if p.is_file()]) == 7
    assert client.get("/api/v1/documents?limit=2&offset=1").json()["total"] == 7
    assert len(client.get("/api/v1/documents?limit=2&offset=1").json()["items"]) == 2
    assert client.get("/api/v1/documents?limit=101").status_code == 422
    assert client.get("/api/v1/documents?offset=-1").status_code == 422
    for suffix in ["", "/pages", "/status"]:
        assert client.get(f"/api/v1/documents/{uuid4()}{suffix}").status_code == 404
    assert client.post(f"/api/v1/documents/{uuid4()}/retry").status_code == 404


def test_mixed_batch_and_duplicates(runtime):
    engine, config, client = runtime
    existing = upload(client).json()["results"][0]["document_id"]
    response = upload(client)
    assert response.status_code == 409
    assert response.json()["results"][0]["document_id"] == existing
    response = client.post(
        "/api/v1/documents",
        files=[
            ("files", ("duplicate.csv", b"a,b\n1,2\n")),
            ("files", ("new.csv", b"a,b\n3,4\n")),
            ("files", ("empty.csv", b"")),
            ("files", ("bad.bin", b"\x00\xff")),
        ],
    )
    assert response.status_code == 202
    assert [r["outcome"] for r in response.json()["results"]] == [
        "duplicate",
        "accepted",
        "rejected",
        "rejected",
    ]
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Document)) == 2
        assert session.scalar(select(func.count()).select_from(ProcessingJob)) == 2
    assert not list(config.storage_root.rglob("*.part"))
    assert len(list(config.storage_root.glob("*/*.csv"))) == 2


def test_parallel_identical_uploads(runtime):
    engine, config, client = runtime
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: upload(client), range(4)))
    assert sorted(r.status_code for r in responses) == [202, 409, 409, 409]
    assert len({r.json()["results"][0]["document_id"] for r in responses}) == 1
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Document)) == 1
        assert session.scalar(select(func.count()).select_from(ProcessingJob)) == 1
    assert len(list(config.storage_root.glob("*/*.csv"))) == 1
    assert not list(config.storage_root.rglob("*.part"))


def test_failure_retry_and_attempt_limit(runtime):
    engine, config, client = runtime
    doc = UUID(
        upload(client, pdf_bytes(encrypted=True), "private.pdf").json()["results"][0]["document_id"]
    )
    for attempt in range(1, 4):
        job = execute(engine, config, doc)
        assert job.status == "failed" and job.attempts == attempt
        assert job.error == "Encrypted PDFs are not supported"
        status = client.get(f"/api/v1/documents/{doc}/status").json()
        assert status["status"] == "failed" and status["job"]["attempts"] == attempt
        response = client.post(f"/api/v1/documents/{doc}/retry")
        assert response.status_code == (202 if attempt < 3 else 409)
    assert job_for(engine, doc).attempts == 3


def test_claiming_heartbeat_stale_and_fencing(runtime):
    engine, config, client = runtime
    doc = UUID(upload(client).json()["results"][0]["document_id"])
    job = job_for(engine, doc)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: claim(engine, job.id, job.rq_job_id), range(2)))
    assert sum(r is not None for r in results) == 1
    assert client.post(f"/api/v1/documents/{doc}/retry").status_code == 409
    heartbeat = Heartbeat(engine, config, job.id, job.rq_job_id, 1)
    before = job_for(engine, doc).heartbeat_at
    heartbeat.pulse()
    assert job_for(engine, doc).heartbeat_at >= before
    with engine.begin() as conn:
        conn.execute(
            update(ProcessingJob)
            .where(ProcessingJob.id == job.id)
            .values(heartbeat_at=now() - timedelta(seconds=301))
        )
    assert requeue_stale(engine, config) == 1
    new_job = job_for(engine, doc)
    assert new_job.rq_job_id != job.rq_job_id and new_job.status == "queued"
    run_inspection(engine, config, job.id, job.rq_job_id)
    assert job_for(engine, doc).status == "queued"
    completed = execute(engine, config, doc)
    assert completed.status == "completed" and completed.attempts == 2
    assert client.get(f"/api/v1/documents/{doc}/pages").json()["total"] == 1
    assert client.post(f"/api/v1/documents/{doc}/retry").status_code == 409


def test_stale_exhaustion_and_parallel_retry(runtime):
    engine, config, client = runtime
    doc = UUID(upload(client).json()["results"][0]["document_id"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(lambda _: client.post(f"/api/v1/documents/{doc}/retry"), range(2))
        )
    assert all(r.status_code == 202 for r in responses)
    job = job_for(engine, doc)
    with engine.begin() as conn:
        conn.execute(
            update(ProcessingJob)
            .where(ProcessingJob.id == job.id)
            .values(status="running", attempts=3, heartbeat_at=now() - timedelta(seconds=301))
        )
    assert requeue_stale(engine, config) == 0
    assert job_for(engine, doc).status == "failed"
    assert client.post(f"/api/v1/documents/{doc}/retry").status_code == 409


def test_stalled_worker_cannot_overwrite_new_attempt(runtime, monkeypatch):
    import threading

    from app.services.inspection import inspect_file as real_inspect

    engine, config, client = runtime
    doc = UUID(upload(client).json()["results"][0]["document_id"])
    old = job_for(engine, doc)
    entered = threading.Event()
    resume = threading.Event()
    calls = 0

    def delayed(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            assert resume.wait(60)
        return real_inspect(*args)

    monkeypatch.setattr("app.workers.inspection.inspect_file", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(run_inspection, engine, config, old.id, old.rq_job_id)
        try:
            assert entered.wait(20)
            with engine.begin() as conn:
                conn.execute(
                    update(ProcessingJob)
                    .where(ProcessingJob.id == old.id)
                    .values(heartbeat_at=now() - timedelta(seconds=301))
                )
            assert requeue_stale(engine, config) == 1
            assert execute(engine, config, doc).status == "completed"
        finally:
            resume.set()
        running.result(timeout=20)
    job = job_for(engine, doc)
    assert job.attempts == 2 and job.status == "completed"
    assert client.get(f"/api/v1/documents/{doc}/pages").json()["total"] == 1


def test_heartbeat_timer_and_nonduplicate_rollback(runtime):
    import time

    import pytest
    from sqlalchemy.exc import IntegrityError

    from app.services.documents import ingest
    from app.services.storage import IncomingFile

    engine, config, client = runtime
    doc = UUID(upload(client).json()["results"][0]["document_id"])
    job = job_for(engine, doc)
    assert claim(engine, job.id, job.rq_job_id)
    before = job_for(engine, doc).heartbeat_at
    with Heartbeat(
        engine, config.model_copy(update={"job_heartbeat_seconds": 1}), job.id, job.rq_job_id, 1
    ):
        deadline = time.monotonic() + 10
        while job_for(engine, doc).heartbeat_at <= before:
            assert time.monotonic() < deadline
            time.sleep(0.2)
    incoming = config.storage_root / ".incoming" / "bad.part"
    incoming.write_bytes(b"a,b\n3,4\n")
    bad = IncomingFile("bad.csv", incoming, 8, "invalid", "csv")
    with pytest.raises(IntegrityError) as error:
        ingest(engine, config, bad)
    assert error.value.orig.diag.constraint_name == "ck_documents_sha256"
    assert len(list(config.storage_root.glob("*/*.csv"))) == 1
    assert not list(config.storage_root.rglob("*.part"))


def test_http_request_boundaries(runtime):
    engine, config, client = runtime
    client.app.state.settings = config.model_copy(update={"max_upload_bytes": 4})
    assert upload(client).status_code == 413
    client.app.state.settings = config.model_copy(update={"max_request_bytes": 20})
    assert upload(client).status_code == 413
    client.app.state.settings = config.model_copy(update={"max_files_per_request": 1})
    response = client.post(
        "/api/v1/documents",
        files=[
            ("files", ("a.csv", b"a,b")),
            ("files", ("b.csv", b"c,d")),
        ],
    )
    assert response.status_code == 413
    assert client.post("/api/v1/documents", content=b"bad").status_code == 400
    assert client.get("/api/v1/documents/not-a-uuid").status_code == 422
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Document)) == 0
    assert not list(config.storage_root.rglob("*.part"))
