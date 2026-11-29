# HaRVey: Progress Report, from Plan to OCR

- **Name:** Michael Warner
- **Repository:** `https://github.com/michaelwarner27/AI4300/tree/main/HaRVey`
- **Branch:** `docling-integration` (code evaluated in the last run: commit `2fdc2168`; results: commit `2d43bb6c`)
- **Date:** 2026-11-28

This report follows HaRVey from the project plan (U0-HW-10) through the vertical slice (U0-HW-11) and the refinement checkpoint (U0-HW-12) to the OCR work done since. That work has two parts:

- **Docling table extraction:** replacing pdfplumber with Docling's TableFormer model.
- **OCR:** reading scanned pages, and reading text that exists only inside figures.

It was measured against a **baseline recorded before any OCR** and then in **four runs**: three on the Dexter trailer catalog and one on the whole corpus. The report summarizes the improvements, the regressions and what to do next.

---

## Summary

| | U0-HW-11 | U0-HW-12 | Baseline (before OCR) | Now (full-1) |
|---|---|---|---|---|
| **Date** | Nov 18 | Nov 25 | Nov 26–28 | Nov 28 |
| **Corpus** | 7 manuals | 49 manuals, 5,822 chunks | 49 manuals + Dexter catalog (100 pages), 6,757 chunks | 50 PDFs + 15 images/videos, 6,982 chunks |
| **Original questions (Q01–Q12)** | 9/12 (graded later) | 12/12 | – | 12/12 |
| **Whole suite, non-Dexter cases** | – | 57/65 | – | 58/65 |
| **Dexter tables stored intact (row recall)** | – | – | 9% | **77%** |
| **Image-only labels found** | – | – | 0 of 7 | **7 of 7** |
| **Dexter retrieval R@10 (strict / lenient)** | – | – | 67% / 89% | 69% / 89% |
| **Dexter end-to-end runs passed** | – | – | 24/30 | 29/36 (two image-only cases now pass) |
| **Ingestion self-tests** | – | – | 238/239 | 317/317 |

- **Main wins:**
  - Tables now reach the database whole, with their headers.
  - Text that exists only in pictures is now searchable.
  - Scanned pages are read: 7 manuals, 22 pages.
  - Part-number lookups rank the right page first more often (MRR 0.73 → 0.92).
- **Main regressions:**
  - One clarify case (C10) now fails consistently. It is linked to how Docling formats tables with merged header cells.
  - Table-cell retrieval went up and then came back down to the baseline (70% → 80% → 70%), because OCR text from figures competes with tables in keyword search.
  - Ingesting the whole corpus now needs far more compute and memory. The first full run was killed by the out-of-memory killer.
- **Largest remaining issue:** wrong section headings on the catalog's near-identical pages. It is unrelated to OCR, and it explains most of the remaining Dexter failures.

---

## 1. Progress Across the Checkpoints

### U0-HW-10: Project plan (Nov 10)

- **Problem:** RV technicians and owners lose time searching fragmented repair manuals.
- **Design:** a RAG system with a ReAct agent. It retrieves from a vector database of manuals and answers with citations, or says the evidence is insufficient.
- **Planned measures:**
  - retrieval precision ≥ 80% and recall ≥ 70% (top 10);
  - LLM accuracy ≥ 85%, with hallucinations < 10%;
  - 100% of safety warnings kept;
  - deploy, revise and do-not-use thresholds.
- **State:** one trial document, and a basic ingest and query pipeline.

### U0-HW-11: Vertical slice (Nov 18)

- **Corpus and test:** 7 manuals and 12 single-turn questions.
- **Result:** graded by hand as 10 yes, 1 partial, 1 no. U0-HW-12 later graded it with the automatic checks: **9/12**.
- **Agent:** one search and one LLM call per question, and no conversation history.
- **Diagrams:** parsed, but not returned (Q06).
- **Lesson recorded then:** "data is only as good as your ability to parse it". Chunks needed their section headings.

### U0-HW-12: Refinement (Nov 25)

- **Corpus:** 49 manuals, 5,822 chunks.
- **New capabilities:**
  - section-aware chunks and diagram context;
  - conversation history and follow-up rewriting;
  - hybrid search (dense, BM25 and exact part numbers) and exact-code lookup;
  - clarifying questions and answer checks;
  - a web interface that shows diagrams.
- **Results:**
  - the 12 original questions: **12/12**;
  - the whole 65-case suite: **57/65** cases and 303/315 checks, with 0 pipeline errors.
- **Known gaps listed then:**
  - no OCR (image-only pages unreadable);
  - conflicting revisions (R10, S08);
  - clarify options limited to the retrieved manuals (C13).
- **Plan:**
  1. Ingest images and videos.
  2. Ingest the 500-page parts catalog and test hybrid search.
  3. OCR for pages with little text.
  4. OCR for richer diagram metadata.

### After U0-HW-12: plan items 1 and 2 (Nov 25–28)

- **Images and videos:** standalone image and video files are now ingested. Images become diagrams; videos become text chunks named by folder and filename. 15 such files are in the corpus.
- **Dexter catalog:** the first 100 pages of the Dexter catalog were added, as a hard, table-heavy test.
- **Test plan:** a four-layer test plan was built for it, with verified ground truth: 11 tables, 40 retrieval queries, 32 probes and 16 end-to-end cases.
- **Baseline:** the baseline was recorded before any OCR work (section 3).

### Since: plan items 3 and 4 (Nov 28)

Implemented in four steps, each committed and measured:

| Phase | What it adds |
|---|---|
| **1. Docling tables** | TableFormer replaces pdfplumber (OCR off; it reads the text layer). Header rows come from the table structure. Conversions are cached. Large tables are split at row boundaries, repeating the header on every part. A `parser_version` on every chunk triggers re-ingestion when parsing changes |
| **2. Scanned pages** | Pages with images and almost no text layer are OCR'd with Docling and RapidOCR. Their headings become sections, merged with the digital pages in page order |
| **2b. Figure OCR** | Every figure crop is OCR'd, and the cleaned text is added to its diagram chunk as `Text in figure (OCR): …` |
| **Hardening** | A per-document Docling timeout, a cache shared across runs, step timing in the ingestion summary, and a plan for batched ingestion after the out-of-memory kill |

---

## 2. How the OCR Work Was Measured

### Test document and layers

The Dexter catalog was chosen because it has what the pipeline handled worst:

- many tables, whose rows pdfplumber returned as fragments;
- near-identical pages for different models;
- labels that exist only in images.

| Layer | Script | What it measures | Needs |
|---|---|---|---|
| 1. Ingestion snapshot | `tests/dexter_snapshot.py` | Chunk counts, tables extracted → kept → stored, page-tag accuracy, section-path accuracy, 32 probes (text that must be present, or is expected missing because it exists only in images) | No servers |
| 2. Table fidelity | `tests/dexter_tables.py` | 11 verified tables: found, row recall, cell accuracy, header kept, plus header-repeated and no-row-cut checks for split tables | No servers |
| 3. Retrieval | `tests/dexter_retrieval.py` | 40 queries: recall@1/5/10, MRR, whether the right page reaches the LLM's context. **Strict** counts the true page only; **lenient** also accepts the page before, because of a known page-tag bug | Embedding server |
| 4. End to end | `tests/test_queries.py --only DX --repeat 3` | 16 cases, 3 runs each, graded on reply kind, cited pages and facts | Embedding + LLM servers |

The whole 81-case suite (`tests/test_queries.py`) was run at the end, to check that the other manuals did not get worse.

### The runs

| Run | Date | What changed | Re-ingested |
|---|---|---|---|
| **Baseline** | Nov 26–28 | pdfplumber tables, no OCR (commit `d8506738`) | All |
| **ocr-1** | Nov 28 | Phase 1: Docling tables, table chunks up to 1,000 characters | Dexter + one Dometic manual |
| **ocr-2** | Nov 28 | + table chunks up to 2,500 characters, scanned-page OCR, figure OCR | Dexter + one Dometic manual |
| **ocr-3** | Nov 28 | Figure OCR text only on the first copy of a repeated image | Dexter + one Dometic manual |
| **full-1** | Nov 28 | Copies keep their figure OCR text when an image repeats on ≤ 3 pages; whole corpus | All 65 documents |

All runs use Gemma-4-26B-A4B (temperature 0.7) and Qwen3-Embedding-8B, with chunks of 1,000 characters and 100 overlap.

---

## 3. Results

### 3.1 Ingestion snapshot (Dexter)

| Measure | Baseline | ocr-1 | ocr-2 | ocr-3 | full-1 |
|---|---|---|---|---|---|
| Chunks: text / table / diagram | 232 / 41 / 647 | 229 / 162 / 647 | 229 / 139 / 647 | 229 / 139 / 647 | 229 / 139 / 647 |
| Tables extracted → kept → stored | 460 → 41 → 41 | 140 → 139 → 162 | 140 → 139 → 139 | same | same |
| Header-only stored tables | 40 | 0 | 0 | 0 | 0 |
| Split tables (header repeated / no row cut) | – | 21 (21/21, 21/21) | 0 (no table above 2,500 characters) | 0 | 0 |
| **Image-only probes found** | **0 / 7** | 0 / 7 | **7 / 7** | 2 / 7 | **7 / 7** |
| Table probes found (expected missing at baseline) | 0 / 7 | 7 / 7 | 7 / 7 | 7 / 7 | 7 / 7 |
| Text chunks fully on their tagged page | 69.1% | 70.9% | 70.9% | 70.9% | 70.9% |
| Section path current | 36.3% | 34.2% | 34.7% | 34.7% | 34.7% |

### 3.2 Table fidelity (11 verified tables)

| Stage | Baseline | ocr-1 to full-1 |
|---|---|---|
| Extracted: found / row recall / cell accuracy | 7 / 34% / 44% | 9 / 77% / 81% |
| **Stored: found / row recall / cell accuracy** | **1 / 9% / 9%** | **9 / 77% / 81%** |
| Header kept (stored) | 1 / 9 | 8 / 9 |
| Pieces per table found | 2.86 (extracted) | 1.0 |

Table fidelity did not change after ocr-1: later changes did not touch tables.

### 3.3 Retrieval (40 queries; strict)

| Category (cases) | Baseline | ocr-1 | ocr-2 | ocr-3 | full-1 |
|---|---|---|---|---|---|
| **All, not xfail (36):** R@10 / MRR | 67% / 0.43 | 72% / 0.45 | 69% / 0.45 | 72% / 0.46 | 69% / 0.47 |
| All: right page in the LLM's context | 83% | 86% | 86% | 86% | 86% |
| Part number (8): R@1 / MRR | 62% / 0.73 | 75% / 0.85 | 75% / 0.85 | 75% / 0.85 | **88% / 0.92** |
| Spec (8): R@10 / in context | 38% / 75% | 38% / 88% | 38% / 88% | 38% / 88% | 38% / 88% |
| Table cell (10): R@10 | 70% | **80%** | 70% | **80%** | 70% |
| Table cell: a table chunk in the top 10 | 1 / 9 | 6 / 9 | 4 / 9 | 5 / 9 | 4 / 9 |
| Disambiguation (6): MRR | 0.08 | 0.08 | 0.13 | 0.13 | 0.13 |
| Image only (5): R@10 strict / lenient | 20% / 80% | 20% / 80% | 40% / 40% | 20% / 40% | 20% / 40% |
| All (36), lenient: R@10 / MRR | 89% / 0.69 | 89% / 0.69 | 89% / 0.69 | 89% / 0.69 | 89% / 0.69 |

### 3.4 End-to-end Dexter cases (16 cases × 3 runs)

| Case | Baseline | ocr-1 | ocr-2 | ocr-3 | full-1 |
|---|---|---|---|---|---|
| DX01 part number K23-026-00 | KFAIL (page tag) | **PASS** | PASS | PASS | PASS |
| DX02, DX05, DX07, DX09, DX11, DX12, DX16 | PASS | PASS | PASS | PASS | PASS |
| DX03, DX10 | KFAIL (page tag) | KFAIL | KFAIL | KFAIL | KFAIL |
| DX04 hanger kit | PASS | PASS | PASS | PASS | FLAKY 2/3 (one run returned no sources) |
| DX06, DX08 #9 Torflex values | FAIL | FAIL | FAIL | FAIL | FAIL |
| DX13 arm length (image only) | XFAIL | XFAIL | XFAIL* | **PASS** | PASS |
| DX14 axle label location | XFAIL | XFAIL | XFAIL* | KFAIL (out of scope) | KFAIL |
| DX15 made in America (image only) | XFAIL | XFAIL | XFAIL* | **PASS** | PASS |
| **Ordinary runs passed** | **24 / 30** | 24 / 30 | 24 / 30 | **30 / 36** | 29 / 36 |

\* **Test changes after ocr-2:** in ocr-2, DX15 already answered correctly and DX13 gave a correct, differently worded answer, but the tests rejected them. Before ocr-3 the tests were changed (user decision, recorded in `tests/test-queries.md`):

- **DX15** accepts any catalog page, because the logo appears on many pages.
- **DX13** accepts "center of the inner bar", the catalog's own wording for the center of the axle.
- **DX14** is marked out of scope, because it asks for a spatial relation in a picture.

### 3.5 Whole suite against U0-HW-12 (65 non-Dexter cases, one run each)

| Measure | U0-HW-12 (report 016) | full-1 (report 024) |
|---|---|---|
| **Cases passed** | **57 / 65** | **58 / 65** |
| Checks passed | 303 / 315 | 307 / 315 |
| Extra searches (in 77 turns) | 3 | 2 |
| Pipeline errors | 0 | 0 |
| By group: Q / RW / C / M / R / S | 12/12 · 13/13 · 9/14 · 5/6 · 10/11 · 8/9 | 12/12 · 13/13 · 9/14 · 5/6 · 10/11 · 9/9 |
| Newly passing | – | C07, C09, S08 |
| Newly failing | – | C04, C10 |

**Follow-up on the newly failing cases** (3 runs each, on the new database and on the backup from before OCR):

- **C04:** 0/3 on both databases, so it was not caused by this work. It passed once in report 016, which fits the run-to-run variation U0-HW-12 noted for clarify cases.
- **C10:** 0/3 on the new database against 2/3 on the old one, so it is a likely regression (section 5).

### 3.6 Cost and robustness

| Item | Value |
|---|---|
| Docling table conversion (CPU, ACCURATE) | About 7.6 s per page (Dexter: 762 s for 100 pages). One document took 827 s |
| Scanned-page OCR | MaxxFan Troubleshooting (8 of 13 pages scanned): 170 s |
| Figure OCR | About 1.8 s per crop OCR'd (Dexter: 419 crops in 737 s). Repeated images are OCR'd once |
| Repeat run from cache | Dexter figure OCR in 0.4 s; whole-corpus parsing in 3.9 min (0 conversions) |
| Whole-corpus first pass | About 2.5 h of conversion and OCR (pre-warm 79 min plus about 70 min done by the killed first attempt) |
| Whole-corpus ingestion from cache | 42.8 min, of which embedding took 36.5 min |
| Memory | First attempt killed at 5.9 GB (7 GB WSL machine). One Docling conversion uses up to 3.6 GB. Ingestion from cache peaks around 1.8 GB |
| Self-tests (`verify_ingestion.py`) | 238/239 at baseline → 317/317 |

---

## 4. Notable Improvements

1. **Tables reach the database whole.**
   - **Before:** pdfplumber split the catalog's tables into one-row pieces, and the junk filter dropped all but 41, 40 of which were header rows with no values. Only 1 of the 11 verified tables was stored intact (row recall 9%).
   - **Now:** Docling stores 9 of 11 whole, with headers (row recall 77%, cell accuracy 81%).
   - **Formatting:** multi-line cells such as `Nominal Capacity (BTU HR) Cooling` (Dometic Unit Data table) are on one line, so markdown rows no longer break.
2. **Image-only text is searchable.**
   - All 7 labels that existed only in pictures are now in their diagram chunks: "Arm Length", "Center of Axle", "Center of Spindle", "Top of Frame" and "Axle Location" (p45), "Axle Label" (p7) and "Made in America" (p15).
   - DX13 and DX15, which failed at the baseline, now pass 3/3.
3. **Scanned pages are read.**
   - 7 manuals with 22 scanned pages now produce text and tables, with section headings.
   - Example: the MaxxFan Troubleshooting parts lists (part numbers by model range) and its PROBLEM / CAUSE / SOLUTION tables.
   - Before, these pages gave no text at all.
4. **More accurate part-number and page answers.**
   - Part-number R@1 rose from 62% to 88% and MRR from 0.73 to 0.92.
   - DX01 (K23-026-00) now cites the right page. The new table chunk carries page 15, while the old text chunk was tagged a page early.
5. **More checks pass across the suite** (303 → 307 of 315), with S08 (safety warning) passing. No pipeline errors.
6. **Infrastructure:**
   - `parser_version` makes parser changes re-ingest automatically.
   - Docling and figure OCR results are cached by file and image hash.
   - A per-document timeout, and fallbacks: a Docling failure falls back to pdfplumber, and an OCR failure skips that text.
   - Step timing in the ingestion summary.
   - The self-tests grew from 239 to 317 checks, including a synthetic scanned-only PDF fixture.

---

## 5. Regressions

| Regression | Evidence | Cause | Status |
|---|---|---|---|
| **C10 now fails** (Blizzard roof thickness when the model is unknown) | 0/3 on the new database, 2/3 on the old one | The answer reads only half of the non-ducted two-panel table and misses the 1.75″ minimum. The values are identical, but Docling copies merged header text into every cell it spans ("Ceiling Thickness" twice, "# Of Rows To Cut" repeated into the Min/Max row) | Open: fix proposed (section 6, item 1) |
| **Table-cell R@10 back to the baseline** (70%) | 80% in ocr-1 and ocr-3, 70% in ocr-2 and full-1 | OCR text on figures competes with tables in keyword (BM25) search. In ocr-2, the same overhang drawing on 10 pages carried the same words as the query and pushed the p14 table from rank 8 to 13. The ocr-3 fix restored 80%. In full-1, two bracket drawings (p52, p54) that now keep their OCR text put the p14 table at rank 12, just outside the top 10 | Partly fixed; one case sits right at the cut-off |
| **#9 Torflex queries drop** (DXR-T05, T06 out of the top 20; DX06 and DX08 still fail) | Ranks 13 and 20 at baseline; unranked now | The p45 tables carry a stale section path ("Easy to identify retail packaging"), so nothing in them says "#9 Torflex". Now that they are whole tables, they look almost identical to the other Torflex pages' tables, which outrank them | Not an OCR issue; needs the section-heading fix |
| **Image-only retrieval, lenient** | R@10 80% → 40% | Lenient scoring also accepts the page before. Figure OCR adds diagram chunks that now win on their own page or on another page with the same drawing (e.g. p43 against p45, or p75/p85 outside the expected list) | Partly a ground-truth issue (DXR-X02 lists pages only up to p79) |
| **Section path current** | 36.3% → 34.7% | Table chunks inherit the same stale paths as the text, and there are now 139 of them instead of 41 | Same root cause as the #9 Torflex row |
| **Ingestion cost and memory** | About 2.5 h first pass; out-of-memory kill at 5.9 GB | Docling models (two sets: OCR and non-OCR) plus memory growth across documents, in one process | Worked around by pre-warming one PDF per process. Batched ingestion is planned |
| **Larger table chunks** | Largest 1,208 → 1,429 characters | Whole tables instead of fragments. With chunks up to 1,000 characters, the Dometic Unit Data table split into 10 parts, so the limit was raised to 2,500 (2 parts) | Accepted; spanned-cell repetition (section 6, item 1) would shrink tables further |

**Not regressions:**

- **C04** fails on the old database too.
- **DX04's** one empty-source run in 3 looks like run-to-run variation.

---

## 6. Possible Improvements

In rough order of value per effort:

1. **Stop repeating merged-cell text** in table headers. Keep a merged header's text once, instead of copying it into every column or row it spans. This should fix C10, make two-panel tables readable, and shrink tables such as the Dometic Unit Data table. Cheap to test: the conversions are cached.
2. **Fix stale section headings on catalog pages.** This is the largest remaining source of errors:
   - DX06 and DX08 quote the #8 Torflex table for #9 questions;
   - DXR-T05 and T06;
   - only 35% of section paths are current.
   - Docling's heading detection could be compared with the current font-based detector on this catalog (Phase 3 of the Docling plan).
3. **Fix the page-tag bug.** Text chunks take the page they start on, so many cite page N−1. The strict-against-lenient gap (69% vs 89% R@10) and two of the known failures (DX03, DX10) come from this.
4. **Keep figure OCR text from crowding out tables and text:**
   - weight OCR text lower in keyword search, or index it in a separate field;
   - filter logos and boilerplate;
   - tune the repeat threshold (`FIGURE_OCR_MAX_REPEAT_PAGES`, now 3).
5. **Batched ingestion,** already planned in `requirements/batched_ingestion_plan.md`: page-budget batches, a fresh process per batch, and each batch stored as it finishes. This removes the memory limit, and progress survives a crash.
6. **Recover the two missed tables** (p15 hubs, p96 springs). Keep pdfplumber's table where Docling finds none in the same region, or try Docling's other table settings.
7. **Clean the remaining extraction errors:** some merged cells (e.g. `10.7" 12.5"` on p43) and doubled OCR cells in one MaxxFan parts table.
8. **Evaluation:**
   - repeat the whole suite 3 times (single runs vary by about 1–2 cases);
   - fix incomplete expected pages (DXR-X02 should include p75 and p85);
   - measure precision and recall as planned in U0-HW-10, which the current harness does not report.
9. **Hardware:** a GPU would cut Docling's ACCURATE mode from seconds per page. On CPU, `TABLE_STRUCTURE_MODE=fast` is an option for quick re-runs.

**Out of scope:** spatial questions about pictures (DX14, e.g. where a label sits on the axle) would need a vision model.

---

## 7. Limitations of This Evaluation

- **Single runs** for the whole suite. U0-HW-12 already saw C07, C10, M06 and Q08 change between runs of nearly the same code, so a difference of one or two cases is within that variation. The new failures were therefore re-run 3 times.
- **Only two documents in the early runs.** ocr-1, ocr-2 and ocr-3 re-ingested only Dexter and one Dometic manual, while the other 63 documents kept their older chunks. full-1 is the only run with every document on the same parser.
- **Several changes between ocr-1 and full-1:** the larger table chunks and figure OCR came together in ocr-2, and the repeat rule changed twice. A separate run with 1,000-character table chunks (`exp-t1000`) showed that chunk size was not the cause of the table-cell drop.
- **Test changes:** DX13, DX14 and DX15 were changed after ocr-2 (section 3.4). Rows that compare them across that change are marked.
- **One catalog** (100 of 516 pages) and one LLM. The catalog has an unusually high share of near-identical pages, which magnifies the section-heading issue.
- **Grader limits:** facts are checked with regular expressions, so a correct reply worded differently can fail (as DX13 did) and a wrong one can slip through.

---

## Appendix: Evidence

| Evidence | Location |
|---|---|
| Baseline | `tests/results/dexter/baseline/README.md`, report `query_results_018.txt` |
| Runs | `tests/results/dexter/{ocr-1,ocr-2,ocr-3,full-1}/README.md` (plus `snapshot.json`, `tables.json`, `retrieval.json`) |
| Table chunk size experiment | `tests/results/dexter/exp-t1000/` |
| End-to-end reports | `query_results_019.txt` (ocr-1), `020` (ocr-2), `021`–`022` (ocr-3), `023` (full-1 DX), `024` (full-1 whole suite), `025`–`026` (C04/C10 follow-up) |
| U0-HW-12 reference | `query_results_016.txt` |
| Plans | `requirements/docling_integration_plan.md`, `requirements/batched_ingestion_plan.md`, `tests/dexter-ocr-test-plan.md` |
| Pipeline documentation | `requirements/ingestion.md` |

**Reproducing a run:**

```bash
python ingestion_main.py
python tests/dexter_snapshot.py  --label <run> && python tests/dexter_snapshot.py  --compare baseline <run>
python tests/dexter_tables.py    --label <run> && python tests/dexter_tables.py    --compare baseline <run>
python tests/dexter_retrieval.py --label <run> && python tests/dexter_retrieval.py --compare baseline <run>
python tests/test_queries.py --only DX --repeat 3
python tests/test_queries.py
```
