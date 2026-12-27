"""Per-page digital and OCR extraction."""

import tempfile
from pathlib import Path

import pymupdf
from PIL import Image

from app.core.config import Settings
from app.services.ocr import OcrUnavailable, render_page_to_image, run_tesseract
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
        return text, confidence
    import cv2
    import numpy as np

    gray_array = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2GRAY)
    processed = cv2.threshold(gray_array, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
    with tempfile.NamedTemporaryFile(suffix=".png") as temporary:
        Image.fromarray(processed).save(temporary.name)
        text, confidence = run_tesseract(
            Path(temporary.name),
            config.ocr_language,
            config.ocr_timeout_seconds,
            config.omp_thread_limit,
        )
    return text, confidence


def _empty_or_unreadable(gray: Image.Image, config: Settings):
    pixels = __import__("numpy").asarray(gray)
    background = float(__import__("numpy").median(pixels))
    dark_ratio = float((pixels < background - 40).mean())
    if dark_ratio <= config.blank_page_ink_ratio:
        return "", None
    raise IngestionError("unreadable_page")


def _image_coverage(page) -> float:
    rect = page.rect
    page_area = max(1.0, rect.width * rect.height)
    coverage = 0.0
    for info in page.get_image_info():
        x0, y0, x1, y1 = info["bbox"]
        width = max(0.0, min(x1, rect.x1) - max(x0, rect.x0))
        height = max(0.0, min(y1, rect.y1) - max(y0, rect.y0))
        coverage += width * height
    return min(1.0, coverage / page_area)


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
            coverage = _image_coverage(page)
            has_digital_text = (
                sum(not character.isspace() for character in text) >= config.digital_text_threshold
            )
            should_ocr = coverage >= config.ocr_image_coverage_ratio or (
                not has_digital_text and coverage >= config.ocr_min_image_coverage
            )
            if should_ocr:
                image = render_page_to_image(
                    page,
                    config.ocr_render_dpi,
                    config.ocr_max_image_pixels,
                    config.ocr_min_dpi,
                    config.ocr_fallback_dpi,
                )
                try:
                    ocr_text, confidence = _ocr(image, config)
                except OcrUnavailable:
                    raise
                digital_characters = sum(not character.isspace() for character in text)
                ocr_characters = sum(not character.isspace() for character in ocr_text)
                if ocr_characters == 0 and digital_characters == 0:
                    ocr_text, confidence = _empty_or_unreadable(image.convert("L"), config)
                prefer_digital = digital_characters > 0 and (
                    ocr_characters == 0 or digital_characters >= 0.8 * ocr_characters
                )
                if not prefer_digital:
                    text = ocr_text
                    method = "ocr"
                else:
                    confidence = None
            elif not text:
                # Empty digital text alone is not proof that a content-bearing page is blank.
                # Render it and require the same positive pixel-level blankness check as OCR.
                if page.get_contents():
                    image = render_page_to_image(
                        page,
                        config.ocr_render_dpi,
                        config.ocr_max_image_pixels,
                        config.ocr_min_dpi,
                        config.ocr_fallback_dpi,
                    )
                    text, confidence = _empty_or_unreadable(image.convert("L"), config)
    else:
        with Image.open(path) as image:
            image.seek(page_number - 1)
            if image.width * image.height > config.ocr_max_image_pixels:
                raise IngestionError("page_too_large_for_safe_render")
            frame = image.copy()
            frame.load()
            text, confidence = _ocr(frame, config)
            if not text:
                text, confidence = _empty_or_unreadable(frame.convert("L"), config)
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
