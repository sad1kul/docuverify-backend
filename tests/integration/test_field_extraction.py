from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.orm import Session

from app.models import (
    Document,
    DocumentPage,
    InvoiceExtraction,
    InvoiceSegment,
    ProcessingJob,
    ValidationIssue,
)
from app.services.structured_extraction import ModelFailure
from app.services.validation import apply_manual_patch, persist_completed_llm_row


def make_document(engine, text):
    with engine.begin() as conn:
        document_id = conn.scalar(
            insert(Document)
            .values(
                original_filename="invoice.pdf",
                file_type="pdf",
                mime_type="application/pdf",
                size_bytes=100,
                sha256=uuid4().hex * 2,
                storage_path=f"ab/{uuid4().hex}.pdf",
                page_count=1,
                status="extracted",
            )
            .returning(Document.id)
        )
        conn.execute(
            insert(DocumentPage).values(
                document_id=document_id,
                page_number=1,
                text=text,
                extraction_method="digital",
                status="extracted",
            )
        )
        segment_id = conn.scalar(
            insert(InvoiceSegment)
            .values(
                document_id=document_id,
                segment_index=1,
                page_start=1,
                page_end=1,
                status="confirmed",
                confidence="high",
                reasons=["header_and_number_found"],
            )
            .returning(InvoiceSegment.id)
        )
        return document_id, segment_id


def fake_output():
    def value(item, snippet):
        return {"value": item, "evidence_page": 1 if item is not None else None, "snippet": snippet}

    return {
        "invoice_number": value("1001", "Invoice No 1001"),
        "invoice_date": {
            "value": "2026-05-05",
            "original": "05/05/2026",
            "evidence_page": 1,
            "snippet": "Invoice Date 05/05/2026",
        },
        "supplier_name": value("Acme Ltd", "Supplier Acme Ltd"),
        "customer_name": value(None, ""),
        "subtotal": value("100.00", "Subtotal 100.00"),
        "tax": value("15.00", "Tax 15.00"),
        "total": value("115.00", "Total 115.00"),
        "currency": value("USD", "Currency USD"),
        "line_items": [],
    }


def test_field_worker_initializes_extracts_validates_and_finishes(runtime, monkeypatch):
    from app.workers.fields import run_field_extraction

    engine, config, _client = runtime
    text = (
        "Invoice No 1001 Invoice Date 05/05/2026 Supplier Acme Ltd "
        "Currency USD Subtotal 100.00 Tax 15.00 Total 115.00"
    )
    document_id, _segment_id = make_document(engine, text)
    token = f"{config.rq_queue}-{uuid4().hex}"
    with engine.begin() as conn:
        job_id = conn.scalar(
            insert(ProcessingJob)
            .values(document_id=document_id, job_type="field_extraction", rq_job_id=token)
            .returning(ProcessingJob.id)
        )
    monkeypatch.setattr(
        "app.workers.fields.model_response", lambda *_args, **_kwargs: fake_output()
    )
    run_field_extraction(engine, config, job_id, token)
    with engine.connect() as conn:
        row = conn.execute(select(InvoiceExtraction)).one()
        job = conn.execute(select(ProcessingJob).where(ProcessingJob.id == job_id)).one()
        document = conn.execute(select(Document).where(Document.id == document_id)).one()
        assert row.status == "completed" and row.model == config.groq_model
        assert row.prompt_version == "invoice-v1" and row.review_status == "valid"
        assert row.fields["invoice_date"] == {"iso": "2026-05-05", "original": "05/05/2026"}
        assert job.status == "completed" and document.status == "extracted"


def test_manual_retry_resets_only_failed_llm_rows(runtime, monkeypatch):
    from app.services.field_jobs import retry_field_extraction

    engine, config, _client = runtime
    document_id, segment_id = make_document(engine, "Invoice No 1001")
    with engine.begin() as conn:
        row_id = conn.scalar(
            insert(InvoiceExtraction)
            .values(
                segment_id=segment_id,
                record_index=0,
                status="failed",
                error_code="llm_unavailable",
                fields={},
                review_status="needs_review",
            )
            .returning(InvoiceExtraction.id)
        )
    dispatched = []
    monkeypatch.setattr("app.services.field_jobs.dispatch", lambda *args: dispatched.append(args))
    job = retry_field_extraction(engine, config, document_id)
    with engine.connect() as conn:
        row = conn.execute(select(InvoiceExtraction).where(InvoiceExtraction.id == row_id)).one()
        assert row.status == "pending" and row.error_code is None
        assert job.job_type == "field_extraction" and job.status == "queued"
        assert len(dispatched) == 1


def test_field_record_error_finishes_job_without_changing_document(runtime, monkeypatch):
    from app.workers.fields import run_field_extraction

    engine, config, _client = runtime
    document_id, _segment_id = make_document(engine, "Invoice No 1001")
    token = f"{config.rq_queue}-{uuid4().hex}"
    with engine.begin() as conn:
        job_id = conn.scalar(
            insert(ProcessingJob)
            .values(document_id=document_id, job_type="field_extraction", rq_job_id=token)
            .returning(ProcessingJob.id)
        )

    def failed(*_args, **_kwargs):
        raise ModelFailure("llm_unavailable")

    monkeypatch.setattr("app.workers.fields.model_response", failed)
    run_field_extraction(engine, config, job_id, token)
    with engine.connect() as conn:
        record = conn.execute(select(InvoiceExtraction)).one()
        job = conn.execute(select(ProcessingJob).where(ProcessingJob.id == job_id)).one()
        document = conn.execute(select(Document).where(Document.id == document_id)).one()
        assert record.status == "failed" and record.error_code == "llm_unavailable"
        assert job.status == "completed" and document.status == "extracted"


def test_ledger_rows_use_chunk_ordinals_and_stable_record_indexes(runtime, monkeypatch):
    from app.workers.fields import run_field_extraction

    engine, config, _client = runtime
    document_id, segment_id = make_document(
        engine,
        "Invoice No,Supplier,Total,Currency,Date\n"
        "1001,Acme Ltd,10.00,USD,05/05/2026\n"
        "1002,Other Ltd,20.00,EUR,06/06/2026\n",
    )
    token = f"{config.rq_queue}-{uuid4().hex}"
    with engine.begin() as conn:
        conn.execute(
            update(Document)
            .where(Document.id == document_id)
            .values(file_type="csv", mime_type="text/csv")
        )
        job_id = conn.scalar(
            insert(ProcessingJob)
            .values(document_id=document_id, job_type="field_extraction", rq_job_id=token)
            .returning(ProcessingJob.id)
        )

    def cell(value, snippet):
        return {"value": value, "evidence_page": 1, "snippet": snippet}

    def fake_chunk(_config, _payload, expected_ordinals):
        rows = {}
        for index in expected_ordinals:
            number, supplier, total, currency, raw_date = (
                ("1001", "Acme Ltd", "10.00", "USD", "05/05/2026")
                if index == 0
                else ("1002", "Other Ltd", "20.00", "EUR", "06/06/2026")
            )
            rows[index] = {
                "invoice_number": cell(number, f"{number},{supplier}"),
                "invoice_date": {
                    "value": "2026-05-05" if index == 0 else "2026-06-06",
                    "original": raw_date,
                    "evidence_page": 1,
                    "snippet": f"{currency},{raw_date}",
                },
                "supplier_name": cell(supplier, f"{number},{supplier}"),
                "customer_name": {"value": None, "evidence_page": None, "snippet": ""},
                "subtotal": {"value": None, "evidence_page": None, "snippet": ""},
                "tax": {"value": None, "evidence_page": None, "snippet": ""},
                "total": cell(total, f"{supplier},{total}"),
                "currency": cell(currency, f"{total},{currency}"),
                "line_items": [],
            }
        return rows

    monkeypatch.setattr("app.workers.fields.model_response", fake_chunk)
    run_field_extraction(engine, config, job_id, token)
    with engine.connect() as conn:
        rows = conn.execute(
            select(InvoiceExtraction)
            .where(InvoiceExtraction.segment_id == segment_id)
            .order_by(InvoiceExtraction.record_index)
        ).all()
    assert [row.record_index for row in rows] == [0, 1]
    assert [row.fields["invoice_number"] for row in rows] == ["1001", "1002"]
    assert all(row.status == "completed" for row in rows)


def test_retry_api_reports_active_and_missing_segments(runtime):
    engine, _config, client = runtime
    document_id, _segment_id = make_document(engine, "Invoice No 1001")
    active_id = uuid4()
    with engine.begin() as conn:
        conn.execute(
            insert(ProcessingJob).values(
                id=active_id,
                document_id=document_id,
                job_type="field_extraction",
                rq_job_id=f"test-{uuid4().hex}",
            )
        )
    response = client.post(f"/api/v1/documents/{document_id}/extraction/retry")
    assert response.status_code == 409 and response.json()["error"] == "extraction_active"

    without_segments, _ = make_document(engine, "Invoice No 2")
    with engine.begin() as conn:
        conn.execute(delete(InvoiceSegment).where(InvoiceSegment.document_id == without_segments))
    response = client.post(f"/api/v1/documents/{without_segments}/extraction/retry")
    assert response.status_code == 409 and response.json()["error"] == "no_segments"


def test_stale_field_job_recovery_keeps_document_extracted(runtime):
    from datetime import timedelta

    from app.services.jobs import now, requeue_stale

    engine, config, _client = runtime
    document_id, _segment_id = make_document(engine, "Invoice No 1001")
    with engine.begin() as conn:
        job_id = conn.scalar(
            insert(ProcessingJob)
            .values(
                document_id=document_id,
                job_type="field_extraction",
                status="running",
                rq_job_id=f"{config.rq_queue}-{uuid4().hex}",
                heartbeat_at=now() - timedelta(seconds=config.stale_job_seconds + 1),
            )
            .returning(ProcessingJob.id)
        )
    assert requeue_stale(engine, config) == 1
    with engine.connect() as conn:
        job = conn.execute(select(ProcessingJob).where(ProcessingJob.id == job_id)).one()
        document = conn.execute(select(Document).where(Document.id == document_id)).one()
    assert job.status == "queued" and job.attempts == 1
    assert document.status == "extracted"


def test_patch_rejects_empty_null_items_unknown_and_read_only_fields(runtime):
    engine, _config, client = runtime
    _document_id, segment_id = make_document(engine, "Invoice No 1001")
    with engine.begin() as conn:
        extraction_id = conn.scalar(
            insert(InvoiceExtraction)
            .values(
                segment_id=segment_id,
                record_index=0,
                status="completed",
                model="fake",
                prompt_version="test",
                fields={"invoice_number": "1001"},
                review_status="needs_review",
            )
            .returning(InvoiceExtraction.id)
        )
    path = f"/api/v1/extractions/{extraction_id}"
    cases = [
        ({}, "empty_patch"),
        ({"line_items": None}, "invalid_patch"),
        ({"unexpected": "value"}, "invalid_patch"),
        ({"status": "completed"}, "invalid_patch"),
        ({"invoice_date": "31/02/2026"}, "invalid_patch"),
        ({"total": "1,000.00"}, "invalid_patch"),
    ]
    for payload, code in cases:
        response = client.patch(path, json=payload)
        assert response.status_code == 422
        assert response.json()["error"] == code


def test_manual_extraction_blocks_automatic_resegmentation(runtime):
    from app.workers.extraction import _finish_or_continue

    engine, config, _client = runtime
    document_id, segment_id = make_document(engine, "Invoice No 1001")
    with engine.begin() as conn:
        conn.execute(
            insert(InvoiceExtraction).values(
                segment_id=segment_id,
                record_index=0,
                status="completed",
                source="manual",
                fields={"invoice_number": "fixed-1001"},
                review_status="valid",
            )
        )
        conn.execute(update(Document).where(Document.id == document_id).values(status="extracting"))
        token = f"{config.rq_queue}-{uuid4().hex}"
        job_id = conn.scalar(
            insert(ProcessingJob)
            .values(
                document_id=document_id, job_type="extraction", status="running", rq_job_id=token
            )
            .returning(ProcessingJob.id)
        )
    _finish_or_continue(engine, config, job_id, token, 0)
    with engine.connect() as conn:
        assert (
            conn.scalar(select(InvoiceSegment.id).where(InvoiceSegment.id == segment_id))
            == segment_id
        )
        row = conn.execute(
            select(InvoiceExtraction).where(InvoiceExtraction.segment_id == segment_id)
        ).one()
        assert row.source == "manual" and row.fields["invoice_number"] == "fixed-1001"


def test_manual_segment_skips_rewrite_but_chains_pending_field_records(runtime, monkeypatch):
    from app.workers.extraction import _finish_or_continue

    engine, config, _client = runtime
    document_id, segment_id = make_document(engine, "Invoice No 1001")
    with engine.begin() as conn:
        conn.execute(
            update(InvoiceSegment).where(InvoiceSegment.id == segment_id).values(source="manual")
        )
        conn.execute(update(Document).where(Document.id == document_id).values(status="extracting"))
        token = f"{config.rq_queue}-{uuid4().hex}"
        job_id = conn.scalar(
            insert(ProcessingJob)
            .values(
                document_id=document_id, job_type="extraction", status="running", rq_job_id=token
            )
            .returning(ProcessingJob.id)
        )
    dispatches = []
    monkeypatch.setattr("app.workers.extraction.dispatch", lambda *args: dispatches.append(args))
    _finish_or_continue(engine, config, job_id, token, 0)
    with engine.connect() as conn:
        segment = conn.execute(select(InvoiceSegment).where(InvoiceSegment.id == segment_id)).one()
        field_job = conn.execute(
            select(ProcessingJob).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "field_extraction",
            )
        ).one()
        row = conn.execute(
            select(InvoiceExtraction).where(InvoiceExtraction.segment_id == segment_id)
        ).one()
    assert segment.source == "manual"
    assert row.status == "pending"
    assert field_job.status == "queued" and len(dispatches) == 1


def test_segmentation_failure_and_zero_segments_create_no_field_job(runtime, monkeypatch):
    from app.workers.extraction import _finish_or_continue

    engine, config, _client = runtime
    for zero_records in (False, True):
        document_id, _segment_id = make_document(engine, "Invoice No 1001")
        with engine.begin() as conn:
            conn.execute(
                update(Document).where(Document.id == document_id).values(status="extracting")
            )
            token = f"{config.rq_queue}-{uuid4().hex}"
            job_id = conn.scalar(
                insert(ProcessingJob)
                .values(
                    document_id=document_id,
                    job_type="extraction",
                    status="running",
                    rq_job_id=token,
                )
                .returning(ProcessingJob.id)
            )
        if zero_records:
            monkeypatch.setattr("app.workers.extraction.segment_pages", lambda *_args: [])
        else:

            def raise_segment_error(*_args):
                raise ValueError("synthetic failure")

            monkeypatch.setattr("app.workers.extraction.segment_pages", raise_segment_error)
        _finish_or_continue(engine, config, job_id, token, 0)
        with engine.connect() as conn:
            document = conn.execute(select(Document).where(Document.id == document_id)).one()
            field_jobs = conn.scalar(
                select(func.count())
                .select_from(ProcessingJob)
                .where(
                    ProcessingJob.document_id == document_id,
                    ProcessingJob.job_type == "field_extraction",
                )
            )
            segments = conn.scalar(
                select(func.count())
                .select_from(InvoiceSegment)
                .where(InvoiceSegment.document_id == document_id)
            )
        assert document.status == "extracted"
        assert field_jobs == 0
        assert segments == (0 if zero_records else 1)


def test_partially_extracted_document_does_not_chain_field_extraction(runtime):
    from app.workers.extraction import _finish_or_continue

    engine, config, _client = runtime
    document_id, _segment_id = make_document(engine, "Invoice No 1001")
    with engine.begin() as conn:
        conn.execute(
            update(Document)
            .where(Document.id == document_id)
            .values(status="extracting", page_count=2)
        )
        conn.execute(
            insert(DocumentPage).values(
                document_id=document_id,
                page_number=2,
                text=None,
                status="failed",
                error="unreadable_page",
            )
        )
        token = f"{config.rq_queue}-{uuid4().hex}"
        job_id = conn.scalar(
            insert(ProcessingJob)
            .values(
                document_id=document_id, job_type="extraction", status="running", rq_job_id=token
            )
            .returning(ProcessingJob.id)
        )
    _finish_or_continue(engine, config, job_id, token, 0)
    with engine.connect() as conn:
        document = conn.execute(select(Document).where(Document.id == document_id)).one()
        field_jobs = conn.scalar(
            select(func.count())
            .select_from(ProcessingJob)
            .where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "field_extraction",
            )
        )
    assert document.status == "partially_extracted" and field_jobs == 0


def test_duplicate_key_writes_are_serialized_for_twenty_races(runtime):
    engine, _config, _client = runtime
    _, first_segment = make_document(engine, "Invoice No 1001")
    _, second_segment = make_document(engine, "Invoice No 1001")
    with engine.begin() as conn:
        ids = [
            conn.scalar(
                insert(InvoiceExtraction)
                .values(segment_id=segment, record_index=0)
                .returning(InvoiceExtraction.id)
            )
            for segment in (first_segment, second_segment)
        ]
    fields = {
        "invoice_number": "1001",
        "invoice_date": None,
        "supplier_name": "Acme Ltd",
        "customer_name": None,
        "subtotal": None,
        "tax": None,
        "total": "10.00",
        "currency": "USD",
        "line_items": [],
    }
    for _ in range(20):
        with engine.begin() as conn:
            conn.execute(delete(ValidationIssue).where(ValidationIssue.extraction_id.in_(ids)))
            conn.execute(
                update(ValidationIssue)
                .where(ValidationIssue.related_extraction_id.in_(ids))
                .values(related_extraction_id=None)
            )
            conn.execute(
                update(InvoiceExtraction)
                .where(InvoiceExtraction.id.in_(ids))
                .values(
                    status="pending",
                    fields={},
                    invoice_number_norm=None,
                    supplier_name_norm=None,
                    total_amount=None,
                    currency=None,
                    invoice_date=None,
                )
            )
        barrier = Barrier(2)

        def write(row_id, sync=barrier):
            sync.wait()
            with Session(engine) as session, session.begin():
                assert persist_completed_llm_row(
                    session, row_id, fields, [], "fake-model", "test-v1"
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(write, ids))
        with engine.connect() as conn:
            issues = conn.execute(
                select(
                    ValidationIssue.extraction_id,
                    ValidationIssue.related_extraction_id,
                    ValidationIssue.detail,
                ).where(
                    ValidationIssue.code == "duplicate_invoice",
                    ValidationIssue.extraction_id.in_(ids),
                )
            ).all()
        assert {(row.extraction_id, row.related_extraction_id) for row in issues} == {
            (ids[0], ids[1]),
            (ids[1], ids[0]),
        }
        assert all(row.detail == {"group_size": 2} for row in issues)


def test_manual_key_change_recomputes_old_and_new_duplicate_groups(runtime):
    engine, _config, _client = runtime
    ids = []
    for invoice_number in ("1001", "1001", "2002"):
        _, segment = make_document(engine, f"Invoice No {invoice_number}")
        with engine.begin() as conn:
            ids.append(
                conn.scalar(
                    insert(InvoiceExtraction)
                    .values(segment_id=segment, record_index=0)
                    .returning(InvoiceExtraction.id)
                )
            )
    values = ["1001", "1001", "2002"]
    for extraction_id, invoice_number in zip(ids, values, strict=True):
        fields = {
            "invoice_number": invoice_number,
            "invoice_date": {"iso": "2026-05-05", "original": "05/05/2026"},
            "supplier_name": "Acme Ltd",
            "customer_name": "Buyer",
            "subtotal": "10.00",
            "tax": "0.00",
            "total": "10.00",
            "currency": "USD",
            "line_items": [],
        }
        with Session(engine) as session, session.begin():
            assert persist_completed_llm_row(session, extraction_id, fields, [], "fake", "test-v1")
    with Session(engine) as session, session.begin():
        row = session.scalar(
            select(InvoiceExtraction).where(InvoiceExtraction.id == ids[1]).with_for_update()
        )
        apply_manual_patch(session, row, {"invoice_number": "2002"})
    with engine.connect() as conn:
        old_group = conn.execute(
            select(ValidationIssue.extraction_id, ValidationIssue.related_extraction_id).where(
                ValidationIssue.code == "duplicate_invoice",
                ValidationIssue.extraction_id.in_(ids),
            )
        ).all()
    assert {(row.extraction_id, row.related_extraction_id) for row in old_group} == {
        (ids[1], ids[2]),
        (ids[2], ids[1]),
    }
    with Session(engine) as session, session.begin():
        row = session.scalar(
            select(InvoiceExtraction).where(InvoiceExtraction.id == ids[1]).with_for_update()
        )
        apply_manual_patch(session, row, {"invoice_number": None})
    with engine.connect() as conn:
        duplicates = conn.execute(
            select(ValidationIssue.extraction_id, ValidationIssue.related_extraction_id).where(
                ValidationIssue.code == "duplicate_invoice",
                ValidationIssue.extraction_id.in_(ids),
            )
        ).all()
    assert duplicates == []


def test_resegmentation_repairs_orphan_duplicate_when_only_skipped_rows_remain(
    runtime, monkeypatch
):
    from app.workers.extraction import _finish_or_continue

    engine, config, _client = runtime
    text = "Invoice No 1001 Supplier Acme Ltd Total 10.00 Currency USD"
    with engine.begin() as conn:
        document_id = conn.scalar(
            insert(Document)
            .values(
                original_filename="large.pdf",
                file_type="pdf",
                mime_type="application/pdf",
                size_bytes=100,
                sha256=uuid4().hex * 2,
                storage_path=f"ab/{uuid4().hex}.pdf",
                page_count=41,
                status="extracting",
            )
            .returning(Document.id)
        )
        conn.execute(
            insert(DocumentPage),
            [
                {
                    "document_id": document_id,
                    "page_number": number,
                    "text": text if number == 1 else "",
                    "status": "extracted",
                }
                for number in range(1, 42)
            ],
        )
        segment_id = conn.scalar(
            insert(InvoiceSegment)
            .values(
                document_id=document_id,
                segment_index=1,
                page_start=1,
                page_end=41,
                status="confirmed",
                confidence="high",
                reasons=["header_and_number_found"],
            )
            .returning(InvoiceSegment.id)
        )
        token = f"{config.rq_queue}-{uuid4().hex}"
        job_id = conn.scalar(
            insert(ProcessingJob)
            .values(
                document_id=document_id, job_type="extraction", status="running", rq_job_id=token
            )
            .returning(ProcessingJob.id)
        )
        old_id = conn.scalar(
            insert(InvoiceExtraction)
            .values(
                segment_id=segment_id,
                record_index=0,
            )
            .returning(InvoiceExtraction.id)
        )
    _, peer_segment = make_document(engine, text)
    peer_fields = {
        "invoice_number": "1001",
        "invoice_date": None,
        "supplier_name": "Acme Ltd",
        "customer_name": None,
        "subtotal": None,
        "tax": None,
        "total": "10.00",
        "currency": "USD",
        "line_items": [],
    }
    with engine.begin() as conn:
        peer_id = conn.scalar(
            insert(InvoiceExtraction)
            .values(segment_id=peer_segment, record_index=0)
            .returning(InvoiceExtraction.id)
        )
    with Session(engine) as session, session.begin():
        assert persist_completed_llm_row(session, peer_id, peer_fields, [], "fake", "test-v1")
        assert persist_completed_llm_row(session, old_id, peer_fields, [], "fake", "test-v1")
    monkeypatch.setattr("app.workers.extraction.dispatch", lambda *_args: False)
    _finish_or_continue(engine, config, job_id, token, 0)
    with engine.connect() as conn:
        peer = conn.execute(select(InvoiceExtraction).where(InvoiceExtraction.id == peer_id)).one()
        source_rows = conn.execute(
            select(InvoiceExtraction)
            .join(InvoiceSegment)
            .where(InvoiceSegment.document_id == document_id)
        ).all()
        active = conn.scalar(
            select(ProcessingJob.id).where(
                ProcessingJob.document_id == document_id,
                ProcessingJob.job_type == "field_extraction",
                ProcessingJob.status.in_(["queued", "running"]),
            )
        )
        orphan_count = conn.scalar(
            select(func.count())
            .select_from(ValidationIssue)
            .where(
                ValidationIssue.extraction_id == peer_id,
                ValidationIssue.code == "duplicate_invoice",
                ValidationIssue.related_extraction_id.is_(None),
            )
        )
    assert peer.review_status == "valid"
    assert not [row for row in source_rows if row.status == "completed"]
    assert source_rows[0].status == "skipped" and source_rows[0].error_code == "segment_too_large"
    assert active is None
    assert orphan_count == 0


def test_results_api_manual_patch_and_filters(runtime):
    engine, _config, client = runtime
    document_id, segment_id = make_document(engine, "Invoice No 1001")
    with engine.begin() as conn:
        extraction_id = conn.scalar(
            insert(InvoiceExtraction)
            .values(
                segment_id=segment_id,
                record_index=0,
                status="completed",
                model="fake",
                prompt_version="test",
                fields={"invoice_number": "1001", "supplier_name": "Acme Ltd", "total": "10.00"},
                invoice_number_norm="1001",
                supplier_name_norm="acme ltd",
                currency="USD",
                total_amount="10.00",
                review_status="needs_review",
            )
            .returning(InvoiceExtraction.id)
        )
        conn.execute(
            insert(ValidationIssue).values(
                extraction_id=extraction_id,
                code="missing_required_field",
                severity="error",
                field="invoice_date",
                detail={},
            )
        )
    patched = client.patch(
        f"/api/v1/extractions/{extraction_id}",
        json={"invoice_date": "2026-05-05", "currency": "USD"},
    )
    assert patched.status_code == 200
    assert patched.json()["source"] == "manual"
    assert patched.json()["original_fields"]["invoice_number"] == "1001"
    assert [issue["code"] for issue in patched.json()["issues"]] == ["missing_customer_name"]
    listed = client.get("/api/v1/extractions", params={"supplier": "acme", "currency": "USD"})
    assert listed.status_code == 200 and listed.json()["total"] == 1
    document_results = client.get(f"/api/v1/documents/{document_id}/extractions")
    assert document_results.json()["summary"]["completed"] == 1
    segments = client.get(f"/api/v1/documents/{document_id}/segments")
    assert segments.status_code == 200 and segments.json()[0]["id"] == str(segment_id)
