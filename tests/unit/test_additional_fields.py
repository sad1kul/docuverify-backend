import json

import pytest

from app.services.additional_fields import (
    AdditionalFieldError,
    apply_additional_fields_patch,
    key_and_label,
    validate_stored_additional_fields,
)


def test_aliases_keep_stable_keys_and_canonical_labels():
    assert key_and_label("PO Number") == ("purchase_order_number", "Purchase order number")
    assert key_and_label("VAT Number") == ("tax_registration_number", "Tax registration number")
    assert key_and_label("Due Date") == ("due_date", "Due date")


def test_unknown_labels_use_deterministic_slugs_and_empty_slug_fallback():
    assert key_and_label("Dispatch Method") == ("dispatch_method", "Dispatch Method")
    first = key_and_label("發票號碼")
    assert first == key_and_label("發票號碼")
    assert first[0].startswith("field_") and len(first[0]) <= 64


def test_stored_shape_rejects_invalid_keys_values_and_oversized_payloads():
    valid_entry = {
        "label": "Purchase order number",
        "original_labels": ["PO Number"],
        "values": [
            {
                "value": "PO-45",
                "page": 1,
                "evidence": "PO Number: PO-45",
                "confidence": 0.9,
                "status": "found",
            }
        ],
    }
    with pytest.raises(AdditionalFieldError, match="normalized field key"):
        validate_stored_additional_fields({"Purchase Order": valid_entry})
    with pytest.raises(AdditionalFieldError, match="finite number"):
        validate_stored_additional_fields(
            {
                "purchase_order_number": {
                    **valid_entry,
                    "values": [{**valid_entry["values"][0], "value": True}],
                }
            }
        )
    with pytest.raises(AdditionalFieldError, match="cannot be null"):
        validate_stored_additional_fields(
            {
                "purchase_order_number": {
                    **valid_entry,
                    "values": [{**valid_entry["values"][0], "value": None}],
                }
            }
        )
    with pytest.raises(AdditionalFieldError, match="32 KB"):
        validate_stored_additional_fields(
            {
                f"memo_{index}": {
                    "label": "Memo",
                    "original_labels": ["Memo"],
                    "values": [
                        {
                            "value": "x" * 500,
                            "page": 1,
                            "evidence": "x" * 500,
                            "confidence": None,
                            "status": "found",
                        }
                    ]
                    * 10,
                }
                for index in range(4)
            }
        )


def test_patch_replaces_values_clears_one_key_and_rejects_duplicate_key():
    existing = {
        "purchase_order_number": {
            "label": "Purchase order number",
            "original_labels": ["PO Number"],
            "values": [
                {
                    "value": "PO-1",
                    "page": 1,
                    "evidence": "PO Number: PO-1",
                    "confidence": 0.8,
                    "status": "found",
                }
            ],
        },
        "due_date": {
            "label": "Due date",
            "original_labels": ["Due date"],
            "values": [
                {
                    "value": "2026-07-01",
                    "page": 1,
                    "evidence": "Due date: 2026-07-01",
                    "confidence": 0.8,
                    "status": "found",
                }
            ],
        },
    }
    updated = apply_additional_fields_patch(
        existing, [{"key": "purchase_order_number", "value": "PO-2"}]
    )
    assert updated["purchase_order_number"]["values"] == [
        {"value": "PO-2", "page": None, "evidence": None, "confidence": None, "status": "found"}
    ]
    assert "due_date" in updated
    cleared = apply_additional_fields_patch(
        existing, [{"key": "purchase_order_number", "value": None}]
    )
    assert "purchase_order_number" not in cleared and "due_date" in cleared
    with pytest.raises(AdditionalFieldError, match="duplicates another normalized key"):
        apply_additional_fields_patch(
            existing,
            [
                {"key": "purchase_order_number", "value": "PO-2"},
                {"key": "purchase_order_number", "value": "PO-3"},
            ],
        )


def test_patch_rejects_object_values_and_invalid_keys():
    with pytest.raises(AdditionalFieldError, match="finite number"):
        apply_additional_fields_patch({}, [{"key": "other", "label": "Other", "value": {"bad": 1}}])
    with pytest.raises(AdditionalFieldError, match="normalized key"):
        apply_additional_fields_patch({}, [{"key": "Other", "label": "Other", "value": "x"}])


def test_stored_payload_is_json_serializable():
    result = validate_stored_additional_fields({})
    assert json.dumps(result) == "{}"
