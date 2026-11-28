"""
Table fidelity for the Dexter catalog (layer 2 of tests/dexter-ocr-test-plan.md).

Scores each ground-truth table in tests/dexter-ground-truth/tables.yaml at three
stages, so it is clear where values are lost:

    extracted   what the pipeline's table extractor returns for the page
    filtered    what is left after TextChunker.is_meaningful_table (the junk filter)
    stored      the table chunks for that page in the live Chroma collection

    python tests/dexter_tables.py                     # writes tests/results/dexter/baseline/tables.json
    python tests/dexter_tables.py --label ocr-1
    python tests/dexter_tables.py --compare baseline ocr-1

Metrics per table and stage:
    found          at least one ground-truth row is fully present in some piece
    fragments      pieces on the page holding at least one ground-truth row (1 is ideal)
    row_recall     share of ground-truth rows whose cells all appear, in order, in one row
    cell_accuracy  share of ground-truth cells present in the best-matching row (a row
                   must match at least half its cells, and at least 2, to earn credit)
    header_kept    the piece holding the most rows also holds the column headers
                   (skipped when the page prints no header row)
    section_ok     (stored only) the chunk's Section heading is printed on its page or the one before

Cells are compared after lower-casing, collapsing whitespace and unifying quote and
dash characters. A cell must match a whole extracted cell; values merged into one
cell or split across cells count as lost.

The 'extracted' stage scores the configured TABLE_EXTRACTOR (Docling by default,
read from the ingestion cache). The parts of a split table are joined back into
one piece for the 'stored' stage, and two splitting checks run on every split
table of the document:
    header_repeated  every piece carries all of the table's header rows
    no_row_cut       no row is divided between pieces (joined bodies equal the table)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pymupdf  # noqa: E402
import yaml  # noqa: E402

from src.config import load_config  # noqa: E402
from src.ingestion.tools import (  # noqa: E402
    ChromaVectorStore, DoclingConverter, DoclingTableExtractor, TableExtractor, TextChunker,
)

GROUND_TRUTH = ROOT / "tests" / "dexter-ground-truth" / "tables.yaml"
RESULTS = ROOT / "tests" / "results" / "dexter"
STAGES = ("extracted", "filtered", "stored")
METRICS = ("found", "fragments", "row_recall", "cell_accuracy", "header_kept")


def norm(text) -> str:
    text = str(text or "")
    text = text.replace("”", '"').replace("“", '"').replace("″", '"').replace("''", '"')
    text = text.replace("–", "-").replace("−", "-").replace("—", "-")
    return re.sub(r"\s+", " ", text).strip().lower()


# --- Pieces: each is a list of rows, each row a list of normalised cells ------

def extractor_name(config) -> str:
    return "Docling (DoclingTableExtractor)" if config.table_extractor == "docling" else "pdfplumber (TableExtractor)"


def extract_pieces(pdf_path: Path, config=None) -> list:
    """
    The pipeline's configured table extractor (TABLE_EXTRACTOR, default Docling). Returns TableData objects.

    Docling reads the conversion cached by ingestion (DOCLING_CACHE_DIR), so this is fast after ingesting.
    """
    if config is not None and config.table_extractor == "docling":
        converter = DoclingConverter(cache_dir=config.docling_cache_dir, table_mode=config.table_structure_mode)
        return DoclingTableExtractor(converter).extract_tables_from_pdf(pdf_path)
    return TableExtractor().extract_tables_from_pdf(pdf_path)


def rows_from_raw(raw: list[list]) -> list[list[str]]:
    return [[norm(cell) for cell in row] for row in raw if row]


def rows_from_markdown(chunk_text: str) -> list[list[str]]:
    """Parse a stored table chunk. A cell with a newline continues on the next line."""
    rows: list[str] = []
    for line in chunk_text.split("\n"):
        if line.startswith("|"):
            if not re.match(r"^\|(-{3}\|)+$", line.strip()):
                rows.append(line)
        elif rows:
            rows[-1] += " " + line
    return [[norm(cell) for cell in row.strip().strip("|").split("|")] for row in rows]


def stored_chunks(config, filename: str) -> list[dict]:
    """Every stored table chunk of the document: text, metadata and parsed rows."""
    store = ChromaVectorStore(config.chroma_persist_directory, config.chroma_collection_name)
    store.initialize_collection()
    data = store.collection.get(
        where={"$and": [{"source_filename": {"$eq": filename}}, {"chunk_type": {"$eq": "table"}}]},
        include=["documents", "metadatas"],
    )
    return [{"text": doc, "meta": meta, "rows": rows_from_markdown(doc)}
            for doc, meta in zip(data["documents"], data["metadatas"])]


def stored_pieces(chunks: list[dict]) -> dict[int, list[dict]]:
    """
    Stored tables per page. The parts of a split table (same table_id) are
    joined back into one piece: the first part's rows, then every later
    part's rows without the repeated header rows.
    """
    tables: dict[tuple, list[dict]] = {}
    for c in chunks:
        meta = c["meta"]
        key = (int(meta["page_number"]), meta.get("table_id") or f"seq{meta['chunk_sequence']}")
        tables.setdefault(key, []).append(c)
    by_page: dict[int, list[dict]] = {}
    for (page, _), parts in sorted(tables.items()):
        parts.sort(key=lambda c: c["meta"].get("table_part", 1))
        header = common_prefix([p["rows"] for p in parts]) if len(parts) > 1 else 0
        rows = parts[0]["rows"] + [row for p in parts[1:] for row in p["rows"][header:]]
        by_page.setdefault(page, []).append({"rows": rows, "section": parts[0]["meta"].get("section_path", "")})
    return by_page


def common_prefix(row_lists: list[list[list[str]]]) -> int:
    """Number of leading rows every list shares (the repeated header rows of split parts)."""
    n = 0
    while all(len(rows) > n for rows in row_lists) and all(rows[n] == row_lists[0][n] for rows in row_lists):
        n += 1
    return n


def splitting_metrics(chunks: list[dict], extracted: list) -> dict:
    """
    Checks on every split table of the document, against the extractor's own table:

        header_repeated  every piece starts with exactly the table's header rows
        no_row_cut       the pieces' body rows, joined, equal the table's body rows
                         (each row whole, in order, none lost or duplicated)
    """
    by_id = {f"p{t.page + 1}_t{t.page_position}": t for t in extracted if TextChunker.is_meaningful_table(t)}
    split: dict[str, list[dict]] = {}
    for c in chunks:
        if c["meta"].get("table_parts", 1) > 1:
            split.setdefault(c["meta"]["table_id"], []).append(c)
    header_ok, rows_ok, failures = 0, 0, []
    for table_id, parts in sorted(split.items()):
        parts.sort(key=lambda c: c["meta"]["table_part"])
        table = by_id.get(table_id)
        if table is None:
            failures.append(f"{table_id}: no extracted table with this id")
            continue
        truth = rows_from_raw(table.raw_data)
        header, body = truth[:table.header_rows], truth[table.header_rows:]
        if all(p["rows"][:len(header)] == header for p in parts):
            header_ok += 1
        else:
            failures.append(f"{table_id}: header rows not repeated on every piece")
        joined = [row for p in parts for row in p["rows"][len(header):]]
        if joined == body:
            rows_ok += 1
        else:
            failures.append(f"{table_id}: body rows differ from the extracted table")
    sizes = [len(c["text"]) for c in chunks]
    return {
        "table_chunks": len(chunks),
        "split_tables": len(split),
        "header_repeated": f"{header_ok}/{len(split)}",
        "no_row_cut": f"{rows_ok}/{len(split)}",
        "largest_table_chunk": max(sizes, default=0),
        "failures": failures,
    }


# --- Scoring ----------------------------------------------------------------

def ordered_matches(expected: list[str], row: list[str]) -> int:
    """How many expected cells appear in `row`, in order (greedy)."""
    count, start = 0, 0
    for cell in expected:
        for i in range(start, len(row)):
            if row[i] == cell:
                count += 1
                start = i + 1
                break
    return count


def header_like(row: list[str], columns: list[str]) -> bool:
    names = {norm(c) for c in columns} | {norm(c).split(" ")[-1] for c in columns}
    cells = [c for c in row if c]
    return bool(cells) and sum(c in names for c in cells) / len(cells) >= 0.5


def score(table: dict, pieces: list[list[list[str]]]) -> dict:
    truth = [[norm(c) for c in row] for row in table["rows"]]
    total_cells = sum(len(r) for r in truth)
    rows_full = 0
    cells_ok = 0
    rows_per_piece = [0] * len(pieces)
    for expected in truth:
        best_cells = 0
        full_in = None
        # A piece row is credited only if it matches at least half of the expected
        # cells (and at least 2), so a stray "B" in a header row earns nothing, but a
        # row that lost one merged cell (blank start angle) still earns its other cells.
        needed = max(2, (len(expected) + 1) // 2)
        for p_idx, piece in enumerate(pieces):
            for row in piece:
                # A filled-in first cell that differs from the expected key means a
                # different row (e.g. tire 20.5X8.0-10 shares many values with 4.80-12).
                if row and row[0] and row[0] != expected[0]:
                    continue
                n = ordered_matches(expected, row)
                if n < needed:
                    continue
                best_cells = max(best_cells, n)
                if n == len(expected) and full_in is None:
                    full_in = p_idx
        cells_ok += best_cells
        if full_in is not None:
            rows_full += 1
            rows_per_piece[full_in] += 1

    fragments = sum(1 for n in rows_per_piece if n)
    header_kept = None
    if table.get("header_printed", True):
        header_kept = False
        if fragments:
            main = pieces[max(range(len(pieces)), key=lambda i: rows_per_piece[i])]
            header_kept = any(header_like(row, table["columns"]) for row in main)
    return {
        "found": rows_full > 0,
        "fragments": fragments,
        "row_recall": round(rows_full / len(truth), 3),
        "cell_accuracy": round(cells_ok / total_cells, 3),
        "header_kept": header_kept,
        "pieces_on_page": len(pieces),
    }


def section_ok(sections: list[str], page: int, page_text: list[str]) -> bool | None:
    if not sections:
        return None
    window = page_text[max(page - 2, 0): page]
    for raw in sections:
        last = [p.strip() for p in raw.split(">") if p.strip()]
        if last and any(norm(last[-1]) in text for text in window):
            return True
    return False


# --- Run --------------------------------------------------------------------

def run(label: str) -> Path:
    spec = yaml.safe_load(GROUND_TRUTH.read_text())
    filename = spec.get("file", "Dexter Trailer Catalog V1-24 p1-100.pdf")
    pdf_path = next((ROOT / "documents").rglob(filename), None)
    if pdf_path is None:
        sys.exit(f"Cannot find {filename} under documents/")
    config = load_config()
    page_text = [norm(p.get_text()) for p in pymupdf.open(pdf_path)]

    extracted = extract_pieces(pdf_path, config)
    chunks = stored_chunks(config, filename)
    stored = stored_pieces(chunks)

    results = []
    for table in spec["tables"]:
        page = table["page"]
        on_page = [t for t in extracted if t.page + 1 == page]
        stages = {
            "extracted": [rows_from_raw(t.raw_data) for t in on_page],
            "filtered": [rows_from_raw(t.raw_data) for t in on_page if TextChunker.is_meaningful_table(t)],
            "stored": [p["rows"] for p in stored.get(page, [])],
        }
        entry = {"id": table["id"], "page": page, "verified": bool(table.get("verified")),
                 "rows": len(table["rows"]), "stages": {s: score(table, pcs) for s, pcs in stages.items()}}
        entry["stages"]["stored"]["section_ok"] = section_ok(
            [p["section"] for p in stored.get(page, [])], page, page_text)
        results.append(entry)

    result = {
        "label": label,
        "file": filename,
        "created": datetime.now().isoformat(timespec="seconds"),
        "extractor": extractor_name(config),
        "summary": summarize(results),
        "splitting": splitting_metrics(chunks, extracted),
        "tables": results,
    }
    out = RESULTS / label / "tables.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False))
    print_report(result)
    print(f"\nWrote {out.relative_to(ROOT)}")
    return out


def summarize(results: list[dict]) -> dict:
    """Averages per stage, over all tables and over verified tables only."""
    def agg(rows: list[dict]) -> dict:
        out = {}
        for stage in STAGES:
            s = [r["stages"][stage] for r in rows]
            if not s:
                continue
            headers = [x["header_kept"] for x in s if x["header_kept"] is not None]
            out[stage] = {
                "found": sum(x["found"] for x in s),
                "tables": len(s),
                "mean_row_recall": round(sum(x["row_recall"] for x in s) / len(s), 3),
                "mean_cell_accuracy": round(sum(x["cell_accuracy"] for x in s) / len(s), 3),
                "mean_fragments_when_found": round(
                    sum(x["fragments"] for x in s if x["found"]) / max(sum(x["found"] for x in s), 1), 2),
                "header_kept": f"{sum(headers)}/{len(headers)}",
            }
        return out
    return {"all": agg(results), "verified": agg([r for r in results if r["verified"]])}


def print_report(result: dict) -> None:
    print(f"Table fidelity '{result['label']}' ({result['extractor']})\n")
    print(f"{'table':30} {'stage':9} {'found':>5} {'frag':>4} {'rows':>6} {'cells':>6} {'header':>6} {'section':>7}")
    for t in result["tables"]:
        mark = "" if t["verified"] else " *"
        for stage in STAGES:
            s = t["stages"][stage]
            header = "-" if s["header_kept"] is None else ("yes" if s["header_kept"] else "no")
            section = {None: "-", True: "ok", False: "stale"}[s.get("section_ok")] if stage == "stored" else ""
            name = (t["id"] + mark) if stage == "extracted" else ""
            print(f"{name:30} {stage:9} {'yes' if s['found'] else 'no':>5} {s['fragments']:>4} "
                  f"{s['row_recall']:>6.0%} {s['cell_accuracy']:>6.0%} {header:>6} {section:>7}")
    print("\n* = not yet verified against the page image")
    for group in ("all", "verified"):
        print(f"\nSummary ({group} tables):")
        for stage, s in result["summary"][group].items():
            print(f"  {stage:9} found {s['found']}/{s['tables']}  row recall {s['mean_row_recall']:.0%}  "
                  f"cell accuracy {s['mean_cell_accuracy']:.0%}  fragments {s['mean_fragments_when_found']}  "
                  f"header kept {s['header_kept']}")
    split = result.get("splitting")
    if split:
        print(f"\nSplitting (all stored tables): {split['table_chunks']} table chunks, "
              f"{split['split_tables']} tables split, header repeated {split['header_repeated']}, "
              f"no row cut {split['no_row_cut']}, largest chunk {split['largest_table_chunk']} chars")
        for failure in split["failures"]:
            print(f"  FAIL {failure}")


def compare(old_label: str, new_label: str) -> None:
    old = json.loads((RESULTS / old_label / "tables.json").read_text())
    new = json.loads((RESULTS / new_label / "tables.json").read_text())
    print(f"Table fidelity '{old_label}' -> '{new_label}'\n")
    for group in ("all", "verified"):
        print(f"Summary ({group} tables):")
        for stage in STAGES:
            a, b = old["summary"][group].get(stage), new["summary"][group].get(stage)
            if not a or not b:
                continue
            print(f"  {stage:9} found {a['found']}->{b['found']}  "
                  f"row recall {a['mean_row_recall']:.0%}->{b['mean_row_recall']:.0%}  "
                  f"cells {a['mean_cell_accuracy']:.0%}->{b['mean_cell_accuracy']:.0%}  "
                  f"header {a['header_kept']}->{b['header_kept']}")
    a, b = old.get("splitting"), new.get("splitting")
    if b:
        print(f"\nSplitting: {b['split_tables']} tables split, header repeated {b['header_repeated']}, "
              f"no row cut {b['no_row_cut']}, largest table chunk "
              f"{a['largest_table_chunk'] if a else '?'} -> {b['largest_table_chunk']} chars")
    print("\nStored stage per table (row recall / cell accuracy):")
    before = {t["id"]: t for t in old["tables"]}
    for t in new["tables"]:
        a = before.get(t["id"], {}).get("stages", {}).get("stored")
        b = t["stages"]["stored"]
        if a:
            print(f"  {t['id']:30} {a['row_recall']:.0%}/{a['cell_accuracy']:.0%} -> "
                  f"{b['row_recall']:.0%}/{b['cell_accuracy']:.0%}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Score Dexter table extraction against ground truth.")
    parser.add_argument("--label", default="baseline", help="results folder name (default: baseline)")
    parser.add_argument("--compare", nargs=2, metavar=("OLD", "NEW"), help="compare two saved results")
    args = parser.parse_args()
    if args.compare:
        compare(*args.compare)
    else:
        run(args.label)
    return 0


if __name__ == "__main__":
    sys.exit(main())
