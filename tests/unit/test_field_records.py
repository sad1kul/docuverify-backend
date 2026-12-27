from types import SimpleNamespace

import pytest

from app.services.field_records import aggregate_field_record_statuses


def document(outcome=None):
    return SimpleNamespace(
        status="extracted",
        processing_outcome=outcome,
        active_stage=None,
        error=None,
    )


def test_zero_records_preserves_no_invoice_outcome():
    current = document("no_invoice_detected")
    assert not aggregate_field_record_statuses(current, {}, 0)
    assert current.processing_outcome == "no_invoice_detected"


def test_exhausted_record_with_active_sibling_keeps_field_extraction_active():
    current = document()
    assert not aggregate_field_record_statuses(
        current, {"completed": 1, "failed": 1, "pending": 1}, active_jobs=1
    )
    assert current.active_stage == "extracting"
    assert current.processing_outcome is None


@pytest.mark.parametrize(
    ("statuses", "expected_status", "expected_outcome"),
    [
        ({"completed": 2}, "extracted", "extracted"),
        ({"completed": 1, "failed": 1}, "partially_extracted", "partially_extracted"),
        ({"failed": 1, "skipped": 1}, "failed", "failed"),
    ],
)
def test_terminal_field_record_aggregation(statuses, expected_status, expected_outcome):
    current = document()
    assert aggregate_field_record_statuses(current, statuses, active_jobs=0)
    assert current.status == expected_status
    assert current.processing_outcome == expected_outcome
    assert current.active_stage is None
