"""
Build tests/fixtures/scanned_manual.pdf: a scanned-only PDF (no text layer).

A small synthetic manual is drawn as an ordinary digital PDF, then every page
is rendered to a grayscale image and placed in a new PDF as a full-page
picture, like a scanner would produce. The text is known exactly, so tests can
check what OCR recovers.

    python tests/fixtures/make_scanned_fixture.py          # rewrites the fixture

Content (2 pages, each with the running header "ACME ROOF UNIT SERVICE GUIDE"
and a footer "Page N"):
    page 1: "1. SAFETY" + body text, "2. SPECIFICATIONS" + a ruled 4x3 table
    page 2: "3. MAINTENANCE" + body text, "4. TROUBLESHOOTING" + body text
"""

from __future__ import annotations

import sys
from pathlib import Path

import pymupdf

HERE = Path(__file__).resolve().parent
OUTPUT = HERE / "scanned_manual.pdf"
DPI = 150

HEADER = "ACME ROOF UNIT SERVICE GUIDE"
TABLE = [
    ["Model", "Voltage", "Capacity"],
    ["RX100", "115V", "13500 BTU"],
    ["RX200", "115V", "15000 BTU"],
    ["RX300", "230V", "17000 BTU"],
]
PAGES = [
    [
        ("heading", "1. SAFETY"),
        ("text", "Disconnect power at the breaker before servicing the unit."),
        ("text", "Wear gloves when handling the condenser fins."),
        ("heading", "2. SPECIFICATIONS"),
        ("table", TABLE),
    ],
    [
        ("heading", "3. MAINTENANCE"),
        ("text", "Clean the return air filter every two weeks of operation."),
        ("text", "Inspect the drain tubes for blockage each season."),
        ("heading", "4. TROUBLESHOOTING"),
        ("text", "If the compressor does not start, check the capacitor."),
    ],
]


def build_digital(path: Path) -> None:
    doc = pymupdf.open()
    for number, items in enumerate(PAGES, start=1):
        page = doc.new_page()
        page.insert_text((72, 40), HEADER, fontsize=9)
        y = 90
        for kind, value in items:
            if kind == "heading":
                y += 14
                page.insert_text((72, y), value, fontsize=16, fontname="hebo")
                y += 28
            elif kind == "text":
                page.insert_text((72, y), value, fontsize=12)
                y += 22
            else:
                x0, cw, rh = 72, 140, 28
                for r, row in enumerate(value):
                    for c, text in enumerate(row):
                        cell = pymupdf.Rect(x0 + c * cw, y + r * rh, x0 + (c + 1) * cw, y + (r + 1) * rh)
                        page.draw_rect(cell, color=(0, 0, 0), width=1)
                        page.insert_text((cell.x0 + 8, cell.y0 + 19), text, fontsize=12)
                y += rh * len(value) + 24
        page.insert_text((290, 760), f"Page {number}", fontsize=9)
    doc.save(str(path))
    doc.close()


def rasterize(source: Path, output: Path, dpi: int = DPI) -> None:
    """Every page of source becomes one grayscale full-page image in output (no text layer)."""
    src = pymupdf.open(str(source))
    out = pymupdf.open()
    for page in src:
        pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
        new = out.new_page(width=page.rect.width, height=page.rect.height)
        new.insert_image(new.rect, stream=pix.tobytes("jpeg", jpg_quality=85))
    out.save(str(output), deflate=True)
    out.close()
    src.close()


def build(output: Path = OUTPUT) -> Path:
    digital = output.with_name(output.stem + "_digital.tmp.pdf")
    try:
        build_digital(digital)
        rasterize(digital, output)
    finally:
        digital.unlink(missing_ok=True)
    return output


if __name__ == "__main__":
    path = build(Path(sys.argv[1]) if len(sys.argv) > 1 else OUTPUT)
    with pymupdf.open(str(path)) as check:
        chars = sum(len(p.get_text().strip()) for p in check)
    print(f"Wrote {path} ({path.stat().st_size // 1024} KB, {len(PAGES)} pages, text-layer characters: {chars})")
