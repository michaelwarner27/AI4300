"""
OCR path for scanned pages.

Layout analysis (src/ingestion/layout.py) needs a PDF text layer with font
sizes. Scanned pages have none, so their sections are built from a Docling
OCR conversion instead and merged with the layout sections in page order.
The result is the same DocumentSection list chunk_text already consumes.

    detect_ocr_pages      which pages need OCR (cheap PyMuPDF checks)
    sections_from_docling OcrSections for those pages, in reading order
    merge_sections        layout sections + OcrSections -> one section list
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from src.data_models import DiagramMetadata, DocumentSection, TableData
from src.ingestion.layout import TextRepair, looks_garbled
from src.utils.logging import get_logger

logger = get_logger()

# Docling item labels
HEADING_LABELS = {"title", "section_header"}
SKIPPED_LABELS = {"page_header", "page_footer", "picture", "chart", "document_index", "form", "key_value_region"}


def _label(item: Any) -> str:
    return str(getattr(item.label, "value", item.label))


def detect_ocr_pages(
    mu_doc: Any, min_text_chars: int = 20, check_garbled: bool = False, repair: TextRepair | None = None,
) -> tuple[list[bool], set[int]]:
    """
    Pages that need OCR.

    A page is scanned when its text layer has fewer than min_text_chars
    non-whitespace characters and it has at least one image. With
    check_garbled, a page whose text is long enough but still looks garbled
    after TextRepair also needs OCR (full-page OCR, OCR_ON_TEXTREPAIR_FAILURE).

    Returns:
        (needs_ocr per 0-indexed page, the subset of pages that are garbled rather than scanned)
    """
    needs: list[bool] = []
    garbled: set[int] = set()
    if check_garbled and repair is None:
        repair = TextRepair(mu_doc)
    for pno, page in enumerate(mu_doc):
        visible = sum(1 for ch in page.get_text() if not ch.isspace())
        if visible < min_text_chars:
            needs.append(bool(page.get_images()))
            continue
        if check_garbled and repair is not None and looks_garbled(repair.clip_text(page, pno)):
            needs.append(True)
            garbled.add(pno)
            continue
        needs.append(False)
    return needs, garbled


@dataclass
class OcrSection:
    """
    Text from scanned pages between one OCR heading and the next.

    The heading path is resolved when merging (it depends on the digital
    headings before it), so the section's path is filled in by merge_sections.
    """

    heading: str | None  # None: text before the first OCR heading of a run
    section: DocumentSection
    tables: list[tuple[int, int]] = field(default_factory=list)  # (0-indexed page, position) of its tables
    has_body: bool = False  # text besides the heading line

    @property
    def first_page(self) -> int:
        return self.section.page_offsets[0][1] if self.section.page_offsets else 0


class _OcrBuilder:
    def __init__(self) -> None:
        self.sections: list[OcrSection] = []
        self.current: OcrSection | None = None
        self.parts: list[str] = []
        self.length = 0
        self.last_page: int | None = None
        self.last_label = ""

    def start(self, heading: str | None, page: int) -> None:
        self.close()
        self.current = OcrSection(heading=heading, section=DocumentSection(path=[], text="", text_source="ocr"))
        self.parts, self.length, self.last_page, self.last_label = [], 0, None, ""
        if heading:
            self.add(heading, page, "section_header")

    def add(self, text: str, page: int, label: str) -> None:
        if self.current is None:
            self.start(None, page)
        assert self.current is not None
        sep = ""
        if self.parts:
            sep = "\n" if label == "list_item" and self.last_label == "list_item" and page == self.last_page else "\n\n"
        offset = self.length + len(sep)
        if page != self.last_page:
            self.current.section.page_offsets.append((offset, page))
        self.parts.append(sep + text)
        self.length = offset + len(text)
        self.last_page, self.last_label = page, label
        if label != "section_header":
            self.current.has_body = True

    def add_table(self, page: int, position: int) -> None:
        if self.current is None:
            self.start(None, page)
        assert self.current is not None
        if not self.current.section.page_offsets:
            self.current.section.page_offsets.append((0, page))
        self.current.tables.append((page, position))

    def close(self) -> None:
        if self.current is not None:
            self.current.section.text = "".join(self.parts)
            if self.current.section.text.strip() or self.current.tables:
                self.sections.append(self.current)
        self.current = None


def sections_from_docling(document: Any, pages: set[int]) -> list[OcrSection]:
    """
    OcrSections for the given 0-indexed pages of a (OCR) DoclingDocument.

    Items are walked in reading order. Titles and section headers start a new
    section; running headers/footers and pictures are dropped; text, list
    items and captions go into the body. Tables are recorded (their chunks
    come from the table extractor) so they can get the section's path.
    A run of OCR pages interrupted by a digital page starts a new section.
    """
    from src.ingestion.tools import DoclingTableExtractor

    positions = {id(table): (page, pos) for table, page, pos in DoclingTableExtractor.table_items(document)}
    builder = _OcrBuilder()
    previous_page: int | None = None
    for item, _level in document.iterate_items():
        prov = getattr(item, "prov", None)
        if not prov:
            continue
        page = prov[0].page_no - 1
        if page not in pages:
            continue
        if previous_page is not None and page > previous_page + 1 and any(
            p not in pages for p in range(previous_page + 1, page)
        ):
            builder.close()  # a digital page sits between: the next text starts a new run
        previous_page = page
        label = _label(item)
        if label == "table":
            if id(item) in positions:
                builder.add_table(*positions[id(item)])
            continue
        if label in SKIPPED_LABELS:
            continue
        text = " ".join(str(getattr(item, "text", "") or "").split())
        if not text:
            continue
        if label in HEADING_LABELS:
            builder.start(text, page)
        else:
            builder.add(text, page, label)
    builder.close()
    return builder.sections


def _page_span(section: DocumentSection) -> tuple[int, int]:
    pages = [p for _, p in section.page_offsets] or [0]
    return min(pages), max(pages)


def _split_section(section: DocumentSection, page: int) -> tuple[DocumentSection | None, DocumentSection | None]:
    """Split a section into the text on pages before `page` and the text after it."""
    cut = next((offset for offset, p in section.page_offsets if p > page), None)
    if cut is None:
        return section, None
    before_offsets = [(o, p) for o, p in section.page_offsets if o < cut]
    after_offsets = [(o - cut, p) for o, p in section.page_offsets if o >= cut]
    before_text = section.text[:cut].rstrip()
    after_text = section.text[cut:]
    before = DocumentSection(list(section.path), before_text, before_offsets, section.text_source) \
        if before_text.strip() else None
    after = DocumentSection(list(section.path), after_text, after_offsets, section.text_source) \
        if after_text.strip() else None
    return before, after


def _drop_pages(section: DocumentSection, pages: set[int]) -> DocumentSection | None:
    """
    The section without its text on the given pages (e.g. garbled text replaced by OCR).

    Sections with no text on those pages are returned unchanged (same object).
    """
    if not any(p in pages for _, p in section.page_offsets):
        return section
    offsets = section.page_offsets + [(len(section.text), -1)]
    parts: list[str] = []
    new_offsets: list[tuple[int, int]] = []
    length = 0
    for (start, page), (end, _) in zip(offsets, offsets[1:]):
        if page in pages:
            continue
        piece = section.text[start:end]
        if parts:
            piece = "\n\n" + piece.lstrip()
        new_offsets.append((length + (2 if parts else 0), page))
        parts.append(piece)
        length += len(piece)
    text = "".join(parts).rstrip()
    if not text.strip():
        return None
    return DocumentSection(list(section.path), text, new_offsets, section.text_source)


def merge_sections(
    digital: list[DocumentSection],
    ocr: list[OcrSection],
    page_count: int,
    page_texts: list[str] | None = None,
    tables: list[TableData] | None = None,
    diagrams: list[DiagramMetadata] | None = None,
    ocr_pages: set[int] | None = None,
) -> tuple[list[DocumentSection], list[str]]:
    """
    Merge layout sections (digital pages) and OcrSections (scanned pages) in page order.

    Heading paths of OCR sections: one level ([heading]), or [top, heading]
    when a digital section before it has a top-level heading. Text before
    the first OCR heading of a run continues the previous section's path.
    A digital section that spans a scanned page is split around it.
    Tables recorded in OCR sections get that section's path (tables matched
    by page and position); diagrams on scanned pages get the path in effect
    on their page. Page texts of scanned pages are filled with their OCR text.

    Returns:
        (merged sections, page texts)
    """
    tables = tables or []
    diagrams = diagrams or []
    ocr_pages = ocr_pages or set()
    texts = list(page_texts or [])
    texts += [""] * (page_count - len(texts))
    by_key = {(t.page, t.page_position): t for t in tables}

    queue = sorted(ocr, key=lambda s: s.first_page)  # stable: keeps reading order within a page
    out: list[DocumentSection] = []
    last_digital_top: str | None = None
    page_paths: dict[int, list[str]] = {}

    def emit_ocr(item: OcrSection) -> None:
        if item.heading is None:
            path = list(out[-1].path) if out else []
        elif last_digital_top and item.heading != last_digital_top:
            path = [last_digital_top, item.heading]
        else:
            path = [item.heading]
        item.section.path = path
        for key in item.tables:
            if key in by_key:
                by_key[key].heading_path = list(path)
        for start, page in item.section.page_offsets:
            page_paths.setdefault(page, list(path))
        if item.has_body:
            out.append(item.section)

    for section in digital:
        current: DocumentSection | None = _drop_pages(section, ocr_pages)
        while current is not None:
            first, last = _page_span(current)
            if queue and queue[0].first_page < first:
                emit_ocr(queue.pop(0))
                continue
            if queue and queue[0].first_page < last:
                before, current = _split_section(current, queue[0].first_page)
                if before is not None:
                    out.append(before)
                    if before.path:
                        last_digital_top = before.path[0]
                continue
            break
        if current is not None:
            out.append(current)
            if current.path:
                last_digital_top = current.path[0]
    for item in queue:
        emit_ocr(item)

    # Page texts and diagram paths for scanned pages (their layout text, if any, is replaced)
    for page in ocr_pages:
        if 0 <= page < len(texts):
            texts[page] = ""
    for section in out:
        if section.text_source != "ocr":
            continue
        offsets = section.page_offsets + [(len(section.text), -1)]
        for (start, page), (end, _) in zip(offsets, offsets[1:]):
            if 0 <= page < len(texts):
                chunk = section.text[start:end].strip()
                texts[page] = (texts[page] + "\n" + chunk).strip() if texts[page] else chunk
    for diagram in diagrams:
        if diagram.page in ocr_pages:
            path = page_paths.get(diagram.page)
            if path is None:
                earlier = [p for p in page_paths if p < diagram.page]
                path = page_paths[max(earlier)] if earlier else None
            if path is not None:
                diagram.heading_path = list(path)
    return out, texts
