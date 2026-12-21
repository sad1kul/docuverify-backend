import csv
import struct
import warnings
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

import pymupdf
import xlrd
from defusedxml.ElementTree import iterparse
from openpyxl import load_workbook
from PIL import Image

from app.core.config import Settings
from app.services.storage import IngestionError, detect_csv

csv.field_size_limit(1048576)


def validate_archive(path: Path, config: Settings) -> None:
    # Bound central-directory allocation before ZipFile constructs ZipInfo objects.
    with path.open("rb") as source:
        source.seek(max(0, path.stat().st_size - 65557))
        tail = source.read(65557)
    offset = tail.rfind(b"PK\x05\x06")
    if offset < 0 or len(tail) - offset < 22:
        raise IngestionError("Invalid XLSX archive")
    _, disk, cd_disk, disk_entries, entries, cd_bytes, _, comment = struct.unpack(
        "<4s4H2LH", tail[offset : offset + 22]
    )
    if (
        disk
        or cd_disk
        or entries != disk_entries
        or entries == 65535
        or entries > config.max_archive_entries
        or cd_bytes > 16777216
        or offset + 22 + comment != len(tail)
    ):
        raise IngestionError("XLSX archive directory exceeds limits or is unsupported")
    with ZipFile(path) as archive:
        if (
            len(archive.infolist()) != entries
            or len(archive.infolist()) > config.max_archive_entries
        ):
            raise IngestionError("XLSX archive entry count is invalid")
        seen = set()
        total = 0
        for item in archive.infolist():
            parts = PurePosixPath(item.filename)
            if (
                parts.is_absolute()
                or ".." in parts.parts
                or "\\" in item.filename
                or item.filename in seen
                or item.flag_bits & 1
            ):
                raise IngestionError("Unsafe XLSX archive entry")
            seen.add(item.filename)
            total += item.file_size
            if (
                item.file_size > config.max_archive_entry_bytes
                or total > config.max_archive_bytes
                or item.file_size > max(1, item.compress_size) * config.max_archive_ratio
            ):
                raise IngestionError("XLSX decompression limit exceeded")
            actual = 0
            with archive.open(item) as stream:
                while block := stream.read(config.upload_chunk_bytes):
                    actual += len(block)
                    if actual > min(item.file_size, config.max_archive_entry_bytes):
                        raise IngestionError("XLSX decompression limit exceeded")
            if item.filename.endswith((".xml", ".rels")):
                with archive.open(item) as stream:
                    events = iterparse(stream, events=("start", "end"), forbid_dtd=True)
                    _, root = next(events)
                    for event, element in events:
                        if event == "end":
                            element.clear()
                            root.clear()
        if not {"[Content_Types].xml", "xl/workbook.xml", "_rels/.rels"} <= seen:
            raise IngestionError("Archive is not an XLSX workbook")
        if any(n.endswith("vbaProject.bin") for n in seen):
            raise IngestionError("Macro-enabled workbooks are not supported")


def image_pages(path: Path, kind: str, config: Settings) -> list[str | None]:
    expected = {"jpg": "JPEG", "png": "PNG", "tiff": "TIFF"}[kind]
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(path) as image:
            if image.format != expected:
                raise IngestionError("Image content does not match its signature")
            pages = []
            limit = config.max_tiff_frames if kind == "tiff" else 1
            for frame in range(limit + 1):
                try:
                    image.seek(frame)
                except EOFError:
                    break
                if frame >= limit:
                    raise IngestionError("Image frame limit exceeded")
                width, height = image.size
                if width <= 0 or height <= 0 or width * height > config.max_image_pixels:
                    raise IngestionError("Image pixel limit exceeded")
                image.load()
                pages.append(None)
            return pages


def csv_pages(path: Path) -> list[None]:
    encoding, delimiter = detect_csv(path)

    def lines(source):
        while line := source.readline(1048577):
            if len(line) > 1048576:
                raise IngestionError("CSV line exceeds 1 MiB")
            if any(ord(c) < 32 and c not in "\r\n\t" for c in line):
                raise IngestionError("CSV contains binary control characters")
            yield line

    encodings = ("utf-8-sig", "cp1252", "latin-1")
    for candidate in encodings[encodings.index(encoding) :]:
        try:
            with path.open(encoding=candidate, newline="") as source:
                rows = 0
                for row in csv.reader(lines(source), delimiter=delimiter, strict=False):
                    if not row:
                        continue
                    if len(row) > 4096:
                        raise IngestionError("CSV row exceeds 4096 fields")
                    rows += 1
                if not rows:
                    raise IngestionError("CSV contains no rows")
            return [None]
        except UnicodeDecodeError:
            continue
    raise IngestionError("Malformed or unsupported document structure")


def inspect_file(path: Path, kind: str, config: Settings) -> list[str | None]:
    try:
        if kind == "pdf":
            with pymupdf.open(path) as pdf:
                if (
                    pdf.needs_pass
                    or pdf.is_encrypted
                    or pdf.xref_get_key(-1, "Encrypt")[0] != "null"
                ):
                    raise IngestionError("Encrypted PDFs are not supported")
                if pdf.is_repaired:
                    raise IngestionError("Malformed PDF requires repair")
                if not 0 < pdf.page_count <= config.max_pdf_pages:
                    raise IngestionError("PDF page limit exceeded or PDF has no pages")
                for page in pdf:
                    if page.rect.is_empty or page.rect.is_infinite:
                        raise IngestionError("Invalid PDF page dimensions")
                return [None] * pdf.page_count
        if kind in {"jpg", "png", "tiff"}:
            return image_pages(path, kind, config)
        if kind == "xlsx":
            validate_archive(path, config)
            workbook = load_workbook(path, read_only=True, data_only=True, keep_links=False)
            try:
                names = [sheet.title for sheet in workbook.worksheets]
            finally:
                workbook.close()
        elif kind == "xls":
            if path.stat().st_size > config.max_archive_entry_bytes:
                raise IngestionError("XLS exceeds the bounded parser input limit")
            workbook = xlrd.open_workbook(str(path), on_demand=True)
            try:
                names = workbook.sheet_names()
                if len(names) > config.max_spreadsheet_sheets:
                    raise IngestionError("Spreadsheet worksheet limit exceeded")
                for index in range(len(names)):
                    workbook.sheet_by_index(index)
                    workbook.unload_sheet(index)
            finally:
                workbook.release_resources()
        elif kind == "csv":
            return csv_pages(path)
        else:
            raise IngestionError("Unsupported document format")
        if not 0 < len(names) <= config.max_spreadsheet_sheets:
            raise IngestionError("Spreadsheet worksheet limit exceeded")
        return names
    except IngestionError:
        raise
    except Exception as error:
        # Parser errors may include local paths or document content.
        raise IngestionError("Malformed or unsupported document structure") from error
