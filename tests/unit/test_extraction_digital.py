from pathlib import Path

import pymupdf
import pytest
from openpyxl import Workbook
from pydantic import SecretStr

from app.core.config import Settings
from app.services.extraction import extract_page
from app.services.spreadsheet import serialize_rows
from app.services.storage import IngestionError, detect_csv


@pytest.fixture
def config(tmp_path):
    return Settings(
        _env_file=None, database_url=SecretStr("postgresql://localhost/test"), storage_root=tmp_path
    )


def test_digital_and_blank_pdf(config, tmp_path: Path):
    path = tmp_path / "digital.pdf"
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((72, 72), "Invoice number 123456789 and a long description")
        document.new_page()
        path.write_bytes(document.tobytes())
    assert extract_page(path, "pdf", 1, config)["method"] == "digital"
    assert extract_page(path, "pdf", 2, config)["text"] == ""


def test_hidden_sheet_and_csv_limits(config, tmp_path: Path):
    path = tmp_path / "book.xlsx"
    workbook = Workbook()
    workbook.active.title = "Hidden"
    workbook.active.sheet_state = "hidden"
    workbook.create_sheet("Visible")
    workbook.active.append(["invoice", "1,234"])
    workbook.save(path)
    workbook.close()
    result = extract_page(path, "xlsx", 1, config)
    assert result["sheet_name"] == "Hidden"
    assert result["text"].startswith("[hidden] Hidden")
    assert '"1,234"' in result["text"]
    small = config.model_copy(update={"max_sheet_rows": 1})
    with pytest.raises(IngestionError, match="content_too_large"):
        serialize_rows([[1], [2]], small)


def test_csv_delimiter_quotes_and_bom(config, tmp_path: Path):
    path = tmp_path / "data.csv"
    path.write_bytes(b'\xef\xbb\xbf"a;b",c\n1,2\n')
    assert detect_csv(path) == ("utf-8-sig", ",")
    assert extract_page(path, "csv", 1, config)["text"] == "a;b,c\n1,2\n"
    path.write_bytes(b"\xef\xbb\xbf\xff,a\n")
    with pytest.raises(IngestionError):
        detect_csv(path)
