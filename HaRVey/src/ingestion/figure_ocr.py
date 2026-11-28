"""
OCR of figure crops (text that exists only as pixels: callouts, logos, photo labels).

The crops DiagramExtractor already wrote are OCR'd one by one with the OCR
engine directly (not a Docling page conversion), after cheap filters:

    1. size       skip crops below FIGURE_OCR_MIN_SIDE / FIGURE_OCR_MIN_AREA (pixels)
    2. duplicate  identical crop bytes are OCR'd once per document. Copies keep the
                  text when the image repeats on at most FIGURE_OCR_MAX_REPEAT_PAGES
                  pages; template art and logos repeated more widely keep it on
                  their first occurrence only

Raw results are cached by image hash and settings in
{DOCLING_CACHE_DIR}/figure_ocr/, shared across documents, so repeated logos and
re-ingestion cost nothing. The cleaned text goes to DiagramMetadata.ocr_text.
A failure on one crop is logged and leaves its ocr_text empty.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from src.data_models import DiagramMetadata
from src.utils.logging import get_logger

logger = get_logger()

FIGURE_OCR_VERSION = "figocr-v1"  # cache key part: bump when engine call or upscaling changes
UPSCALE_BELOW = 300  # px: crops whose shorter side is below this are upscaled 2x before OCR
UPSCALE_FACTOR = 2
OCR_KINDS = ("raster", "vector_figure")  # PDF figures; standalone images (image_file) are left alone

_CJK = re.compile(r"[⺀-鿿가-힯豈-﫿＀-￯]")
_EDGE_PUNCT = "\"'`.,;:!?()[]{}<>«»“”‘’|/\\*•·-–—_~"


class OcrEngine(Protocol):
    """Reads text lines from an image: [(text, confidence 0..1), ...]."""

    name: str

    def read(self, image: Any) -> list[tuple[str, float]]:
        ...


class RapidOcrEngine:
    name = "rapidocr"

    def __init__(self) -> None:
        self._engine: Any = None

    def read(self, image: Any) -> list[tuple[str, float]]:
        if self._engine is None:
            import logging
            from rapidocr import RapidOCR
            logging.getLogger("RapidOCR").setLevel(logging.ERROR)
            self._engine = RapidOCR()
        result = self._engine(image)
        return [(str(t), float(s)) for t, s in zip(result.txts or [], result.scores or [])]


class EasyOcrEngine:
    name = "easyocr"

    def __init__(self) -> None:
        self._reader: Any = None

    def read(self, image: Any) -> list[tuple[str, float]]:
        import numpy as np
        if self._reader is None:
            import easyocr
            self._reader = easyocr.Reader(["en"], verbose=False)
        return [(str(text), float(conf)) for _, text, conf in self._reader.readtext(np.asarray(image))]


class TesseractEngine:
    name = "tesseract"

    def read(self, image: Any) -> list[tuple[str, float]]:
        import pytesseract
        data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT)
        return [(str(t), float(c) / 100.0) for t, c in zip(data["text"], data["conf"])
                if str(t).strip() and float(c) >= 0]


def make_engine(name: str) -> OcrEngine:
    engines = {"rapidocr": RapidOcrEngine, "easyocr": EasyOcrEngine, "tesseract": TesseractEngine}
    if name not in engines:
        raise ValueError(f"Unknown OCR engine {name!r}")
    return engines[name]()


def _norm_token(token: str) -> str:
    return token.strip(_EDGE_PUNCT).lower()


def clean_ocr_text(lines: list[tuple[str, float]], caption: str = "", min_confidence: float = 0.5) -> str:
    """
    Text worth storing from raw OCR lines.

    Drops, in order: lines below min_confidence; lines repeating an earlier
    line (a label printed twice, e.g. "SPRING CENTERS" on both sides of a
    drawing, would inflate keyword matches); tokens shorter than 2
    characters unless they are digits; tokens with no letters or digits;
    tokens with CJK characters (misreads of shapes: the corpus is English);
    tokens already in the caption (the text-layer words inside the figure,
    compared case-insensitively), so text-layer labels aren't duplicated.
    """
    caption_words = {_norm_token(t) for t in caption.split()} - {""}
    kept: list[str] = []
    seen_lines: set[str] = set()
    for text, confidence in lines:
        if confidence < min_confidence:
            continue
        line_key = " ".join(_norm_token(t) for t in text.split())
        if line_key in seen_lines:
            continue
        seen_lines.add(line_key)
        for token in text.split():
            core = token.strip(_EDGE_PUNCT)
            if len(core) < 2 and not core.isdigit():
                continue
            if not any(ch.isalnum() for ch in core) or _CJK.search(core):
                continue
            if core.lower() in caption_words:
                continue
            kept.append(core)
    return " ".join(kept)


@dataclass
class FigureOcrStats:
    seen: int = 0  # PDF figure crops considered
    skipped_page_ocr: int = 0  # on pages that already got full-page OCR
    skipped_small: int = 0
    skipped_duplicate: int = 0  # copy of an image repeated on > max_repeat_pages pages (no OCR text)
    reused: int = 0  # copy of an image repeated on few pages (OCR text reused, no second OCR call)
    ocred: int = 0  # engine calls
    cache_hits: int = 0
    with_text: int = 0  # crops that got OCR text after cleaning
    failed: int = 0
    seconds: float = 0.0

    def add(self, other: "FigureOcrStats") -> None:
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))

    def summary(self) -> str:
        return (f"{self.seen} crops, {self.skipped_page_ocr} on page-OCR pages, {self.skipped_small} small, "
                f"{self.skipped_duplicate} widely repeated copies without text, {self.reused} copies with text, "
                f"{self.ocred} OCR'd ({self.seconds:.0f}s), "
                f"{self.cache_hits} from cache, {self.with_text} with text, {self.failed} failed")


@dataclass
class FigureOCR:
    """OCR the figure crops of a document and fill DiagramMetadata.ocr_text."""

    cache_dir: Path
    engine_name: str = "rapidocr"
    min_side: int = 24
    min_area: int = 4000
    min_confidence: float = 0.5
    max_repeat_pages: int = 3  # an image repeated on more pages keeps OCR text on its first occurrence only
    engine: OcrEngine | None = None  # injected in tests; built from engine_name on first use
    _memo: dict[str, list[tuple[str, float]] | None] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.cache_dir = Path(self.cache_dir)

    def _engine(self) -> OcrEngine:
        if self.engine is None:
            self.engine = make_engine(self.engine_name)
        return self.engine

    def cache_path(self, digest: str) -> Path:
        name = self.engine.name if self.engine is not None else self.engine_name
        return self.cache_dir / f"{digest}_{name}_{FIGURE_OCR_VERSION}.json"

    def _read(self, path: Path, digest: str, stats: FigureOcrStats) -> list[tuple[str, float]] | None:
        """Raw OCR lines for one crop: from the cache, or by running the engine (cached afterwards)."""
        cache = self.cache_path(digest)
        if cache.exists():
            try:
                stats.cache_hits += 1
                return [(t, float(c)) for t, c in json.loads(cache.read_text())["lines"]]
            except Exception as e:
                logger.debug(f"Unreadable figure OCR cache {cache.name}: {e}")
        from PIL import Image

        started = time.monotonic()
        with Image.open(path) as img:
            image = img.convert("RGB")
        if min(image.size) < UPSCALE_BELOW:
            image = image.resize((image.width * UPSCALE_FACTOR, image.height * UPSCALE_FACTOR), Image.LANCZOS)
        lines = self._engine().read(image)
        stats.seconds += time.monotonic() - started
        stats.ocred += 1
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".tmp")
            tmp.write_text(json.dumps({"lines": lines}))
            tmp.replace(cache)
        except Exception as e:
            logger.debug(f"Could not cache figure OCR for {path.name}: {e}")
        return lines

    def process(self, diagrams: list[DiagramMetadata], skip_pages: set[int] | None = None) -> FigureOcrStats:
        """
        OCR each PDF figure crop that passes the filters and set its ocr_text.

        Args:
            diagrams: the document's diagrams (crops already on disk)
            skip_pages: 0-indexed pages already OCR'd in full (scanned pages);
                        their crops would only repeat that text
        """
        from PIL import Image

        stats = FigureOcrStats()
        skip_pages = skip_pages or set()

        # Pass 1: hash every PDF crop, so it is known how many pages each image repeats on
        digests: dict[int, str] = {}
        pages_of: dict[str, set[int]] = defaultdict(set)
        for index, diagram in enumerate(diagrams):
            if diagram.kind in OCR_KINDS:
                try:
                    digests[index] = hashlib.sha256(Path(diagram.image_path).read_bytes()).hexdigest()
                except OSError:
                    continue
                pages_of[digests[index]].add(diagram.page)

        seen_in_doc: set[str] = set()
        for index, diagram in enumerate(diagrams):
            if diagram.kind not in OCR_KINDS:
                continue
            stats.seen += 1
            if diagram.page in skip_pages:
                stats.skipped_page_ocr += 1
                continue
            path = Path(diagram.image_path)
            try:
                with Image.open(path) as img:
                    width, height = img.size
                if min(width, height) < self.min_side or width * height < self.min_area:
                    stats.skipped_small += 1
                    continue
                digest = digests.get(index) or hashlib.sha256(path.read_bytes()).hexdigest()
                if digest in seen_in_doc:
                    # A repeated image is OCR'd once. A diagram reused on a few pages
                    # (e.g. one drawing for three axle models) keeps its text on every
                    # copy. Template art and logos repeated on more pages keep it on
                    # the first occurrence only: the copies add no page-specific
                    # information, and identical OCR text on many pages crowds out
                    # the right chunks in keyword search.
                    if len(pages_of[digest]) > self.max_repeat_pages:
                        stats.skipped_duplicate += 1
                        diagram.ocr_text = ""
                        continue
                    stats.reused += 1
                    lines = self._memo.get(digest)
                else:
                    seen_in_doc.add(digest)
                    if digest in self._memo:
                        stats.cache_hits += 1  # OCR'd for an earlier document in this run
                    else:
                        self._memo[digest] = self._read(path, digest, stats)
                    lines = self._memo[digest]
                diagram.ocr_text = clean_ocr_text(lines or [], diagram.caption, self.min_confidence)
                if diagram.ocr_text:
                    stats.with_text += 1
            except Exception as e:
                stats.failed += 1
                diagram.ocr_text = ""
                logger.warning(f"Figure OCR failed for {path.name}: {e}")
        return stats
