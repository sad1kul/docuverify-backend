from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Document, DocumentPage, ProcessingJob
from app.workers.extraction import run_extraction
from app.workers.inspection import run_inspection


def test_csv_chain_retry_and_page_api(runtime):
    engine, config, client = runtime
    upload = client.post(
        "/api/v1/documents",
        files={"files": ("sample.csv", b"name,value\ninvoice,42\n", "text/csv")},
    )
    assert upload.status_code == 202
    document_id = UUID(upload.json()["results"][0]["document_id"])
    with Session(engine) as session:
        inspection = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "inspection",
            )
        )
        inspection_id, inspection_token = inspection.id, inspection.rq_job_id
    run_inspection(engine, config, inspection_id, inspection_token)
    with Session(engine) as session:
        extraction = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "extraction",
            )
        )
        assert extraction.status == "queued"
        extraction_id, extraction_token = extraction.id, extraction.rq_job_id
    assert client.get(f"/api/v1/documents/{document_id}/status").json()["pending_pages"] == 1
    run_extraction(engine, config, extraction_id, extraction_token)
    status = client.get(f"/api/v1/documents/{document_id}/status").json()
    assert (status["status"], status["succeeded_pages"], status["failed_pages"]) == (
        "extracted",
        1,
        0,
    )
    page = client.get(f"/api/v1/documents/{document_id}/pages").json()["items"][0]
    assert page["text"] is None and page["attempts"] == 1
    assert page["extraction_method"] == "spreadsheet"
    visible = client.get(f"/api/v1/documents/{document_id}/pages?include_text=true").json()[
        "items"
    ][0]
    assert visible["text"] == "name,value\ninvoice,42\n"
    run_extraction(engine, config, extraction_id, extraction_token)
    with Session(engine) as session:
        page = session.scalar(select(DocumentPage).where(DocumentPage.document_id == document_id))
        assert page.attempts == 1


def test_verified_blank_pdf_with_no_invoice_header_finishes_without_llm_records(
    runtime, monkeypatch
):
    from app.models import InvoiceExtraction, InvoiceSegment
    from tests.synthetic import pdf_bytes

    engine, config, client = runtime
    monkeypatch.setattr("app.workers.extraction.dispatch", lambda *_args: True)
    response = client.post(
        "/api/v1/documents",
        files={"files": ("blank.pdf", pdf_bytes(), "application/pdf")},
    )
    document_id = UUID(response.json()["results"][0]["document_id"])
    with Session(engine) as session:
        inspection_job = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "inspection",
            )
        )
        inspection_id, inspection_token = inspection_job.id, inspection_job.rq_job_id
    run_inspection(engine, config, inspection_id, inspection_token)
    with Session(engine) as session:
        extraction_job = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "extraction",
            )
        )
        job_id, token = extraction_job.id, extraction_job.rq_job_id
    run_extraction(engine, config, job_id, token)
    document = client.get(f"/api/v1/documents/{document_id}").json()
    assert (document["status"], document["processing_outcome"], document["active_stage"]) == (
        "extracted",
        "no_invoice_detected",
        None,
    )
    with Session(engine) as session:
        segment = session.scalar(
            select(InvoiceSegment).where(InvoiceSegment.document_id == document_id)
        )
        count = session.scalar(
            select(func.count())
            .select_from(InvoiceExtraction)
            .join(InvoiceSegment, InvoiceExtraction.segment_id == InvoiceSegment.id)
            .where(InvoiceSegment.document_id == document_id)
        )
        assert segment.reasons == ["no_invoice_header_found", "blank_page_attached"]
        assert count == 0


def test_missing_page_record_cannot_produce_no_invoice_outcome(runtime):
    engine, config, client = runtime
    response = client.post(
        "/api/v1/documents",
        files={
            "files": (
                "missing-page.csv",
                b"notes,value\nno invoice header,none\n",
                "text/csv",
            )
        },
    )
    assert response.status_code == 202
    document_id = UUID(response.json()["results"][0]["document_id"])
    with Session(engine) as session:
        inspection_job = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "inspection",
            )
        )
        inspection_id, inspection_token = inspection_job.id, inspection_job.rq_job_id
    run_inspection(engine, config, inspection_id, inspection_token)
    with Session(engine) as session, session.begin():
        document = session.get(Document, document_id)
        document.page_count = 2
        extraction_job = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "extraction",
            )
        )
        extraction_id, extraction_token = extraction_job.id, extraction_job.rq_job_id
    run_extraction(engine, config, extraction_id, extraction_token)
    detail = client.get(f"/api/v1/documents/{document_id}").json()
    assert (detail["status"], detail["processing_outcome"], detail["active_stage"]) == (
        "partially_extracted",
        "partially_extracted",
        None,
    )


def test_partial_retry_preserves_success(runtime, monkeypatch):
    from app.services.storage import IngestionError
    from tests.synthetic import pdf_bytes

    engine, config, client = runtime
    response = client.post(
        "/api/v1/documents",
        files={"files": ("two.pdf", pdf_bytes(2), "application/pdf")},
    )
    assert response.status_code == 202
    document_id = UUID(response.json()["results"][0]["document_id"])
    with Session(engine) as session:
        inspection = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "inspection",
            )
        )
        inspection_id, inspection_token = inspection.id, inspection.rq_job_id
    run_inspection(engine, config, inspection_id, inspection_token)
    with Session(engine) as session:
        job = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "extraction",
            )
        )
        first_job_id, first_token = job.id, job.rq_job_id

    def extract(_path, _kind, number, _config):
        if number == 1:
            raise IngestionError("content_too_large")
        return {
            "text": "synthetic",
            "sheet_name": None,
            "method": "digital",
            "confidence": None,
        }

    monkeypatch.setattr("app.workers.extraction.extract_page", extract)
    run_extraction(engine, config, first_job_id, first_token)
    status = client.get(f"/api/v1/documents/{document_id}/status").json()
    assert status["status"] == "partially_extracted"
    with Session(engine) as session:
        pages = list(
            session.scalars(
                select(DocumentPage)
                .where(DocumentPage.document_id == document_id)
                .order_by(DocumentPage.page_number)
            )
        )
        assert [(page.status, page.attempts) for page in pages] == [("failed", 1), ("extracted", 1)]
    retry = client.post(f"/api/v1/documents/{document_id}/retry")
    assert retry.status_code == 202
    new_id = UUID(retry.json()["id"])
    with Session(engine) as session:
        new_token = session.get(ProcessingJob, new_id).rq_job_id
    monkeypatch.setattr(
        "app.workers.extraction.extract_page",
        lambda _path, _kind, number, _config: {
            "text": "recovered",
            "sheet_name": None,
            "method": "digital",
            "confidence": None,
        },
    )
    run_extraction(engine, config, first_job_id, first_token)
    run_extraction(engine, config, new_id, new_token)
    assert client.get(f"/api/v1/documents/{document_id}/status").json()["status"] == "extracted"
    with Session(engine) as session:
        pages = list(
            session.scalars(
                select(DocumentPage)
                .where(DocumentPage.document_id == document_id)
                .order_by(DocumentPage.page_number)
            )
        )
        assert [(page.text, page.attempts) for page in pages] == [
            ("recovered", 1),
            ("synthetic", 1),
        ]


def test_stale_page_recovery_fences_old_token(runtime):
    from datetime import timedelta

    import pytest
    from sqlalchemy import update

    from app.services.jobs import now, recover_job
    from app.workers.extraction import _claim_job, _claim_page, _save_page
    from app.workers.inspection import LostAttempt
    from tests.synthetic import pdf_bytes

    engine, config, client = runtime
    response = client.post(
        "/api/v1/documents",
        files={"files": ("one.pdf", pdf_bytes(1), "application/pdf")},
    )
    document_id = UUID(response.json()["results"][0]["document_id"])
    with Session(engine) as session:
        inspection = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "inspection",
            )
        )
        inspection_id, inspection_token = inspection.id, inspection.rq_job_id
    run_inspection(engine, config, inspection_id, inspection_token)
    with Session(engine) as session:
        job = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "extraction",
            )
        )
        job_id, old_token = job.id, job.rq_job_id
    assert _claim_job(engine, job_id, old_token)
    page_id, number = _claim_page(engine, job_id, old_token, 0)
    assert number == 1
    with engine.begin() as connection:
        connection.execute(
            update(ProcessingJob)
            .where(ProcessingJob.id == job_id)
            .values(
                heartbeat_at=now() - timedelta(seconds=301),
            )
        )
    next_token = recover_job(engine, config, job_id, now() - timedelta(seconds=300))
    assert next_token and next_token != old_token
    with pytest.raises(LostAttempt):
        _save_page(engine, job_id, old_token, 0, page_id, error="transient_extraction_error")
    with Session(engine) as session:
        page = session.get(DocumentPage, page_id)
        assert (page.status, page.attempts) == ("pending", 1)
    run_extraction(engine, config, job_id, next_token)
    assert client.get(f"/api/v1/documents/{document_id}/status").json()["status"] == "extracted"


def test_chunk_continuation_keeps_failure_budget(runtime, monkeypatch):
    import time

    from tests.synthetic import pdf_bytes

    engine, config, client = runtime
    config = config.model_copy(update={"chunk_time_budget_seconds": 1})
    response = client.post(
        "/api/v1/documents",
        files={"files": ("chunk.pdf", pdf_bytes(2), "application/pdf")},
    )
    document_id = UUID(response.json()["results"][0]["document_id"])
    with Session(engine) as session:
        inspection = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "inspection",
            )
        )
        inspection_id, inspection_token = inspection.id, inspection.rq_job_id
    run_inspection(engine, config, inspection_id, inspection_token)
    with Session(engine) as session:
        job = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "extraction",
            )
        )
        job_id, first_token = job.id, job.rq_job_id
    from app.services.extraction import extract_page as real_extract

    def slow_extract(*args):
        result = real_extract(*args)
        time.sleep(1.1)
        return result

    monkeypatch.setattr("app.workers.extraction.extract_page", slow_extract)
    run_extraction(engine, config, job_id, first_token)
    with Session(engine) as session:
        job = session.get(ProcessingJob, job_id)
        assert job.status == "queued" and job.attempts == 0
        assert job.rq_job_id != first_token
        next_token = job.rq_job_id
    monkeypatch.setattr("app.workers.extraction.extract_page", real_extract)
    run_extraction(engine, config, job_id, next_token)
    with Session(engine) as session:
        job = session.get(ProcessingJob, job_id)
        assert job.status == "completed" and job.attempts == 0
        pages = list(
            session.scalars(select(DocumentPage).where(DocumentPage.document_id == document_id))
        )
        assert all(page.attempts == 1 for page in pages)


def test_previously_inspected_document_enqueues_extraction(runtime):
    from sqlalchemy import delete, update

    from app.models import Document

    engine, config, client = runtime
    response = client.post(
        "/api/v1/documents", files={"files": ("saved.csv", b"a,b\n1,2\n", "text/csv")}
    )
    document_id = UUID(response.json()["results"][0]["document_id"])
    with Session(engine) as session:
        inspection = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "inspection",
            )
        )
        inspection_id, inspection_token = inspection.id, inspection.rq_job_id
    run_inspection(engine, config, inspection_id, inspection_token)
    with engine.begin() as connection:
        connection.execute(
            delete(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "extraction",
            )
        )
        connection.execute(
            update(Document).where(Document.id == document_id).values(status="inspected")
        )
    first = client.post(f"/api/v1/documents/{document_id}/retry")
    second = client.post(f"/api/v1/documents/{document_id}/retry")
    assert first.status_code == second.status_code == 202
    assert first.json()["id"] == second.json()["id"]
    with Session(engine) as session:
        assert (
            len(
                list(
                    session.scalars(
                        select(ProcessingJob).where(
                            ProcessingJob.document_id == document_id,
                            ProcessingJob.job_type == "extraction",
                        )
                    )
                )
            )
            == 1
        )


def test_transient_page_attempt_cap_and_all_failed(runtime, monkeypatch):
    from app.services.ocr import OcrTimeout

    engine, config, client = runtime
    response = client.post(
        "/api/v1/documents", files={"files": ("limited.csv", b"a,b\n1,2\n", "text/csv")}
    )
    document_id = UUID(response.json()["results"][0]["document_id"])
    with Session(engine) as session:
        inspection = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "inspection",
            )
        )
        inspection_id, inspection_token = inspection.id, inspection.rq_job_id
    run_inspection(engine, config, inspection_id, inspection_token)
    with Session(engine) as session:
        job = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "extraction",
            )
        )
        job_id, token = job.id, job.rq_job_id

    def broken(*_args):
        raise OcrTimeout("synthetic timeout")

    monkeypatch.setattr("app.workers.extraction.extract_page", broken)
    run_extraction(engine, config, job_id, token)
    with Session(engine) as session:
        page = session.scalar(select(DocumentPage).where(DocumentPage.document_id == document_id))
        assert (page.status, page.attempts, page.error) == (
            "failed",
            3,
            "ocr_timeout",
        )
    assert client.get(f"/api/v1/documents/{document_id}/status").json()["status"] == "failed"


def test_ordinary_page_exception_continues_to_next_page(runtime, monkeypatch):
    from tests.synthetic import pdf_bytes

    engine, config, client = runtime
    response = client.post(
        "/api/v1/documents", files={"files": ("ordinary.pdf", pdf_bytes(2), "application/pdf")}
    )
    document_id = UUID(response.json()["results"][0]["document_id"])
    with Session(engine) as session:
        inspection = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "inspection",
            )
        )
        inspection_id, inspection_token = inspection.id, inspection.rq_job_id
    run_inspection(engine, config, inspection_id, inspection_token)
    with Session(engine) as session:
        job = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "extraction",
            )
        )
        job_id, token = job.id, job.rq_job_id
        first_page = session.scalar(
            select(DocumentPage).where(
                DocumentPage.document_id == document_id,
                DocumentPage.page_number == 1,
            )
        )
        first_page.max_attempts = 1
        session.commit()

    def page_extract(_path, _kind, number, _config):
        if number == 1:
            raise RuntimeError("synthetic ordinary page error")
        return {"text": "ok", "sheet_name": None, "method": "digital", "confidence": None}

    monkeypatch.setattr("app.workers.extraction.extract_page", page_extract)
    run_extraction(engine, config, job_id, token)
    with Session(engine) as session:
        pages = list(
            session.scalars(
                select(DocumentPage)
                .where(DocumentPage.document_id == document_id)
                .order_by(DocumentPage.page_number)
            )
        )
        assert [(page.status, page.error) for page in pages] == [
            ("failed", "transient_extraction_error"),
            ("extracted", None),
        ]
    assert (
        client.get(f"/api/v1/documents/{document_id}/status").json()["status"]
        == "partially_extracted"
    )


def test_missing_ocr_engine_fails_cleanly_and_manual_retry_resumes(runtime, monkeypatch):
    from app.services.ocr import OcrUnavailable
    from tests.synthetic import formats

    engine, config, client = runtime
    tiff, _ = formats()["tiff"]
    response = client.post("/api/v1/documents", files={"files": ("scan.tiff", tiff, "image/tiff")})
    document_id = UUID(response.json()["results"][0]["document_id"])
    with Session(engine) as session:
        inspection = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "inspection",
            )
        )
        inspection_id, inspection_token = inspection.id, inspection.rq_job_id
    run_inspection(engine, config, inspection_id, inspection_token)
    with Session(engine) as session:
        job = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "extraction",
            )
        )
        job_id, token = job.id, job.rq_job_id

    monkeypatch.setattr(
        "app.workers.extraction.extract_page", lambda *_: (_ for _ in ()).throw(OcrUnavailable())
    )
    run_extraction(engine, config, job_id, token)
    with Session(engine) as session:
        pages = list(
            session.scalars(select(DocumentPage).where(DocumentPage.document_id == document_id))
        )
        job = session.get(ProcessingJob, job_id)
        document = session.get(Document, document_id)
        assert all((page.status, page.attempts) == ("pending", 0) for page in pages)
        assert (job.status, job.error, document.status, document.error) == (
            "failed",
            "ocr_engine_unavailable",
            "failed",
            "ocr_engine_unavailable",
        )

    retry = client.post(f"/api/v1/documents/{document_id}/retry")
    assert retry.status_code == 202
    with Session(engine) as session:
        job = session.get(ProcessingJob, UUID(retry.json()["id"]))
        token = job.rq_job_id
    monkeypatch.setattr(
        "app.workers.extraction.extract_page",
        lambda *_: {"text": "recovered", "sheet_name": None, "method": "ocr", "confidence": 0.8},
    )
    run_extraction(engine, config, job.id, token)
    assert client.get(f"/api/v1/documents/{document_id}/status").json()["status"] == "extracted"


def test_manual_stale_retry_and_claim_reset_extracting_pages(runtime, monkeypatch):
    from datetime import timedelta

    from app.services.jobs import now
    from tests.synthetic import pdf_bytes

    engine, config, client = runtime
    response = client.post(
        "/api/v1/documents", files={"files": ("stale.pdf", pdf_bytes(2), "application/pdf")}
    )
    document_id = UUID(response.json()["results"][0]["document_id"])
    with Session(engine) as session:
        inspection = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "inspection",
            )
        )
        inspection_id, inspection_token = inspection.id, inspection.rq_job_id
    run_inspection(engine, config, inspection_id, inspection_token)
    with Session(engine) as session, session.begin():
        job = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "extraction",
            )
        )
        job.status = "running"
        job.heartbeat_at = now() - timedelta(seconds=config.stale_job_seconds + 1)
        pages = list(
            session.scalars(
                select(DocumentPage)
                .where(DocumentPage.document_id == document_id)
                .order_by(DocumentPage.page_number)
            )
        )
        for page in pages:
            page.status = "extracting"
            page.attempts = 1
        job_id = job.id
    retry = client.post(f"/api/v1/documents/{document_id}/retry")
    assert retry.status_code == 202
    with Session(engine) as session:
        job = session.get(ProcessingJob, job_id)
        token = job.rq_job_id
        pages = list(
            session.scalars(
                select(DocumentPage)
                .where(DocumentPage.document_id == document_id)
                .order_by(DocumentPage.page_number)
            )
        )
        assert all(page.status == "pending" for page in pages)
    with Session(engine) as session, session.begin():
        first_page = session.scalar(
            select(DocumentPage).where(
                DocumentPage.document_id == document_id,
                DocumentPage.page_number == 1,
            )
        )
        first_page.status = "extracting"
    extracted = []

    def page_extract(_path, _kind, number, _config):
        extracted.append(number)
        return {"text": "ok", "sheet_name": None, "method": "digital", "confidence": None}

    monkeypatch.setattr("app.workers.extraction.extract_page", page_extract)
    run_extraction(engine, config, job_id, token)
    assert extracted == [1, 2]
    assert client.get(f"/api/v1/documents/{document_id}/status").json()["status"] == "extracted"


def test_exhausted_recovery_preserves_999_successes_and_retry_resumes(runtime, monkeypatch):
    from datetime import timedelta

    from app.services.jobs import now, recover_job, retry_document

    engine, config, client = runtime
    response = client.post(
        "/api/v1/documents", files={"files": ("large.csv", b"a,b\n1,2\n", "text/csv")}
    )
    document_id = UUID(response.json()["results"][0]["document_id"])
    with Session(engine) as session:
        inspection = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "inspection",
            )
        )
        inspection_id, inspection_token = inspection.id, inspection.rq_job_id
    run_inspection(engine, config, inspection_id, inspection_token)
    with Session(engine) as session, session.begin():
        job = session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "extraction",
            )
        )
        document = session.get(Document, document_id)
        document.page_count = 1000
        job.attempts = job.max_attempts - 1
        job.status = "running"
        job.heartbeat_at = now() - timedelta(seconds=1000)
        first_page = session.scalar(
            select(DocumentPage).where(
                DocumentPage.document_id == document_id,
                DocumentPage.page_number == 1,
            )
        )
        first_page.status = "extracting"
        first_page.attempts = first_page.max_attempts
        session.add_all(
            DocumentPage(
                document_id=document_id,
                page_number=number,
                attempts=1,
                max_attempts=3,
                status="extracted",
                text="safe",
                extraction_method="digital",
            )
            for number in range(2, 1001)
        )
        job_id = job.id
    assert recover_job(engine, config, job_id, now() - timedelta(seconds=300)) is None
    with Session(engine) as session:
        document = session.get(Document, document_id)
        assert document.status == "failed"
        assert document.processing_outcome == "failed" and document.active_stage is None
        assert (
            session.scalar(
                select(func.count())
                .select_from(DocumentPage)
                .where(DocumentPage.document_id == document_id, DocumentPage.status == "extracted")
            )
            == 999
        )
    retry = retry_document(engine, config, document_id)
    assert retry.status == "queued"

    def recovered(*_args):
        return {"text": "recovered", "sheet_name": None, "method": "digital", "confidence": None}

    monkeypatch.setattr("app.workers.extraction.extract_page", recovered)
    run_extraction(engine, config, job_id, retry.rq_job_id)
    with Session(engine) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(DocumentPage)
                .where(DocumentPage.document_id == document_id, DocumentPage.status == "extracted")
            )
            == 1000
        )
