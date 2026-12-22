import pymupdf
import pytest
from pydantic import SecretStr

from app.core.config import Settings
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
