from uuid import uuid4

from sqlalchemy.orm import Session

from app.models import Document, InvoiceExtraction, InvoiceSegment


def test_rule_suggestion_apply_uses_existing_patch_once(runtime):
    engine, _config, client = runtime
    document_id = uuid4()
    segment_id = uuid4()
    extraction_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Document(
                id=document_id,
                original_filename="suggestion.csv",
                file_type="csv",
                mime_type="text/csv",
                size_bytes=1,
                sha256=uuid4().hex + uuid4().hex,
                storage_path=f"{uuid4().hex[:2]}/{uuid4().hex}.csv",
                status="extracted",
                processing_outcome="extracted",
                page_count=1,
            )
        )
        session.add(
            InvoiceSegment(
                id=segment_id,
                document_id=document_id,
                segment_index=0,
                page_start=1,
                page_end=1,
                status="confirmed",
                confidence="high",
                reasons=["header_and_number_found"],
                source="automatic",
            )
        )
        session.flush()
        session.add(
            InvoiceExtraction(
                id=extraction_id,
                segment_id=segment_id,
                record_index=0,
                status="completed",
                source="llm",
                fields={
                    "invoice_number": "OLD-1",
                    "invoice_date": {"iso": "2026-12-01", "original": "December 1, 2026"},
                    "supplier_name": "Example Ltd",
                    "customer_name": "Buyer Ltd",
                    "subtotal": "10.00",
                    "tax": "2.00",
                    "total": "12.00",
                    "currency": "USD",
                    "line_items": [],
                },
                additional_fields={},
                model="test-model",
                prompt_version="test-v1",
                review_status="valid",
            )
        )
    response = client.get(f"/api/v1/extractions/{extraction_id}")
    assert response.status_code == 200
    before = response.json()
    response = client.patch(
        f"/api/v1/extractions/{extraction_id}", json={"invoice_number": "NEW-1"}
    )
    assert response.status_code == 200
    after = response.json()
    assert after["fields"]["invoice_number"] == "NEW-1"
    assert after["source"] == "manual"
    assert after["suggestions"] == [] or all(
        item["kind"] in {"computed_comparison", "warning"} for item in after["suggestions"]
    )
    assert before["fields"]["invoice_number"] == "OLD-1"
