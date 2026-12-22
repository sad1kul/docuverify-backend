"""Bounded PDF rendering and Tesseract invocation."""

import math
import os
import signal
import subprocess
from pathlib import Path

import pymupdf
from PIL import Image


class OcrTimeout(Exception):
    pass


def render_page_to_image(
    page, dpi: int, max_pixels: int, min_dpi: int = 100, fallback_dpi: int = 200
) -> Image.Image:
    rect = page.rect
    if rect.width <= 0 or rect.height <= 0:
        raise ValueError("page_too_large_for_safe_render")
    safe_dpi = math.floor(72 * math.sqrt(max_pixels / (rect.width * rect.height)))
    allowed_dpi = dpi if dpi <= safe_dpi else min(fallback_dpi, safe_dpi)
    if allowed_dpi < min_dpi:
        raise ValueError("page_too_large_for_safe_render")
    scale = allowed_dpi / 72
    width = math.ceil(rect.width * scale)
    height = math.ceil(rect.height * scale)
    while width * height > max_pixels and allowed_dpi >= min_dpi:
        allowed_dpi -= 1
        scale = allowed_dpi / 72
        width = math.ceil(rect.width * scale)
        height = math.ceil(rect.height * scale)
    if allowed_dpi < min_dpi:
        raise ValueError("page_too_large_for_safe_render")
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    if pixmap.width * pixmap.height > max_pixels:
        raise ValueError("page_too_large_for_safe_render")
    return Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)


def run_tesseract(
    path: Path, lang: str, timeout: int, omp_limit: int = 1
) -> tuple[str, float | None]:
    environment = os.environ.copy()
    environment["OMP_THREAD_LIMIT"] = str(omp_limit)
    process = subprocess.Popen(
        ["tesseract", str(path), "stdout", "-l", lang, "tsv"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
        start_new_session=True,
    )
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise OcrTimeout("ocr_timeout") from None
    if process.returncode:
        raise ValueError("ocr_failed")
    words, confidences = [], []
    for line in output.splitlines()[1:]:
        fields = line.split("\t")
        if len(fields) >= 12 and fields[11].strip():
            words.append(fields[11])
            try:
                value = float(fields[10])
            except ValueError:
                continue
            if 0 <= value <= 100:
                confidences.append(value / 100)
    return " ".join(words), sum(confidences) / len(confidences) if confidences else None
