"""Persistence, duplicate-key serialization and orphan repair for validation issues."""

from datetime import date
from decimal import Decimal

from sqlalchemy import delete, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import AdditionalFieldLabel, InvoiceExtraction, InvoiceSegment, ValidationIssue
from app.services.additional_fields import validate_stored_additional_fields
from app.services.structured_extraction import (
    ISO_CURRENCIES,
    MAX_DUPLICATE_PEERS,
    Issue,
    normalize_invoice_number,
    normalize_supplier,
)

DUPLICATE_CODES = ("duplicate_invoice", "duplicate_invoice_value_mismatch")


def duplicate_key(supplier: str | None, number: str | None) -> str | None:
    if not supplier or not number:
        return None
    return supplier + chr(31) + number


def _lock_keys(session: Session, keys: set[str | None]) -> None:
    for key in sorted(value for value in keys if value is not None):
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}
        )


def recompute_review_status(session: Session, extraction_id) -> str | None:
    row = session.execute(
        select(
            InvoiceExtraction.status,
            InvoiceExtraction.source,
            InvoiceExtraction.additional_fields,
            InvoiceSegment.status,
        )
        .join(InvoiceSegment, InvoiceExtraction.segment_id == InvoiceSegment.id)
        .where(InvoiceExtraction.id == extraction_id)
    ).one_or_none()
    if row is None:
        return None
    status, source, additional_fields, segment_status = row
    additional_needs_review = any(
        item.get("status") in {"uncertain", "conflicting"}
        for entry in (additional_fields or {}).values()
        for item in entry.get("values", [])
    )
    issues = list(
        session.execute(
            select(ValidationIssue.code, ValidationIssue.severity).where(
                ValidationIssue.extraction_id == extraction_id
            )
        )
    )
    error = any(severity == "error" for _, severity in issues)
    warnings = {code for code, severity in issues if severity == "warning"}
    if source == "manual":
        review = (
            "needs_review"
            if error or segment_status == "needs_review" or additional_needs_review
            else "valid"
        )
    else:
        review = (
            "needs_review"
            if status != "completed"
            or error
            or segment_status == "needs_review"
            or additional_needs_review
            or warnings.intersection(
                {"segment_partially_sent", "value_not_found_in_text", "ambiguous_date"}
            )
            else "valid"
        )
    session.execute(
        update(InvoiceExtraction)
        .where(InvoiceExtraction.id == extraction_id)
        .values(review_status=review)
    )
    return review


def recompute_duplicate_group(session: Session, key: str) -> None:
    supplier, number = key.split(chr(31), 1)
    members = list(
        session.scalars(
            select(InvoiceExtraction)
            .where(
                InvoiceExtraction.status == "completed",
                InvoiceExtraction.supplier_name_norm == supplier,
                InvoiceExtraction.invoice_number_norm == number,
            )
            .order_by(InvoiceExtraction.created_at, InvoiceExtraction.id)
        )
    )
    if not members:
        return
    ids = [row.id for row in members]
    session.execute(
        delete(ValidationIssue).where(
            ValidationIssue.extraction_id.in_(ids),
            ValidationIssue.code.in_(DUPLICATE_CODES),
        )
    )
    values = []
    size = len(members)
    if size >= 2:
        for row in members:
            peers = [peer for peer in members if peer.id != row.id][:MAX_DUPLICATE_PEERS]
            for peer in peers:
                values.append(
                    {
                        "extraction_id": row.id,
                        "related_extraction_id": peer.id,
                        "code": "duplicate_invoice",
                        "severity": "error",
                        "detail": {"group_size": size},
                    }
                )
            differing = [
                peer
                for peer in members
                if peer.id != row.id
                and (
                    peer.total_amount != row.total_amount
                    or peer.currency != row.currency
                    or peer.invoice_date != row.invoice_date
                )
            ][:MAX_DUPLICATE_PEERS]
            for peer in differing:
                values.append(
                    {
                        "extraction_id": row.id,
                        "related_extraction_id": peer.id,
                        "code": "duplicate_invoice_value_mismatch",
                        "severity": "error",
                        "detail": {
                            "total_differs": int(peer.total_amount != row.total_amount),
                            "currency_differs": int(peer.currency != row.currency),
                            "date_differs": int(peer.invoice_date != row.invoice_date),
                        },
                    }
                )
    if values:
        session.execute(insert(ValidationIssue).values(values))
    for member in members:
        recompute_review_status(session, member.id)


def _replace_issues(session: Session, extraction_id, issues: list[Issue]) -> None:
    session.execute(delete(ValidationIssue).where(ValidationIssue.extraction_id == extraction_id))
    if issues:
        session.execute(
            insert(ValidationIssue).values(
                [
                    {
                        "extraction_id": extraction_id,
                        "code": issue.code,
                        "severity": issue.severity,
                        "field": issue.field,
                        "detail": issue.detail or {},
                    }
                    for issue in issues
                ]
            )
        )


def _register_additional_field_labels(session: Session, fields: dict) -> dict:
    for key, entry in fields.items():
        session.execute(
            insert(AdditionalFieldLabel)
            .values(key=key, label=entry["label"])
            .on_conflict_do_nothing(index_elements=["key"])
        )
        entry["label"] = session.scalar(
            select(AdditionalFieldLabel.label).where(AdditionalFieldLabel.key == key)
        )
    return fields


def persist_completed_llm_row(
    session: Session,
    extraction_id,
    fields: dict,
    issues: list[Issue],
    model: str,
    prompt_version: str,
) -> bool:
    row = session.scalar(
        select(InvoiceExtraction).where(InvoiceExtraction.id == extraction_id).with_for_update()
    )
    if row is None or row.source != "llm" or row.status != "pending":
        return False
    old_key = duplicate_key(row.supplier_name_norm, row.invoice_number_norm)
    standard_fields = {key: value for key, value in fields.items() if key != "additional_fields"}
    additional_fields = _register_additional_field_labels(
        session, validate_stored_additional_fields(fields.get("additional_fields", {}))
    )
    supplier = (
        normalize_supplier(standard_fields["supplier_name"])
        if standard_fields.get("supplier_name")
        else None
    )
    number = (
        normalize_invoice_number(standard_fields["invoice_number"])
        if standard_fields.get("invoice_number")
        else None
    )
    new_key = duplicate_key(supplier, number)
    _lock_keys(session, {old_key, new_key})
    result = session.execute(
        update(InvoiceExtraction)
        .where(
            InvoiceExtraction.id == extraction_id,
            InvoiceExtraction.source == "llm",
            InvoiceExtraction.status == "pending",
            InvoiceExtraction.segment_id == InvoiceSegment.id,
        )
        .values(
            status="completed",
            error_code=None,
            fields=standard_fields,
            additional_fields=additional_fields,
            invoice_number_norm=number,
            supplier_name_norm=supplier,
            invoice_date=(
                standard_fields["invoice_date"]["iso"]
                if standard_fields.get("invoice_date") is not None
                else None
            ),
            currency=standard_fields.get("currency"),
            total_amount=Decimal(standard_fields["total"])
            if standard_fields.get("total") is not None
            else None,
            model=model,
            prompt_version=prompt_version,
        )
        .returning(InvoiceExtraction.id)
    )
    if result.scalar_one_or_none() is None:
        return False
    _replace_issues(session, extraction_id, issues)
    for key in {old_key, new_key}:
        if key is not None:
            recompute_duplicate_group(session, key)
    recompute_review_status(session, extraction_id)
    return True


def apply_manual_patch(
    session: Session,
    extraction: InvoiceExtraction,
    patch: dict,
    additional_fields: dict | None = None,
) -> None:
    old_fields = dict(extraction.fields or {})
    fields = old_fields | patch
    old_key = duplicate_key(extraction.supplier_name_norm, extraction.invoice_number_norm)
    invoice = fields.get("invoice_number")
    supplier = fields.get("supplier_name")
    invoice_norm = normalize_invoice_number(invoice) if invoice else None
    supplier_norm = normalize_supplier(supplier) if supplier else None
    new_key = duplicate_key(supplier_norm, invoice_norm)
    _lock_keys(session, {old_key, new_key})
    date_value = fields.get("invoice_date")
    if isinstance(date_value, dict):
        date_value = date_value.get("iso")
    parsed_date = date.fromisoformat(date_value) if date_value else None
    total = Decimal(fields["total"]) if fields.get("total") is not None else None
    if extraction.original_fields is None:
        extraction.original_fields = {
            **old_fields,
            "additional_fields": dict(extraction.additional_fields or {}),
        }
    extraction.fields = fields
    if additional_fields is not None:
        extraction.additional_fields = _register_additional_field_labels(
            session, validate_stored_additional_fields(additional_fields)
        )
    extraction.source = "manual"
    extraction.status = "completed"
    extraction.error_code = None
    extraction.invoice_number_norm = invoice_norm
    extraction.supplier_name_norm = supplier_norm
    extraction.invoice_date = parsed_date
    extraction.currency = fields.get("currency")
    extraction.total_amount = total
    if new_key is None and old_key is not None:
        session.execute(
            delete(ValidationIssue).where(
                ValidationIssue.extraction_id == extraction.id,
                ValidationIssue.code.in_(DUPLICATE_CODES),
            )
        )
    issues = []
    for required in ("invoice_number", "invoice_date", "supplier_name", "total", "currency"):
        if fields.get(required) is None:
            issues.append(Issue("missing_required_field", "error", required, {}))
    currency = fields.get("currency")
    if currency and currency.upper() not in ISO_CURRENCIES:
        issues.append(Issue("invalid_currency", "error", "currency", {}))
    if fields.get("customer_name") is None:
        issues.append(Issue("missing_customer_name", "warning", "customer_name", {}))
    for name in ("subtotal", "tax", "total"):
        amount = fields.get(name)
        if amount is not None and Decimal(amount) < 0:
            issues.append(Issue("negative_amount", "warning", name, {}))
    line_items = fields.get("line_items") or []
    amounts = []
    for index, line in enumerate(line_items):
        quantity = line.get("quantity")
        unit_price = line.get("unit_price")
        amount = line.get("amount")
        if amount is not None:
            amounts.append(Decimal(amount))
            if Decimal(amount) < 0:
                issues.append(
                    Issue("negative_amount", "warning", f"line_items[{index}].amount", {})
                )
        if quantity is not None and unit_price is not None and amount is not None:
            expected = Decimal(quantity) * Decimal(unit_price)
            actual = Decimal(amount)
            difference = abs(expected - actual)
            if difference > Decimal("0.01"):
                issues.append(
                    Issue(
                        "line_amount_mismatch",
                        "warning",
                        f"line_items[{index}].amount",
                        {
                            "expected": format(expected, "f"),
                            "actual": format(actual, "f"),
                            "difference": format(difference, "f"),
                        },
                    )
                )
    if fields.get("subtotal") is not None and amounts:
        line_sum = sum(amounts, Decimal(0))
        difference = abs(line_sum - Decimal(fields["subtotal"]))
        tolerance = Decimal("0.01") * max(1, len(amounts))
        if difference > tolerance:
            issues.append(
                Issue(
                    "line_items_sum_mismatch",
                    "error",
                    None,
                    {
                        "lines_sum": format(line_sum, "f"),
                        "subtotal": str(fields["subtotal"]),
                        "difference": format(difference, "f"),
                        "tolerance": format(tolerance, "f"),
                        "line_count": len(amounts),
                    },
                )
            )
    if all(fields.get(name) is not None for name in ("subtotal", "tax", "total")):
        computed = Decimal(fields["subtotal"]) + Decimal(fields["tax"])
        difference = abs(computed - Decimal(fields["total"]))
        if difference > Decimal("0.01"):
            issues.append(
                Issue(
                    "totals_mismatch",
                    "error",
                    None,
                    {
                        "computed_total": format(computed, "f"),
                        "stated_total": str(fields["total"]),
                        "difference": format(difference, "f"),
                    },
                )
            )
    segment = session.get(InvoiceSegment, extraction.segment_id)
    if segment and segment.status == "needs_review":
        issues.append(Issue("segment_needs_review", "warning", None, {}))
    _replace_issues(session, extraction.id, issues)
    for key in {old_key, new_key}:
        if key is not None:
            recompute_duplicate_group(session, key)
    recompute_review_status(session, extraction.id)


def fail_llm_row(session: Session, extraction_id, error_code: str) -> bool:
    result = session.execute(
        update(InvoiceExtraction)
        .where(
            InvoiceExtraction.id == extraction_id,
            InvoiceExtraction.source == "llm",
            InvoiceExtraction.status == "pending",
            InvoiceExtraction.segment_id == InvoiceSegment.id,
        )
        .values(status="failed", error_code=error_code, review_status="needs_review")
        .returning(InvoiceExtraction.id)
    )
    return result.scalar_one_or_none() is not None


def repair_orphaned_duplicates(engine, limit: int = 100) -> int:
    from sqlalchemy.orm import Session as DbSession

    repaired = 0
    with DbSession(engine) as session:
        candidates = list(
            session.scalars(
                select(ValidationIssue.extraction_id)
                .where(
                    ValidationIssue.related_extraction_id.is_(None),
                    ValidationIssue.code.in_(DUPLICATE_CODES),
                )
                .distinct()
                .limit(limit)
            )
        )
    for extraction_id in candidates:
        for _ in range(3):
            with DbSession(engine) as session, session.begin():
                row = session.scalar(
                    select(InvoiceExtraction).where(InvoiceExtraction.id == extraction_id)
                )
                if row is None:
                    break
                key = duplicate_key(row.supplier_name_norm, row.invoice_number_norm)
                if key:
                    _lock_keys(session, {key})
                refreshed = session.scalar(
                    select(InvoiceExtraction).where(InvoiceExtraction.id == extraction_id)
                )
                if refreshed is None:
                    break
                current = duplicate_key(refreshed.supplier_name_norm, refreshed.invoice_number_norm)
                if current != key:
                    continue
                if current is None:
                    session.execute(
                        delete(ValidationIssue).where(
                            ValidationIssue.extraction_id == extraction_id,
                            ValidationIssue.code.in_(DUPLICATE_CODES),
                        )
                    )
                    recompute_review_status(session, extraction_id)
                else:
                    recompute_duplicate_group(session, current)
                repaired += 1
                break
    return repaired
