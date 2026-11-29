# Task: Batched ingestion (bounded memory)

**Status: implemented** (`src/ingestion/batching.py`, documented in `requirements/ingestion.md`, "Batched ingestion").

**Verified:**

- `tests/verify_ingestion.py` section 7d: 13 checks, including a simulated crash.
- A real batched run of Dexter and Dometic with `INGEST_BATCH_PAGES=50` (2 batches) stored chunks identical to the single-pass run (1,121 of 1,121). Peak memory was 1,034 MB for the 100-page batch, against 5.9 GB at the out-of-memory kill.

## Why

The first whole-corpus run with Docling (2026-11-28) was killed by the out-of-memory killer after 70 minutes, at document 45 of 65. WSL had 7 GB of RAM and 2 GB of swap, and the ingestion process had grown to 5.9 GB. The database was unharmed (nothing is stored until the last step), but every uncached step had to be redone.

**Where the memory goes**, all in one process across all documents:

1. **Docling models:** layout and TableFormer, loaded twice (one set for the non-OCR converter, one for the OCR converter), plus the RapidOCR models for figure OCR.
2. **Docling per-document memory:** it is not fully released between documents, so the process keeps growing.
3. **Pipeline state:** it holds every document's text, sections, tables and diagrams, and then every chunk with its embedding. About 6,000 chunks × 4,096 floats as Python lists is roughly 0.8 GB.
4. **No progress saved:** a crash late in the run saves nothing, because `store_vectors` runs once, at the end.

## Decisions (user, 2026-11-28)

| Question | Decision |
|---|---|
| How to group documents | **Page budget:** fill each batch up to `INGEST_BATCH_PAGES` pages (default 150). A larger document gets a batch to itself |
| Isolation | **Fresh process per batch**, so all model and state memory is released when the batch ends |
| A batch process dies | **Retry its documents one per process.** A document that still fails alone is logged and skipped, and the run continues. Stored batches are kept |
| Default | **On.** `INGEST_BATCH_PAGES=0` turns it off and gives today's single-pass behaviour |

## Design

```
ingestion_main.py
  └─ run_batched(config)                      src/ingestion/batching.py
       1. discover + change detection          (parent: load_documents, no parsing)
       2. plan_batches(docs, page_budget)       pure function, page counts from metadata
       3. for each batch, one at a time:
            spawn a child process ─► run_batch(files)
                                       state.only_files = files
                                       same LangGraph: load → parse → metadata → chunk → embed → store
                                       returns counts, errors, step times, peak RSS
            child died (e.g. exit -9 OOM)?  → re-run each of its files in its own process
       4. aggregate: counts, errors, step-time table, per-batch lines
```

- **Same pipeline in the child.** The child runs the existing graph unchanged. The only addition is an optional `IngestionState.only_files` list, which `load_documents` uses to load just those files (with change detection still applied). Node functions, `manage_documents.py` and the tests that call nodes directly are unaffected.
- **Discovery in the parent.** The parent runs only discovery and change detection, without parsing, to learn which files need ingesting and their page counts (`DocumentMetadata.total_pages`; images and videos count as 1 page). Nothing heavy is loaded in the parent.
- **Batch planning** (`plan_batches`): keep the discovery order (path order, so runs are reproducible). Add documents to the current batch until the next one would exceed the budget. A document larger than the budget forms its own batch. Batches never split a document.
- **Process model:** `multiprocessing` with the `spawn` start method (a clean interpreter, nothing inherited from the parent), one process at a time. The result comes back through a queue. A non-zero or negative exit code, or a missing result, counts as a failed batch.
- **Progress is durable.** Each batch ends with `store_vectors`, which is already all-or-nothing per document. A crash loses at most the current batch, and a re-run continues through change detection.
- **Caches** (Docling JSON, figure OCR) work across processes unchanged, since they are files.
- **Reporting:**
  - Per batch: batch i of n, documents, pages, seconds, peak RSS (the child's `resource.getrusage(RUSAGE_SELF).ru_maxrss`), and stored/failed counts.
  - The summary adds up counts and errors, prints the step-time table summed over batches, and states the largest peak RSS, so `INGEST_BATCH_PAGES` can be tuned.
- **Failure handling:**
  - A batch whose process dies is re-run one document per process.
  - A document that fails alone goes into `errors` (`stage: "batch"`, file, exit code) and is not stored, so the next run retries it.
  - Ordinary per-document errors inside a healthy batch are handled by the pipeline as today.

## Configuration

| Setting | Default | Meaning |
|---|---|---|
| `INGEST_BATCH_PAGES` | `150` | Page budget per batch; `0` = single pass, as today |

`parser_version` is not affected: batching changes how documents are processed, not what is stored.

## Tests (`tests/verify_ingestion.py`)

- **`plan_batches` unit checks:**
  - it respects the budget;
  - a document over the budget gets its own batch;
  - order is kept;
  - budget 0 gives a single batch;
  - images and videos count as 1 page.
- **Batched run on the test workspace** (several small PDFs, small budget, more than one batch):
  - every document is stored;
  - chunks are identical to a single-pass run (same content and metadata, apart from `ingested_at`);
  - the summary adds up the counts.
- **Crash handling:** a test hook (environment variable naming a file) makes the child process exit hard when it reaches that file.
  - The other documents in the batch are re-run singly and stored.
  - The crashing file is reported in `errors` and is not stored.
  - A re-run with the hook removed ingests it.
- **Change detection:** a second batched run skips everything.

## Docs

Update `requirements/ingestion.md`:

- the architecture diagram (batch runner around the graph);
- a "Batched ingestion" section;
- the configuration block;
- the Files table;
- a troubleshooting entry for out-of-memory kills, covering exit 137 and lowering `INGEST_BATCH_PAGES`.

## Acceptance

- The whole corpus (65 documents) ingests on the 7 GB WSL machine without an out-of-memory kill, with the largest batch peak RSS logged.
- The stored chunks equal those of a single-pass run.
- Killing the run mid-way and re-running it finishes the remaining documents without redoing stored batches.

## Out of scope

- Running batches in parallel (CPU and memory bound on this machine).
- Lowering Docling's own memory use, for example by unloading models between documents.
