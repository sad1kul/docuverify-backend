from io import BytesIO

import pymupdf
import pytest
from PIL import Image
from pydantic import SecretStr

from app.core.config import Settings
from app.services.extraction import _ocr
from app.services.ocr import render_page_to_image
from app.services.spreadsheet import serialize_rows
from app.services.storage import IngestionError


@pytest.fixture
def config():
    return Settings(_env_file=None, database_url=SecretStr("postgresql://localhost/test"))


@pytest.mark.parametrize(
    "changes,rows",
    [
        ({"max_sheet_rows": 1}, [[1], [2]]),
        ({"max_row_columns": 1}, [[1, 2]]),
        ({"max_sheet_cells": 1}, [[1], [2]]),
        ({"max_cell_characters": 1}, [["two"]]),
        ({"max_page_text_bytes": 2}, [["long"]]),
    ],
)
def test_spreadsheet_limits(config, changes, rows):
    with pytest.raises(IngestionError, match="content_too_large"):
        serialize_rows(rows, config.model_copy(update=changes))


def test_large_serialization(config):
    text = serialize_rows(((row, row + 1) for row in range(1000)), config)
    assert text.count("\n") == 1000
    assert text.startswith("0,1\n") and text.endswith("999,1000\n")


def test_serialization_stops_at_total_text_limit(config):
    small = config.model_copy(update={"max_page_text_bytes": 8})
    with pytest.raises(IngestionError, match="content_too_large"):
        serialize_rows((("abc",), ("def",), ("ghi",)), small)


def test_render_pixel_limit():
    with pymupdf.open() as document:
        page = document.new_page(width=2000, height=2000)
        with pytest.raises(ValueError, match="page_too_large_for_safe_render"):
            render_page_to_image(page, 300, 100, 100)
        image = render_page_to_image(page, 300, 1_000_000, 10)
        assert image.width * image.height <= 1_000_000


@pytest.mark.parametrize("preprocessing", [False, True])
@pytest.mark.parametrize("kind", ["white", "noise", "content"])
def test_blank_page_ink_decision(config, monkeypatch, preprocessing, kind):
    from PIL import Image, ImageDraw

    image = Image.new("L", (200, 200), "white")
    if kind == "noise":
        for x in range(8):
            image.putpixel((x * 17, x * 19), 0)
    if kind == "content":
        ImageDraw.Draw(image).text((30, 50), "faint", fill=220)
    monkeypatch.setattr("app.services.extraction.run_tesseract", lambda *_: ("", 0.9))
    current = config.model_copy(update={"ocr_preprocessing": preprocessing})
    if kind == "content":
        with pytest.raises(IngestionError, match="unreadable_page"):
            _ocr(image, current)
    else:
        assert _ocr(image, current) == ("", None)


def test_tesseract_line_reconstruction(monkeypatch, tmp_path):
    from app.services.ocr import run_tesseract

    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\t"
        "height\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t90\tFirst\n"
        "5\t1\t1\t1\t1\t2\t1\t0\t1\t1\t80\tline\n"
        "5\t1\t1\t1\t2\t1\t0\t1\t1\t1\t70\tSecond\n"
        "5\t1\t2\t1\t1\t1\t0\t2\t1\t1\t60\tBlock\n"
    )

    class Process:
        pid = 100
        returncode = 0

        def communicate(self, timeout):
            return tsv, ""

    monkeypatch.setattr("app.services.ocr.subprocess.Popen", lambda *a, **k: Process())
    monkeypatch.setattr("app.services.ocr.os.killpg", lambda *a: None)
    assert run_tesseract(tmp_path / "unused.png", "eng", 1) == (
        "First line\nSecond\n\nBlock",
        0.75,
    )


def test_missing_tesseract_binary_is_unavailable(monkeypatch, tmp_path):
    from app.services.ocr import OcrUnavailable, run_tesseract

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("tesseract")

    monkeypatch.setattr("app.services.ocr.subprocess.Popen", missing)
    with pytest.raises(OcrUnavailable):
        run_tesseract(tmp_path / "unused.png", "eng", 1)


def test_image_coverage_triggers_ocr_but_small_logo_stays_digital(config, monkeypatch, tmp_path):
    from app.services.extraction import extract_page

    image_buffer = BytesIO()
    Image.new("RGB", (10, 10), "black").save(image_buffer, format="PNG")
    image_data = image_buffer.getvalue()
    calls = []

    def ocr(_image, _config):
        calls.append(True)
        return "scan text", 0.9

    monkeypatch.setattr("app.services.extraction._ocr", ocr)
    small_path = tmp_path / "logo.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.insert_text(
            (5, 15), "This page has a sufficient amount of embedded digital text.", fontsize=5
        )
        page.insert_image(pymupdf.Rect(5, 30, 15, 40), stream=image_data)
        doc.save(small_path)
    result = extract_page(small_path, "pdf", 1, config)
    assert result["method"] == "digital" and not calls

    tiled_path = tmp_path / "tiled.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=100, height=100)
        page.insert_text((5, 15), "STAMP 123")
        for index in range(8):
            x = 5 + index * 11
            page.insert_image(pymupdf.Rect(x, 30, x + 12, 90), stream=image_data)
        doc.save(tiled_path)
    result = extract_page(tiled_path, "pdf", 1, config)
    assert result["method"] == "ocr" and result["text"] == "scan text"
    assert len(calls) == 1
