from app.services.suggestions import build_suggestions


def suggest(fields=None, additional=None, *, status="completed", source="llm", outcome=None):
    return build_suggestions(
        status=status,
        source=source,
        fields=fields or {},
        additional_fields=additional or {},
        document_outcome=outcome,
    )


def by_rule(items, rule):
    return next((item for item in items if item["rule_id"] == rule), None)


def test_currency_only_uses_unambiguous_iso_codes_in_same_record():
    assert (
        by_rule(suggest({"currency": None, "supplier_name": "Price $20"}), "currency.iso_code")
        is None
    )
    assert (
        by_rule(suggest({"currency": None, "supplier_name": "R 200"}), "currency.iso_code") is None
    )
    conflict = suggest({"currency": None, "invoice_number": "USD and EUR"})
    assert by_rule(conflict, "currency.iso_code") is None
    clear = suggest(
        {"currency": None, "invoice_number": "Invoice USD"},
        {"payment": {"values": [{"value": "USD"}]}},
    )
    assert by_rule(clear, "currency.iso_code")["proposed_value"] == "USD"
    assert (
        by_rule(suggest({"currency": "USD", "invoice_number": "EUR"}), "currency.iso_code") is None
    )
    lowercase = suggest({"currency": "usd"})
    assert by_rule(lowercase, "currency.iso_code")["proposed_value"] == "USD"


def test_dates_normalize_only_unambiguous_forms_and_warn_when_due_is_earlier():
    for value in ("03/04/2026", "03/04/26"):
        assert (
            by_rule(suggest({"invoice_date": {"original": value, "iso": value}}), "date.normalize")
            is None
        )
    normalized = suggest({"invoice_date": {"original": "13/04/2026", "iso": "13/04/2026"}})
    assert by_rule(normalized, "date.normalize")["proposed_value"] == "2026-04-13"
    spelled = suggest({"invoice_date": {"original": "April 3, 2026", "iso": "April 3, 2026"}})
    assert by_rule(spelled, "date.normalize")["proposed_value"] == "2026-04-03"
    due = suggest(
        {"invoice_date": {"original": "April 3, 2026", "iso": "2026-04-03"}},
        {"due_date": {"values": [{"value": "March 3, 2026"}]}},
    )
    assert by_rule(due, "date.due_before_invoice")["kind"] == "warning"
    assert by_rule(due, "date.due_before_invoice")["proposed_value"] is None


def test_arithmetic_rounds_half_up_and_observes_one_cent_tolerance():
    half_up = suggest(
        {
            "currency": "USD",
            "subtotal": None,
            "line_items": [{"quantity": "1", "unit_price": "1.005", "amount": "1.01"}],
        }
    )
    assert by_rule(half_up, "arithmetic.line_sum")["proposed_value"] == "1.01"
    within = suggest(
        {
            "currency": "USD",
            "subtotal": "2.00",
            "line_items": [
                {"quantity": "1", "unit_price": "1", "amount": "1.01"},
                {"quantity": "1", "unit_price": "1", "amount": "1"},
            ],
        }
    )
    assert by_rule(within, "arithmetic.line_sum") is None
    outside = suggest(
        {
            "currency": "USD",
            "subtotal": "2.00",
            "line_items": [
                {"quantity": "1", "unit_price": "1", "amount": "1.02"},
                {"quantity": "1", "unit_price": "1", "amount": "1"},
            ],
        }
    )
    assert by_rule(outside, "arithmetic.line_sum")["kind"] == "computed_comparison"
    totals = suggest({"currency": "USD", "subtotal": "10.00", "tax": "0.005", "total": None})
    assert by_rule(totals, "arithmetic.total")["proposed_value"] == "10.01"


def test_arithmetic_suggests_only_unambiguous_missing_values_and_skips_unsupported_or_bad_inputs():
    items = suggest({"currency": "USD", "subtotal": "10", "tax": "2", "total": None})
    assert by_rule(items, "arithmetic.total")["proposed_value"] == "12.00"
    assert (
        by_rule(
            suggest({"currency": "USD", "subtotal": "10", "tax": None, "total": "12"}),
            "arithmetic.tax",
        )["proposed_value"]
        == "2.00"
    )
    assert not suggest({"currency": "JPY", "subtotal": "10", "tax": "2", "total": None})
    assert not suggest(
        {
            "currency": "USD",
            "subtotal": "10",
            "tax": "2",
            "total": None,
            "line_items": [{"quantity": "1", "unit_price": None, "amount": None}],
        }
    )
    assert not suggest(
        {
            "currency": "USD",
            "subtotal": "10",
            "tax": "2",
            "total": None,
            "line_items": [{"quantity": "-1", "unit_price": "2", "amount": None}],
        }
    )


def test_eligibility_manual_source_ordering_uniqueness_and_determinism():
    assert not suggest({"currency": None, "invoice_number": "USD"}, status="pending")
    assert not suggest({"currency": None, "invoice_number": "USD"}, status="failed")
    assert not suggest({"currency": None, "invoice_number": "USD"}, outcome="no_invoice_detected")
    manual = suggest(
        {
            "currency": None,
            "invoice_number": "USD",
            "invoice_date": {"original": "April 3, 2026", "iso": "April 3, 2026"},
        },
        source="manual",
    )
    assert manual and all(item["kind"] == "computed_comparison" for item in manual)
    assert all(item["proposed_value"] is not None for item in manual)
    assert manual == suggest(
        {
            "currency": None,
            "invoice_number": "USD",
            "invoice_date": {"original": "April 3, 2026", "iso": "April 3, 2026"},
        },
        source="manual",
    )
    keys = [(item["rule_id"], item["field_key"]) for item in manual]
    assert keys == sorted(keys) and len(keys) == len(set(keys))
