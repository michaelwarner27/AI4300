"""
A/B comparison of the two table extractors (pdfplumber vs Docling) on the PDFs in documents/.

For each PDF it prints:
    - tables found by each extractor, and how many the junk filter keeps
    - for tables both extractors find (same page, overlapping boxes): whether
      layout analysis gives them the same section path. Equal paths show the
      Docling bbox conversion is right.
    - whether the detected headings change when Docling's table regions are
      used (lines inside a table are never headings)

    python tests/compare_tables.py                         # summary of every PDF
    python tests/compare_tables.py --doc Dometic --markdown  # also print both extractors' tables
    python tests/compare_tables.py --json out.json         # save the per-document results

Docling conversions are cached in DOCLING_CACHE_DIR (default ./.docling_cache),
so the first run is slow (seconds per page on CPU) and later runs are fast.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pymupdf  # noqa: E402

from src.data_models import TableData  # noqa: E402
from src.ingestion.layout import analyze_document  # noqa: E402
from src.ingestion.tools import (  # noqa: E402
    DiagramExtractor, DoclingConverter, DoclingTableExtractor, TableExtractor, TextChunker,
)

DOCS = ROOT / "documents"


def overlap(a: tuple, b: tuple) -> float:
    """Intersection area over the smaller box's area."""
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    smaller = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return (x1 - x0) * (y1 - y0) / smaller if smaller > 0 else 0.0


def analyze(pdf: Path, tables: list[TableData], diagram_dir: Path) -> list:
    """Run layout analysis with these tables; fills table.heading_path. Returns the headings."""
    diagrams = DiagramExtractor(diagram_dir).extract_all_diagrams(pdf)
    with pymupdf.open(pdf) as mu_doc:
        analysis = analyze_document(mu_doc, diagrams=diagrams, tables=tables)
    return [(h.page, h.level, h.text) for h in analysis.headings]


def compare_document(pdf: Path, docling: DoclingTableExtractor, diagram_dir: Path, show_markdown: bool) -> dict:
    plumber_all = TableExtractor().extract_tables_from_pdf(pdf)
    started = time.monotonic()
    docling_all = docling.extract_tables_from_pdf(pdf)
    docling_seconds = time.monotonic() - started
    plumber = [t for t in plumber_all if TextChunker.is_meaningful_table(t)]
    dl = [t for t in docling_all if TextChunker.is_meaningful_table(t)]

    headings_plumber = analyze(pdf, plumber, diagram_dir)
    headings_docling = analyze(pdf, dl, diagram_dir)
    lost = [h for h in headings_plumber if h not in headings_docling]
    gained = [h for h in headings_docling if h not in headings_plumber]

    matches = []
    for p in plumber:
        best = max(
            (d for d in dl if d.page == p.page and p.bbox and d.bbox),
            key=lambda d: overlap(p.bbox, d.bbox), default=None,
        )
        if best is not None and overlap(p.bbox, best.bbox) >= 0.5:
            matches.append({
                "page": p.page + 1,
                "pdfplumber_path": " > ".join(p.heading_path),
                "docling_path": " > ".join(best.heading_path),
                "same": p.heading_path == best.heading_path,
            })

    result = {
        "document": pdf.relative_to(DOCS).as_posix(),
        "pdfplumber": {"extracted": len(plumber_all), "kept": len(plumber)},
        "docling": {"extracted": len(docling_all), "kept": len(dl), "seconds": round(docling_seconds, 1)},
        "matched_tables": len(matches),
        "section_path_equal": sum(m["same"] for m in matches),
        "section_path_diffs": [m for m in matches if not m["same"]],
        "headings_lost": lost,
        "headings_gained": gained,
    }

    if show_markdown:
        pages = sorted({t.page for t in plumber_all + docling_all})
        for page in pages:
            print(f"\n  ===== {result['document']} page {page + 1} =====")
            for name, tables in (("pdfplumber", plumber_all), ("docling", docling_all)):
                for t in (t for t in tables if t.page == page):
                    kept = "kept" if TextChunker.is_meaningful_table(t) else "dropped"
                    print(f"\n  --- {name} #{t.page_position} ({t.row_count}x{t.col_count}, {kept}, "
                          f"section: {' > '.join(t.heading_path) or '-'})")
                    print("\n".join("    " + line for line in t.content.split("\n")))
    return result


def print_summary(r: dict) -> None:
    p, d = r["pdfplumber"], r["docling"]
    line = (f"{r['document'][:60]:60}  plumber {p['extracted']:>3}->{p['kept']:<3} docling {d['extracted']:>3}->"
            f"{d['kept']:<3} ({d['seconds']:>5.1f}s)  paths {r['section_path_equal']}/{r['matched_tables']}")
    if r["headings_lost"] or r["headings_gained"]:
        line += f"  headings -{len(r['headings_lost'])} +{len(r['headings_gained'])}"
    print(line)
    for diff in r["section_path_diffs"]:
        print(f"      p{diff['page']}: pdfplumber '{diff['pdfplumber_path']}' vs docling '{diff['docling_path']}'")
    for h in r["headings_lost"]:
        print(f"      heading lost:   p{h[0] + 1} L{h[1]} {h[2]!r}")
    for h in r["headings_gained"]:
        print(f"      heading gained: p{h[0] + 1} L{h[1]} {h[2]!r}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--doc", help="only PDFs whose path contains this text")
    parser.add_argument("--markdown", action="store_true", help="print both extractors' tables")
    parser.add_argument("--json", help="write the per-document results to this file")
    parser.add_argument("--mode", default=os.getenv("TABLE_STRUCTURE_MODE", "accurate"), help="accurate or fast")
    args = parser.parse_args()

    os.chdir(ROOT)
    pdfs = sorted(p for p in DOCS.rglob("*") if p.suffix.lower() == ".pdf")
    if args.doc:
        pdfs = [p for p in pdfs if args.doc.lower() in p.as_posix().lower()]
    cache_dir = os.getenv("DOCLING_CACHE_DIR", "./.docling_cache")
    docling = DoclingTableExtractor(DoclingConverter(cache_dir=cache_dir, table_mode=args.mode))

    import tempfile
    results = []
    with tempfile.TemporaryDirectory(prefix="compare_tables_") as diagram_dir:
        for pdf in pdfs:
            try:
                r = compare_document(pdf, docling, Path(diagram_dir), args.markdown)
            except Exception as e:  # one bad PDF must not stop the comparison
                print(f"{pdf.name}: FAILED ({e})")
                continue
            results.append(r)
            print_summary(r)

    total = {
        "documents": len(results),
        "pdfplumber_extracted": sum(r["pdfplumber"]["extracted"] for r in results),
        "pdfplumber_kept": sum(r["pdfplumber"]["kept"] for r in results),
        "docling_extracted": sum(r["docling"]["extracted"] for r in results),
        "docling_kept": sum(r["docling"]["kept"] for r in results),
        "docling_seconds": round(sum(r["docling"]["seconds"] for r in results), 1),
        "matched_tables": sum(r["matched_tables"] for r in results),
        "section_path_equal": sum(r["section_path_equal"] for r in results),
        "documents_with_heading_changes": sum(1 for r in results if r["headings_lost"] or r["headings_gained"]),
    }
    print("\nTOTAL", json.dumps(total))
    if args.json:
        Path(args.json).write_text(json.dumps({"total": total, "documents": results}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
