# Whole corpus: full-1 (Docling tables, scanned-page OCR, figure OCR v3)

The first whole-corpus run with every Phase 1, 2 and 2b change (`docling-tables-v2+ocr-v1-rapidocr+figocr-v3-rapidocr`). All 65 documents were re-ingested.

## Run and timing (2026-11-28)

The first attempt (16:47) was killed by the out-of-memory killer after 70 minutes, at document 45 of 65: the process had grown to 5.9 GB on a 7 GB WSL machine. Nothing was stored, but the caches survived. The second attempt pre-warmed the caches one PDF per process, then ingested everything from the cache. See [`requirements/batched_ingestion_plan.md`](../../../../requirements/batched_ingestion_plan.md) for the follow-up.

| Stage | Time |
|---|---|
| Pre-warm (50 PDFs, one process each: Docling conversion + figure OCR) | 79.2 min (plus about 70 min of cache filled by the killed first attempt) |
| Ingestion (all from cache) | 42.8 min |
| &nbsp;&nbsp;load_documents | 4 s |
| &nbsp;&nbsp;parse_documents | 3.9 min (0 Docling conversions, 46 cached; 0 figure OCR calls, 2,246 cached) |
| &nbsp;&nbsp;extract_metadata | 30 s |
| &nbsp;&nbsp;chunk_text | 1 s (6,982 chunks) |
| &nbsp;&nbsp;generate_embeddings | 36.5 min |
| &nbsp;&nbsp;store_vectors | 25 s |
| Dexter snapshot / tables / retrieval | 6 s / 4 s / 20 s |
| DX cases ×3 | 3.8 min |
| Full `test_queries.py` ×1 (81 cases) | 9.0 min |

**Memory:**

- A single Docling conversion used up to 3.6 GB in its own process.
- The cached ingestion peaked around 1.8 GB.

**Docling timeout:** the Coleman parts manual hit the pipeline's 600 s timeout in the first attempt. With 1,800 s in the pre-warm, it finished in 827 s and is cached.

**Corpus totals:**

- Scanned pages: 7 documents with 22 scanned pages OCR'd.
- Figure OCR: 2,934 crops. 1,665 got OCR text; 416 copies of widely repeated images got none; 0 failed.

## Dexter (baseline → full-1)

| Signal | Baseline | ocr-3 (Dexter only, figocr-v2) | full-1 |
|---|---|---|---|
| Image-only probes found | 0 of 7 | 2 of 7 | **7 of 7** |
| Stored table row recall / tables found | 9% / 1 of 11 | 77% / 9 of 11 | 77% / 9 of 11 |
| Header-only stored tables | 40 | 0 | 0 |
| Retrieval R@10, all | 67% | 72% | 69% |
| Retrieval R@10, table cell | 70% | 80% | 70% |
| Part-number MRR | 0.73 | 0.85 | 0.92 |
| DX ordinary runs | 24/30 | 30/36 | 29/36 (DX04 flaky 2/3: one run returned no sources) |

**Retrieval details:**

- **DXR-T01** (D35 overhang, p14 table) is at rank 12, against 10 in ocr-3. Under the 3-page rule, two bracket drawings on p52 and p54 ("will vary … SIDE spindle TOP MOUNT …") now keep their OCR text, and they rank 10th and 11th.
- **DXR-X02** (center of spindle to top of frame): the drawing's best hits are p75 and p85 (ranks 8 and 10). Those pages carry the same drawing, but the case's expected-page list stops at p79.

## Whole query suite (81 cases, one run each)

| | Before Docling (`query_results_016`, 2026-11-25) | full-1 (`query_results_024`) |
|---|---|---|
| Non-DX cases passed | 57/65 | 58/65 |
| Failing | C03, C07, C08, C09, C13, M06, R10, S08 | C03, C04, C08, C10, C13, M06, R10 |

**Follow-up on the two new failures** (3 runs each, new database against the pre-Docling backup `chroma_db.bak-pre-docling`):

| Case | New database | Old database | Verdict |
|---|---|---|---|
| C04 (winterize: should ask which water heater) | 0/3 | 0/3 | Not caused by this work (it already fails on the old database) |
| C10 (Blizzard roof thickness, model unknown) | 0/3 | 2/3 | **Likely regression.** The answer stops at the 3.25″ row of the non-ducted p9 two-panel table and misses the 1.75″ minimum. The table values are identical; Docling's repeated spanned header cells ("Ceiling Thickness" twice, "# Of Rows To Cut" repeated into the Min/Max row) plausibly confuse the model |

Reports: [`query_results_023.txt`](../../query_results_023.txt) (DX ×3), [`query_results_024.txt`](../../query_results_024.txt) (whole suite), [`query_results_025.txt`](../../query_results_025.txt) (C04/C10, new database), [`query_results_026.txt`](../../query_results_026.txt) (C04/C10, old database).
