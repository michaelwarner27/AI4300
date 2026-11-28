# Dexter catalog: ocr-2 (Docling tables + scanned-page OCR + figure OCR)

Phases 1, 2 and 2b of [`requirements/docling_integration_plan.md`](../../../../requirements/docling_integration_plan.md), compared with the [baseline](../baseline/README.md) and [ocr-1](../ocr-1/README.md) (Phase 1 only).

| | |
|---|---|
| **Recorded** | 2026-11-28 |
| **Changes since ocr-1** | `TABLE_CHUNK_SIZE` 1000 → 2500. Scanned-page OCR is on, but Dexter has no scanned pages, so it has no effect here. Figure OCR (RapidOCR) is on |
| **Re-ingested** | Only the Dexter catalog and the Dometic 457915 manual (whole-corpus run pending) |
| **Figure OCR cost** | Dexter: 647 crops, 19 skipped as small, 209 duplicates reused, 419 OCR'd in 737 s (about 1.8 s per crop on CPU), 454 crops with text, 0 failures. Dometic: 41 crops, 68 s. A second pass over all Dexter crops took 0.4 s (419 cache hits, 0 OCR calls) |
| **Ingestion** | Dexter: 1,015 chunks (229 text, 139 table, 647 diagram), no errors |

## Headline results

| Signal | Baseline | ocr-1 | ocr-2 |
|---|---|---|---|
| Image-only probes found | 0 of 7 | 0 of 7 | **7 of 7** (xpass) |
| Stored row recall / tables found | 9% / 1 of 11 | 77% / 9 of 11 | 77% / 9 of 11 |
| Header-only stored tables | 40 | 0 | 0 |
| Table chunks (split tables) | 41 | 162 (21) | 139 (TABLE_CHUNK_SIZE 2500) |
| Retrieval R@10, all (strict) | 67% | 72% | 69% |
| Retrieval R@10, image-only | 20% | 20% | 40% (DXR-X02 now an XPASS) |
| DX ordinary runs passed | 24/30 | 24/30 | 24/30 |
| DX13–DX15 | XFAIL | XFAIL | XFAIL (see below) |

## Layer 1: snapshot

- **Image-only probes:** all now xpass.
  - p45: "Arm Length", "Center of Spindle", "Center of Axle", "Top of Frame", "Axle Location"
  - p7: "Axle Label"
  - p15: "Made in America"
- **Target crops:** all three pass the size and duplicate filters and carry the text in a `Text in figure (OCR):` line:
  - `p6_fig0` (635×255): `AXLE LABEL`. The figure's other labels are already in the text layer, so the caption filter removes them.
  - `p14_fig0` (153×124): `DEXTER MADE IN AMERICA`
  - `p44_fig0` (526×321): `Center of Spindle to Top of Frame Start Angle Arm Length Center of Axle Axle Location Center of Spindle`
- **Known failures:** `L68149 INNER/L44649 OUTER` (p14) and `K23-026-00` (p15) went from known_fail to pass.
- **Text chunks:** unchanged from ocr-1, 229. Only diagram chunks gained OCR lines.

## Layer 2: tables

Same as ocr-1: 9 of 11 found, 77% row recall, 81% cell accuracy, header kept 8 of 9. The larger `TABLE_CHUNK_SIZE` does not change table fidelity.

## Layer 3: retrieval (strict)

| Category | Baseline | ocr-1 | ocr-2 |
|---|---|---|---|
| Part number R@10 | 88% | 100% | 100% |
| Table cell R@10 | 70% | 80% | 70% |
| Disambiguation MRR | 0.08 | 0.08 | 0.13 |
| Image only R@10 | 20% | 20% | 40% |
| All R@10 | 67% | 72% | 69% |

- **Gains:**
  - DXR-X02 (center of spindle to top of frame): 14 → 9, now an XPASS.
  - DXR-X01 (Torflex arm length): not ranked → 17.
  - DXR-D06: 4 → 2.
- **Drops since ocr-1:**
  - DXR-T01: 8 → 13, so it falls out of the top 10. The top hit is the p13 text chunk, which is the page-tag issue.
  - DXR-T04: 3 → 6.
  - DXR-T05: unranked → 15.
- **Cause not isolated:** two things changed between ocr-1 and ocr-2 (table chunks of 2500 instead of 1000, and figure OCR text on diagram chunks). This run cannot tell which caused the table-cell drop.

## Layer 4: end-to-end DX ([`../../query_results_020.txt`](../../query_results_020.txt))

The same 24/30 ordinary runs pass as in ocr-1 (DX06 and DX08 still fail for the stale-section reason described there).

The image-only cases stay XFAIL, for different reasons:

| Case | What happens now | Why it still fails |
|---|---|---|
| DX15 made in America | The answer is **correct** in all 3 runs ("Yes … DEXTER MADE IN AMERICA") | It cites pages 16–18 and 37 instead of 15. The logo appears on many pages, and figure OCR now finds it on all of them. The test expects page 15 only |
| DX14 axle label location | Cites p7 correctly and finds "AXLE LABEL" | The question asks **where** the label is (on the tube/beam). That is a spatial relation in the picture, and OCR only gives the words |
| DX13 arm length | Mentions center of spindle | The p45 figure chunk ranks 17th, so the answer comes from a p9 text chunk ("center of spindle to center of inner bar"). The OCR text is also a list of labels, not the relation between them |
