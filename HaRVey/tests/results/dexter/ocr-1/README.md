# Dexter catalog: ocr-1 (Docling tables, Phase 1)

Phase 1 of [`requirements/docling_integration_plan.md`](../../../../requirements/docling_integration_plan.md), measured against the [baseline](../baseline/README.md).

| | |
|---|---|
| **Recorded** | 2026-11-28 |
| **Pipeline** | Same as the baseline, except for tables: Docling 2.154.0 TableFormer (ACCURATE, OCR off) replaces pdfplumber. Large tables are split at row boundaries, with the header rows repeated (`TABLE_CHUNK_SIZE` = `CHUNK_SIZE` = 1000) |
| **Re-ingested** | Only the Dexter catalog and the Dometic 457915 manual. The other 48 documents still hold their pdfplumber-era chunks (whole-corpus re-ingest pending) |
| **Docling cost** | Dexter: 762 s for 100 pages on CPU (about 7.6 s/page), once. The ingest itself read the cache (0 s) |
| **Ingestion** | Dexter: 1,038 chunks (229 text, 162 table, 647 diagram), no errors |

## Headline results

| Signal | Baseline | ocr-1 |
|---|---|---|
| Tables extracted → kept by filter → stored chunks | 460 → 41 → 41 | 140 → 139 → 162 (21 tables split) |
| Header-only stored tables | 40 of 41 | 0 |
| Ground-truth tables found (stored) | 1 / 11 | 9 / 11 |
| Stored row recall / cell accuracy | 9% / 9% | 77% / 81% |
| Header kept (stored) | 1/9 | 8/9 |
| Split tables: header repeated / no row cut | n/a | 21/21 / 21/21 |
| Largest table chunk | 1,208 chars | 993 chars |
| Retrieval R@10 (all, strict) | 67% | 72% |
| Retrieval "in context" (all, strict) | 83% | 86% |
| DX ordinary runs passed | 24/30 | 24/30 |
| Image-only probes / DX13–DX15 | missing / XFAIL | missing / XFAIL (Phase 2b) |

## Layer 1: snapshot

- **Probes:** 7 table probes moved from `pass` to `xpass` (p45 tire rows and values, p15 `182753`, p14 `15.75`). `K23-026-00` (p15) went from known_fail to pass, because the new p15 table chunk carries the right page.
- **Page tags:** 69.1% → 70.9% on their page.
- **Section path current:** 36.3% → 34.2%. Table chunks inherit the stale section paths (baseline point 2), and there are now 162 of them instead of 41.
- **Text chunks:** text chunks on p75, p77, p83 and p94 lost 30–50% of their characters. No text was lost: every word that was in a text chunk before is still in one. The text moved to chunks tagged with a neighbouring page, because the bogus heading `SPINDLE HUB TYPE MINIMUM NO BRACKET ZONE MAXIMUM` (a table header row) no longer splits the section.

## Layer 2: table fidelity

- **Found:** 9 of 11 tables, each in one piece, all with headers but one.
- **Not found:**
  - `p15-hubs` (the "HUB ONLY" table): Docling detects the neighbouring hub tables on p15 but not this one.
  - `p96-brake-springs-adjusters`: Docling finds only a bearings table on p96.
- **Partial:**
  - `p32-hanger-kits` (71% rows): some rows merged.
  - `p45-articulation` (50% rows, 92% cells): some rows have one cell merged with its neighbour.
- **Scorer fix:** `norm()` now maps the em dash `—` to `-`, as its docstring already promised. Without it, `p14-d35-overhang` (`STRAIGHT—2 3/8"`) scored 0% although Docling extracts every row. pdfplumber's extracted score is unchanged by the fix (34%).

## Layer 3: retrieval

| Category | R@10 baseline → ocr-1 | MRR |
|---|---|---|
| Part number | 88% → 100% | 0.73 → 0.85 |
| Table cell | 70% → 80% | 0.36 → 0.35 |
| Spec | 38% → 38% | 0.18 → 0.18 (in context 75% → 88%) |
| Disambiguation | 50% → 50% | 0.08 → 0.08 |
| All (not xfail) | 67% → 72% | 0.43 → 0.45 |

**Regressions:** DXR-T05 and DXR-T06 (#9 Torflex bracket F and articulation) fell out of the top 20, from ranks 13 and 20. The p45 tables carry the stale section path, so nothing in them says "#9 Torflex", and they now compete with near-identical whole tables from the other Torflex pages. The fix is the section-path / heading issue, not table extraction.

## Layer 4: end-to-end DX ([`../../query_results_019.txt`](../../query_results_019.txt))

| Result | Cases |
|---|---|
| PASS 3/3 | DX01 (was KFAIL page-tag), DX02, DX04, DX05, DX07, DX09, DX11, DX12, DX16 |
| FAIL 0/3 | **DX06**: now cites the right page (p45) in all runs, but reads the 4.80-12 row from a flat text chunk and picks the 10° column (9.4") instead of 0° (8.4"). **DX08**: still quotes the #8 Torflex values from p43 |
| KFAIL (page-tag) | DX03, DX10 |
| XFAIL | DX13, DX14, DX15 (image-only, Phase 2b) |

## Not yet run

- Whole-corpus re-ingest, and `python tests/test_queries.py --repeat 1` to check that the RV manuals didn't get worse.
- `python tests/compare_tables.py` on every PDF. So far it has run only on Dometic (4/4 section paths equal, no heading changes) and Dexter (31/41 equal). In the 10 Dexter differences, layout analysis had taken a table header row as a heading, and Docling's table box now covers that row. Headings lost: 4, all table header rows. Headings gained: 2 real kit titles on p28 and p34.
