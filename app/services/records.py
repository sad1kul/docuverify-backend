"""Deterministic record layout for extracted documents and spreadsheets."""

import csv
import io
import unicodedata
from dataclasses import dataclass

LEDGER_CHUNK_ROWS = 25
MAX_RECORDS_PER_SEGMENT = 500
LABEL_CELLS = frozenset(
    {
        "invoice no",
        "invoice no.",
        "invoice number",
        "invoice #",
        "inv no",
        "inv. #",
        "tax invoice no",
    }
)


@dataclass(frozen=True)
class RecordInput:
    record_index: int
    evidence_page: int
    text: str
    ledger: bool


def normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def split_cells(row_text: str) -> list[str]:
    """Read one row emitted by Checkpoint A's quote-aware csv.writer serializer."""
    try:
        rows = list(csv.reader(io.StringIO(row_text), strict=True))
    except csv.Error as error:
        raise ValueError("invalid serialized spreadsheet row") from error
    if len(rows) != 1:
        raise ValueError("expected exactly one serialized spreadsheet row")
    return rows[0]


def _read_rows(text: str) -> list[list[str]]:
    try:
        return list(csv.reader(io.StringIO(text), strict=True))
    except csv.Error as error:
        raise ValueError("invalid serialized spreadsheet text") from error


def _row_text(cells: list[str]) -> str:
    output = io.StringIO()
    csv.writer(output, lineterminator="\n").writerow(cells)
    return output.getvalue()


def is_ledger_sheet(text: str) -> tuple[bool, list[list[str]]]:
    rows = _read_rows(text)
    rows = [row for row in rows if any(cell.strip() for cell in row)]
    # Checkpoint A prefixes hidden sheets with a plain metadata line.
    if rows and len(rows[0]) == 1 and rows[0][0].startswith("[hidden] "):
        rows.pop(0)
        rows = [row for row in rows if any(cell.strip() for cell in row)]
    if not rows:
        return False, []
    header = rows[0]
    labels = set()
    for cell in header:
        normalized = normalize_text(cell).removesuffix(":").strip()
        labels.add(normalized)
    return bool(labels & LABEL_CELLS), rows


def plan_records(
    pages: list[dict], file_type: str, page_start: int, page_end: int
) -> list[RecordInput]:
    """Return stable records for one segment, using persisted page text only."""
    segment_pages = [p for p in pages if page_start <= p["page_number"] <= page_end]
    segment_pages.sort(key=lambda page: page["page_number"])
    if file_type not in {"csv", "xls", "xlsx"}:
        text = "\n".join((page.get("text") or "") for page in segment_pages)
        return [RecordInput(0, page_start, text, False)]
    records = []
    for page in segment_pages:
        ledger, rows = is_ledger_sheet(page.get("text") or "")
        number = page["page_number"]
        if ledger:
            for row in rows[1:]:
                if any(cell.strip() for cell in row):
                    records.append(RecordInput(len(records), number, _row_text(row), True))
        elif rows:
            records.append(
                RecordInput(len(records), number, "".join(_row_text(row) for row in rows), False)
            )
    return records
