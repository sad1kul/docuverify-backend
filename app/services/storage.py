import codecs
import csv
import hashlib
import io
import os
import re
import tempfile
import unicodedata
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from anyio import to_thread
from fastapi import Request
from python_multipart import MultipartParser
from python_multipart.multipart import parse_options_header

from app.core.config import Settings


class IngestionError(Exception):
    def __init__(self, message: str, status_code: int = 422):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


MIME_TYPES = {
    "pdf": "application/pdf",
    "jpg": "image/jpeg",
    "png": "image/png",
    "tiff": "image/tiff",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xls": "application/vnd.ms-excel",
    "csv": "text/csv",
}


def display_name(value: str) -> str:
    value = unicodedata.normalize("NFC", value.replace("\\", "/").split("/")[-1])
    value = "".join(c for c in value if not unicodedata.category(c).startswith("C"))
    return value.strip(" .")[:240] or "document"


def storage_path(root: Path, relative: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{2}/[0-9a-f]{32}\.(pdf|jpg|png|tiff|xlsx|xls|csv)", relative):
        raise IngestionError("Invalid stored document reference")
    resolved = (root / relative).resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise IngestionError("Invalid stored document reference")
    return resolved


def detect_csv(path: Path) -> tuple[str, str]:
    with path.open("rb") as source:
        head = source.read(8192)
    if not head:
        raise IngestionError("Unsupported document content")
    final = len(head) < 8192
    encodings = (
        ("utf-8-sig",) if head.startswith(codecs.BOM_UTF8) else ("utf-8-sig", "cp1252", "latin-1")
    )
    sample = None
    for encoding in encodings:
        try:
            sample = codecs.getincrementaldecoder(encoding)().decode(head, final=final)
            break
        except UnicodeDecodeError:
            continue
    if not sample or any(ord(c) < 32 and c not in "\r\n\t" for c in sample):
        raise IngestionError("Unsupported document content")
    lines = [line for line in sample.splitlines() if line.strip()][:20]
    if not lines:
        raise IngestionError("Unsupported document content")
    delimiters = (",", ";", "\t", "|")
    counts = {}
    for delim in delimiters:
        try:
            rows = list(csv.reader(io.StringIO(sample), delimiter=delim, strict=True))
            counts[delim] = sum(max(0, len(row) - 1) for row in rows)
        except csv.Error:
            counts[delim] = -1
    delimiter = max(counts, key=counts.get)
    if counts[delimiter] == 0:
        raise IngestionError("CSV must contain a supported delimiter")
    return encoding, delimiter


def file_type(path: Path) -> str:
    with path.open("rb") as source:
        head = source.read(8192)
    for signature, kind in [
        (b"%PDF-", "pdf"),
        (b"\xff\xd8\xff", "jpg"),
        (b"\x89PNG\r\n\x1a\n", "png"),
        (b"II*\x00", "tiff"),
        (b"MM\x00*", "tiff"),
        (b"II+\x00", "tiff"),
        (b"MM\x00+", "tiff"),
        (b"PK\x03\x04", "xlsx"),
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "xls"),
    ]:
        if head.startswith(signature):
            return kind
    detect_csv(path)
    return "csv"


@dataclass
class IncomingFile:
    filename: str
    path: Path | None = None
    size: int = 0
    sha256: str = ""
    kind: str = ""
    error: str | None = None


class UploadParser:
    def __init__(self, config: Settings, boundary: bytes):
        self.config = config
        self.root = config.storage_root.resolve()
        self.temporary = self.root / ".incoming"
        self.temporary.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.temporary.resolve().is_relative_to(self.root):
            raise IngestionError("Invalid storage configuration", 503)
        self.files: list[IncomingFile] = []
        self.current = None
        self.stream = None
        self.ended = False
        self.parser = MultipartParser(
            boundary,
            callbacks={
                "on_part_begin": self.begin,
                "on_header_field": self.header_field,
                "on_header_value": self.header_value,
                "on_header_end": self.header_end,
                "on_headers_finished": self.headers_finished,
                "on_part_data": self.data,
                "on_part_end": self.end,
                "on_end": self.finish,
            },
        )

    def begin(self):
        self.headers = {}
        self.field = bytearray()
        self.value = bytearray()
        self.header_bytes = 0

    def header_field(self, data, start, end):
        self.header_bytes += end - start
        if self.header_bytes > 8192:
            raise IngestionError("Multipart headers too large", 413)
        self.field.extend(data[start:end])

    def header_value(self, data, start, end):
        self.header_bytes += end - start
        if self.header_bytes > 8192:
            raise IngestionError("Multipart headers too large", 413)
        self.value.extend(data[start:end])

    def header_end(self):
        key = bytes(self.field).lower()
        if key in self.headers:
            raise IngestionError("Duplicate multipart header", 400)
        self.headers[key] = bytes(self.value)
        self.field.clear()
        self.value.clear()

    def headers_finished(self):
        disposition, options = parse_options_header(self.headers.get(b"content-disposition", b""))
        if (
            disposition != b"form-data"
            or options.get(b"name") != b"files"
            or b"filename" not in options
        ):
            raise IngestionError("Use multipart file fields named files", 400)
        if len(self.files) >= self.config.max_files_per_request:
            raise IngestionError("Too many files", 413)
        self.current = IncomingFile(display_name(options[b"filename"].decode("utf-8", "replace")))
        self.files.append(self.current)
        fd, path = tempfile.mkstemp(dir=self.temporary, suffix=".part")
        self.current.path = Path(path)
        self.stream = os.fdopen(fd, "wb")
        self.digest = hashlib.sha256()

    def data(self, data, start, end):
        self.current.size += end - start
        if self.current.size > self.config.max_upload_bytes:
            self.current.error = "File exceeds MAX_UPLOAD_BYTES"
            if self.stream:
                self.stream.close()
                self.stream = None
                self.current.path.unlink(missing_ok=True)
            return
        self.stream.write(data[start:end])
        self.digest.update(data[start:end])

    def end(self):
        if self.stream:
            self.stream.close()
            self.stream = None
        if self.current.error:
            return
        if not self.current.size:
            self.current.error = "Empty files are not accepted"
            return
        self.current.sha256 = self.digest.hexdigest()
        try:
            self.current.kind = file_type(self.current.path)
        except IngestionError as error:
            self.current.error = error.message

    def finish(self):
        self.ended = True

    def cleanup(self):
        if self.stream:
            self.stream.close()
        for file in self.files:
            if file.path:
                file.path.unlink(missing_ok=True)


@asynccontextmanager
async def receive_files(request: Request, config: Settings):
    content_type, options = parse_options_header(request.headers.get("content-type", ""))
    boundary = options.get(b"boundary", b"")
    if content_type != b"multipart/form-data" or not boundary or len(boundary) > 200:
        raise IngestionError("Expected multipart/form-data with a boundary", 400)
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isdecimal():
            raise IngestionError("Invalid Content-Length", 400)
        if len(length) > 20 or int(length) > config.max_request_bytes:
            raise IngestionError("Request exceeds MAX_REQUEST_BYTES", 413)
    try:
        parser = UploadParser(config, boundary)
    except OSError:
        raise IngestionError("Document storage is unavailable", 503) from None
    total = 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > config.max_request_bytes:
                raise IngestionError("Request exceeds MAX_REQUEST_BYTES", 413)
            for start in range(0, len(chunk), config.upload_chunk_bytes):
                await to_thread.run_sync(
                    parser.parser.write, chunk[start : start + config.upload_chunk_bytes]
                )
        parser.parser.finalize()
        if not parser.ended or not parser.files:
            raise IngestionError("Incomplete or empty multipart upload", 400)
        yield parser.files
    except IngestionError:
        raise
    except ValueError:
        raise IngestionError("Invalid multipart upload", 400) from None
    except OSError:
        raise IngestionError("Document storage is unavailable", 503) from None
    finally:
        parser.cleanup()


def promote(file: IncomingFile, root: Path) -> str:
    name = uuid4().hex
    relative = f"{name[:2]}/{name}.{file.kind}"
    target = storage_path(root, relative)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Both paths are on the storage volume, so rename is atomic.
    os.replace(file.path, target)
    return relative
