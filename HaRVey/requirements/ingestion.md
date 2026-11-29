# Vector Ingestion Pipeline

This document describes the LangGraph-based ingestion pipeline. It processes PDF documents, plus standalone image and video files, and turns them into embeddings stored in a vector database. The pipeline also handles table extraction, diagram detection, change tracking, and managing documents after ingestion.

## Overview

The ingestion pipeline reads documents from a local folder. It extracts text, tables and diagrams, splits the text into chunks, generates embeddings with automatic retries, and saves everything to Chroma for retrieval. Change detection skips files that haven't changed, and documents can be added, deleted and updated after ingestion.

Besides PDFs, the manual collection includes some standalone images (`.jpg`, `.jpeg`, `.png`) and videos (`.mp4`). These are ingested as one-page documents. With no text to read, they are found by their folder path and filename (see [Standalone images and videos](#standalone-images-and-videos)).

### Architecture Diagram

```
PDF, image and video files
    ↓
┌─────────────────────────┐
│  load_documents         │ Discover PDFs, images, videos; calculate
│                         │ hashes (skip unchanged hash + parser_version)
└─────────────┬───────────┘
              ↓
┌─────────────────────────┐
│  parse_documents        │ Extract text, tables, diagrams
│                         │ (pypdf + Docling TableFormer [pdfplumber
│                         │  fallback] + PyMuPDF)
└─────────────┬───────────┘     ↕ .docling_cache/ (by file hash)
              ↓
┌─────────────────────────┐
│  extract_metadata       │ Layout analysis: headings, reading order,
│                         │ sections, diagram/table section paths
└─────────────┬───────────┘
              ↓
┌─────────────────────────┐
│  chunk_text             │ Split each section + create table & diagram
│                         │ chunks (every chunk has a "Section:" line)
└─────────────┬───────────┘
              ↓
┌─────────────────────────┐
│  generate_embeddings    │ Embed with retry logic (3 retries)
│                         │ (exponential backoff on failure)
└─────────────┬───────────┘
              ↓
┌─────────────────────────┐
│  store_vectors          │ Persist to Chroma database
└─────────────┬───────────┘
              ↓
        Pipeline Complete
              ↓
┌─────────────────────────┐
│  list_documents         │ Query ingested documents
├─────────────────────────┤
│  delete_document        │ Remove document + vectors
├─────────────────────────┤
│  update_document        │ Re-ingest changed document
└─────────────────────────┘
```

---

## Nodes

### 1. load_documents

**Purpose**: Discover and load PDF, image and video files from the configured input directory.

**Inputs**: None (reads from `DOCUMENT_INPUT_DIR`)

**Outputs**: List of Document objects with file metadata

**Change detection**: a document is skipped only when Chroma already holds it with the same file hash **and** the same `parser_version`. The parser version comes from `parser_version()` in `src/ingestion/tools.py`: `docling-tables-v2` (with `-fast` in fast mode), `pdfplumber-tables-v2`, or `no-tables-v1` when table extraction is off. With `ENABLE_OCR`, `+ocr-v1-{engine}` is appended (and `-textrepair` with `OCR_ON_TEXTREPAIR_FAILURE`), With `ENABLE_FIGURE_OCR`, `+figocr-v3-{engine}` is appended. The default is `docling-tables-v2+ocr-v1-rapidocr+figocr-v3-rapidocr`. Images and videos use `media-v1`. Switching `TABLE_EXTRACTOR` or the Docling mode, or bumping a version constant after a parser change, re-ingests the affected documents on the next run without `ENABLE_CHANGE_DETECTION=false`. Chunks stored before `parser_version` existed have none, so the first run after this change re-ingests every document.

**Responsibilities**:
- Scan `./documents/` and its subfolders for every file type the pipeline reads: `.pdf`, `.jpg`, `.jpeg`, `.png` and `.mp4`, in any letter case. Other files are ignored, including `.wmv` (most browsers can't play it)
- Extract document-level metadata (filename, page count, timestamps). Images and videos get `total_pages=1` and no PDF metadata
- Validate file readability
- Handle missing or empty directories gracefully (skip and continue pattern)

**Key Functions**:
- Uses `Path.rglob("*")` filtered by `media_kind()` (`src/ingestion/tools.py`), which returns `"pdf"`, `"image"`, `"video"` or `None` from the file extension
- Creates Document objects with metadata (`PDFLoader._load_single_document`, which handles images and videos too)
- Logs documents found and processing status

---

### 2. parse_documents

**Purpose**: Extract text content, tables, and diagrams from PDF files.

**Inputs**: List of Document objects with file hashes

**Outputs**: ParsedDocument objects with text, tables, and diagram metadata

**Responsibilities**:
- Extract text from each PDF page using pypdf. This text is a fallback: `extract_metadata` replaces it with layout-ordered text when layout analysis succeeds
- Extract structured table data and each table's position (bbox) with Docling's TableFormer model (`TABLE_EXTRACTOR=docling`, default) or pdfplumber (`TABLE_EXTRACTOR=pdfplumber`), if enabled. See Table Extraction below
- Set `parser_version` on the document (copied onto every chunk)
- Extract diagrams as viewable image files into `extracted_diagrams/` (see Diagram Extraction below)
- Preserve page boundaries and text structure
- Extract optional metadata (author, creation date) from PDF properties
- Handle parsing errors gracefully without stopping the pipeline
- Track table and diagram counts in metadata

**Configuration**:
- `ENABLE_TABLE_EXTRACTION=true` - Extract tables as structured data
- `TABLE_EXTRACTOR=docling` - `docling` (TableFormer) or `pdfplumber`
- `TABLE_STRUCTURE_MODE=accurate` - Docling TableFormer mode, `accurate` or `fast`
- `DOCLING_CACHE_DIR=./.docling_cache` - cached Docling conversions

**Key Functions**:
- Uses `pypdf` library for fallback text extraction
- Uses Docling (`DoclingTableExtractor`) or `pdfplumber` (`TableExtractor`) for table detection and extraction
- Uses `PyMuPDF` for diagram extraction (`pypdf` for raster images only if PyMuPDF is missing)
- Maintains per-page text organization
- Handles encoding issues and malformed PDFs. Text stored in fonts whose character codes are shifted by 29 (e.g. `7+(50267$7` for `THERMOSTAT`) is detected per font and page, and decoded (`TextRepair` in `src/ingestion/layout.py`)

**Table Extraction**:
- `DoclingTableExtractor` (`src/ingestion/tools.py`) returns the same `list[TableData]` as the pdfplumber `TableExtractor`, so `extract_metadata` and `chunk_text` treat both alike. pdfplumber returned tables without ruled lines as one-row fragments that the junk filter dropped. Docling returns whole tables, with merged cells filled in and multi-line cells on one line
- **When Docling runs:** only for PDFs where pdfplumber or PyMuPDF `find_tables()` finds at least one table candidate. Documents without candidates are never converted
- **Settings:** OCR off (`do_ocr=False`; TableFormer reads the PDF text layer), `TableFormerMode.ACCURATE` (or `FAST`), cell matching on
- **Fields:**
  - `page` is 0-indexed (Docling's `prov.page_no` minus 1)
  - `bbox` is converted from Docling's bottom-left origin to top-left PDF points, because layout analysis assigns `heading_path` in PyMuPDF coordinates
  - `raw_data` comes from the table grid. Cells spanning several columns repeat their text in each column
  - `header_rows` counts the leading rows whose filled cells are all column headers (2 for a two-level header such as the Torflex `START ANGLE` / `TIRE` rows). pdfplumber tables get 1
  - `content` is compact markdown built from the grid (`| a | b |`), not Docling's padded `export_to_markdown()`
- Tables of contents (Docling label `document_index`) are skipped
- A table spanning several regions (several `prov` entries) uses the first for page and bbox. This is logged, and cross-page merging is not attempted
- **Cache:** `DoclingConverter` runs one conversion per document and saves the `DoclingDocument` as JSON in `DOCLING_CACHE_DIR`, named `{file_hash}_docling{version}-tables-{mode}-noocr.json`. Later runs reload it, so ACCURATE mode (several seconds per page on CPU) is paid once per document
- **Timeout:** a conversion that runs past `DOCLING_DOCUMENT_TIMEOUT` (600 s) stops with a partial result, so a pathological PDF cannot hang the pipeline. The partial result is used, but it is logged and **not cached**, so the next re-ingest of that document tries again in full
- **Step times:** every pipeline step logs its duration, and `ingestion_main.py` prints a step-time table in its summary (`STEP_SECONDS` in `src/ingestion/graph.py`)
- **Fallback:** if Docling fails on a document, its tables come from pdfplumber. The failure is logged and added to `state.errors`, and the document is stored under the pdfplumber `parser_version`, so the next run retries Docling
- The junk filter (≥2 rows, ≥2 columns, ≥6 filled cells, ≥60% filled) applies to both extractors. `parse_documents` logs how many Docling tables it drops
- `tests/compare_tables.py` compares the two extractors per PDF: table counts, section paths of matching tables and heading changes. `--markdown` prints both extractors' tables

**OCR for scanned pages** (`src/ingestion/ocr.py`, `_run_ocr` in `nodes.py`):
- **Detection** (`detect_ocr_pages`): a page needs OCR when its PyMuPDF text layer has fewer than `OCR_MIN_TEXT_CHARS` (default 20) non-whitespace characters **and** it has at least one image. The result is stored per page in `ParsedDocument.needs_ocr`. Documents without such pages are never OCR'd and pay no OCR cost. In the current corpus, 10 of 50 PDFs have scanned pages (e.g. MaxxFan Troubleshooting pages 6–13, the Coleman wall thermostat flowcharts on pages 12–15)
- **Conversion:** one Docling conversion with OCR on (`do_ocr=True`, `OCR_ENGINE`, default RapidOCR), cached separately from the non-OCR conversion (`..._ocr-rapidocr.json`). For these documents it also supplies **all tables** (with `TABLE_EXTRACTOR=pdfplumber`, only the tables on scanned pages), so each document is converted once
- **Sections** (`sections_from_docling`): items on scanned pages are walked in reading order.
  - `title` and `section_header` items start a new section.
  - `page_header`, `page_footer` and pictures are dropped.
  - Text, list items and captions go into the body.
  - Tables are recorded, so their chunks get the section's path.
  - A run of scanned pages interrupted by a digital page starts a new section.
- **Merge** (`merge_sections`): digital pages keep the layout sections, which are not changed. OCR sections are inserted in page order.
  - OCR heading paths are one level (`[heading]`), or `[top-level heading, heading]` when a digital page before them has a top-level heading. Docling's own heading levels are not used.
  - Text before the first OCR heading continues the previous section.
  - A digital section that spans a scanned page is split around it.
  - Diagrams on scanned pages get the section path of their page.
- **Metadata:** chunks from OCR sections, and tables on scanned pages, store `text_source="ocr"`. Everything else stores `"pdf"`
- **Failures:** an OCR failure is logged and added to `state.errors`. The document continues without OCR text
- **Optional, `OCR_ON_TEXTREPAIR_FAILURE=false`:** also flag pages whose text, after `TextRepair`, is long enough but still `looks_garbled()`. Those pages are OCR'd in full (`force_full_page_ocr=True`, a separate cached conversion), and their layout text is replaced by the OCR text. In the current corpus this would affect 4 single pages
- **Fixture:** `tests/fixtures/scanned_manual.pdf` is a 2-page synthetic manual (headings, body, a ruled table, running header and footer) rasterized to images, with no text layer. `python tests/fixtures/make_scanned_fixture.py` rebuilds it

**Figure OCR** (`src/ingestion/figure_ocr.py`, `ENABLE_FIGURE_OCR=true`): text that exists only as pixels, such as callouts on raster diagram pieces, logos and labels on photos (e.g. Dexter's "AXLE LABEL", "MADE IN AMERICA", "Arm Length"). After `DiagramExtractor` writes the crops, `FigureOCR.process` OCRs each PDF figure (`kind` `raster` or `vector_figure`; standalone images are left alone):
- **Filters, cheap first:**
  - Skip crops on pages that already got page OCR (Phase 2); OCR there would only repeat the page text.
  - **Size:** skip crops with a side under `FIGURE_OCR_MIN_SIDE` (24 px) or an area under `FIGURE_OCR_MIN_AREA` (4000 px²). These defaults let the small Dexter p7 label pieces (about 236×55) through.
  - **Duplicates:** identical crop bytes (SHA-256) are OCR'd once per document.
    - An image repeated on at most `FIGURE_OCR_MAX_REPEAT_PAGES` (3) pages keeps its text on every copy. Example: the Dexter Torflex arm-length drawing, shared by p43, p45 and p47.
    - Template art and logos repeated on more pages keep it on their **first occurrence only**. Such copies carry no page-specific information, and identical OCR text on many pages crowded the right chunks out of keyword search. The Dexter overhang drawing on p18–p26 and p100 pushed the p14 D35 table from rank 8 to 13.
- **OCR:** the `OCR_ENGINE` is called directly on the image (RapidOCR `RapidOCR()(image)`; EasyOCR and Tesseract adapters exist), not through a Docling page conversion. Crops whose shorter side is under 300 px are upscaled 2× first
- **Cache:** raw OCR lines are stored in `{DOCLING_CACHE_DIR}/figure_ocr/{image_hash}_{engine}_figocr-v1.json`, shared across documents, so repeated logos and re-ingestion cost nothing
- **Cleaning** (`clean_ocr_text`): drop lines below `FIGURE_OCR_MIN_CONFIDENCE` (0.5); lines repeating an earlier line of the same crop (a label printed twice, e.g. `SPRING CENTERS`); tokens shorter than 2 characters unless digits; tokens with no letters or digits; tokens with CJK characters (the default RapidOCR model reads some shapes as Chinese characters); tokens already in the figure's `caption` (case-insensitive), so text-layer labels aren't repeated
- **Output:** `DiagramMetadata.ocr_text`. `diagram_chunk_text` adds a `Text in figure (OCR): …` line after the `Text in figure:` line, only when there is OCR text, and such chunks store `text_source="pdf+ocr"`
- **Logging:** per document and in total: crops seen, skipped on page-OCR pages, skipped as small, skipped as duplicate, OCR'd (seconds), cache hits, crops with text, failures. An OCR failure on one crop logs a warning and leaves its `ocr_text` empty

**Diagram Extraction**:
- Embedded raster images are extracted with PyMuPDF as `{stem}_p{page}_img{N}.{ext}`, together with their position on the page. Images under 50px on either side are dropped
- Vector drawings (which pypdf cannot see) are found with PyMuPDF `cluster_drawings()`, then each region is rendered at 150 dpi to `{stem}_p{page}_fig{N}.png`. Regions under 40pt are ignored
- Each `DiagramMetadata` records `page`, `image_path`, `type` (file format), `kind` (`raster` or `vector_figure`), `bbox`, and a `caption` built from the text inside the figure region (e.g. `FIG. 5 Roof Opening Dimensions Are Nominal`). Shifted-font text is decoded and overprinted (fake bold) text is read once. Captions that are still unreadable are left empty
- `heading_path`, `label` and `context` are filled in later by `extract_metadata`
- Figures found close together may merge into one crop
- Previously extracted files for a document are deleted before re-extracting, so re-ingesting never leaves stale images

#### Standalone images and videos

Image and video files skip the PDF parsing above. `_parse_media` (`src/ingestion/nodes.py`) handles them instead:

- **Image** (`.jpg`, `.jpeg`, `.png`): `DiagramExtractor.store_image_file` copies the file unchanged into `extracted_diagrams/` as `{stem}-{hash}_p0_img1.{ext}`. It uses the same naming scheme as extracted images, so re-ingesting replaces the file instead of adding another. Standalone images always get the path hash in the name, even at the top level, so `a.png` can never delete the diagrams of `a.pdf`. The document has no text and one `DiagramMetadata`:
  - `kind="image_file"`, `page=0`
  - `label`: the title built from the filename (e.g. `Americana measure for squareness`)
  - `context`: `Image in folder Dometic > Guides > Refrigerators > Americana`
- **Video** (`.mp4`): one page of text naming the video and its folder, chunked as ordinary text. There are no tables or diagrams:
  ```
  Video: Testing Non Zone Thermostat
  Folder: Airxcel > Airxcel Coleman Mach > Zone Control
  ```

Neither type is OCR'd, transcribed or described by a vision model. Only the folder path and filename are searchable, so this works because the collection's media files have descriptive names. On the query side:
- The LLM shows a standalone image in the diagram viewer like any other diagram, but only when its title clearly matches the topic.
- The LLM cites a matching video as a source. The web app links it through `/manuals/<path>`, which serves PDFs, images and mp4s and supports seeking within videos.

---

### 3. extract_metadata

**Purpose**: Attach enriched metadata including document structure and content analysis.

**Inputs**: ParsedDocument objects with content, tables, and diagrams

**Outputs**: ParsedDocument objects with comprehensive metadata

**Responsibilities**:
- Extract creation date and author from PDF metadata
- Run layout analysis (`analyze_document` in `src/ingestion/layout.py`) to get the section structure:
  - **Reading order**: text lines with font size, bold and position, ordered column-aware. Blocks are split at the page middle, and large headings and full-width blocks start a new band
  - **Headings** (`FontHeadingDetector`): lines larger than body text, or bold and heading-shaped (ALL CAPS, `A. ...` labels, short title case). Rejected: running headers/footers (same small text on 30%+ of pages), table-of-contents regions, text inside tables or figures, NOTE/WARNING/CAUTION callouts, bold paragraphs, part numbers. Levels come from ranking font styles by size
  - **Sections**: the text between one heading and the next, with its heading path (e.g. `MAINTENANCE > A. Air Filter`). A section title repeated at the top of a continuation page keeps the current sub-section
  - **Diagrams**: each gets its `heading_path`, a nearby `FIG. N` `label`, and `context` (up to 500 characters of text back to the previous heading, keeping the part nearest the figure)
  - **Tables**: each meaningful table gets the `heading_path` at its position
- Replace the pypdf text with the layout text (repeated headers/footers removed). pypdf text is kept only if layout analysis finds no text
- Add processing/extraction timestamp
- Ensure metadata completeness for downstream filtering
- Skip documents with missing optional metadata (don't fail the pipeline)
- Track page count and heading hierarchy

**Key Functions**:
- Extracts PDF properties via pypdf
- Detects section headings from font styling (PyMuPDF is required). If layout analysis fails, the document gets no headings, an error is recorded, and `chunk_text` chunks it page by page
- Generates processing timestamps
- Validates metadata availability
- `python tests/verify_ingestion.py --headings` prints every heading detected in `documents/` for review
- Images and videos skip layout analysis and PDF metadata. They get `page_count=1` and an extraction timestamp

---

### 4. chunk_text

**Purpose**: Split document text into chunks, with special handling for tables and diagrams.

**Inputs**: ParsedDocument objects with content, tables, and diagrams

**Outputs**: TextChunk objects with chunk-type and source metadata

**Responsibilities**:
- Split each section separately with LangChain's `RecursiveCharacterTextSplitter`, so no chunk mixes two sections
- Start every chunk with a `Section: A > B` line. It is embedded with the text and seen by the LLM
- Create separate chunks for table content (preserves structure)
- Create reference chunks for every diagram (links to extracted images)
- Apply configured chunk size (default: 1000 characters, including the section line) and overlap (default: 100 characters)
- Without layout sections (layout analysis failed or found no text), treat each page as one section with no heading path, so chunks keep correct page numbers
- Map chunks back to original pages and document sources
- Store the heading path in `section_headings` (Chroma: `section_path`, joined with ` > `)
- Label content before the first heading with the document title, built from the filename (e.g. `Dometic 457915 Installation & Operating Instructions Manual1`)
- Extract part numbers into `part_numbers` on every chunk (see Part numbers below)
- Skip documents that produce no valid chunks (with logging)

**Part numbers** (`TextChunker.chunk_all`, `src/utils/part_numbers.py`): every chunk, of all three types, gets `ChunkMetadata.part_numbers`, the normalized model / part / fault-code keys used by hybrid search for exact matching (see [hybrid_search.md](hybrid_search.md)):
- Keys from the chunk text (`part_keys`): each code (`457915.70X`, `8330-733`, `CCC2`, `E1`) normalized to uppercase without `.`/`-` (`45791570X`, `8330733`), plus its model family (`457915`). Decimals, units (`12VDC`), fractions, ranges and words like `9-Pin` are not extracted
- Plus the keys in the manual's filename (`filename_part_keys`: `CCC2-Operating-Instructions.pdf` → `CCC2`, `Dometic 457915 ... Manual1.pdf` → `457915`), so every chunk of a manual carries its model number
- Stored in Chroma as one delimited string, `part_numbers="|45791570X|457915|"` (metadata values must be scalars); `""` when there are none
- On the current corpus, 448 distinct codes; part-number heading candidates are still rejected by `FontHeadingDetector`, the codes only go to metadata

**Configuration**:
- Chunk size and overlap are tunable via `.env` variables
- Parameters: `CHUNK_SIZE=1000`, `CHUNK_OVERLAP=100`
- Changing them requires a re-ingest with `ENABLE_CHANGE_DETECTION=false`, because unchanged PDFs are otherwise skipped

**Chunk Types** (`chunk_sequence` runs continuously across all three, so chunk IDs stay unique):
- `text` - Section text, split to fit `CHUNK_SIZE`. Content is the `Section:` line followed by the text. Each video is one `text` chunk whose text starts with `Video:`
- `table` - One chunk per meaningful table, split when large (see Table splitting below). Content is `Table from {file}, page N:`, the `Section:` line, then the markdown table. A strict filter drops junk tables (drawn boxes, empty grids, labels): a table needs at least 2 rows, 2 columns, 6 cells with text, and 60% of cells filled
- `diagram_reference` - One per diagram, captioned or not. Content lists the page, `Section:`, `Label:` (a nearby `FIG. N` line), `Text in figure:` (caption), `Text in figure (OCR):` (figure OCR) and `Context:`, skipping empty parts. Metadata holds `diagram_path` and `diagram_kind` (`raster`, `vector_figure`, or `image_file` for a standalone image). A standalone image is the document's only chunk, and its first line is `Image: {filename}` instead of the page line

Pages in all chunk metadata are 1-indexed. Each chunk also stores `file_hash`, `ingested_at`, `total_chunks` (used by `store_vectors` as a completeness check), `part_numbers`, `parser_version` and `text_source` (`pdf`, `ocr` for scanned pages, or `pdf+ocr` for diagram chunks with figure OCR text).

**Table splitting** (`TextChunker.chunk_tables` / `split_table`, both extractors):
- A table whose full chunk, prefix lines included, fits in `TABLE_CHUNK_SIZE` (default 2500; `0` means `CHUNK_SIZE`) stays one chunk, in the format above
- A larger table is split **only between rows**. A single row longer than the limit becomes its own piece, over the limit, and is logged
- Every piece repeats **all header rows** (`TableData.header_rows`, e.g. both rows of a two-level header). Each piece is a valid markdown table: the first header row, the separator, the other header rows, then its own rows
- After the prefix lines, each piece has a line such as `Table part 2 of 3 (rows 11–20 of 30):`. Rows are numbered among the body rows
- Every table chunk stores `table_id` (`p{page}_t{index}`, stable within the document), `table_part` and `table_parts`. Unsplit tables get `1` / `1`
- The parts are consecutive `chunk_sequence`s with the same section. On the query side, `_add_table_parts` (`src/query/nodes.py`) fetches the other parts by `table_id` whenever one part is retrieved, in both the first retrieval and `search_documents`. `read_section` already returns every part, because they share the section

**Example chunks** (Dometic manual, PDF page 16, a two-column page):

`text`:
```
Section: MAINTENANCE > A. Air Filter
A. Air Filter
1. Periodically (a minimum of every 2 weeks of op-
eration) remove the return air filter located behind
the return air grille and wash it with soap and
warm water, let dry and then reinstall.
NEVER run unit without return air filter in
place. This will plug the unit evaporator coil
with dirt and may substantially degrade the
performance of the unit over time.
```
Metadata: `chunk_type="text"`, `page_number=16`, `section_path="MAINTENANCE > A. Air Filter"`

`table` (PDF page 7, Docling, first of two parts, shortened; multi-line cells are on one line):
```
Table from Dometic 457915 Installation & Operating Instructions Manual1.pdf, page 7:
Section: SPECIFICATIONS > A. Table - Unit Data
Table part 1 of 2 (rows 1–11 of 19):
| Model No. | Nominal Capacity (BTU HR) Cooling | Electrical Rating 120 Vac 60 Hz 1 ph | Compressor ...
|---|---|---|---|...
| 457915.70X | 13,500 | Electrical Rating 120 Vac 60 Hz 1 ph | 12.4 | ...
```
Metadata: `chunk_type="table"`, `page_number=7`, `section_path="SPECIFICATIONS > A. Table - Unit Data"`, `table_id="p7_t0"`, `table_part=1`, `table_parts=2`, `part_numbers="|45791570X|457915|64031280X|640312|..."`

`diagram_reference` (PDF page 18, wiring diagram whose labels were stored in a shifted font, shortened):
```
Figure on page 18 of Dometic 457915 Installation & Operating Instructions Manual1.pdf
Section: WIRING DIAGRAMS > B. Air Distribution Box Wiring Diagram
Text in figure: ELEC HEAT H,6 C,4 L,3 THERMOSTAT 314841.000 WHT BLK ... FACTORY WIRING ...
Context: 115 VAC FIELD WIRING
```
Metadata: `chunk_type="diagram_reference"`, `diagram_path=".../..._p17_fig1.png"`, `diagram_kind="vector_figure"`

`diagram_reference` for a standalone image (`Dometic/Guides/Refrigerators/Americana/Americana measure for squareness.jpg`):
```
Image: Americana measure for squareness.jpg
Section: Americana measure for squareness
Label: Americana measure for squareness
Context: Image in folder Dometic > Guides > Refrigerators > Americana
```
Metadata: `chunk_type="diagram_reference"`, `page_number=1`, `diagram_path=".../Americana measure for squareness-{hash}_p0_img1.jpg"`, `diagram_kind="image_file"`

`text` for a video (`Airxcel/Airxcel Coleman Mach/Zone Control/Testing Non Zone Thermostat.mp4`):
```
Section: Testing Non Zone Thermostat
Video: Testing Non Zone Thermostat
Folder: Airxcel > Airxcel Coleman Mach > Zone Control
```
Metadata: `chunk_type="text"`, `page_number=1`

**Key Functions**:
- Creates metadata for each chunk including page, type, and sequence
- Preserves document context through overlap
- Validates chunk content before inclusion
- Tracks section headings in chunk context

---

### 5. generate_embeddings

**Purpose**: Convert text chunks into vector embeddings with automatic retry logic.

**Inputs**: TextChunk objects

**Outputs**: TextChunk objects with embedding vectors attached

**Responsibilities**:
- Call embedding service API with batch requests (32 chunks per batch for efficiency)
- Implement exponential backoff retry logic (3 retries, 2^attempt seconds)
- Handle API errors and timeouts gracefully
- Skip chunks that fail embedding after all retries (with logging)
- Validate response format and vector dimensions
- Show progress bar with real-time processing updates

**Configuration**:
- Service URL: `EMBEDDING_BASE_URL`
- Model: `EMBEDDING_MODEL` (e.g., Qwen3-Embedding-8B)
- Authentication: API key from `EMBEDDING_API_KEY`
- Timeout: 30 seconds per request
- Retry settings: `EMBEDDING_MAX_RETRIES=3`, `EMBEDDING_RETRY_BACKOFF_BASE=2`
- Progress: `SHOW_PROGRESS_BAR=true`

**Key Functions**:
- Uses HTTP requests for API communication
- Implements exponential backoff retry (1s, 2s, 4s waits)
- Batch processing for efficiency
- Real-time progress tracking
- Error handling maintains pipeline continuity

---

### 6. store_vectors

**Purpose**: Persist embedding vectors and metadata to Chroma vector database.

**Inputs**: TextChunk objects with embeddings

**Outputs**: Confirmation of storage completion

**Responsibilities**:
- Initialize Chroma collection if it doesn't exist
- Create unique IDs for each chunk (`{filename}_{page}_{chunk_seq}`)
- Store vectors with full metadata (source, page, content, `chunk_type`, `section_path`, `diagram_path`, `diagram_kind`, `part_numbers`)
- Enable metadata-based filtering (by document, by page) and exact part-number lookup (the query side builds its BM25 / part-number index from the stored documents and `part_numbers`)
- Handle storage errors gracefully (skip and continue)

**Configuration**:
- Database: Chroma
- Persist directory: `CHROMA_PERSIST_DIRECTORY` (default: `./chroma_db/`)
- Collection name: `CHROMA_COLLECTION_NAME` (default: `vector_ingestion_collection`)
- Distance metric: Cosine similarity

**Key Functions**:
- Validates chunk embeddings before storage
- Batches storage operations for efficiency
- Maintains persistent storage across sessions

---

## State Management

The pipeline uses a central `IngestionState` object that flows through all nodes:

```python
@dataclass
class IngestionState:
    # Core data
    documents: list[Document]              # Original documents with hashes
    chunks: list[TextChunk]                # Text chunks with embeddings
    errors: list[dict]                     # Accumulated errors
    config: IngestionConfig                # Configuration reference
    status: str                            # Pipeline status
    
    # Progress counters
    documents_loaded: int
    documents_parsed: int
    chunks_created: int
    embeddings_generated: int
    vectors_stored: int
    
    # New: Enhanced tracking
    documents_skipped_duplicate: int       # Unchanged documents skipped
    tables_extracted: int                  # Tables found and extracted
    diagrams_found: int                    # Diagrams detected
    batches_re_embedded: int               # Batches processed with retry
```

Each node receives this state, processes its data, and returns updated state for the next node. This enables:
- Real-time progress tracking throughout the pipeline
- Change detection (skip re-processing unchanged documents)
- Error accumulation without stopping
- Configuration availability in all nodes
- Clear data flow and dependency management
- Metrics for table and diagram extraction

---

## Error Handling Pattern

All nodes implement a **skip and continue** error handling strategy:

1. Errors are caught at the node level
2. Failed items are logged with descriptive error messages
3. Errors are accumulated in `state.errors`
4. Processing continues with remaining items
5. Final summary includes error count and details

**Example**: If 10 chunks fail embedding but 90 succeed:
- 90 chunks are returned successfully embedded
- 10 failures are logged and added to errors list
- Pipeline continues to storage step with 90 vectors
- Final summary shows "10 embedding failures encountered"

---

## Configuration

All pipeline behavior is controlled via environment variables in `.env`:

```bash
# Embedding Service
EMBEDDING_BASE_URL=http://golem:4000/v1
EMBEDDING_MODEL=Qwen3-Embedding-8B
EMBEDDING_API_KEY=your_api_key

# Retry Logic
EMBEDDING_MAX_RETRIES=3                  # Max retry attempts
EMBEDDING_RETRY_BACKOFF_BASE=2           # Exponential backoff (2^attempt)

# Table Extraction
ENABLE_TABLE_EXTRACTION=true              # Extract tables as structured data
TABLE_EXTRACTOR=docling                   # docling (TableFormer) or pdfplumber
TABLE_STRUCTURE_MODE=accurate             # Docling TableFormer mode: accurate or fast
TABLE_CHUNK_SIZE=2500                     # Max chars per table chunk (0 = CHUNK_SIZE)
DOCLING_CACHE_DIR=./.docling_cache        # Cached Docling conversions (by file hash + settings)
DOCLING_DOCUMENT_TIMEOUT=600              # Seconds per Docling conversion (0 = no limit)

# Batched ingestion
INGEST_BATCH_PAGES=150                    # Pages per batch, each batch in a fresh process (0 = single pass)

# OCR (scanned pages only)
ENABLE_OCR=true                           # OCR pages with images and (almost) no text layer
OCR_ENGINE=rapidocr                       # rapidocr (bundled models), easyocr or tesseract
OCR_MIN_TEXT_CHARS=20                     # Fewer text-layer characters than this + images = scanned
OCR_ON_TEXTREPAIR_FAILURE=false           # Also full-page OCR pages whose text stays garbled

# Figure OCR (text inside figure crops)
ENABLE_FIGURE_OCR=true                    # OCR PDF figure crops; adds "Text in figure (OCR):" lines
FIGURE_OCR_MIN_SIDE=24                    # Skip crops with a side under this (px)
FIGURE_OCR_MIN_AREA=4000                  # Skip crops under this area (px²)
FIGURE_OCR_MIN_CONFIDENCE=0.5             # Drop OCR lines below this confidence
FIGURE_OCR_MAX_REPEAT_PAGES=3             # Images repeated on more pages: OCR text on the first only

# Change Detection (skips documents with the same file hash AND parser_version)
ENABLE_CHANGE_DETECTION=true              # Skip unchanged documents
CHANGE_DETECTION_LOG_LEVEL=critical       # Log level for warnings

# Progress Tracking
SHOW_PROGRESS_BAR=true                    # Display progress bars

# LLM Service (optional, for query pipeline)
LLM_BASE_URL=http://golem:4000/v1
LLM_MODEL=Qwen3.8-Flash-Next
LLM_API_KEY=your_api_key

# Chunking
CHUNK_SIZE=1000
CHUNK_OVERLAP=100

# Vector Storage
CHROMA_PERSIST_DIRECTORY=./chroma_db
CHROMA_COLLECTION_NAME=vector_ingestion_collection

# Document Input
DOCUMENT_INPUT_DIR=./documents
```

---

## Running the Pipeline

### Standard Pipeline Execution

```bash
# Navigate to project
cd /home/michael24/4300-CS/HaRVey

# Activate virtual environment
source .venv/bin/activate

# Run ingestion pipeline
python ingestion_main.py
```

### Batched ingestion (default)

`src/ingestion/batching.py`, `INGEST_BATCH_PAGES=150`. A single process that holds every document, the Docling and OCR models and every chunk embedding until the end can run out of memory. On the 7 GB WSL machine, the first whole-corpus run with Docling was killed at document 45 of 65 with 5.9 GB in use, and nothing was stored. `ingestion_main.py` therefore runs batches:

```
run_batched(config)
  1. load_documents in this process: discovery + change detection only (hashes, page counts)
  2. plan_batches: up to INGEST_BATCH_PAGES pages per batch, in path order; a larger
     document gets a batch of its own; documents are never split
  3. each batch, one at a time, in a fresh process (multiprocessing "spawn"):
       the normal graph (load -> parse -> metadata -> chunk -> embed -> store),
       restricted to the batch's files through IngestionState.only_files
  4. a batch process that dies (e.g. exit -9, out of memory): its documents run
     again, one per process; a document that still fails alone is reported
     (stage "batch") and skipped, and the next run retries it
```

- **Memory:** everything the batch loaded (models, Docling page data, chunks, embeddings) is released when its process ends. Each batch reports its peak memory (`ru_maxrss`), and the summary shows the largest, so the budget can be tuned.
- **Progress is saved per batch:** each batch ends with `store_vectors`, which is still all-or-nothing per document. A crash loses at most the current batch, and a re-run continues through change detection.
- **Same results:** the batch process runs the unchanged pipeline, so the stored chunks equal those of a single pass. The caches (Docling JSON, figure OCR) are files, shared by all batch processes.
- **Summary:** per batch, the documents, pages, minutes, peak memory, chunks stored and status, followed by the step times summed over batches and the wall-clock time. The exit status is 1 if a document failed alone.
- **Cost:** each batch process starts Python again, about 5–10 s, plus model loading when a Docling conversion or OCR is not cached.
- **Single pass:** `INGEST_BATCH_PAGES=0` gives the previous single-process run (all 6 nodes in one process).

**Expected Output**:
- Configuration loads successfully
- Batched (default): one log block per batch, then the batched summary. Single pass: all 6 nodes execute in sequence with progress bars
- Summary displays statistics:
  - Documents loaded (and number skipped as unchanged)
  - Documents parsed
  - Tables extracted
  - Diagrams found
  - Chunks created
  - Embeddings generated (with retry counts)
  - Vectors stored
  - Any errors encountered

**Change Detection**:
- Source of truth is Chroma: every chunk stores `file_hash`, `ingested_at` and `total_chunks` in its metadata (no separate hash file)
- On first run: All documents processed and stored with their file hash
- On subsequent runs: a document is skipped when its hash already in Chroma matches the file
- Documents are stored all-or-nothing in `store_vectors`: if any chunk fails embedding or storage, the document is not saved (or is rolled back), so it is retried on the next run
- Unchanged document log: `"Skipping unchanged document: example.pdf"`
- To disable: Set `ENABLE_CHANGE_DETECTION=false` in `.env`

---

## Key Design Decisions

✅ **Synchronous Execution** - All operations are synchronous (no async/await)

✅ **Skip & Continue** - Pipeline maximizes data processing despite individual failures

✅ **High-Level Logging** - Only logs node entry/exit and summary stats, no verbose noise

✅ **Full Type Hints** - All functions and data structures are fully type-annotated

✅ **Batch Processing** - Embeddings processed in batches of 32 for efficiency

✅ **Persistent Storage** - Vectors stored persistently for retrieval across sessions

✅ **Automatic Retry** - Exponential backoff retry (3 attempts) for embedding API calls

✅ **Change Detection** - File hash-based change tracking prevents re-processing unchanged documents

✅ **Table Awareness** - Tables extracted as structured data and embedded separately

✅ **Diagram Support** - Diagram detection and image extraction. Every diagram is searchable by its section path, label, figure text and context

✅ **Standalone Media** - Image files are stored as diagrams, and mp4 videos as text chunks the answer can link to. Both are found by folder path and filename only

✅ **Section Awareness** - Font-based heading detection, column-aware reading order, and a section path on every chunk

✅ **Part-Number Metadata** - Model, part and fault codes extracted from each chunk and its filename, for exact matching in hybrid search

✅ **Progress Visibility** - Per-node progress bars show real-time advancement

---

## Extending the Pipeline

To add a new processing step:

1. Create a new node function in `src/ingestion/nodes.py`
2. Create supporting tools in `src/ingestion/tools.py` if needed
3. Add the node to the graph in `src/ingestion/graph.py` with proper edge connections
4. Update `IngestionState` if new data fields are needed
5. Test the node with sample data

Example:

```python
# In src/ingestion/nodes.py
def validate_chunks(state: IngestionState) -> dict[str, Any]:
    """New node to validate chunk quality"""
    logger.info("Validating chunks...")
    
    valid_chunks = []
    for chunk in state.chunks:
        if len(chunk.content) > 50:  # Minimum content threshold
            valid_chunks.append(chunk)
    
    return {"chunks": valid_chunks}
```

---

## Files

| File | Purpose |
|------|---------|
| `src/config.py` | Configuration loading from .env (enhanced with retry, table, change-detection options) |
| `src/data_models.py` | Data structures (Document, TextChunk, IngestionState, TableData, DiagramMetadata) |
| `src/ingestion/nodes.py` | 9 node function implementations (6 pipeline + 3 document management) |
| `src/ingestion/tools.py` | Tool classes (PDFLoader, PDFParser, DocumentHasher, TableExtractor, DoclingConverter, DoclingTableExtractor, DiagramExtractor, TextChunker, EmbeddingService, ChromaVectorStore), plus `media_kind` / `folder_path` / `parser_version` / `markdown_table` and the `IMAGE_EXTS` / `VIDEO_EXTS` file types |
| `src/ingestion/batching.py` | Batched ingestion: `plan_batches`, `run_batched` (one process per page-budget batch, retry documents singly) |
| `src/ingestion/figure_ocr.py` | Figure-crop OCR: filters, engine adapters, cache, `clean_ocr_text` |
| `src/ingestion/ocr.py` | OCR path for scanned pages: `detect_ocr_pages`, `sections_from_docling`, `merge_sections` |
| `tests/fixtures/scanned_manual.pdf` | Scanned-only test PDF (built by `tests/fixtures/make_scanned_fixture.py`) |
| `.docling_cache/` | Cached Docling conversions (`{file_hash}_{settings}.json`); safe to delete, rebuilt on the next ingest (git-ignored) |
| `tests/compare_tables.py` | A/B comparison of the pdfplumber and Docling table extractors per PDF |
| `src/ingestion/layout.py` | Layout analysis: TextRepair (shifted fonts), DocumentLayout (reading order), FontHeadingDetector, `analyze_document` (sections, diagram/table section paths) |
| `src/ingestion/graph.py` | LangGraph pipeline definition with new nodes and edges |
| `src/utils/logging.py` | Logging configuration |
| `src/utils/part_numbers.py` | Part-number extraction / normalization for `part_numbers` metadata (shared with the query side) |
| `ingestion_main.py` | Entry point and pipeline execution |
| `manage_documents.py` | CLI for listing, deleting and updating ingested documents |

---

## Post-Ingestion Document Management

After documents are ingested into the vector database, use the `manage_documents.py` CLI tool to query, delete, or update them. This tool provides a user-friendly interface for document lifecycle management.

### Using the CLI Tool

```bash
# List all ingested documents
python manage_documents.py --list

# Delete a document and all its vectors
python manage_documents.py --delete report.pdf

# Prepare a document for re-ingestion
python manage_documents.py --update ./documents/report.pdf
```

---

### 7. list_documents - List Ingested Documents

**Purpose**: Query all documents currently stored in the vector database.

**Command**:
```bash
python manage_documents.py --list
```

**Output Example**:
```
====================================================================================================
ID         Document Name                                Chunks   Ingested At                   
====================================================================================================
a1b2c3d4   report.pdf                                   245      2026-11-12T10:30:45.123456
e5f6a7b8   whitepaper.pdf                               512      2026-11-12T10:35:12.789012
====================================================================================================

Total: 2 document(s) in vector database
Delete with: python manage_documents.py --delete <ID or filename>
```

**Information Returned**:
- Document ID (8 characters, derived from the filename, stable across re-ingestion)
- Document filename
- Number of chunks/vectors stored
- Ingestion timestamp
- File hash (for change detection)

**Use Cases**:
- Inventory of ingested documents
- Verify successful ingestion
- Check document status before update/delete
- Monitor storage usage

---

### 8. delete_document - Remove a Document

**Purpose**: Remove a document's vectors from Chroma and its extracted diagram files. Works for every ingested type (PDF, image, video).

**Command** (by document ID from `--list`, or by filename):
```bash
python manage_documents.py --delete a1b2c3d4
python manage_documents.py --delete report.pdf
```

**Interaction Flow**:
```
Document: report.pdf
ID:       a1b2c3d4
Chunks:   245
Diagram files: 37
Delete this document, its vectors and its diagram files? This cannot be undone. (y/n): y

Success! Deleted 245 vectors and 37 diagram files for 'report.pdf'
```

**Behavior**:
- Resolves the argument as a filename first, then as a document ID (case-insensitive). Images and videos are deleted by their stored name too, e.g. `"Dometic/Guides/Awnings/Power Awning Proper Extension.PNG"`
- Exits with an error if nothing matches
- Shows the document name, ID, chunk count and diagram file count, then asks for confirmation
- Deletes the document's diagram files, then all its chunks from Chroma
- The diagram files come from `document_diagram_files` (`src/ingestion/nodes.py`), which combines two sources:
  - the `diagram_path` of each of its `diagram_reference` chunks,
  - any file in `extracted_diagrams/` named with its image prefix, which catches files left over from an older extraction.
- Only files directly inside `extracted_diagrams/` are ever deleted (`DiagramExtractor.owns`). Another document's images, including a `manual.png` next to `manual.pdf`, are not touched

**Use Cases**:
- Remove outdated or incorrect documents
- Clean up storage space
- Delete documents that have been superseded
- Manage document versions

**Important Notes**:
- Removes vectors from the database and the document's images in `extracted_diagrams/`
- The file in `./documents/` is NOT affected, so the next ingestion run adds the document back unless the file is removed too
- This action cannot be undone (deleted vectors are permanently removed)
- Confirmation is required before deletion

---

### 9. update_document - Prepare for Re-ingestion

**Purpose**: Delete old vectors and diagram files and prepare a document for re-ingestion. Uses `delete_document`, so it works for every ingested type.

**Command**:
```bash
python manage_documents.py --update ./documents/report.pdf
```

**Interaction Flow**:
```
Preparing to update document: report.pdf
Chunks: 245, diagram files: 37
Delete old vectors and diagram files and prepare for re-ingestion? (y/n): y

Success! Deleted 245 old vectors and 37 diagram files for 'report.pdf'

Next steps:
  1. Modify report.pdf if needed
  2. Ensure the file is in ./documents/
  3. Run: python ingestion_main.py

The document will be re-ingested with its latest version.
```

**Workflow**:

1. **Delete old vectors**:
   ```bash
   python manage_documents.py --update ./documents/report.pdf
   ```

2. **Modify the PDF** (optional):
   - Edit, correct, or update the PDF file
   - Save changes to the same location

3. **Re-ingest the document**:
   ```bash
   python ingestion_main.py
   ```
   - The change detection system automatically detects the updated file
   - Only the modified document is re-processed through the pipeline

**Behavior**:
- Validates that the file exists and is a type the pipeline reads (PDF, jpg/jpeg/png or mp4)
- Checks if document exists in database
- Shows the chunk and diagram file counts and asks for confirmation before deletion
- Deletes all existing vectors and diagram files for the document (through `delete_document`)
- Returns the counts of deleted vectors and diagram files
- Does NOT automatically re-ingest (by design)
- Provides clear next steps

**Use Cases**:
- Update document with corrected information
- Fix incomplete ingestion (if error occurred first time)
- Refresh with new extraction methods (e.g., better table detection)
- Handle document version changes

**Alternative: Using Change Detection**:
Instead of manually calling `update_document()`, you can rely on automatic change detection:
1. Modify the PDF file (in-place or replace)
2. Run `python ingestion_main.py`
3. Change detection automatically re-processes the modified document (no manual deletion needed)

This is the recommended approach for most document updates.

---

## Document Management Quick Reference

| Operation | Command | Use Case |
|-----------|---------|----------|
| **List** | `python manage_documents.py --list` | View all documents, verify ingestion status |
| **Delete** | `python manage_documents.py --delete <ID or filename>` | Remove outdated/incorrect documents (vectors and diagram files) |
| **Update** | `python manage_documents.py --update <path>` | Delete old vectors and diagram files, prepare for re-ingestion |

---

## Troubleshooting

**Error: ".env file not found"**
- Ensure `.env` exists in project root
- Check you're running from `/home/michael24/4300-CS/HaRVey`

**Error: "Missing required environment variables"**
- Verify all variables in `src/config.py` are set in `.env`
- Ensure no placeholder values remain (no `<>` brackets)

**Error: "No PDF, image or video files found"**
- Create `./documents/` directory if it doesn't exist
- Add PDF, image or mp4 files to the directory (`python tests/build_corpus.py --copy` copies the test corpus)
- Verify PDFs are readable

**Error: "Embedding API connection failed"**
- Verify `EMBEDDING_BASE_URL` is accessible
- Check API key is valid
- Ensure embedding service is running

**First ingest after enabling Docling is slow / downloads files**
- The first Docling run downloads the layout and TableFormer model weights (a few hundred MB, to `~/.cache`) and needs network access once
- On CPU, ACCURATE mode takes several seconds per page (about 7 s on the Dexter catalog). Each document is converted once. Later runs read `.docling_cache/`, and change detection skips unchanged documents
- For a faster first pass, set `TABLE_STRUCTURE_MODE=fast`. This changes `parser_version`, so switching back re-ingests
- Documents Docling fails on fall back to pdfplumber, with an entry in `state.errors`. They are retried on the next run

**Ingestion killed (exit code 137, "Killed", or `oom-killer` in `dmesg`)**
- The process ran out of memory. A single Docling conversion can use about 3.6 GB
- With batched ingestion (default), only the current batch is lost: the batch's documents are retried one per process, and stored batches are kept. If even single documents die, free memory (close other programs), give WSL more memory (`memory=` in `%UserProfile%\.wslconfig`, then `wsl --shutdown`), or lower `INGEST_BATCH_PAGES`
- `INGEST_BATCH_PAGES=0` (single pass) holds the whole corpus in one process and is the most likely to be killed

**Many documents re-ingest at once**
- Expected after a `parser_version` change: switching `TABLE_EXTRACTOR` or `TABLE_STRUCTURE_MODE`, a version bump, or the first run after `parser_version` was added. To re-ingest only some top-level documents first, symlink them into an empty folder and run `DOCUMENT_INPUT_DIR=<folder> python ingestion_main.py`. Stored names are paths relative to the input folder, so they stay the same

**Error: "Chroma connection failed"**
- Verify `CHROMA_PERSIST_DIRECTORY` path exists or is writable
- Check disk space available
- Ensure no permission issues with database directory
