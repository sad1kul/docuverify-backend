"""Normalization and request validation for variable invoice fields."""

import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Mapping

MAX_KEYS = 50
MAX_VALUES_PER_KEY = 10
MAX_PAYLOAD_BYTES = 32 * 1024
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")

_ALIASES = {
    "purchase order": ("purchase_order_number", "Purchase order number"),
    "purchase order no": ("purchase_order_number", "Purchase order number"),
    "purchase order number": ("purchase_order_number", "Purchase order number"),
    "po": ("purchase_order_number", "Purchase order number"),
    "po no": ("purchase_order_number", "Purchase order number"),
    "po number": ("purchase_order_number", "Purchase order number"),
    "due date": ("due_date", "Due date"),
    "payment reference": ("payment_reference", "Payment reference"),
    "payment reference number": ("payment_reference", "Payment reference"),
    "account number": ("account_number", "Account number"),
    "account no": ("account_number", "Account number"),
    "tax registration number": ("tax_registration_number", "Tax registration number"),
    "tax registration no": ("tax_registration_number", "Tax registration number"),
    "vat number": ("tax_registration_number", "Tax registration number"),
    "vat registration number": ("tax_registration_number", "Tax registration number"),
    "tax id": ("tax_registration_number", "Tax registration number"),
    "company registration number": ("company_registration_number", "Company registration number"),
    "delivery date": ("delivery_date", "Delivery date"),
    "delivery reference": ("delivery_reference", "Delivery reference"),
    "delivery address": ("delivery_address", "Delivery address"),
    "iban": ("iban", "IBAN"),
    "swift": ("swift_code", "SWIFT code"),
    "swift code": ("swift_code", "SWIFT code"),
    "bic": ("swift_code", "SWIFT code"),
}


class AdditionalFieldError(ValueError):
    """A variable invoice field failed the storage or PATCH contract."""


def _clean_label(label: str) -> str:
    if not isinstance(label, str):
        raise AdditionalFieldError("additional_fields.label must be text")
    cleaned = " ".join(unicodedata.normalize("NFKC", label).split())
    if not cleaned or len(cleaned) > 100:
        raise AdditionalFieldError("additional_fields.label must contain 1 to 100 characters")
    return cleaned


def key_and_label(label: str) -> tuple[str, str]:
    cleaned = _clean_label(label)
    alias = _ALIASES.get(cleaned.casefold())
    if alias:
        return alias
    decomposed = unicodedata.normalize("NFKD", cleaned).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "_", decomposed.casefold()).strip("_")
    if not slug:
        slug = "field_" + hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
    if not slug[0].isalpha():
        slug = "field_" + slug
    slug = slug[:64].rstrip("_")
    return slug, cleaned[:100]


def is_scalar_value(value: object) -> bool:
    return (
        value is None
        or isinstance(value, str)
        or (isinstance(value, int) and not isinstance(value, bool))
        or (isinstance(value, float) and math.isfinite(value))
    )


def validate_stored_additional_fields(value: object) -> dict:
    if not isinstance(value, Mapping):
        raise AdditionalFieldError(
            "additional_fields must be an object keyed by normalized field key"
        )
    if len(value) > MAX_KEYS:
        raise AdditionalFieldError(f"additional_fields supports at most {MAX_KEYS} keys")
    normalized: dict = {}
    for key, entry in value.items():
        if not isinstance(key, str) or len(key) > 64 or not KEY_PATTERN.fullmatch(key):
            raise AdditionalFieldError(
                f"additional_fields key {key!r} must be a normalized field key matching "
                "[a-z][a-z0-9_]{0,63}"
            )
        if not isinstance(entry, Mapping) or set(entry) != {"label", "original_labels", "values"}:
            raise AdditionalFieldError(
                f"additional_fields.{key} must contain label, original_labels, and values"
            )
        label = _clean_label(entry["label"])
        originals = entry["original_labels"]
        if not isinstance(originals, list) or len(originals) > 50:
            raise AdditionalFieldError(
                f"additional_fields.{key}.original_labels must be a list of at most 50 labels"
            )
        cleaned_originals = [_clean_label(original) for original in originals]
        values = entry["values"]
        if not isinstance(values, list) or len(values) > MAX_VALUES_PER_KEY:
            raise AdditionalFieldError(
                f"additional_fields.{key}.values must contain at most {MAX_VALUES_PER_KEY} values"
            )
        cleaned_values = []
        for index, item in enumerate(values):
            field_path = f"additional_fields.{key}.values[{index}]"
            if not isinstance(item, Mapping) or set(item) != {
                "value",
                "page",
                "evidence",
                "confidence",
                "status",
            }:
                raise AdditionalFieldError(f"{field_path} has an invalid shape")
            field_value = item["value"]
            if not is_scalar_value(field_value):
                raise AdditionalFieldError(
                    f"{field_path}.value must be text, a finite number, or null"
                )
            if isinstance(field_value, str) and len(field_value) > 500:
                raise AdditionalFieldError(f"{field_path}.value exceeds 500 characters")
            page = item["page"]
            if page is not None and (type(page) is not int or page < 1):
                raise AdditionalFieldError(
                    f"{field_path}.page must be an integer of at least 1 or null"
                )
            evidence = item["evidence"]
            if evidence is not None and (not isinstance(evidence, str) or len(evidence) > 500):
                raise AdditionalFieldError(
                    f"{field_path}.evidence must be at most 500 characters or null"
                )
            confidence = item["confidence"]
            if confidence is not None and (
                isinstance(confidence, bool)
                or not isinstance(confidence, (int, float))
                or not math.isfinite(confidence)
                or not 0 <= confidence <= 1
            ):
                raise AdditionalFieldError(
                    f"{field_path}.confidence must be between 0 and 1 or null"
                )
            status = item["status"]
            if not isinstance(status, str) or status not in {"found", "uncertain", "conflicting"}:
                raise AdditionalFieldError(
                    f"{field_path}.status must be found, uncertain, or conflicting"
                )
            if status == "found" and field_value is None:
                raise AdditionalFieldError(
                    f"{field_path}.value cannot be null when status is found"
                )
            if field_value is None and status == "found":
                raise AdditionalFieldError(
                    f"{field_path}.value must be non-null when status is found"
                )
            cleaned_values.append(
                {
                    "value": field_value,
                    "page": page,
                    "evidence": evidence,
                    "confidence": confidence,
                    "status": status,
                }
            )
        normalized[key] = {
            "label": label,
            "original_labels": cleaned_originals,
            "values": cleaned_values,
        }
    if (
        len(json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        > MAX_PAYLOAD_BYTES
    ):
        raise AdditionalFieldError("additional_fields exceeds the 32 KB payload limit")
    return normalized


def apply_additional_fields_patch(current: object, changes: object) -> dict:
    existing = validate_stored_additional_fields(current or {})
    if not isinstance(changes, list) or not changes:
        raise AdditionalFieldError("additional_fields must be a non-empty list of key changes")
    if len(changes) > MAX_KEYS:
        raise AdditionalFieldError(f"additional_fields accepts at most {MAX_KEYS} key changes")
    seen: set[str] = set()
    result = dict(existing)
    for index, change in enumerate(changes):
        path = f"additional_fields[{index}]"
        if (
            not isinstance(change, Mapping)
            or set(change) - {"key", "label", "value"}
            or not {"key", "value"} <= set(change)
        ):
            raise AdditionalFieldError(f"{path} must contain key and value, with optional label")
        key = change["key"]
        if not isinstance(key, str) or len(key) > 64 or not KEY_PATTERN.fullmatch(key):
            raise AdditionalFieldError(
                f"{path}.key must be a normalized key matching [a-z][a-z0-9_]{{0,63}}"
            )
        normalized_key = key_and_label(key)[0]
        if normalized_key != key:
            raise AdditionalFieldError(f"{path}.key must already be normalized")
        if normalized_key in seen:
            raise AdditionalFieldError(f"{path}.key duplicates another normalized key")
        seen.add(normalized_key)
        field_value = change["value"]
        if field_value is None:
            result.pop(normalized_key, None)
            continue
        if not is_scalar_value(field_value):
            raise AdditionalFieldError(f"{path}.value must be text, a finite number, or null")
        if isinstance(field_value, str) and len(field_value) > 500:
            raise AdditionalFieldError(f"{path}.value exceeds 500 characters")
        prior = result.get(normalized_key)
        if prior is None:
            if "label" not in change:
                raise AdditionalFieldError(f"{path}.label is required when creating a new key")
            label = _clean_label(change["label"])
            prior = {"label": label, "original_labels": [label], "values": []}
        elif "label" in change:
            raise AdditionalFieldError(
                f"{path}.label cannot replace the canonical label of an existing key"
            )
        prior["values"] = [
            {
                "value": field_value,
                "page": None,
                "evidence": None,
                "confidence": None,
                "status": "found",
            }
        ]
        result[normalized_key] = prior
    return validate_stored_additional_fields(result)
