from io import BytesIO
from pathlib import Path

import pymupdf
import xlwt
from openpyxl import Workbook
from PIL import Image, ImageDraw


def pdf_bytes(pages=1, encrypted=False, user_password="synthetic-reader"):
    with pymupdf.open() as pdf:
        for _ in range(pages):
            pdf.new_page(width=72, height=72)
        kwargs = {}
        if encrypted:
            kwargs = {
                "encryption": pymupdf.PDF_ENCRYPT_AES_256,
                "owner_pw": "synthetic-owner",
                "user_pw": user_password,
            }
        return pdf.tobytes(**kwargs)


def image_bytes(kind="PNG", frames=1, size=(4, 4)):
    stream = BytesIO()
    images = [Image.new("RGB", size, color="white") for _ in range(frames)]
    if size[0] >= 100 and size[1] >= 50:
        for image in images:
            ImageDraw.Draw(image).text((20, 50), "Invoice 123456 Total 987.65", fill="black")
    try:
        images[0].save(stream, format=kind, save_all=frames > 1, append_images=images[1:])
        return stream.getvalue()
    finally:
        for image in images:
            image.close()


def workbook_bytes(kind="xlsx"):
    stream = BytesIO()
    if kind == "xlsx":
        workbook = Workbook()
        workbook.active.title = "First"
        workbook.create_sheet("Second")
        workbook.active.append(["name", "value"])
        workbook.save(stream)
        workbook.close()
    else:
        workbook = xlwt.Workbook()
        workbook.add_sheet("First").write(0, 0, "synthetic")
        workbook.add_sheet("Second")
        workbook.save(stream)
    return stream.getvalue()


def formats():
    return {
        "pdf": (pdf_bytes(2), 2),
        "jpg": (image_bytes("JPEG", size=(600, 200)), 1),
        "png": (image_bytes(size=(600, 200)), 1),
        "tiff": (image_bytes("TIFF", frames=2, size=(600, 200)), 2),
        "xlsx": (workbook_bytes(), 2),
        "xls": (workbook_bytes("xls"), 2),
        "csv": (b"name,value\nsynthetic,1\n", 1),
    }


def put(path: Path, data: bytes):
    path.write_bytes(data)
    return path
