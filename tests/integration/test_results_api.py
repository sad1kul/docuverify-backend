"""Results API filters, pagination, patch semantics and retry error cases."""

from datetime import date
from uuid import uuid4

from sqlalchemy import delete, insert, select

from app.models import Document, InvoiceExtraction, InvoiceSegment, ProcessingJob, ValidationIssue


def make_api_document(engine, text="Invoice No 1001"):
    with engine.begin() as conn:
        document_id = conn.scalar(
            insert(Document)
            .values(
                original_filename="api.pdf",
                file_type="pdf",
                mime_type="application/pdf",
                size_bytes=12,
                sha256=uuid4().hex * 2,
                storage_path=f"ab/{uuid4().hex}.pdf",
                page_count=1,
                status="extracted",
            )
            .returning(Document.id)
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


def add_result(engine, segment_id, *, number, supplier, invoice_date, currency, total, review):
    with engine.begin() as conn:
        return conn.scalar(
            insert(InvoiceExtraction)
            .values(
                segment_id=segment_id,
                record_index=0,
                status="completed",
                model="fake",
                prompt_version="test-v1",
                fields={
                    "invoice_number": number,
                    "invoice_date": {"iso": invoice_date.isoformat()},
                    "supplier_name": supplier,
                    "customer_name": None,
                    "subtotal": None,
                    "tax": None,
                    "total": total,
                    "currency": currency,
                    "line_items": [],
                },
                invoice_number_norm=number,
                supplier_name_norm=supplier.lower(),
                invoice_date=invoice_date,
                currency=currency,
                total_amount=total,
                review_status=review,
            )
            .returning(InvoiceExtraction.id)
        )


def test_results_api_filters_all_pagination_routes_and_patch_null_semantics(runtime):
    engine, _config, client = runtime
    doc_a, segment_a = make_api_document(engine)
    doc_b, segment_b = make_api_document(engine, "Invoice No 3003")
    with engine.begin() as conn:
        segment_a2 = conn.scalar(
            insert(InvoiceSegment)
            .values(
                document_id=doc_a,
                segment_index=2,
                page_start=1,
                page_end=1,
                status="confirmed",
                confidence="high",
                reasons=["header_and_number_found"],
            )
            .returning(InvoiceSegment.id)
        )
    first = add_result(
        engine,
        segment_a,
        number="1001",
        supplier="Acme Ltd",
        invoice_date=date(2026, 5, 5),
        currency="USD",
        total="10.00",
        review="needs_review",
    )
    second = add_result(
        engine,
        segment_a2,
        number="2002",
        supplier="Beta Ltd",
        invoice_date=date(2026, 6, 5),
        currency="EUR",
        total="20.00",
        review="valid",
    )
    third = add_result(
        engine,
        segment_b,
        number="3003",
        supplier="Gamma Ltd",
        invoice_date=date(2026, 7, 5),
        currency="GBP",
        total="30.00",
        review="valid",
    )
    with engine.begin() as conn:
        conn.execute(
            insert(ValidationIssue).values(
                extraction_id=first,
                code="missing_required_field",
                severity="error",
                field="invoice_date",
                detail={},
            )
        )

    filters = [
        ({"supplier": "acme"}, first),
        ({"invoice_number": "200"}, second),
        ({"date_from": "2026-07-05", "date_to": "2026-07-05"}, third),
        ({"currency": "EUR"}, second),
        ({"total_min": "29.99"}, third),
        ({"total_max": "10.01"}, first),
        ({"review_status": "needs_review"}, first),
        ({"review_status": "valid", "document_id": str(doc_b)}, third),
        ({"has_errors": "true"}, first),
        ({"has_errors": "false", "document_id": str(doc_a)}, second),
        ({"document_id": str(doc_b)}, third),
        ({"q": "gamma"}, third),
        ({"q": "200"}, second),
    ]
    for params, expected in filters:
        response = client.get("/api/v1/extractions", params=params)
        assert response.status_code == 200, params
        assert {item["id"] for item in response.json()["items"]} == {str(expected)}, params

    paginated = client.get("/api/v1/extractions", params={"limit": 1, "offset": 1})
    assert paginated.status_code == 200 and paginated.json()["total"] == 3
    assert len(paginated.json()["items"]) == 1
    assert client.get("/api/v1/extractions", params={"limit": 101}).status_code == 422
    document_page = client.get(
        f"/api/v1/documents/{doc_a}/extractions", params={"limit": 1, "offset": 1}
    )
    assert document_page.status_code == 200 and document_page.json()["total"] == 2
    assert document_page.json()["items"][0]["id"] == str(second)
    segments = client.get(f"/api/v1/documents/{doc_a}/segments")
    assert segments.status_code == 200 and len(segments.json()) == 2
    segment_page = client.get(
        f"/api/v1/documents/{doc_a}/segments", params={"limit": 1, "offset": 1}
    )
    assert segment_page.status_code == 200
    assert [item["segment_index"] for item in segment_page.json()] == [2]
    assert (
        client.get(f"/api/v1/documents/{doc_a}/segments", params={"limit": 101}).status_code == 422
    )
    detail = client.get(f"/api/v1/extractions/{first}")
    assert detail.status_code == 200
    assert detail.json()["issues"][0]["code"] == "missing_required_field"
    assert detail.json()["original_fields"] is None

    patch = client.patch(f"/api/v1/extractions/{first}", json={"customer_name": None})
    assert patch.status_code == 200
    assert patch.json()["fields"]["invoice_number"] == "1001"
    assert patch.json()["fields"]["customer_name"] is None
    assert patch.json()["original_fields"]["invoice_number"] == "1001"
    patch = client.patch(f"/api/v1/extractions/{first}", json={"invoice_date": None})
    assert patch.status_code == 200 and patch.json()["fields"]["invoice_date"] is None


def test_retry_api_success_and_every_conflict_case(runtime, monkeypatch):
    engine, _config, client = runtime
    monkeypatch.setattr("app.services.field_jobs.dispatch", lambda *args: True)
    not_extracted, _ = make_api_document(engine)
    with engine.begin() as conn:
        conn.execute(
            Document.__table__.update()
            .where(Document.id == not_extracted)
            .values(status="partially_extracted")
        )
    response = client.post(f"/api/v1/documents/{not_extracted}/extraction/retry")
    assert response.status_code == 409 and response.json()["error"] == "not_extracted"

    no_segments, _ = make_api_document(engine)
    with engine.begin() as conn:
        conn.execute(delete(InvoiceSegment).where(InvoiceSegment.document_id == no_segments))
    response = client.post(f"/api/v1/documents/{no_segments}/extraction/retry")
    assert response.status_code == 409 and response.json()["error"] == "no_segments"

    nothing, nothing_segment = make_api_document(engine)
    add_result(
        engine,
        nothing_segment,
        number="1001",
        supplier="Acme Ltd",
        invoice_date=date(2026, 5, 5),
        currency="USD",
        total="10.00",
        review="valid",
    )
    response = client.post(f"/api/v1/documents/{nothing}/extraction/retry")
    assert response.status_code == 409 and response.json()["error"] == "nothing_to_retry"

    active, _ = make_api_document(engine)
    with engine.begin() as conn:
        conn.execute(
            insert(ProcessingJob).values(
                document_id=active,
                job_type="field_extraction",
                rq_job_id=f"active-{uuid4().hex}",
            )
        )
    response = client.post(f"/api/v1/documents/{active}/extraction/retry")
    assert response.status_code == 409 and response.json()["error"] == "extraction_active"

    successful, segment = make_api_document(engine)
    with engine.begin() as conn:
        conn.execute(
            insert(InvoiceExtraction).values(
                segment_id=segment,
                record_index=0,
                status="failed",
                error_code="llm_timeout",
                fields={},
                review_status="needs_review",
            )
        )
    response = client.post(f"/api/v1/documents/{successful}/extraction/retry")
    assert response.status_code == 202
    with engine.connect() as conn:
        job = conn.execute(
            select(ProcessingJob).where(ProcessingJob.document_id == successful)
        ).one()
        row = conn.execute(
            select(InvoiceExtraction).where(InvoiceExtraction.segment_id == segment)
        ).one()
    assert job.job_type == "field_extraction" and job.status == "queued"
    assert row.status == "pending" and row.error_code is None


def test_manual_patch_rescues_failed_record_and_clears_error_code(runtime):
    engine, _config, client = runtime
    _document_id, segment_id = make_api_document(engine)
    with engine.begin() as conn:
        extraction_id = conn.scalar(
            insert(InvoiceExtraction)
            .values(
                segment_id=segment_id,
                record_index=0,
                status="failed",
                error_code="llm_timeout",
                fields={},
                review_status="needs_review",
            )
            .returning(InvoiceExtraction.id)
        )
    response = client.patch(
        f"/api/v1/extractions/{extraction_id}",
        json={
            "invoice_number": "1001",
            "invoice_date": "2026-05-05",
            "supplier_name": "Acme Ltd",
            "total": "10.00",
            "currency": "USD",
        },
    )
    assert response.status_code == 200
    assert response.json()["source"] == "manual"
    assert response.json()["status"] == "completed"
    assert response.json()["error_code"] is None
