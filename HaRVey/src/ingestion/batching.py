"""
Batched ingestion: bounded memory for large runs.

A single-pass run keeps every document, every model (Docling, OCR) and every
chunk embedding in one process until the very end; on a 7 GB machine the
whole corpus was killed by the out-of-memory killer (5.9 GB) at document 45
of 65, with nothing stored. Batched ingestion instead:

    1. discovers documents and applies change detection in this process
       (load_documents: hashes and page counts only, no parsing)
    2. groups them into batches of at most INGEST_BATCH_PAGES pages
       (plan_batches; a larger document gets a batch of its own)
    3. runs each batch through the unchanged pipeline (load -> ... -> store)
       in a fresh process, one at a time, so all memory is released between
       batches and every finished batch is stored
    4. re-runs a batch whose process dies one document per process; a
       document that still fails alone is reported and skipped (the next run
       retries it)

See requirements/batched_ingestion_plan.md.
"""

from __future__ import annotations

import multiprocessing
import queue as queue_module
import resource
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from src.config import IngestionConfig
from src.data_models import IngestionState
from src.utils.logging import get_logger

logger = get_logger()

# Result fields summed across batches
COUNT_FIELDS = (
    "documents_loaded", "documents_parsed", "chunks_created", "embeddings_generated",
    "vectors_stored", "tables_extracted", "diagrams_found",
)


def plan_batches(documents: list[tuple[str, int]], page_budget: int) -> list[list[str]]:
    """
    Group documents into batches of at most page_budget pages, keeping their order.

    Args:
        documents: (relative path, page count) in discovery order; images and
                   videos count as 1 page
        page_budget: maximum pages per batch; 0 puts everything in one batch

    A document larger than the budget gets a batch of its own. Documents are
    never split.
    """
    if not documents:
        return []
    if page_budget <= 0:
        return [[name for name, _ in documents]]
    batches: list[list[str]] = []
    current: list[str] = []
    pages = 0
    for name, count in documents:
        count = max(int(count or 0), 1)
        if current and pages + count > page_budget:
            batches.append(current)
            current, pages = [], 0
        current.append(name)
        pages += count
    batches.append(current)
    return batches


def run_pipeline_batch(config: IngestionConfig, files: list[str]) -> dict[str, Any]:
    """
    Default batch worker: the normal ingestion graph, restricted to `files`.

    Runs in the batch's own process. Returns the counts, errors and step times.
    """
    from src.ingestion.graph import STEP_SECONDS, create_ingestion_graph

    graph = create_ingestion_graph(config)
    state = IngestionState(config=config, show_progress_bar=config.show_progress_bar, only_files=list(files))
    result = graph.invoke(state)
    out = {name: int(result.get(name, 0) or 0) for name in COUNT_FIELDS}
    out["errors"] = list(result.get("errors", []))
    out["step_seconds"] = dict(STEP_SECONDS)
    return out


def _process_entry(
    worker: Callable[[IngestionConfig, list[str]], dict[str, Any]],
    config: IngestionConfig,
    files: list[str],
    diagram_defaults: tuple | None,
    results: Any,
) -> None:
    """Body of a batch process: run the worker and send its result (plus peak memory) back."""
    if diagram_defaults is not None:
        # Keep the parent's diagram output folder (tests point it at a temp dir)
        from src.ingestion.tools import DiagramExtractor
        DiagramExtractor.__init__.__defaults__ = diagram_defaults
    result = worker(config, files)
    # ru_maxrss is in kilobytes on Linux
    result["peak_rss_mb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    results.put(result)


@dataclass
class BatchOutcome:
    files: list[str]
    pages: int
    seconds: float
    exit_code: int | None
    result: dict[str, Any] | None  # None when the process died without a result

    @property
    def ok(self) -> bool:
        return self.result is not None and self.exit_code == 0


@dataclass
class BatchedRunSummary:
    """Totals of a batched run, in the shape ingestion_main prints."""

    status: str = "pipeline_complete"
    documents_skipped_duplicate: int = 0
    counts: dict[str, int] = field(default_factory=lambda: {name: 0 for name in COUNT_FIELDS})
    errors: list[dict] = field(default_factory=list)
    step_seconds: dict[str, float] = field(default_factory=dict)
    batches: list[BatchOutcome] = field(default_factory=list)
    retried_singly: list[str] = field(default_factory=list)  # files re-run alone after their batch died
    failed_files: list[str] = field(default_factory=list)  # files whose own process died too
    seconds: float = 0.0

    @property
    def peak_rss_mb(self) -> float:
        return max((b.result or {}).get("peak_rss_mb", 0.0) for b in self.batches) if self.batches else 0.0

    def add(self, outcome: BatchOutcome) -> None:
        self.batches.append(outcome)
        if outcome.result is None:
            return
        for name in COUNT_FIELDS:
            self.counts[name] += int(outcome.result.get(name, 0) or 0)
        self.errors.extend(outcome.result.get("errors", []))
        for step, seconds in outcome.result.get("step_seconds", {}).items():
            self.step_seconds[step] = self.step_seconds.get(step, 0.0) + float(seconds)


def _run_in_process(
    worker: Callable[[IngestionConfig, list[str]], dict[str, Any]],
    config: IngestionConfig,
    files: list[str],
    pages: int,
) -> BatchOutcome:
    """Run one batch in a fresh (spawned) process and wait for it."""
    from src.ingestion.tools import DiagramExtractor

    context = multiprocessing.get_context("spawn")
    results = context.Queue()
    process = context.Process(
        target=_process_entry,
        args=(worker, config, files, DiagramExtractor.__init__.__defaults__, results),
        daemon=False,
    )
    started = time.monotonic()
    process.start()
    result: dict[str, Any] | None = None
    # Read while the process runs: a large result could block the child on a full pipe
    while result is None:
        try:
            result = results.get(timeout=1.0)
        except queue_module.Empty:
            if not process.is_alive():
                try:
                    result = results.get(timeout=1.0)
                except queue_module.Empty:
                    pass
                break
    process.join()
    return BatchOutcome(files=list(files), pages=pages, seconds=time.monotonic() - started,
                        exit_code=process.exitcode, result=result)


def run_batched(
    config: IngestionConfig,
    worker: Callable[[IngestionConfig, list[str]], dict[str, Any]] = run_pipeline_batch,
) -> BatchedRunSummary:
    """
    Ingest the changed documents in page-budget batches, each in a fresh process.

    Args:
        config: ingestion configuration (INGEST_BATCH_PAGES > 0)
        worker: top-level function run in each batch process (tests pass a
                fake one); must return the COUNT_FIELDS, errors and step_seconds
    """
    from src.ingestion.nodes import load_documents

    started = time.monotonic()
    summary = BatchedRunSummary()

    # 1. Discovery and change detection only (no parsing): what needs ingesting, and its size
    discovery = load_documents(IngestionState(config=config, show_progress_bar=False))
    summary.documents_skipped_duplicate = int(discovery.get("documents_skipped_duplicate", 0) or 0)
    discovery_errors = list(discovery.get("errors", []))
    summary.errors.extend(discovery_errors)
    documents = [(doc.metadata.filename, doc.metadata.total_pages or 1) for doc in discovery.get("documents", [])]
    pages_of = dict(documents)
    if not documents:
        logger.info("Batched ingestion: no new or changed documents")
        summary.status = "pipeline_complete" if not discovery_errors else discovery.get("status", "load_failed")
        summary.seconds = time.monotonic() - started
        return summary

    # 2. Plan
    batches = plan_batches(documents, config.ingest_batch_pages)
    total_pages = sum(pages_of.values())
    logger.info(
        f"Batched ingestion: {len(documents)} documents ({total_pages} pages) in {len(batches)} batches "
        f"of at most {config.ingest_batch_pages} pages"
    )

    # 3. Run, one batch at a time
    for number, files in enumerate(batches, start=1):
        pages = sum(pages_of[name] for name in files)
        logger.info(f"Batch {number}/{len(batches)}: {len(files)} documents, {pages} pages")
        outcome = _run_in_process(worker, config, files, pages)
        if outcome.ok:
            summary.add(outcome)
            r = outcome.result or {}
            logger.info(
                f"Batch {number}/{len(batches)} done in {outcome.seconds:.0f}s: "
                f"{r.get('vectors_stored', 0)} chunks stored, peak memory {r.get('peak_rss_mb', 0):.0f} MB"
            )
            continue

        # 4. The process died (e.g. out of memory): its documents again, one per process
        logger.warning(
            f"Batch {number}/{len(batches)} failed (exit {outcome.exit_code}) after {outcome.seconds:.0f}s; "
            f"retrying its {len(files)} documents one at a time"
        )
        summary.batches.append(outcome)
        for name in files:
            summary.retried_singly.append(name)
            single = _run_in_process(worker, config, [name], pages_of[name])
            if single.ok:
                summary.add(single)
                logger.info(f"  {name}: done alone in {single.seconds:.0f}s")
                continue
            summary.batches.append(single)
            summary.failed_files.append(name)
            msg = (f"Ingestion process died (exit {single.exit_code}) on this document alone; "
                   f"skipped, it will be retried on the next run")
            logger.warning(f"  {name}: {msg}")
            summary.errors.append({"stage": "batch", "file": name, "error": msg})

    summary.seconds = time.monotonic() - started
    if summary.failed_files:
        summary.status = "pipeline_complete_with_failures"
    logger.info(
        f"Batched ingestion finished in {summary.seconds / 60:.1f} min: {summary.counts['vectors_stored']} chunks "
        f"stored, {len(summary.failed_files)} documents failed, peak batch memory {summary.peak_rss_mb:.0f} MB"
    )
    return summary
