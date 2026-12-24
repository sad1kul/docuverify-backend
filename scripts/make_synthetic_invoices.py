"""Create three synthetic digital invoices for local smoke testing."""

from pathlib import Path

import pymupdf

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "var" / "smoke"

INVOICES = (
    ("invoice-clean.pdf", "Northwind Paper Co.", "NW-2026-001", "100.00", "15.00", "115.00"),
    (
        "invoice-totals-mismatch.pdf",
        "Harbor Office Supply",
        "HOS-2026-042",
        "200.00",
        "30.00",
        "245.00",
    ),
    (
        "invoice-duplicate-different-total.pdf",
        "Northwind Paper Co.",
        "NW-2026-001",
        "100.00",
        "15.00",
        "125.00",
    ),
)


def create_invoice(
    path: Path, supplier: str, number: str, subtotal: str, tax: str, total: str
) -> None:
    document = pymupdf.open()
    page = document.new_page(width=595, height=842)
    content = [
        "SYNTHETIC INVOICE — FOR LOCAL TESTING ONLY",
        f"Supplier: {supplier}",
        f"Invoice number: {number}",
        "Invoice date: 2026-12-24",
        "Currency: USD",
        f"Subtotal: {subtotal}",
        f"Tax: {tax}",
        f"Total: {total}",
    ]
    for index, line in enumerate(content):
        page.insert_text((60, 80 + index * 36), line, fontsize=13)
    document.save(path)
    document.close()


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for name, *fields in INVOICES:
        create_invoice(OUTPUT / name, *fields)
        print(f"Created {OUTPUT / name}")


if __name__ == "__main__":
    main()
