import copy

import pytest

from app.services.segmentation import (
    BOUNDARY_REASONS,
    CONFIDENCE,
    HEADER_MAX_LINE_CHARS,
    HEADER_SEARCH_CHARS,
    HEADER_SEARCH_LINES,
    INFORMATIONAL_REASONS,
    segment_pages,
    window_text,
)
from app.services.segmentation import TEXT_WINDOW_CHARS as W


def pages(*texts):
    return [{"page_number": i, "text": text} for i, text in enumerate(texts, 1)]


def inv(number="A", header="Invoice"):
    return f"{header}\nInvoice Number: {number}"


def test_single_invoice_several_invoices_and_multipage():
    assert segment_pages(pages(inv()), "pdf")[0]["status"] == "confirmed"
    result = segment_pages(pages(inv(), "details", inv("B")), "pdf")
    assert [(s["page_start"], s["page_end"]) for s in result] == [(1, 2), (3, 3)]
    assert segment_pages(pages(inv(), "Page 2 of 2"), "pdf")[0]["page_end"] == 2


def test_repeated_header_missing_header_and_header_without_number():
    repeated = segment_pages(pages(inv(), inv()), "pdf")[0]
    assert "repeated_header_same_number" in repeated["reasons"]
    assert segment_pages(pages("unstructured text"), "pdf")[0]["reasons"] == [
        "no_invoice_header_found"
    ]
    no_num = segment_pages(pages("Invoice"), "pdf")[0]
    assert (no_num["status"], no_num["confidence"]) == ("needs_review", "medium")
    assert no_num["reasons"] == ["header_without_number"]


def test_number_change_without_header_and_blank_page():
    changed = segment_pages(pages(inv(), "Invoice Number: B"), "pdf")
    assert len(changed) == 2
    assert (changed[1]["status"], changed[1]["confidence"], changed[1]["reasons"]) == (
        "needs_review",
        "medium",
        ["number_changed_without_header"],
    )
    blank = segment_pages(pages(inv(), ""), "pdf")[0]
    assert blank["reasons"] == ["header_and_number_found", "blank_page_attached"]
    assert (blank["status"], blank["confidence"]) == ("confirmed", "high")


def test_spreadsheets_and_determinism():
    result = segment_pages(pages(inv(), inv("B")), "xlsx")
    assert (result[0]["status"], result[0]["confidence"]) == ("needs_review", "low")
    source = pages(inv(), inv("B"))
    assert segment_pages(source, "pdf") == segment_pages(copy.deepcopy(source), "pdf")


@pytest.mark.parametrize(
    "bad",
    [
        [{"page_number": 1, "text": "x"}, {"page_number": 3, "text": "x"}],
        [{"page_number": 1, "text": "x"}, {"page_number": 1, "text": "x"}],
        [{"page_number": 2, "text": "x"}, {"page_number": 1, "text": "x"}],
        [{"page_number": 1, "text": None}, {"page_number": 2, "text": "x"}],
        [{"page_number": True, "text": "x"}],
        [{"page_number": 1.0, "text": "x"}],
        [{"page_number": 1}],
        [{"page_number": 1, "text": 42}],
    ],
)
def test_pages_input_contract(bad):
    if bad[0].get("text") is None and len(bad) == 2:
        assert segment_pages(bad, "pdf")[0]["page_end"] == 2
    else:
        with pytest.raises(ValueError):
            segment_pages(bad, "pdf")


@pytest.mark.parametrize(
    "length,expected",
    [
        (W, "h" * W),
        (W + 1, "h" * W + "t"),
        (2 * W, "h" * W + "t" * W),
        (2 * W + 1, "h" * W + "\n" + "t" * W),
    ],
)
def test_window_text_boundaries(length, expected):
    assert window_text(length, "h" * W, "t" * W) == expected


def test_evidence_outside_window_is_ignored():
    middle_evidence = "Invoice\nInvoice No: MID-A\nInvoice No: MID-B"
    raw_middle = "x" * W + middle_evidence + "y" * W
    viewed_middle = window_text(len(raw_middle), raw_middle[:W], raw_middle[-W:])
    assert (
        "multiple_numbers_on_page" not in segment_pages(pages(viewed_middle), "pdf")[0]["reasons"]
    )
    assert "multiple_numbers_on_page" in segment_pages(pages(raw_middle), "pdf")[0]["reasons"]

    head_evidence = middle_evidence + "x" * (W - len(middle_evidence))
    raw_head = head_evidence + "y" * W
    viewed_head = window_text(len(raw_head), raw_head[:W], raw_head[-W:])
    assert "multiple_numbers_on_page" in segment_pages(pages(viewed_head), "pdf")[0]["reasons"]
    assert "multiple_numbers_on_page" in segment_pages(pages(raw_head), "pdf")[0]["reasons"]


@pytest.mark.parametrize(
    "label",
    [
        "Invoice No",
        "Invoice No.",
        "Invoice Number",
        "Invoice #",
        "Inv No",
        "Inv. #",
        "Tax Invoice No",
    ],
)
def test_supported_invoice_number_labels(label):
    result = segment_pages(pages(f"Invoice\n{label}: inv/2026-001."), "pdf")[0]
    assert result["status"] == "confirmed"
    assert result["invoice_number_hint"] == "INV/2026-001"


@pytest.mark.parametrize(
    "label",
    ["Invoice #1001", "Invoice # 1001", "Inv #1001", "Inv. #1001", "Invoice #: 1001"],
)
def test_hash_number_label_forms_without_boundary(label):
    result = segment_pages(pages(f"Invoice\n{label}"), "pdf")[0]
    assert (result["status"], result["confidence"], result["invoice_number_hint"]) == (
        "confirmed",
        "high",
        "1001",
    )


def test_number_near_misses_newline_and_normalisation():
    for label in ("Invoice Notes: X", "Invoice Nominal: X"):
        result = segment_pages(pages(f"Invoice\n{label}"), "pdf")[0]
        assert result["reasons"] == ["header_without_number"]
    assert segment_pages(pages("Invoice\nInvoice\nNo: X"), "pdf")[0]["reasons"] == [
        "header_without_number"
    ]
    equal = segment_pages(
        pages("Invoice\nInvoice No: A", "Invoice\nInvoice No: a", "Invoice\nInvoice No: A."),
        "pdf",
    )
    assert len(equal) == 1 and equal[0]["invoice_number_hint"] == "A"
    assert (
        segment_pages(pages("Invoice\nInvoice No: A.B-7"), "pdf")[0]["invoice_number_hint"]
        == "A.B-7"
    )
    assert (
        segment_pages(pages("Invoice\nInvoice No: A_B-7/9.X"), "pdf")[0]["invoice_number_hint"]
        == "A_B-7/9.X"
    )


def test_number_label_is_not_a_header_and_rule_two_handles_missing_number():
    result = segment_pages(pages("Invoice No: B"), "pdf")[0]
    assert (result["status"], result["confidence"], result["reasons"]) == (
        "needs_review",
        "low",
        ["no_invoice_header_found"],
    )
    split = segment_pages(pages("Invoice", "Invoice\nInvoice No: B"), "pdf")
    assert len(split) == 2
    assert (split[1]["status"], split[1]["confidence"], split[1]["reasons"]) == (
        "confirmed",
        "high",
        ["header_and_new_number"],
    )


def test_spreadsheet_types_all_return_review_segment():
    for file_type in ("csv", "xls", "xlsx"):
        segment = segment_pages(pages(inv(), inv("B")), file_type)[0]
        assert (segment["status"], segment["confidence"], segment["reasons"]) == (
            "needs_review",
            "low",
            ["no_boundary_detection_for_spreadsheet"],
        )


def test_header_search_limits():
    assert segment_pages(pages("\n".join(["ordinary"] * 20 + ["Invoice"] + [inv()])), "pdf")[0][
        "reasons"
    ] == ["no_invoice_header_found"]
    assert segment_pages(pages("x" * HEADER_SEARCH_CHARS + "\n" + inv()), "pdf")[0]["reasons"] == [
        "no_invoice_header_found"
    ]
    assert segment_pages(pages("Invoice " + "x" * HEADER_MAX_LINE_CHARS), "pdf")[0]["reasons"] == [
        "no_invoice_header_found"
    ]
    assert segment_pages(pages("Invoice\nInvoice Number: A"), "pdf")[0]["status"] == "confirmed"
    assert (HEADER_SEARCH_LINES, HEADER_SEARCH_CHARS, HEADER_MAX_LINE_CHARS) == (20, 1500, 60)


@pytest.mark.parametrize("title", ["Invoice #", "Invoice No.", "Invoice Number", "Invoice No: B"])
def test_number_label_lines_are_not_headers(title):
    assert segment_pages(pages(title), "pdf")[0]["reasons"] == ["no_invoice_header_found"]


@pytest.mark.parametrize("title", ["INVOICE", "Tax Invoice", "Proforma Invoice:", "-- Invoice --"])
def test_title_like_header_lines_are_headers(title):
    assert segment_pages(pages(title), "pdf")[0]["reasons"] == ["header_without_number"]


def test_page_one_rules_p1_to_p5():
    p1 = segment_pages(pages("Invoice\nInvoice Number: A\nInvoice Number: B"), "pdf")[0]
    assert (p1["status"], p1["confidence"], p1["reasons"], p1["invoice_number_hint"]) == (
        "needs_review",
        "medium",
        ["multiple_numbers_on_page"],
        None,
    )
    p1_later = segment_pages(
        pages("Invoice\nInvoice No: A\nInvoice No: B", "Invoice\nInvoice No: C"), "pdf"
    )
    assert p1_later[1]["reasons"] == ["header_and_new_number"]
    no_header_multi = segment_pages(pages("Invoice No: A\nInvoice No: B"), "pdf")[0]
    assert (
        no_header_multi["status"],
        no_header_multi["confidence"],
        no_header_multi["reasons"],
        no_header_multi["invoice_number_hint"],
    ) == (
        "needs_review",
        "low",
        ["multiple_numbers_on_page"],
        None,
    )
    p2 = segment_pages(pages(inv()), "pdf")[0]
    assert (p2["status"], p2["confidence"], p2["reasons"]) == (
        "confirmed",
        "high",
        ["header_and_number_found"],
    )
    assert p2["invoice_number_hint"] == "A"
    p3 = segment_pages(pages("Invoice"), "pdf")[0]
    assert (p3["status"], p3["confidence"], p3["reasons"], p3["invoice_number_hint"]) == (
        "needs_review",
        "medium",
        ["header_without_number"],
        None,
    )
    p4 = segment_pages(pages("cover", "more cover", inv("A"), inv("B")), "pdf")
    assert len(p4) == 2
    assert (p4[0]["page_start"], p4[0]["page_end"], p4[0]["status"]) == (1, 3, "needs_review")
    assert p4[0]["confidence"] == "low"
    assert (
        p4[0]["reasons"] == ["content_before_first_header"] and p4[0]["invoice_number_hint"] == "A"
    )
    assert p4[1]["page_start"] == 4 and p4[1]["reasons"] == ["header_and_new_number"]
    p5 = segment_pages(pages("cover", "no title"), "pdf")[0]
    assert (p5["status"], p5["confidence"], p5["reasons"], p5["invoice_number_hint"]) == (
        "needs_review",
        "low",
        ["no_invoice_header_found"],
        None,
    )


def test_preamble_ambiguities_keep_low_confidence_and_no_hint():
    page1_ambiguous = segment_pages(
        pages("Invoice No: A\nInvoice No: B", "cover", inv("C"), inv("D")), "pdf"
    )
    assert (
        page1_ambiguous[0]["reasons"],
        page1_ambiguous[0]["confidence"],
        page1_ambiguous[0]["invoice_number_hint"],
    ) == (["multiple_numbers_on_page", "content_before_first_header"], "low", None)
    assert page1_ambiguous[1]["reasons"] == ["header_and_new_number"]

    pagek_ambiguous = segment_pages(
        pages(
            "cover", "cover 2", "Invoice\nInvoice No: A\nInvoice No: B", "Invoice\nInvoice No: A"
        ),
        "pdf",
    )
    assert (
        pagek_ambiguous[0]["reasons"],
        pagek_ambiguous[0]["confidence"],
        pagek_ambiguous[0]["invoice_number_hint"],
    ) == (["content_before_first_header", "multiple_numbers_on_page"], "low", None)
    assert pagek_ambiguous[1]["reasons"] == ["header_and_new_number"]


def test_page_one_ambiguous_hint_stays_null_while_internal_number_drives_boundary():
    result = segment_pages(
        pages(
            "Invoice\nInvoice No: A\nInvoice No: B",
            "Invoice No: C",
            "Invoice\nInvoice No: D",
        ),
        "pdf",
    )
    assert (
        result[0]["status"],
        result[0]["confidence"],
        result[0]["reasons"],
        result[0]["invoice_number_hint"],
        result[0]["page_end"],
    ) == ("needs_review", "medium", ["multiple_numbers_on_page"], None, 2)
    assert (
        result[1]["page_start"],
        result[1]["status"],
        result[1]["confidence"],
        result[1]["reasons"],
        result[1]["invoice_number_hint"],
    ) == (3, "confirmed", "high", ["header_and_new_number"], "D")


def test_single_number_in_preamble_does_not_change_low_confidence_or_hint():
    result = segment_pages(
        pages("Invoice No: PREAMBLE", "continued Invoice No: IGNORE", "Invoice\nInvoice No: REAL"),
        "pdf",
    )[0]
    assert result["status"] == "needs_review"
    assert result["confidence"] == "low"
    assert result["reasons"] == ["content_before_first_header"]
    assert result["invoice_number_hint"] == "REAL"


def test_blank_page_reason_attaches_without_changing_preamble_or_fallback_evidence():
    preamble = segment_pages(pages("cover", "continued", "Invoice\nInvoice No: A"), "pdf")[0]
    preamble_blank = segment_pages(pages("cover", "", "Invoice\nInvoice No: A"), "pdf")[0]
    assert preamble["status"] == "needs_review"
    assert preamble_blank["reasons"] == ["content_before_first_header", "blank_page_attached"]
    assert (preamble_blank["status"], preamble_blank["confidence"]) == (
        preamble["status"],
        preamble["confidence"],
    )

    fallback = segment_pages(pages("cover"), "pdf")[0]
    fallback_blank = segment_pages(pages("", "cover"), "pdf")[0]
    assert fallback_blank["reasons"] == ["no_invoice_header_found", "blank_page_attached"]
    assert (
        (fallback_blank["status"], fallback_blank["confidence"])
        == (fallback["status"], fallback["confidence"])
        == ("needs_review", "low")
    )


def test_boundary_precedence_rules_one_to_three():
    # 1: two values attach to current range and force review.
    one = segment_pages(pages(inv(), "Invoice Number: B\nInvoice Number: C", inv("D")), "pdf")
    assert (
        len(one) == 2
        and one[0]["page_end"] == 2
        and "multiple_numbers_on_page" in one[0]["reasons"]
    )
    # 2: a new numbered header splits even when it says Page 2 of 2.
    two = segment_pages(pages(inv(), "Invoice\nInvoice Number: B\nPage 2 of 2"), "pdf")
    assert two[1]["reasons"] == ["header_and_new_number"] and two[1]["status"] == "confirmed"
    # 3: a changed number without a header starts a review segment.
    three = segment_pages(pages(inv(), "Invoice Number: B"), "pdf")
    assert three[1]["reasons"] == ["number_changed_without_header"]


def test_boundary_precedence_rules_four_to_six():
    four = segment_pages(pages(inv(), "Invoice\nPage 2 of 3", "tail"), "pdf")[0]
    assert four["page_end"] == 3 and "page_marker_continuation" in four["reasons"]
    four_without_marker = segment_pages(pages(inv(), "Invoice"), "pdf")
    assert four_without_marker[1]["reasons"] == ["boundary_header_without_number"]
    five = segment_pages(pages(inv(), "Invoice\nInvoice Number: A"), "pdf")[0]
    assert "repeated_header_same_number" in five["reasons"]
    six = segment_pages(pages(inv(), "Page 2 of 3", ""), "pdf")[0]
    assert {"page_marker_continuation", "blank_page_attached"} <= set(six["reasons"])


def test_informational_reasons_do_not_downgrade_or_change_confidence():
    result = segment_pages(pages(inv(), "Page 2 of 2", "Invoice\nInvoice Number: A", ""), "pdf")[0]
    assert result["status"] == "confirmed" and result["confidence"] == "high"
    assert set(result["reasons"]) & INFORMATIONAL_REASONS
    assert BOUNDARY_REASONS.isdisjoint(INFORMATIONAL_REASONS)


def test_confidence_evidence_table_and_coverage_invariant(monkeypatch):
    high = segment_pages(pages(inv()), "pdf")[0]
    medium = segment_pages(pages("Invoice"), "pdf")[0]
    low = segment_pages(pages("unstructured"), "pdf")[0]
    assert (high["confidence"], medium["confidence"], low["confidence"]) == (
        "high",
        "medium",
        "low",
    )
    assert CONFIDENCE == {"high", "medium", "low"}
    import app.services.segmentation as module

    segment_type = module._Segment

    def broken_draft(*args, **kwargs):
        result = segment_type(*args, **kwargs)
        result.page_end = 0
        return result

    monkeypatch.setattr(module, "_Segment", broken_draft)
    with pytest.raises(ValueError):
        module.segment_pages(pages("x"), "pdf")
