from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Document, DocumentPage, InvoiceExtraction, InvoiceSegment, ProcessingJob
from app.services.jobs import retry_document
from app.workers.extraction import run_extraction


def seed(engine, *, texts):
    with Session(engine) as session, session.begin():
        document = Document(
            original_filename="synthetic.pdf",
            file_type="pdf",
            mime_type="application/pdf",
            size_bytes=1,
            sha256=uuid4().hex * 2,
            storage_path=f"aa/{uuid4().hex}.pdf",
            page_count=len(texts),
        )
        session.add(document)
        session.flush()
        for i, _text in enumerate(texts, 1):
            session.add(
                DocumentPage(document_id=document.id, page_number=i, text=None, status="pending")
            )
        job = ProcessingJob(
            document_id=document.id,
            job_type="extraction",
            status="queued",
            rq_job_id=uuid4().hex,
            pages_total=len(texts),
        )
        session.add(job)
        session.flush()
        return document.id, job.id, job.rq_job_id


def install_text(monkeypatch, values, fail_once=None):
    calls = {"n": 0}

    def extract(_path, _kind, number, _config):
        calls["n"] += 1
        if fail_once == number and calls["n"] == 1:
            raise ValueError("temporary test failure")
        return {
            "text": values[number - 1],
            "sheet_name": None,
            "method": "digital",
            "confidence": None,
        }

    monkeypatch.setattr("app.workers.extraction.extract_page", extract)
    return calls


def test_extraction_creates_invoice_segments(runtime, monkeypatch):
    engine, config, _ = runtime
    doc, job, token = seed(engine, texts=["Invoice\nInvoice Number: A", "line 2"])
    install_text(monkeypatch, ["Invoice\nInvoice Number: A", "line 2"])
    run_extraction(engine, config, job, token)
    with Session(engine) as session:
        segment = session.scalar(select(InvoiceSegment).where(InvoiceSegment.document_id == doc))
        assert (segment.page_start, segment.page_end, segment.status, segment.confidence) == (
            1,
            2,
            "confirmed",
            "high",
        )


def test_partial_document_retry_then_segmented(runtime, monkeypatch):
    engine, config, client = runtime
    doc, job, token = seed(engine, texts=["Invoice\nInvoice No: A", "Invoice\nInvoice No: B"])
    calls = {"n": 0}

    from app.services.storage import IngestionError

    def fail_page_two(_path, _kind, number, _config):
        calls["n"] += 1
        if number == 2:
            raise IngestionError("unreadable_page")
        return {
            "text": "Invoice\nInvoice No: A",
            "sheet_name": None,
            "method": "digital",
            "confidence": None,
        }

    monkeypatch.setattr("app.workers.extraction.extract_page", fail_page_two)
    run_extraction(engine, config, job, token)
    with Session(engine) as session:
        current = session.get(ProcessingJob, job)
        assert current.status == "completed" and current.finished_at is not None
        assert session.get(Document, doc).status == "partially_extracted"
        page1, page2 = list(
            session.scalars(
                select(DocumentPage)
                .where(DocumentPage.document_id == doc)
                .order_by(DocumentPage.page_number)
            )
        )
        assert page1.status == "extracted" and page2.status == "failed"
        assert (
            list(session.scalars(select(InvoiceSegment).where(InvoiceSegment.document_id == doc)))
            == []
        )
    retry = client.post(f"/api/v1/documents/{doc}/retry")
    assert retry.status_code == 202
    retry_job_id = retry.json()["id"]
    with Session(engine) as session:
        retry_job = session.get(ProcessingJob, retry_job_id)
        retry_token = retry_job.rq_job_id

    def recover_page_two(_path, _kind, number, _config):
        calls["n"] += 1
        if number == 1:
            raise AssertionError("successful page 1 must not be extracted again")
        return {
            "text": "Invoice\nInvoice No: B",
            "sheet_name": None,
            "method": "digital",
            "confidence": None,
        }

    monkeypatch.setattr("app.workers.extraction.extract_page", recover_page_two)
    run_extraction(engine, config, retry_job_id, retry_token)
    with Session(engine) as session:
        assert session.get(Document, doc).status == "extracted"
        segments = list(
            session.scalars(
                select(InvoiceSegment)
                .where(InvoiceSegment.document_id == doc)
                .order_by(InvoiceSegment.segment_index)
            )
        )
        assert [(segment.page_start, segment.page_end) for segment in segments] == [(1, 1), (2, 2)]
        page1 = session.scalar(
            select(DocumentPage).where(
                DocumentPage.document_id == doc, DocumentPage.page_number == 1
            )
        )
        assert page1.attempts == 1
    assert calls["n"] == 3


def test_rerun_rewrites_same_automatic_results(runtime, monkeypatch):
    engine, config, _ = runtime
    doc, job, token = seed(engine, texts=["Invoice\nInvoice Number: A", "Invoice Number: A"])
    install_text(monkeypatch, ["Invoice\nInvoice Number: A", "Invoice Number: A"])
    run_extraction(engine, config, job, token)
    with Session(engine) as session, session.begin():
        before = [
            (s.id, s.page_start, s.page_end, s.status, s.confidence, s.reasons)
            for s in session.scalars(
                select(InvoiceSegment)
                .where(InvoiceSegment.document_id == doc)
                .order_by(InvoiceSegment.segment_index)
            )
        ]
        current = session.get(ProcessingJob, job)
        current.status, current.rq_job_id = "queued", uuid4().hex
        rerun_token = current.rq_job_id
    run_extraction(engine, config, job, rerun_token)
    with Session(engine) as session:
        after = [
            (s.id, s.page_start, s.page_end, s.status, s.confidence, s.reasons)
            for s in session.scalars(
                select(InvoiceSegment)
                .where(InvoiceSegment.document_id == doc)
                .order_by(InvoiceSegment.segment_index)
            )
        ]
        assert [row[1:] for row in after] == [row[1:] for row in before]
        assert {row[0] for row in after}.isdisjoint({row[0] for row in before})


def test_manual_segment_survives_rerun(runtime, monkeypatch):
    engine, config, _ = runtime
    doc, job, token = seed(engine, texts=["Invoice\nInvoice Number: A"])
    install_text(monkeypatch, ["Invoice\nInvoice Number: A"])
    run_extraction(engine, config, job, token)
    with Session(engine) as session:
        automatic_before = session.scalar(
            select(InvoiceSegment.id).where(
                InvoiceSegment.document_id == doc, InvoiceSegment.source == "automatic"
            )
        )
        assert automatic_before is not None
        auto = session.get(InvoiceSegment, automatic_before)
        auto_values = (
            auto.segment_index,
            auto.page_start,
            auto.page_end,
            auto.status,
            auto.confidence,
            auto.reasons,
            auto.invoice_number_hint,
            auto.source,
        )
    with Session(engine) as session, session.begin():
        manual = InvoiceSegment(
            document_id=doc,
            segment_index=2,
            page_start=1,
            page_end=1,
            status="confirmed",
            confidence="high",
            reasons=["header_and_number_found"],
            source="manual",
        )
        session.add(manual)
        session.flush()
        manual_id = manual.id
        manual_values = (
            manual.segment_index,
            manual.page_start,
            manual.page_end,
            manual.status,
            manual.confidence,
            manual.reasons,
            manual.invoice_number_hint,
            manual.source,
        )
        current = session.get(ProcessingJob, job)
        current.status, current.rq_job_id = "queued", uuid4().hex
        rerun_token = current.rq_job_id
    run_extraction(engine, config, job, rerun_token)
    with Session(engine) as session:
        segments = list(
            session.scalars(select(InvoiceSegment).where(InvoiceSegment.document_id == doc))
        )
        assert {(s.id, s.source) for s in segments} == {
            (manual_id, "manual"),
            (automatic_before, "automatic"),
        }
        automatic_after = session.get(InvoiceSegment, automatic_before)
        manual_after = session.get(InvoiceSegment, manual_id)
        assert (
            automatic_after.segment_index,
            automatic_after.page_start,
            automatic_after.page_end,
            automatic_after.status,
            automatic_after.confidence,
            automatic_after.reasons,
            automatic_after.invoice_number_hint,
            automatic_after.source,
        ) == auto_values
        assert (
            manual_after.segment_index,
            manual_after.page_start,
            manual_after.page_end,
            manual_after.status,
            manual_after.confidence,
            manual_after.reasons,
            manual_after.invoice_number_hint,
            manual_after.source,
        ) == manual_values


def test_forced_segmentation_error_marks_failed(runtime, monkeypatch, caplog):
    engine, config, _ = runtime
    doc, job, token = seed(engine, texts=["Invoice\nInvoice Number: A"])
    install_text(monkeypatch, ["Invoice\nInvoice Number: A"])
    monkeypatch.setattr(
        "app.workers.extraction.segment_pages",
        lambda *_: (_ for _ in ()).throw(RuntimeError("private detail")),
    )
    run_extraction(engine, config, job, token)
    with Session(engine) as session:
        document = session.get(Document, doc)
        assert document.status == "failed"
        assert document.processing_outcome == "failed" and document.active_stage is None
        assert document.error == "Segmentation failed; retry available"
        assert (
            list(session.scalars(select(InvoiceSegment).where(InvoiceSegment.document_id == doc)))
            == []
        )
    assert "RuntimeError" in caplog.text
    assert "private detail" not in caplog.text


def test_database_segmentation_failure_rolls_back_automatic_delete(runtime, monkeypatch, caplog):
    engine, config, _ = runtime
    doc, job, token = seed(engine, texts=["Invoice\nInvoice No: A"])
    install_text(monkeypatch, ["Invoice\nInvoice No: A"])
    run_extraction(engine, config, job, token)
    with Session(engine) as session, session.begin():
        existing = session.scalar(select(InvoiceSegment).where(InvoiceSegment.document_id == doc))
        before = (
            existing.id,
            existing.segment_index,
            existing.page_start,
            existing.page_end,
            existing.status,
            existing.confidence,
            existing.reasons,
            existing.invoice_number_hint,
            existing.source,
        )
        current = session.get(ProcessingJob, job)
        current.status, current.rq_job_id = "queued", uuid4().hex
        rerun_token = current.rq_job_id

    monkeypatch.setattr(
        "app.workers.extraction.segment_pages",
        lambda *_: [
            {
                "segment_index": 1,
                "page_start": 1,
                "page_end": 0,
                "status": "confirmed",
                "confidence": "high",
                "reasons": ["header_and_number_found"],
                "invoice_number_hint": "A",
            }
        ],
    )
    run_extraction(engine, config, job, rerun_token)
    with Session(engine) as session:
        segment = session.scalar(select(InvoiceSegment).where(InvoiceSegment.document_id == doc))
        after = (
            segment.id,
            segment.segment_index,
            segment.page_start,
            segment.page_end,
            segment.status,
            segment.confidence,
            segment.reasons,
            segment.invoice_number_hint,
            segment.source,
        )
        assert after == before
        document = session.get(Document, doc)
        assert document.status == "failed"
        assert document.processing_outcome == "failed" and document.active_stage is None
        assert document.error == "Segmentation failed; retry available"
        assert session.get(ProcessingJob, job).status == "completed"
    assert "IntegrityError" in caplog.text


def test_retry_after_segmentation_failure_replaces_segments_and_requeues_extraction(
    runtime, monkeypatch
):
    engine, config, _client = runtime
    doc, job, token = seed(engine, texts=["Invoice\nInvoice Number: A"])
    page_calls = install_text(monkeypatch, ["Invoice\nInvoice Number: A"])
    drafts = [
        {
            "segment_index": 1,
            "page_start": 1,
            "page_end": 1,
            "status": "confirmed",
            "confidence": "high",
            "reasons": ["header_and_number_found"],
            "invoice_number_hint": "A",
        }
    ]
    segment_calls = {"n": 0}

    def segment(*_args):
        segment_calls["n"] += 1
        if segment_calls["n"] == 1:
            raise ValueError("synthetic failure")
        return drafts

    monkeypatch.setattr("app.workers.extraction.segment_pages", segment)
    run_extraction(engine, config, job, token)
    with Session(engine) as session, session.begin():
        old_segment = InvoiceSegment(
            document_id=doc,
            segment_index=1,
            page_start=1,
            page_end=1,
            status="confirmed",
            confidence="high",
            reasons=["header_and_number_found"],
            source="automatic",
        )
        session.add(old_segment)
        session.flush()
        old_id = old_segment.id
        old_extraction = InvoiceExtraction(
            segment_id=old_id,
            record_index=0,
            status="completed",
            model="fake",
            prompt_version="test",
            fields={"x": "y"},
        )
        session.add(old_extraction)
        session.flush()
        old_extraction_id = old_extraction.id
    retry = retry_document(engine, config, doc)
    run_extraction(engine, config, retry.id, retry.rq_job_id)
    with Session(engine) as session:
        segments = list(
            session.scalars(select(InvoiceSegment).where(InvoiceSegment.document_id == doc))
        )
        records = list(
            session.scalars(
                select(InvoiceExtraction)
                .join(InvoiceSegment)
                .where(InvoiceSegment.document_id == doc)
            )
        )
        assert page_calls["n"] == 1
        assert len(segments) == 1 and segments[0].id != old_id
        assert session.get(InvoiceExtraction, old_extraction_id) is None
        assert records and all(record.segment_id == segments[0].id for record in records)
        assert all(record.status == "pending" for record in records)
