"""Per-page digital and OCR extraction."""

import tempfile
from pathlib import Path

import pymupdf
from PIL import Image

from app.core.config import Settings
from app.services.ocr import render_page_to_image, run_tesseract
from app.services.spreadsheet import extract_sheet
from app.services.storage import IngestionError


def _ocr(image: Image.Image, config: Settings):
    if not config.ocr_preprocessing:
        with tempfile.NamedTemporaryFile(suffix=".png") as temporary:
            image.save(temporary.name)
            text, confidence = run_tesseract(
                Path(temporary.name),
                config.ocr_language,
                config.ocr_timeout_seconds,
                config.omp_thread_limit,
            )
        if not text:
            raise IngestionError("unreadable_page")
        return text, confidence
    import cv2
    import numpy as np

    gray = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2GRAY)
    processed = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
    with tempfile.NamedTemporaryFile(suffix=".png") as temporary:
        Image.fromarray(processed).save(temporary.name)
        text, confidence = run_tesseract(
            Path(temporary.name),
            config.ocr_language,
            config.ocr_timeout_seconds,
            config.omp_thread_limit,
        )
    if not text and int(processed.min()) != int(processed.max()):
        raise IngestionError("unreadable_page")
    return text, confidence


def extract_page(path: Path, file_type: str, page_number: int, config: Settings):
    method = "spreadsheet" if file_type in {"xlsx", "xls", "csv"} else "digital"
    confidence = None
    sheet_name = None
    if method == "spreadsheet":
        text, sheet_name = extract_sheet(path, file_type, page_number, config)
    elif file_type == "pdf":
        with pymupdf.open(path) as document:
            page = document[page_number - 1]
            text = page.get_text().strip()
            area = max(1, page.rect.width * page.rect.height)
            raster = any(
                (item["bbox"][2] - item["bbox"][0]) * (item["bbox"][3] - item["bbox"][1])
                >= 0.2 * area
                for item in page.get_image_info()
            )
            if (
                sum(not character.isspace() for character in text) < config.digital_text_threshold
                and raster
            ):
                image = render_page_to_image(
                    page,
                    config.ocr_render_dpi,
                    config.ocr_max_image_pixels,
                    config.ocr_min_dpi,
                    config.ocr_fallback_dpi,
                )
                text, confidence = _ocr(image, config)
                method = "ocr"
            elif not text and page.get_contents():
                # A page with drawing commands but no readable text needs review.
                drawings = page.get_drawings()
                if drawings:
                    raise IngestionError("unreadable_page")
    else:
        with Image.open(path) as image:
            image.seek(page_number - 1)
            if image.width * image.height > config.ocr_max_image_pixels:
                raise IngestionError("page_too_large_for_safe_render")
            frame = image.copy()
            frame.load()
            text, confidence = _ocr(frame, config)
            method = "ocr"
    if len(text.encode("utf-8")) > config.max_page_text_bytes:
        raise IngestionError("content_too_large")
    return {
        "page_number": page_number,
        "sheet_name": sheet_name,
        "text": text,
        "method": method,
        "confidence": confidence,
        "status": "extracted",
        "error": None,
    }


def extract_document(path: Path, file_type: str, config: Settings):
    if file_type == "pdf":
        with pymupdf.open(path) as document:
            count = len(document)
    elif file_type in {"jpg", "png", "tiff"}:
        with Image.open(path) as image:
            count = getattr(image, "n_frames", 1)
    elif file_type == "xlsx":
        from openpyxl import load_workbook

        workbook = load_workbook(path, read_only=True, data_only=True)
        count = len(workbook.worksheets)
        workbook.close()
    elif file_type == "xls":
        import xlrd

        workbook = xlrd.open_workbook(path, on_demand=True)
        count = workbook.nsheets
        workbook.release_resources()
    else:
        count = 1
    return [extract_page(path, file_type, number, config) for number in range(1, count + 1)]
