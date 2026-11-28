# Dexter catalog: ocr-3 (figure OCR on first occurrences only)

Same as [ocr-2](../ocr-2/README.md), except for one figure OCR change: a crop repeated in a document (same bytes) keeps OCR text only on its first occurrence, and lines repeated within one crop's OCR text are dropped (`figocr-v2`).

**Why:** in ocr-2, the overhang template drawing repeated on p18–p26 and p100 put `DROP SPRING CENTERS SPRING CENTERS HUB FACE HUB FACE` on every one of those pages. Six identical diagram chunks then outranked the p14 D35 table in keyword search (DXR-T01: rank 8 → 13). A run with `TABLE_CHUNK_SIZE=1000` ([exp-t1000](../exp-t1000/)) ruled out the larger table chunks as the cause.

| | |
|---|---|
| **Recorded** | 2026-11-28 |
| **Figure OCR** | Dexter: 647 crops, 209 repeats without text, 260 crops with text (454 in ocr-2). Everything was served from the cache (0 OCR calls) |
| **Re-ingested** | Dexter catalog and Dometic 457915 only |

## Results

| Signal | ocr-1 (tables) | ocr-2 (+ figure OCR) | ocr-3 (first occurrence) |
|---|---|---|---|
| Retrieval R@10, all | 72% | 69% | **72%** |
| Retrieval R@10, table cell | 80% | 70% | **80%** (DXR-T01 rank 10) |
| Retrieval R@10, image only | 20% | 40% | 20% (DXR-X02 rank 9 → 15) |
| Image-only probes found on their page | 0 of 7 | 7 of 7 | 2 of 7 (p7 "Axle Label", p15 "Made in America") |
| Table row recall (stored) | 77% | 77% | 77% |
| DX ordinary runs | 24/30 | 24/30 | 30/36 (DX13 and DX15 are ordinary cases now; both pass 3/3) |

**p45 probes:** the five p45 probes ("Arm Length", "Center of Axle", …) are now missing *from p45*. The arm-length diagram is the same image on p43, p45 and p47 (the #8, #9 and #10 Torflex pages), and its OCR text now sits on p43 only. DX13 still passes, because it accepts any page, but DXR-X02 (strict page 45) lost its XPASS.

Query report: [`../../query_results_022.txt`](../../query_results_022.txt).
