# Task: Integrate Docling into the HaRVey ingestion pipeline

## Context

HaRVey's ingestion pipeline is a LangGraph pipeline (see `requirements/ingestion.md`): `load_documents → parse_documents → extract_metadata → chunk_text → generate_embeddings → store_vectors`. Parsing currently uses pypdf (fallback text), pdfplumber (tables) and PyMuPDF (diagrams, layout). `src/ingestion/layout.py` holds custom layout analysis (`TextRepair`, `DocumentLayout`, `FontHeadingDetector`, `analyze_document`).

Goal: add [Docling](https://github.com/docling-project/docling) (MIT license) to **(1) improve table extraction**, **(2) add OCR for scanned PDFs** and **(2b) read text inside figures**. Keeping tables intact is the top priority.

This is an **addition, not a rewrite**. Keep everything not listed below as-is.

## Do NOT change

- `FontHeadingDetector`, heading levels, column-aware reading order, header/footer removal (tuned to this corpus; Docling's heading levels are weaker)
- `TextRepair` (shifted-by-29 font decoding). Docling reads the same broken text layer and won't fix it
- PyMuPDF diagram extraction and captions. Phase 2b adds an OCR text field next to the caption; it does not change how figures are found or cropped.
- `chunk_text` / `TextChunker` (section lines, diagram refs, part numbers, text splitting). **One exception:** `TextChunker.chunk_tables` gains table splitting (Phase 1, task 7). Do NOT use Docling's HybridChunker
- Embedding, Chroma storage, change detection, `manage_documents.py`

Before writing code, read `src/data_models.py` (`TableData`, `ParsedDocument`, `DiagramMetadata`), `src/ingestion/tools.py` (`TableExtractor`, `PDFParser`, `DiagramExtractor`, `TextChunker.diagram_chunk_text`), `src/ingestion/nodes.py` and `src/ingestion/layout.py`. Match the existing field names and conventions. Don't guess them.

## When to run Docling and OCR

Running OCR on every page of every document is slow and unnecessary. Three different needs get three cheap triggers. All signals come from PyMuPDF or pdfplumber, which the pipeline already runs.

| Need | How to detect it | What to run | Phase |
|---|---|---|---|
| **Table structure.** Tables are in the text layer but come out broken. | The document has any table candidates: pdfplumber or PyMuPDF `find_tables()` finds at least one on any page. | Docling table structure with OCR **off**, once per document, cached by file hash. No pixel OCR. | 1 |
| **Scanned pages** | A page has fewer than ~20 non-whitespace characters of text (configurable) **and** has images. | Full-page OCR (Docling `do_ocr=True`) on those pages only | 2 |
| **Text inside figures.** Labels and logos that exist only as pixels. | Every figure crop `DiagramExtractor` already produces, after size and duplicate filters | OCR each crop with the OCR engine directly, not a page conversion | 2b |

Why these triggers, based on the Dexter catalog (`tests/results/dexter/baseline/README.md`):

- **Tables don't need OCR.** Every page has a real text layer. The table problem is structure: pdfplumber returns one-row fragments, and the junk filter drops them. Docling's table model reads the text layer, so `do_ocr=False` is enough and costs no OCR time.
- **Page-level image triggers miss figure text.** The rule "OCR large images with no text-layer words over them" flagged 74 of 100 pages but missed pages 7, 15 and 45. Those pages hold all three image-only targets:
  - The "AXLE LABEL" image pieces on p7 cover about 0.4% of the page each.
  - The "MADE IN AMERICA" logo on p15 covers about 1.4%.
  - The p45 diagrams already have text-layer labels over them, so they don't look textless.

  Docling's own bitmap OCR on digital pages probably uses an area threshold (by default about 5% of the page, if I remember right; check it in the pinned version). That would miss these targets too. OCR on figure crops reaches them because the pipeline has already found every figure.
- **Cost is paid once per document.** Change detection skips unchanged files, and both the Docling conversion and the figure OCR results are cached.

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

## Phase 2b: OCR text inside figures (digital PDFs too)

Phase 2 only helps pages with no text layer. Digital PDFs also carry text that exists only as pixels: callouts on raster diagram pieces, logos, and labels on photos. The Dexter baseline tracks six such labels on pages 7, 15 and 45, including "Arm Length", "Center of Axle", "AXLE LABEL" and "MADE IN AMERICA". It also has three end-to-end cases (DX13–DX15) that fail without them. This phase OCRs the figure crops the pipeline already extracts and adds the text to the diagram chunks.

### Tasks

1. **Config.**
   - `ENABLE_FIGURE_OCR=true`.
   - Use the same `OCR_ENGINE` as Phase 2.
   - `FIGURE_OCR_MIN_SIDE` (px, default 24) and `FIGURE_OCR_MIN_AREA` (px², default 4000).
   - `FIGURE_OCR_MIN_CONFIDENCE` (default 0.5).
2. **Where it runs.** After `DiagramExtractor` has written the crops, in `parse_documents` or a small helper called from it, for PDF figures (`kind` = `raster` or `vector_figure`).
   - Standalone image files (`kind` = `image_file`) may use the same code path. Enable that only if it is cheap and doesn't change their existing chunks otherwise.
3. **Filters, in this order** (cheap first):
   - **Size.** Skip crops smaller than the minimum side or area. These defaults were chosen so the small p7 "AXLE LABEL" pieces (about 236×55 px) still pass. Do not raise them without checking the targets below.
   - **Duplicates.** Hash the crop file's bytes. Logos and template art repeat: Dexter has 647 crops but only 428 unique ones.
4. **OCR each unique crop once.**
   - Call the OCR engine directly on the image (e.g. EasyOCR `readtext` / RapidOCR), not a Docling page conversion.
   - Upscale small crops (e.g. to at least 2× or about 300 DPI equivalent) before OCR. Small labels read poorly at extraction resolution.
   - **Cache** results by image hash and OCR settings (e.g. `.docling_cache/figure_ocr/{hash}_{engine}.json`). The cache is shared across documents, so repeated logos cost nothing.
5. **Clean the OCR text before storing it:**
   - Drop words below the confidence threshold.
   - Drop tokens shorter than 2 characters, unless they are digits.
   - Drop tokens with no letters or digits.
   - Drop words already in the figure's `caption` (the text-layer words inside the figure region), compared case-insensitively, so text-layer labels aren't duplicated.
6. **Store the text.**
   - Add `ocr_text: str = ""` to `DiagramMetadata`.
   - In `TextChunker.diagram_chunk_text`, add a line `Text in figure (OCR): …` after the existing `Text in figure:` line, only when `ocr_text` is non-empty. Keep the existing caption line unchanged.
   - Set `text_source` (from Phase 2) on these chunks to `"pdf+ocr"` when OCR text was added.
7. **Version and cost.**
   - Bump `parser_version` (e.g. `docling-tables-v1+figocr-v1`) so documents re-ingest automatically.
   - Log per document: crops seen, skipped as small, skipped as duplicate, OCR'd, cache hits, crops that got OCR text, and total OCR seconds.
8. **Errors.** An OCR failure for one crop logs a warning and leaves `ocr_text` empty. It never fails the document.

### Acceptance criteria

- **Text chunks are untouched.** Text chunks of digital PDFs are identical to before. Only diagram chunks change, and only by gaining the `Text in figure (OCR):` line.
- **The baseline's image-only targets are found.** On the Dexter catalog:
  - The image-only probes in `tests/dexter-ground-truth/probes.yaml` turn from `pass` (expected missing) to `xpass` in `python tests/dexter_snapshot.py --label ocr-1`. The goal is most of the six. Report any that stay missing and say why (crop filtered out, OCR misread, or the text is in a figure the extractor never cropped).
  - Confirm the crops holding "Arm Length" (p45), "AXLE LABEL" (p7) and "MADE IN AMERICA" (p15) pass the size and duplicate filters.
  - DX13–DX15 should move from XFAIL toward XPASS in `python tests/test_queries.py --only DX --repeat 3`.
- **No regressions.** The probes that must stay present still pass. Ordinary DX cases and the rest of `tests/test_queries.py` don't get worse, and OCR noise in diagram chunks doesn't push correct text chunks out of the results.
- **Cost is reported.** Report figure OCR time for the Dexter catalog and for the full corpus in the final summary. A second ingestion of the same documents must be served from the cache.
- **Unit checks** in `tests/verify_ingestion.py`, using a fake OCR engine so no model download is needed: the size filter, duplicate skipping, cleaning rules, and the new chunk line.

---

## Phase 3: Out of scope for now

Do not implement. Later, compare Docling's picture detection and heading detection against the current PyMuPDF/`FontHeadingDetector` output, and switch only where Docling clearly wins.

## General

- Follow existing conventions: synchronous code, full type hints, skip-and-continue error handling (Docling failures for a document fall back to the pdfplumber/pypdf path, are logged and added to `state.errors`, and don't stop the pipeline), high-level logging only.
- Update the ingestion doc: architecture diagram, `parse_documents` section, configuration block (`TABLE_EXTRACTOR`, `TABLE_CHUNK_SIZE`, `ENABLE_OCR`, `OCR_ENGINE`, `ENABLE_FIGURE_OCR`, `FIGURE_OCR_MIN_SIDE`, `FIGURE_OCR_MIN_AREA`, `FIGURE_OCR_MIN_CONFIDENCE`, cache dir, `parser_version`), the Files table, and a troubleshooting note that the first run downloads Docling model weights.
- Note for the user: switching extractors requires a re-ingest. After step 6 of Phase 1, this happens automatically through `parser_version`.
