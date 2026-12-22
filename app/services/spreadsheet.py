"""Bounded, quote-aware serialization of spreadsheet records."""

import csv
import io
from pathlib import Path

import xlrd
from openpyxl import load_workbook

from app.core.config import Settings
from app.services.storage import IngestionError, detect_csv


def serialize_rows(rows, config: Settings) -> str:
    result = io.StringIO()
    byte_count = 0
    cells = 0
    for row_number, row in enumerate(rows, 1):
        row = list(row)
        cells += len(row)
        if (
            row_number > config.max_sheet_rows
            or len(row) > config.max_row_columns
            or cells > config.max_sheet_cells
        ):
            raise IngestionError("content_too_large")
        values = ["" if value is None else str(value) for value in row]
        if any(len(value) > config.max_cell_characters for value in values):
            raise IngestionError("content_too_large")
        row_output = io.StringIO()
        csv.writer(row_output, lineterminator="\n").writerow(values)
        line = row_output.getvalue()
        byte_count += len(line.encode("utf-8"))
        if byte_count > config.max_page_text_bytes:
            raise IngestionError("content_too_large")
        result.write(line)
    return result.getvalue()


def extract_sheet(path: Path, kind: str, page_number: int, config: Settings):
    if kind == "csv":
        if page_number != 1:
            raise IndexError(page_number)
        encoding, delimiter = detect_csv(path)
        with path.open(encoding=encoding, newline="") as source:
            try:
                return serialize_rows(
                    csv.reader(source, delimiter=delimiter, strict=True), config
                ), None
            except (csv.Error, UnicodeDecodeError):
                raise IngestionError("invalid_csv") from None
    if kind == "xlsx":
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            sheet = workbook.worksheets[page_number - 1]
            heading = f"[hidden] {sheet.title}\n" if sheet.sheet_state != "visible" else ""
            text = heading + serialize_rows(sheet.iter_rows(values_only=True), config)
            if len(text.encode("utf-8")) > config.max_page_text_bytes:
                raise IngestionError("content_too_large")
            return text, sheet.title
        finally:
            workbook.close()
    workbook = xlrd.open_workbook(path, on_demand=True)
    try:
        sheet = workbook.sheet_by_index(page_number - 1)
        heading = f"[hidden] {sheet.name}\n" if getattr(sheet, "visibility", 0) else ""
        text = heading + serialize_rows((sheet.row_values(i) for i in range(sheet.nrows)), config)
        if len(text.encode("utf-8")) > config.max_page_text_bytes:
            raise IngestionError("content_too_large")
        return text, sheet.name
    finally:
        workbook.release_resources()
