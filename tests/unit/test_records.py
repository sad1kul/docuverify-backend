import pytest

from app.services.records import is_ledger_sheet, plan_records, split_cells


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ('"A,B",plain\n', ["A,B", "plain"]),
        ('"a""b",x\n', ['a"b', "x"]),
        ('"two\nlines",x\n', ["two\nlines", "x"]),
        ("\n", []),
    ],
)
def test_split_cells_round_trip(row, expected):
    assert split_cells(row) == expected


def test_split_cells_rejects_multiple_or_malformed_rows():
    with pytest.raises(ValueError):
        split_cells("a,b\nc,d\n")
    with pytest.raises(ValueError):
        split_cells('"unfinished\n')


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
def test_each_label_cell_detects_ledger_even_without_adjacent_value(label):
    ledger, rows = is_ledger_sheet(f'"{label}:"\n')
    assert ledger
    assert rows == [[f"{label}:"]]


def test_label_is_exact_cell_match_and_header_row_is_first_nonempty():
    assert not is_ledger_sheet("\nDescription,Invoice Number Details\nrow,foo\n")[0]
    assert is_ledger_sheet("\nDescription,Invoice Number\nrow,foo\n")[0]


def test_mixed_sheet_layout_has_stable_ordinals_and_page_evidence():
    pages = [
        {"page_number": 4, "text": "Supplier,Invoice No,Total\nACME,1,10\nACME,2,20\n"},
        {"page_number": 2, "text": "Invoice No,Total\nA,5\n"},
        {"page_number": 3, "text": "Invoice 3\nSupplier: C\nTotal: 9\n"},
    ]
    records = plan_records(pages, "xlsx", 2, 4)
    assert [(r.record_index, r.evidence_page, r.ledger) for r in records] == [
        (0, 2, True),
        (1, 3, False),
        (2, 4, True),
        (3, 4, True),
    ]
    assert plan_records(pages, "xlsx", 2, 4) == records


def test_non_spreadsheet_segment_is_one_record():
    records = plan_records(
        [{"page_number": 1, "text": "A"}, {"page_number": 2, "text": "B"}],
        "pdf",
        1,
        2,
    )
    assert [(row.record_index, row.evidence_page, row.text) for row in records] == [(0, 1, "A\nB")]
