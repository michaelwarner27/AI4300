# Task: Integrate Docling into the HaRVey ingestion pipeline

## Context

HaRVey's ingestion pipeline is a LangGraph pipeline (see `requirements/ingestion.md`): `load_documents → parse_documents → extract_metadata → chunk_text → generate_embeddings → store_vectors`. Parsing currently uses pypdf (fallback text), pdfplumber (tables) and PyMuPDF (diagrams, layout). `src/ingestion/layout.py` holds custom layout analysis (`TextRepair`, `DocumentLayout`, `FontHeadingDetector`, `analyze_document`).

Goal: add [Docling](https://github.com/docling-project/docling) (MIT license) to **(1) improve table extraction** and **(2) add OCR for scanned PDFs**. Keeping tables intact is the top priority.

This is an **addition, not a rewrite**. Keep everything not listed below as-is.

## Do NOT change

- `FontHeadingDetector`, heading levels, column-aware reading order, header/footer removal (tuned to this corpus; Docling's heading levels are weaker)
- `TextRepair` (shifted-by-29 font decoding). Docling reads the same broken text layer and won't fix it
- PyMuPDF diagram extraction and captions
- `chunk_text` / `TextChunker` (section lines, diagram refs, part numbers, text splitting). **One exception:** `TextChunker.chunk_tables` gains table splitting (Phase 1, task 7). Do NOT use Docling's HybridChunker
- Embedding, Chroma storage, change detection, `manage_documents.py`

Before writing code, read `src/data_models.py` (`TableData`, `ParsedDocument`), `src/ingestion/tools.py` (`TableExtractor`, `PDFParser`), `src/ingestion/nodes.py` and `src/ingestion/layout.py`. Match the existing field names and conventions. Don't guess them.

---

## Phase 1: Replace pdfplumber table extraction with Docling (TableFormer)

### Tasks

1. Add `docling` to dependencies and pin the version (the API changes often).
2. In `src/ingestion/tools.py`, add `DoclingTableExtractor` with the same interface and return type as the existing `TableExtractor` (`list[TableData]`). `extract_metadata` and `chunk_text` must not need changes.
   - Pipeline options: `PdfPipelineOptions(do_ocr=False, do_table_structure=True)`, `table_structure_options.mode = TableFormerMode.ACCURATE`, `table_structure_options.do_cell_matching = True`.
   - For each `table` in `doc.tables`:
     - page: `table.prov[0].page_no` (already 1-indexed, same as the pipeline)
     - bbox: **convert to top-left origin in PDF points** with `prov.bbox.to_top_left_origin(page_height=doc.pages[page_no].size.height)`. Docling often uses a bottom-left origin. `extract_metadata` assigns `heading_path` from table position in PyMuPDF (top-left) coordinates, so a wrong origin silently attaches tables to the wrong sections.
     - markdown: `table.export_to_markdown(doc=doc)`
     - Fill any other `TableData` fields (rows/cells) from `table.export_to_dataframe(doc=doc)` or `table.data` as needed. If the installed version's signatures differ (`doc=` argument), adapt.
   - A table spanning several pages may have several `prov` entries. Use the first for page and bbox, and log a note. Don't build cross-page merging.
3. Add config `TABLE_EXTRACTOR=docling|pdfplumber` in `src/config.py` and `.env` (default `docling`), and select the extractor in `parse_documents`. Keep the pdfplumber path working for A/B comparison.
4. Keep the existing junk-table filter (≥2 rows, ≥2 cols, ≥6 filled cells, ≥60% filled), but log how many Docling tables it drops so it can be relaxed later if needed.
5. **Cache Docling results.** Docling is slow on CPU (seconds per page in ACCURATE mode). Save each converted `DoclingDocument` as JSON (e.g. `.docling_cache/{file_hash}.json`) and reload it when the hash matches. Use one conversion per document for everything Docling is used for, Phase 2 included.
6. Add `parser_version` (e.g. a constant like `"docling-tables-v1"`) to chunk metadata. Change detection should treat a document as changed when its stored `parser_version` differs from the current one, so parser upgrades trigger re-ingestion without `ENABLE_CHANGE_DETECTION=false`.
7. **Split large tables, repeating the header on every piece.** Today every table is one chunk whatever its size. Docling returns whole tables instead of pdfplumber's fragments, so some will be much larger than text chunks. Change `TextChunker.chunk_tables`:
   - **Size limit.** Add config `TABLE_CHUNK_SIZE` (characters, default `CHUNK_SIZE`). A table whose full chunk, prefix lines included, fits in the limit stays one chunk, exactly as today.
   - **Split only at row boundaries.** Never cut a row in half. A single row longer than the limit becomes its own piece, over the limit, and is logged.
   - **Repeat the header on every piece.** "Header" means all header rows, including multi-level headers like the Torflex tables' `START ANGLE / 45° DOWN …` row above `TIRE | H | B | C …`. Take the header rows from the Docling table structure (column-header cells), not by assuming one header line. Each piece is a valid markdown table on its own: header, separator, then its rows.
   - **Piece format.** Each piece keeps the existing prefix lines (`Table from {file}, page N:` and `Section:`). Add a `Table part i of n (rows a–b of total):` line after them so the LLM knows it is reading part of a table.
   - **Metadata.** Store `table_id` (stable within the document, e.g. `p{page}_t{index}`), `table_part` and `table_parts` on every table chunk, unsplit tables included (`1` / `1`). This lets the query side fetch the rest of a table.
   - **Query side.** Check that `_add_neighbors` / `read_section` bring in the other parts of a split table when one part is retrieved (same section, adjacent `chunk_sequence`). If they don't, add a small step to fetch sibling parts by `table_id`. Keep it minimal.
   - **Both extractors.** Splitting applies whatever the extractor is (`TABLE_EXTRACTOR=pdfplumber` included), so the A/B comparison stays fair.

### Acceptance criteria

- Table chunks keep the existing format (`Table from {file}, page N:` / `Section:` line / markdown table). Tables within `TABLE_CHUNK_SIZE` are one chunk.
- Larger tables are split at row boundaries only. Every piece repeats all header rows, carries the `Table part i of n` line, and has `table_id` / `table_part` / `table_parts` metadata. No row is divided between pieces. Add unit checks for this to `tests/verify_ingestion.py`: a synthetic table with a two-row header, split into 3 parts.
- **Multi-line cells no longer break Markdown rows.** For example, the Dometic manual's page 7 "Unit Data" table must give one row per line, with cells like `Nominal Capacity (BTU HR) Cooling` on a single line.
- Table `section_path` values match what the pdfplumber path gives for the same tables (proves the bbox conversion is right).
- `tables_extracted` count is reported. Add a comparison script or `tests/verify_ingestion.py --tables` flag that prints, per document, table counts and the Markdown from both extractors side by side.
- Existing tests pass.

### Measuring Phase 1 against the baseline

A baseline for a table-heavy catalog was recorded before this work. Read `tests/results/dexter/baseline/README.md` (results and "what should change") and `tests/dexter-ocr-test-plan.md` (method) first.

- **Point the table test at the new extractor.** In `tests/dexter_tables.py`, update `extract_pieces()` so the "extracted" stage scores the Docling output.
- **Add the two splitting metrics** reserved in the test plan to `dexter_tables.py`: *header repeated* (every piece of a split table carries all its header rows) and *no row cut in half*.
- **After re-ingesting the catalog**, run every layer with `--label ocr-1`, then compare:

  ```bash
  python tests/dexter_snapshot.py  --label ocr-1 && python tests/dexter_snapshot.py  --compare baseline ocr-1
  python tests/dexter_tables.py    --label ocr-1 && python tests/dexter_tables.py    --compare baseline ocr-1
  python tests/dexter_retrieval.py --label ocr-1 && python tests/dexter_retrieval.py --compare baseline ocr-1
  python tests/test_queries.py --only DX --repeat 3
  python tests/test_queries.py --repeat 1      # the whole suite, to check the RV manuals didn't get worse
  ```

- **Expected:** stored-table row recall well above the baseline's 9%, header-only stored tables near zero, and no regressions in ordinary DX cases or other groups.
- **Not expected:** gains in page tags and section paths. Those come from the separate page-tag and heading issues, not this phase.

---

## Phase 2: OCR path for scanned PDFs

Today a scanned PDF gives no pypdf text and no layout text. `analyze_document` can't help, because it depends on PyMuPDF font size and bold, which OCR text doesn't have. So scanned content needs its own path that produces the **same section structure** `chunk_text` already consumes.

### Tasks

1. In `parse_documents`, detect scanned pages: pages where the PyMuPDF/pypdf text layer is empty or below a small threshold (e.g. < 20 non-whitespace characters) but the page has images. Store a per-page `needs_ocr` flag. Make the threshold configurable.
2. Add config `ENABLE_OCR=true` and `OCR_ENGINE=easyocr` (Docling supports EasyOCR, Tesseract, RapidOCR. Default to whichever installs cleanly, and document the choice).
3. For documents with any `needs_ocr` pages, run Docling with `do_ocr=True` (reuse the cache from Phase 1; the cache key must include OCR settings so OCR and non-OCR conversions don't collide).
4. For `needs_ocr` pages, build sections from the Docling document instead of `analyze_document`:
   - Walk items in reading order (`doc.iterate_items()`), restricted to those pages.
   - Items labeled `section_header` (and `title`) start new sections. Docling's heading levels are unreliable, so use a flat heading path (one level), or level 2 under the current top-level heading if the digital pages give one.
   - Drop `page_header` / `page_footer` items.
   - Text, list items and captions go into the section body.
   - Tables on OCR'd pages come from the same Docling conversion (Phase 1 logic).
   - Output the same section objects/fields that `analyze_document` produces (text, heading path, pages), so `chunk_text` is unchanged.
5. Documents with both digital and scanned pages: digital pages keep the existing layout path, and scanned pages use the Docling path. Merge sections in page order.
6. Record in chunk metadata whether a chunk came from OCR (e.g. `text_source="ocr"|"pdf"`) for debugging and filtering.
7. **Optional, behind a flag (`OCR_ON_TEXTREPAIR_FAILURE=false`):** when `TextRepair` can't decode a page's text, OCR that page with `force_full_page_ocr=True` and use the OCR text instead.

### Acceptance criteria

- A scanned-only PDF (add one to test fixtures) produces text chunks with page numbers, `Section:` lines and table chunks.
- Digital PDFs give **identical** chunks to before (except table improvements from Phase 1). Verify with `python tests/verify_ingestion.py --headings` before and after.
- OCR is skipped entirely for documents with no `needs_ocr` pages (no performance cost for digital PDFs).

---

## Phase 3: Out of scope for now

Do not implement. Later, compare Docling's picture detection and heading detection against the current PyMuPDF/`FontHeadingDetector` output, and switch only where Docling clearly wins.

## General

- Follow existing conventions: synchronous code, full type hints, skip-and-continue error handling (Docling failures for a document fall back to the pdfplumber/pypdf path, are logged and added to `state.errors`, and don't stop the pipeline), high-level logging only.
- Update the ingestion doc: architecture diagram, `parse_documents` section, configuration block (`TABLE_EXTRACTOR`, `ENABLE_OCR`, `OCR_ENGINE`, cache dir, `parser_version`), the Files table, and a troubleshooting note that the first run downloads Docling model weights.
- Note for the user: switching extractors requires a re-ingest. After step 6 of Phase 1, this happens automatically through `parser_version`.
