import asyncio
from dataclasses import replace
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from fastapi import Request
from pydantic import SecretStr

from app.core.config import Settings
from app.services.inspection import inspect_file
from app.services.storage import (
    IngestionError,
    detect_csv,
    display_name,
    file_type,
    receive_files,
    storage_path,
)
from tests.synthetic import formats, image_bytes, pdf_bytes, put, workbook_bytes


@pytest.fixture
def config(tmp_path):
    return Settings(
        _env_file=None,
        database_url=SecretStr("postgresql://localhost/test"),
        storage_root=tmp_path / "store",
    )


@pytest.mark.parametrize("kind", ["pdf", "jpg", "png", "tiff", "xlsx", "xls", "csv"])
def test_supported_formats(kind, config, tmp_path):
    data, count = formats()[kind]
    path = put(tmp_path / f"sample.{kind}", data)
    assert file_type(path) == kind
    names = inspect_file(path, kind, config)
    assert len(names) == count
    if kind in {"xlsx", "xls"}:
        assert names == ["First", "Second"]


@pytest.mark.parametrize(
    "kind,data",
    [
        ("pdf", b"%PDF-1.7\ninvalid"),
        ("jpg", b"\xff\xd8\xffbroken"),
        ("png", b"\x89PNG\r\n\x1a\nbroken"),
        ("tiff", b"II*\x00broken"),
        ("xlsx", b"PK\x03\x04broken"),
        ("xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1broken"),
    ],
)
def test_malformed(kind, data, config, tmp_path):
    with pytest.raises(IngestionError):
        inspect_file(put(tmp_path / f"bad.{kind}", data), kind, config)


@pytest.mark.parametrize(
    "name,data,expected_encoding,expected_delimiter",
    [
        ("utf8", b"a,b\n1,2\n", "utf-8-sig", ","),
        ("utf8_bom", "\ufeffa,b\n1,2\n".encode(), "utf-8-sig", ","),
        ("cp1252", "item;price\ncafé;12€\n".encode("cp1252"), "cp1252", ";"),
        ("semicolon", b"a;b\n1;2\n", "utf-8-sig", ";"),
        ("tab", b"a\tb\n1\t2\n", "utf-8-sig", "\t"),
        ("pipe", b"a|b\n1|2\n", "utf-8-sig", "|"),
        ("ragged", b"a,b\n1\n1,2,3\n", "utf-8-sig", ","),
        (
            "title_footer",
            b"Quarterly Report\n\ncol1;col2\n1;2\nEnd of Report\n",
            "utf-8-sig",
            ";",
        ),
    ],
)
def test_csv_variants_accepted(name, data, expected_encoding, expected_delimiter, config, tmp_path):
    path = put(tmp_path / f"{name}.csv", data)
    assert file_type(path) == "csv"
    assert detect_csv(path) == (expected_encoding, expected_delimiter)
    assert inspect_file(path, "csv", config) == [None]


@pytest.mark.parametrize(
    "name,data",
    [
        ("plain_text", b"just some plain text\nwithout any delimiter\n"),
        ("control_chars", b"a,b\n1,\x01\n"),
        ("empty", b""),
        ("line_over_1mib", b"a,b\n" + b"x" * 1048577 + b"\n"),
    ],
)
def test_csv_invalid_rejected(name, data, config, tmp_path):
    path = put(tmp_path / f"{name}.csv", data)
    with pytest.raises(IngestionError):
        if file_type(path) == "csv":
            inspect_file(path, "csv", config)


@pytest.mark.parametrize(
    "name,prefix",
    [
        ("late_cp1252", b"a,b\n" + b"1,2\n" * 2600 + b"caf\xe9,3\n"),
        ("bom_late_invalid", b"\xef\xbb\xbfa,b\n" + b"1,2\n" * 2600 + b"bad\x81,3\n"),
    ],
)
def test_csv_late_encoding_fallback(name, prefix, config, tmp_path):
    path = put(tmp_path / f"{name}.csv", prefix)
    assert file_type(path) == "csv"
    assert inspect_file(path, "csv", config) == [None]


@pytest.mark.parametrize("password", ["synthetic-reader", ""])
def test_pdf_encryption_rejected_even_without_open_password(password, config, tmp_path):
    path = put(tmp_path / "encrypted.pdf", pdf_bytes(encrypted=True, user_password=password))
    with pytest.raises(IngestionError, match="Encrypted PDFs are not supported"):
        inspect_file(path, "pdf", config)


def test_caps_and_encryption(config, tmp_path):
    for kind, data, settings, message in [
        ("pdf", pdf_bytes(encrypted=True), {}, "Encrypted"),
        ("pdf", pdf_bytes(3), {"max_pdf_pages": 2}, "page limit"),
        ("png", image_bytes(size=(10, 10)), {"max_image_pixels": 99}, "pixel limit"),
        ("tiff", image_bytes("TIFF", 3), {"max_tiff_frames": 2}, "frame limit"),
        ("xlsx", workbook_bytes(), {"max_archive_entries": 1}, "directory"),
        ("xlsx", workbook_bytes(), {"max_archive_bytes": 100}, "decompression"),
    ]:
        with pytest.raises(IngestionError, match=message):
            inspect_file(
                put(tmp_path / f"limit.{kind}", data), kind, config.model_copy(update=settings)
            )


def test_zip_bomb_and_invalid_workbook(config, tmp_path):
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("huge.xml", "0" * 1000000)
    with pytest.raises(IngestionError, match="decompression"):
        inspect_file(put(tmp_path / "bomb.xlsx", buffer.getvalue()), "xlsx", config)
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("../escape", "x")
    with pytest.raises(IngestionError, match="Unsafe"):
        inspect_file(put(tmp_path / "unsafe.xlsx", buffer.getvalue()), "xlsx", config)


def test_filename_and_path_safety(config, tmp_path):
    assert display_name("../../private\\danger\x00.csv") == "danger.csv"
    for unsafe in ["../a.csv", "/tmp/a.csv", "aa/../../a.csv"]:
        with pytest.raises(IngestionError):
            storage_path(config.storage_root, unsafe)
    config.storage_root.mkdir()
    (config.storage_root / "ab").symlink_to(tmp_path)
    with pytest.raises(IngestionError):
        storage_path(config.storage_root, "ab/" + "a" * 32 + ".csv")


def multipart(files):
    body = b""
    for name, data in files:
        body += (
            b'--boundary\r\nContent-Disposition: form-data; name="files"; filename="'
            + name.encode()
            + b'"\r\nContent-Type: application/octet-stream\r\n\r\n'
            + data
            + b"\r\n"
        )
    return body + b"--boundary--\r\n"


async def parse(body, config, length=False, cancel=False):
    chunks = [body[i : i + 17] for i in range(0, len(body), 17)]

    async def receive():
        if cancel and len(chunks) == 2:
            raise asyncio.CancelledError()
        chunk = chunks.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

    headers = [(b"content-type", b"multipart/form-data; boundary=boundary")]
    if length:
        headers.append((b"content-length", str(len(body)).encode()))
    request = Request({"type": "http", "headers": headers}, receive)
    async with receive_files(request, config) as files:
        return [replace(file) for file in files]


def test_streaming_limits_and_cleanup(config):
    body = multipart([("fake.exe", b"a,b\n1,2\n")])
    result = asyncio.run(parse(body, config))[0]
    assert result.kind == "csv" and result.size == 8 and len(result.sha256) == 64
    assert not list(config.storage_root.rglob("*.part"))
    result = asyncio.run(parse(body, config.model_copy(update={"max_upload_bytes": 3})))[0]
    assert result.error == "File exceeds MAX_UPLOAD_BYTES"
    for length in (False, True):
        with pytest.raises(IngestionError, match="Request exceeds"):
            asyncio.run(parse(body, config.model_copy(update={"max_request_bytes": 20}), length))
    with pytest.raises(IngestionError, match="Too many files"):
        asyncio.run(
            parse(
                multipart([("a.csv", b"a,b"), ("b.csv", b"c,d")]),
                config.model_copy(update={"max_files_per_request": 1}),
            )
        )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(parse(body, config, cancel=True))
    with pytest.raises(IngestionError, match="Incomplete"):
        asyncio.run(parse(body[:-20], config))
    for data in [b"", b"\x00binary"]:
        assert asyncio.run(parse(multipart([("x.pdf", data)]), config))[0].error
    assert not list(config.storage_root.rglob("*.part"))


def test_workbook_xml_is_fully_validated(config, tmp_path):
    for replacement in [
        b"<worksheet><sheetData></worksheet>",
        b'<!DOCTYPE worksheet [<!ENTITY value "blocked">]><worksheet>&value;</worksheet>',
    ]:
        source = BytesIO(workbook_bytes())
        output = BytesIO()
        with ZipFile(source) as original, ZipFile(output, "w") as changed:
            for entry in original.infolist():
                data = (
                    replacement
                    if entry.filename == "xl/worksheets/sheet1.xml"
                    else original.read(entry)
                )
                changed.writestr(entry.filename, data)
        with pytest.raises(IngestionError, match="Malformed"):
            inspect_file(put(tmp_path / "invalid.xlsx", output.getvalue()), "xlsx", config)


def test_unwritable_storage_returns_service_error(config, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("private filesystem details")

    monkeypatch.setattr("app.services.storage.Path.mkdir", unavailable)
    with pytest.raises(IngestionError) as error:
        asyncio.run(parse(multipart([("a.csv", b"a,b")]), config))
    assert error.value.status_code == 503
    assert "private" not in error.value.message
