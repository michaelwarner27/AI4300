"""
Tool implementations for the vector ingestion pipeline.
Encapsulates external tool interactions in reusable classes.
"""

from typing import Any
from pathlib import Path
from pypdf import PdfReader
from langchain_text_splitters import RecursiveCharacterTextSplitter
import requests
import chromadb
from chromadb.config import Settings
import hashlib
import importlib.metadata
import importlib.util
import json
import re
import time
from collections import defaultdict
from datetime import datetime
try:
    import pdfplumber
except ImportError:
    pdfplumber = None
from src.data_models import (
    TextChunk, ChunkMetadata, ParsedDocument, DocumentMetadata, DocumentSection, TableData, DiagramMetadata,
)
from src.ingestion.layout import TextRepair, looks_garbled
from src.utils.logging import get_logger
from src.utils.part_numbers import (
    extract_part_numbers, filename_part_keys, join_keys, normalize_part, part_family, part_keys,
)

logger = get_logger()

# Standalone media files in the manual collection, ingested alongside PDFs.
# Images become one diagram each; videos become one text chunk (shown as a source link).
IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
VIDEO_EXTS = {".mp4"}  # .wmv is left out: most browsers can't play it


def media_kind(filename: str | Path) -> str | None:
    """"pdf", "image" or "video" by file extension (any case), or None if not ingested."""
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    return None


# Parser versions, stored on every chunk. Change detection re-ingests a document
# whose stored version differs from the current one, so bump these whenever
# parsing or chunking changes in a way that alters the stored chunks.
PARSER_VERSIONS = {
    "docling": "docling-tables-v2",  # v2: TABLE_CHUNK_SIZE default 2500
    "pdfplumber": "pdfplumber-tables-v2",
}
NO_TABLES_PARSER_VERSION = "no-tables-v1"
MEDIA_PARSER_VERSION = "media-v1"  # standalone images and videos (no PDF parsing)
OCR_PARSER_VERSION = "ocr-v1"  # scanned-page OCR path (appended with the engine when ENABLE_OCR)
# figure-crop OCR (appended when ENABLE_FIGURE_OCR); v2: repeated crops and repeated lines dropped;
# v3: copies keep their text when the image repeats on <= FIGURE_OCR_MAX_REPEAT_PAGES pages
FIGURE_OCR_PARSER_VERSION = "figocr-v3"


def parser_version(config: Any, table_extractor: str | None = None, filename: str | None = None) -> str:
    """
    The parser version for documents ingested with this configuration.

    Args:
        config: IngestionConfig (table settings are read from it)
        table_extractor: override config.table_extractor (e.g. after a fallback)
        filename: when given, standalone images and videos get MEDIA_PARSER_VERSION
    """
    if filename is not None and media_kind(filename) in ("image", "video"):
        return MEDIA_PARSER_VERSION
    if not getattr(config, "enable_table_extraction", True):
        version = NO_TABLES_PARSER_VERSION
    else:
        extractor = table_extractor or getattr(config, "table_extractor", "docling")
        version = PARSER_VERSIONS.get(extractor, extractor)
        if extractor == "docling" and getattr(config, "table_structure_mode", "accurate") != "accurate":
            version += f"-{config.table_structure_mode}"
    if getattr(config, "enable_ocr", False):
        version += f"+{OCR_PARSER_VERSION}-{getattr(config, 'ocr_engine', 'rapidocr')}"
        if getattr(config, "ocr_on_textrepair_failure", False):
            version += "-textrepair"
    if getattr(config, "enable_figure_ocr", False):
        version += f"+{FIGURE_OCR_PARSER_VERSION}-{getattr(config, 'ocr_engine', 'rapidocr')}"
    return version


def folder_path(filename: str) -> str:
    """The folders a document sits in, as "A > B > C" ("" at the top level)."""
    return " > ".join(Path(filename).parent.parts)


def _cosine(a: list[float], b: Any) -> float:
    """Cosine similarity of two vectors (matches Chroma's 1 - cosine distance)."""
    b = [float(x) for x in b]
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


class PDFLoader:
    """
    Loads metadata for PDF documents.

    File discovery and change detection happen in the load_documents node.
    """

    def _load_single_document(self, pdf_path: Path) -> ParsedDocument:
        """
        Load metadata for a single PDF document.

        Args:
            pdf_path: Path to PDF file

        Returns:
            ParsedDocument with metadata populated
        """
        # Get relative path from document directory (preserves folder structure)
        filename = pdf_path.name

        # Images and videos are stored as one-page documents with no PDF metadata
        if media_kind(pdf_path) in ("image", "video"):
            return ParsedDocument(
                content="",
                metadata=DocumentMetadata(filename=filename, total_pages=1, processing_timestamp=""),
                pages=[],
            )

        # Open PDF and extract metadata
        try:
            reader = PdfReader(pdf_path)
            total_pages = len(reader.pages)
            
            # Try to extract document metadata
            metadata = reader.metadata
            author = metadata.author if metadata and hasattr(metadata, 'author') else None
            creation_date = metadata.creation_date if metadata and hasattr(metadata, 'creation_date') else None
        except Exception as e:
            logger.debug(f"Could not extract PDF metadata from {filename}: {str(e)}")
            total_pages = 0
            author = None
            creation_date = None
        
        # Create document with metadata
        doc = ParsedDocument(
            content="",  # Will be populated in parse_documents node
            metadata=DocumentMetadata(
                filename=filename,
                total_pages=total_pages,
                processing_timestamp="",  # Will be set during processing
                author=author,
                creation_date=str(creation_date) if creation_date else None,
            ),
            pages=[],  # Will be populated in parse_documents node
        )
        
        return doc


class PDFParser:
    """
    Wrapper around pypdf for text extraction from PDF documents.
    
    Extracts text from each page while preserving page boundaries and
    handling errors gracefully.
    """
    
    def parse_document(self, filepath: str) -> tuple[str, list[str]]:
        """
        Extract text from a PDF document.
        
        Extracts all text content from each PDF page, preserves page
        boundaries and ordering, and handles special characters/encoding.
        
        Args:
            filepath: Path to the PDF file
        
        Returns:
            Tuple of (full_text, per_page_texts)
            - full_text: Concatenated text from all pages
            - per_page_texts: List of text strings, one per page
        
        Raises:
            FileNotFoundError: If PDF file doesn't exist
            ValueError: If PDF cannot be parsed
        """
        pdf_path = Path(filepath)
        
        # Check file exists
        if not pdf_path.exists():
            raise FileNotFoundError(f"PDF file not found: {filepath}")
        
        # Check file is readable
        if not pdf_path.is_file():
            raise ValueError(f"Path is not a file: {filepath}")
        
        try:
            reader = PdfReader(pdf_path)
            total_pages = len(reader.pages)
            
            if total_pages == 0:
                logger.warning(f"PDF has no pages: {pdf_path.name}")
                return "", []
            
            # Extract text from each page
            per_page_texts: list[str] = []
            full_text_parts: list[str] = []
            repair = self._text_repair(pdf_path)

            for page_num, page in enumerate(reader.pages, 1):
                try:
                    # Extract text from page
                    page_text = page.extract_text()
                    if page_text and repair is not None:
                        page_text = repair.fix_plain_text(page_num - 1, page_text)

                    if not page_text or not page_text.strip():
                        # Handle image-only or empty pages
                        logger.warning(
                            f"No text extracted from page {page_num} "
                            f"in {pdf_path.name} (possibly image-only)"
                        )
                        page_text = ""
                    
                    per_page_texts.append(page_text)
                    full_text_parts.append(page_text)
                    
                except Exception as e:
                    error_msg = (
                        f"Failed to extract text from page {page_num} "
                        f"in {pdf_path.name}: {str(e)}"
                    )
                    logger.warning(error_msg)
                    # Still add empty page to maintain page numbering
                    per_page_texts.append("")
                    # Continue with next page
            
            # Combine all page texts
            full_text = "\n\n".join(full_text_parts)
            
            logger.debug(
                f"Parsed {pdf_path.name}: {total_pages} pages, "
                f"{len(full_text)} characters extracted"
            )
            
            return full_text, per_page_texts
            
        except PdfReader.PdfReadError as e:
            raise ValueError(f"Invalid PDF file {pdf_path.name}: {str(e)}")
        except Exception as e:
            raise ValueError(f"Error parsing PDF {pdf_path.name}: {str(e)}")

    @staticmethod
    def _text_repair(pdf_path: Path) -> TextRepair | None:
        """Detect shifted-font text with PyMuPDF; None if unavailable or not needed."""
        try:
            import pymupdf
            with pymupdf.open(pdf_path) as mu_doc:
                repair = TextRepair(mu_doc)
            return repair if repair.active else None
        except Exception as e:
            logger.debug(f"Text repair skipped for {pdf_path.name}: {e}")
            return None


class TextChunker:
    """
    Split text into overlapping chunks for embedding using LangChain.
    
    Uses RecursiveCharacterTextSplitter for intelligent text splitting that
    respects document structure (paragraphs, sentences, words).
    """
    
    def __init__(self, chunk_size: int, overlap: int, table_chunk_size: int | None = None) -> None:
        """
        Initialize the text chunker.

        Args:
            chunk_size: Target size for each chunk (in characters)
            overlap: Overlap between consecutive chunks (in characters)
            table_chunk_size: Max characters per table chunk (default: chunk_size)
        """
        self.chunk_size = chunk_size
        self.overlap = overlap
        self.table_chunk_size = table_chunk_size or chunk_size
        logger.debug(f"TextChunker initialized: chunk_size={chunk_size}, overlap={overlap}")
    
    def chunk_document(
        self, 
        document: ParsedDocument,
    ) -> list[TextChunk]:
        """
        Split document text into overlapping chunks with metadata.
        
        Args:
            document: ParsedDocument object with content and metadata
        
        Uses the sections from layout analysis. When there are none (layout
        analysis failed or found no text), each page becomes one section with
        no heading path, so chunks still get correct page numbers and a
        "Section: <document title>" line.

        Returns:
            List of TextChunk objects with chunk-level metadata
        """
        filename = document.metadata.filename
        logger.debug(f"TextChunker.chunk_document() called for {filename}")

        if document.sections:
            return self._chunk_sections(document, document.sections)

        if media_kind(filename) == "image":  # its only chunk is the diagram reference
            return []

        if not any(page.strip() for page in document.pages):
            logger.warning(f"Document {filename} has no content to chunk")
            return []

        logger.debug(f"No layout sections for {filename}; chunking page by page")
        page_sections = [
            DocumentSection(path=[], text=page, page_offsets=[(0, index)])
            for index, page in enumerate(document.pages)
        ]
        return self._chunk_sections(document, page_sections)
    
    @staticmethod
    def document_title(filename: str) -> str:
        """
        Title used as the section path for content before the first heading.

        Built from the filename: embedded PDF titles are usually junk (URLs,
        file paths, dates).
        """
        stem = Path(filename).stem
        return " ".join(re.sub(r"[_\-]+", " ", stem).split()) or filename

    @classmethod
    def section_path(cls, path: list[str], filename: str) -> list[str]:
        """The heading path, or [document title] when there is no heading yet."""
        return list(path) if path else [cls.document_title(filename)]

    @staticmethod
    def section_line(path: list[str]) -> str:
        return "Section: " + " > ".join(path)

    MIN_SECTION_CHUNK = 200  # never shrink the split size below this for long prefixes

    def _chunk_sections(self, document: ParsedDocument, sections: list[DocumentSection]) -> list[TextChunk]:
        """
        Chunk each section separately, so no chunk mixes two sections.

        Every chunk starts with a "Section: A > B" line (embedded with the text
        and seen by the LLM). The split size is reduced by that line's length
        so the whole chunk still fits in chunk_size.
        """
        filename = document.metadata.filename
        chunks: list[TextChunk] = []
        section_start = 0  # offset of the section in document.content ("\n\n"-joined)

        for section in sections:
            path = self.section_path(section.path, filename)
            prefix = self.section_line(path)
            size = max(self.chunk_size - len(prefix) - 1, self.MIN_SECTION_CHUNK)
            splitter = RecursiveCharacterTextSplitter(
                chunk_size=size,
                chunk_overlap=min(self.overlap, size // 4),
                length_function=len,
                separators=["\n\n", "\n", " ", ""],
            )
            cursor = 0
            for piece in splitter.split_text(section.text):
                local = section.text.find(piece, cursor)
                if local < 0:
                    local = cursor
                cursor = local + 1
                start = section_start + local
                chunks.append(TextChunk(
                    content=f"{prefix}\n{piece}",
                    metadata=ChunkMetadata(
                        source_filename=filename,
                        page_number=section.page_at(local) + 1,
                        chunk_sequence=len(chunks),
                        start_char_index=start,
                        end_char_index=start + len(piece),
                        section_headings=path,
                        file_hash=document.metadata.file_hash,
                        ingested_at=document.metadata.processing_timestamp,
                        text_source=section.text_source,
                    ),
                ))
            section_start += len(section.text) + 2

        for chunk in chunks:
            chunk.metadata.total_chunks = len(chunks)
        logger.debug(f"Created {len(chunks)} chunks from {len(sections)} sections of {filename}")
        return chunks

    # --- Strict junk-table filter -------------------------------------------
    MIN_TABLE_ROWS = 2
    MIN_TABLE_COLS = 2
    MIN_TABLE_FILLED_CELLS = 6      # cells that contain real text
    MIN_TABLE_FILL_RATIO = 0.6      # filled cells / total cells
    
    @classmethod
    def is_meaningful_table(cls, table: TableData) -> bool:
        """
        Decide whether an extracted table is worth embedding.
        
        pdfplumber reports drawn boxes, diagram labels and empty grids as
        tables. A table must have at least 2 rows and 2 columns, at least 6
        cells containing text, and at least 60% of its cells filled.
        """
        if table.row_count < cls.MIN_TABLE_ROWS or table.col_count < cls.MIN_TABLE_COLS:
            return False
        
        cells = [str(cell or "").strip() for row in table.raw_data for cell in row]
        if not cells:
            return False
        
        filled = sum(1 for cell in cells if any(ch.isalnum() for ch in cell))
        return filled >= cls.MIN_TABLE_FILLED_CELLS and filled / len(cells) >= cls.MIN_TABLE_FILL_RATIO
    
    TABLE_PART_LINE = "Table part {part} of {parts} (rows {first}–{last} of {total}):"

    def split_table(self, table: TableData, prefix: str, label: str = "") -> list[str]:
        """
        Split a table into pieces of at most table_chunk_size characters.

        Cuts only between rows. Every piece repeats all header rows (the first
        table.header_rows rows) and is a valid markdown table on its own,
        preceded by the prefix lines and a "Table part i of n (rows a–b of
        total):" line; rows are numbered among the body rows. A single row too
        long for the limit becomes a piece of its own (over the limit) and is
        logged.

        Returns:
            The full text of each piece (one item when the table fits or has no body rows)
        """
        rows = table.raw_data
        header_count = min(max(table.header_rows, 1), len(rows))
        header, body = rows[:header_count], rows[header_count:]
        if not body:
            return [f"{prefix}\n{table.content}"]

        total = len(body)
        # Room for the part line at its widest (every number as long as the row total)
        widest = self.TABLE_PART_LINE.format(part=total, parts=total, first=total, last=total, total=total)
        budget = self.table_chunk_size - len(prefix) - len(widest) - 2  # two newlines
        header_size = len(markdown_table(header))

        groups: list[list[list[Any]]] = []
        current: list[list[Any]] = []
        size = header_size
        for row in body:
            row_size = len(markdown_row(row)) + 1  # plus its newline
            if current and size + row_size > budget:
                groups.append(current)
                current, size = [], header_size
            if not current and header_size + row_size > budget:
                logger.info(f"A table row in {label} is longer than TABLE_CHUNK_SIZE; kept whole in its own piece")
            current.append(row)
            size += row_size
        groups.append(current)

        pieces: list[str] = []
        first = 1
        for part, group in enumerate(groups, start=1):
            last = first + len(group) - 1
            part_line = self.TABLE_PART_LINE.format(part=part, parts=len(groups), first=first, last=last, total=total)
            pieces.append(f"{prefix}\n{part_line}\n{markdown_table(header + group)}")
            first = last + 1
        return pieces

    def chunk_tables(self, document: ParsedDocument, start_sequence: int) -> list[TextChunk]:
        """
        Create chunks for every meaningful table.

        A table whose chunk fits in table_chunk_size is one chunk. A larger one
        is split at row boundaries (split_table), each piece repeating the
        header rows. Every table chunk carries table_id (p{page}_t{index},
        shared by its pieces), table_part and table_parts (1 / 1 when unsplit).

        Args:
            document: Parsed document with extracted tables
            start_sequence: chunk_sequence number for the first table chunk

        Returns:
            List of table TextChunks (pages are 1-indexed)
        """
        filename = document.metadata.filename
        chunks: list[TextChunk] = []
        skipped = 0

        for table in document.tables:
            if not self.is_meaningful_table(table):
                skipped += 1
                continue

            page_number = table.page + 1  # TableData.page is 0-indexed
            path = self.section_path(table.heading_path, filename)
            prefix = f"Table from {Path(filename).name}, page {page_number}:\n{self.section_line(path)}"
            whole = f"{prefix}\n{table.content}"
            if len(whole) <= self.table_chunk_size:
                pieces = [whole]
            else:
                pieces = self.split_table(table, prefix, label=f"{filename} page {page_number}")
            table_id = f"p{page_number}_t{table.page_position}"
            for part, content in enumerate(pieces, start=1):
                chunks.append(TextChunk(
                    content=content,
                    metadata=ChunkMetadata(
                        source_filename=filename,
                        page_number=page_number,
                        chunk_sequence=start_sequence + len(chunks),
                        chunk_type="table",
                        section_headings=path,
                        table_rows=table.row_count,
                        table_cols=table.col_count,
                        table_id=table_id,
                        table_part=part,
                        table_parts=len(pieces),
                        file_hash=document.metadata.file_hash,
                        ingested_at=document.metadata.processing_timestamp,
                        text_source=table.text_source,
                    ),
                ))

        if skipped:
            logger.debug(f"Skipped {skipped} junk tables in {filename}")
        return chunks
    
    @staticmethod
    def diagram_chunk_text(diagram: DiagramMetadata, filename: str) -> str:
        """
        Searchable text for a diagram: where it is, the section it belongs to,
        its figure label, the text inside it and the text leading up to it.
        """
        if diagram.kind == "image_file":  # a standalone image, not a figure inside a PDF
            lines = [f"Image: {Path(filename).name}"]
        else:
            lines = [f"Figure on page {diagram.page + 1} of {Path(filename).name}"]
        lines.append(TextChunker.section_line(TextChunker.section_path(diagram.heading_path, filename)))
        if diagram.label.strip():
            lines.append("Label: " + diagram.label.strip())
        if diagram.caption.strip():
            lines.append("Text in figure: " + diagram.caption.strip())
        if diagram.ocr_text.strip():
            lines.append("Text in figure (OCR): " + diagram.ocr_text.strip())
        if diagram.context.strip():
            lines.append("Context: " + diagram.context.strip())
        return "\n".join(lines)

    def chunk_diagrams(self, document: ParsedDocument, start_sequence: int) -> list[TextChunk]:
        """
        Create one reference chunk per diagram.

        Every diagram gets a chunk, even without a caption: the section heading
        path and surrounding context (filled in by layout analysis) are usually
        enough to find it, and ranking decides whether it is relevant.

        Args:
            document: Parsed document with extracted diagrams
            start_sequence: chunk_sequence number for the first diagram chunk

        Returns:
            List of diagram_reference TextChunks (pages are 1-indexed)
        """
        filename = document.metadata.filename
        chunks: list[TextChunk] = []

        for diagram in document.diagrams:
            page_number = diagram.page + 1  # DiagramMetadata.page is 0-indexed
            chunks.append(TextChunk(
                content=self.diagram_chunk_text(diagram, filename),
                metadata=ChunkMetadata(
                    source_filename=filename,
                    page_number=page_number,
                    chunk_sequence=start_sequence + len(chunks),
                    chunk_type="diagram_reference",
                    section_headings=self.section_path(diagram.heading_path, filename),
                    diagram_path=diagram.image_path,
                    diagram_kind=diagram.kind,
                    file_hash=document.metadata.file_hash,
                    ingested_at=document.metadata.processing_timestamp,
                    text_source="pdf+ocr" if diagram.ocr_text.strip() else "pdf",
                ),
            ))

        return chunks
    
    def chunk_all(self, document: ParsedDocument) -> list[TextChunk]:
        """
        Produce every chunk for a document: text, then tables, then diagrams.
        
        chunk_sequence runs continuously across all three types so chunk IDs
        ({filename}_{page}_{seq}) stay unique, and total_chunks is set once on
        the combined list (store_vectors uses it as a completeness check).
        """
        chunks = self.chunk_document(document)
        chunks.extend(self.chunk_tables(document, start_sequence=len(chunks)))
        chunks.extend(self.chunk_diagrams(document, start_sequence=len(chunks)))

        # Codes in the filename (e.g. "457915", "CCC2") tag every chunk of the
        # manual, so an exact part-number search can always find the right one
        # (the basename only: folder names are not model numbers)
        doc_keys = filename_part_keys(Path(document.metadata.filename).name)
        for chunk in chunks:
            chunk.metadata.total_chunks = len(chunks)
            chunk.metadata.parser_version = document.metadata.parser_version
            keys = part_keys(chunk.content)
            chunk.metadata.part_numbers = keys + [k for k in doc_keys if k not in keys]
        return chunks


class EmbeddingService:
    """
    Interface to embedding service (local or remote).
    
    Configured to use the embedding service specified in .env.
    Makes HTTP calls to embedding API endpoint for vector generation.
    """
    
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str,
    ) -> None:
        """
        Initialize embedding service client.
        
        Args:
            base_url: Base URL of embedding service (e.g., http://localhost:4000/v1)
            model: Model identifier (e.g., Qwen3-Embedding-8B)
            api_key: API key for authentication
        """
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        logger.debug(f"EmbeddingService initialized: {base_url}, model={model}")
    
    def embed_text(self, text: str) -> list[float]:
        """
        Generate embedding vector for a single text.
        
        Args:
            text: Text to embed
        
        Returns:
            Embedding vector as list of floats
        
        Raises:
            ConnectionError: If unable to reach embedding service
            ValueError: If embedding fails
        """
        logger.debug(f"EmbeddingService.embed_text() called for {len(text)} chars")
        
        # Use embed_batch for single text
        embeddings = self.embed_batch([text])
        return embeddings[0] if embeddings else []
    
    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """
        Generate embeddings for multiple texts efficiently.
        
        Makes a single HTTP request to the embedding service API with multiple texts.
        
        Args:
            texts: List of texts to embed
        
        Returns:
            List of embedding vectors, one per input text
            
        Raises:
            ConnectionError: If unable to reach embedding service
            ValueError: If API returns invalid response
        """
        if not texts:
            logger.warning("EmbeddingService.embed_batch() called with empty list")
            return []
        
        logger.debug(f"EmbeddingService.embed_batch() called for {len(texts)} texts")
        
        # Prepare API request
        endpoint = f"{self.base_url}/embeddings"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "input": texts,
        }
        
        try:
            # Make HTTP request to embedding service
            response = requests.post(endpoint, json=payload, headers=headers, timeout=30)
            response.raise_for_status()
            
            # Parse response
            response_data = response.json()
            
            # Extract embeddings from response
            # Expected format: {"data": [{"embedding": [...]}, ...]}
            if "data" not in response_data:
                raise ValueError(f"Invalid API response: missing 'data' field")
            
            embeddings_data = response_data["data"]
            
            # Validate we got embeddings for all texts
            if len(embeddings_data) != len(texts):
                logger.warning(
                    f"API returned {len(embeddings_data)} embeddings for {len(texts)} texts"
                )
            
            # Extract embedding vectors
            embeddings = []
            for item in embeddings_data:
                if "embedding" not in item:
                    raise ValueError(f"Invalid API response: missing 'embedding' field in data item")
                embeddings.append(item["embedding"])
            
            logger.debug(f"Successfully generated {len(embeddings)} embeddings")
            return embeddings
            
        except requests.exceptions.ConnectionError as e:
            error_msg = f"Failed to connect to embedding service at {endpoint}: {str(e)}"
            logger.error(error_msg)
            raise ConnectionError(error_msg) from e
        except requests.exceptions.Timeout as e:
            error_msg = f"Embedding service request timed out: {str(e)}"
            logger.error(error_msg)
            raise ConnectionError(error_msg) from e
        except requests.exceptions.HTTPError as e:
            error_msg = f"Embedding service returned HTTP {response.status_code}: {response.text}"
            logger.error(error_msg)
            raise ValueError(error_msg) from e
        except ValueError as e:
            # Re-raise ValueError for invalid response format
            logger.error(f"Invalid embedding service response: {str(e)}")
            raise
        except Exception as e:
            error_msg = f"Unexpected error calling embedding service: {str(e)}"
            logger.error(error_msg)
            raise ValueError(error_msg) from e


class ChromaVectorStore:
    """
    Interface to Chroma vector database.
    
    Manages persistent storage of embedding vectors and metadata.
    Supports similarity search operations and metadata-based filtering.
    
    **Storage Features:**
    - Vector storage with indexing for efficient similarity search
    - Metadata storage alongside vectors (source_filename, page_number, chunk_sequence)
    - Filtering by source document filename
    - Filtering by page number
    - Support for metadata-based queries
    - Cosine similarity distance metric (default)
    - Persistent filesystem-based storage
    """
    
    def __init__(
        self,
        persist_directory: str,
        collection_name: str,
    ) -> None:
        """
        Initialize Chroma vector store client.
        
        Args:
            persist_directory: Directory path for persistent storage (e.g., ./chroma_db)
            collection_name: Name of the collection to store vectors in
                (default: "vector_ingestion_collection")
        """
        self.persist_directory = persist_directory
        self.collection_name = collection_name
        self.client = None
        self.collection = None
        logger.debug(
            f"ChromaVectorStore initialized: dir={persist_directory}, "
            f"collection={collection_name}"
        )
    
    def initialize_collection(self) -> None:
        """
        Connect to or create the Chroma collection.
        
        Creates persistent connection to Chroma database at the configured
        persist_directory and initializes/accesses the collection with cosine
        similarity distance metric.
        
        Raises:
            ConnectionError: If unable to connect to Chroma database
        """
        try:
            # Create persist directory if it doesn't exist
            persist_path = Path(self.persist_directory)
            persist_path.mkdir(parents=True, exist_ok=True)
            logger.debug(f"Chroma persist directory: {persist_path.absolute()}")
            
            # Create Chroma client with persistent storage
            settings = Settings(
                is_persistent=True,
                persist_directory=str(persist_path.absolute()),
                allow_reset=True,
            )
            
            self.client = chromadb.Client(settings)
            logger.debug("Chroma client created with persistent storage")
            
            # Get or create collection with cosine similarity distance metric
            self.collection = self.client.get_or_create_collection(
                name=self.collection_name,
                metadata={"hnsw:space": "cosine"},
            )
            
            logger.info(
                f"Chroma collection '{self.collection_name}' initialized at "
                f"{persist_path.absolute()}"
            )
            
        except Exception as e:
            error_msg = f"Failed to initialize Chroma collection: {str(e)}"
            logger.error(error_msg)
            raise ConnectionError(error_msg) from e
    
    def store_chunks(self, chunks: list[TextChunk]) -> int:
        """
        Store text chunks with embeddings and metadata in Chroma collection.
        
        Persists all chunks with their embedding vectors and metadata to enable
        similarity search and metadata-based filtering. Each chunk is stored with
        a unique ID in format: "{filename}_{page}_{chunk_seq}".
        
        Uses batch processing to respect Chroma's maximum batch size limit (5461).
        Chunks are stored in batches of 5000 to ensure reliable storage.
        
        **Stored Metadata per chunk:**
        - source_filename: Original PDF filename
        - page_number: Page number in original document
        - chunk_sequence: Chunk order within document
        - start_char_index: Starting character position in source text
        - end_char_index: Ending character position in source text
        
        **Indexing:**
        - Vectors indexed for cosine similarity search
        - Metadata indexed to support filtering queries
        
        **Batch Processing:**
        - Maximum 5000 chunks per batch (Chroma limit: 5461)
        - Partial failures handled: failed batches logged, pipeline continues
        - Returns count of successfully stored chunks
        
        Args:
            chunks: List of TextChunk objects with embedding vectors populated
        
        Returns:
            Number of chunks successfully stored in Chroma
        
        Raises:
            RuntimeError: If storage operation fails
            ValueError: If chunks missing embeddings or metadata
        """
        if not chunks:
            logger.warning("No chunks to store in Chroma")
            return 0
        
        if not self.collection:
            raise RuntimeError("Collection not initialized. Call initialize_collection() first.")
        
        try:
            # First pass: validate and prepare all chunks
            validated_chunks = []
            for chunk in chunks:
                # Validate chunk has embedding
                if chunk.embedding is None:
                    logger.warning(
                        f"Skipping chunk {chunk.metadata.chunk_sequence} "
                        f"from {chunk.metadata.source_filename}: no embedding"
                    )
                    continue
                validated_chunks.append(chunk)
            
            if not validated_chunks:
                logger.warning("No valid chunks with embeddings to store")
                return 0
            
            logger.info(f"Storing {len(validated_chunks)} chunks in Chroma (validated, {len(chunks) - len(validated_chunks)} skipped)")
            
            # Second pass: batch store chunks (5000 per batch to respect Chroma limit)
            batch_size = 5000
            total_stored = 0
            batch_failures = 0
            
            for batch_start in range(0, len(validated_chunks), batch_size):
                batch_end = min(batch_start + batch_size, len(validated_chunks))
                batch_chunks = validated_chunks[batch_start:batch_end]
                
                try:
                    # Prepare batch data for Chroma
                    ids = []
                    embeddings = []
                    documents = []
                    metadatas = []
                    
                    for chunk in batch_chunks:
                        # Create unique ID in format: {filename}_{page}_{chunk_seq}
                        chunk_id = (
                            f"{chunk.metadata.source_filename}_"
                            f"{chunk.metadata.page_number}_"
                            f"{chunk.metadata.chunk_sequence}"
                        )
                        
                        # Prepare metadata dict
                        metadata_dict = {
                            "source_filename": chunk.metadata.source_filename,
                            "page_number": chunk.metadata.page_number,
                            "chunk_sequence": chunk.metadata.chunk_sequence,
                            "start_char_index": chunk.metadata.start_char_index,
                            "end_char_index": chunk.metadata.end_char_index,
                            "file_hash": chunk.metadata.file_hash,
                            "ingested_at": chunk.metadata.ingested_at,
                            "total_chunks": chunk.metadata.total_chunks,
                            "chunk_type": chunk.metadata.chunk_type,
                            "diagram_path": chunk.metadata.diagram_path,
                            "diagram_kind": chunk.metadata.diagram_kind,
                            # Chroma metadata values must be scalars, so the path is joined
                            "section_path": " > ".join(chunk.metadata.section_headings or []),
                            # "|KEY1|KEY2|" (scalar); see src/utils/part_numbers.join_keys
                            "part_numbers": join_keys(chunk.metadata.part_numbers),
                            "parser_version": chunk.metadata.parser_version,
                            "text_source": chunk.metadata.text_source,
                        }
                        if chunk.metadata.chunk_type == "table":
                            metadata_dict.update({
                                "table_id": chunk.metadata.table_id,
                                "table_part": chunk.metadata.table_part,
                                "table_parts": chunk.metadata.table_parts,
                            })
                        
                        ids.append(chunk_id)
                        embeddings.append(chunk.embedding)
                        documents.append(chunk.content)
                        metadatas.append(metadata_dict)
                    
                    # Store batch in Chroma
                    self.collection.upsert(
                        ids=ids,
                        embeddings=embeddings,
                        documents=documents,
                        metadatas=metadatas,
                    )
                    
                    batch_stored = len(ids)
                    total_stored += batch_stored
                    logger.debug(
                        f"Stored batch {batch_start // batch_size + 1}: "
                        f"{batch_stored} chunks (indices {batch_start}-{batch_end})"
                    )
                    
                except Exception as e:
                    batch_failures += 1
                    error_msg = (
                        f"Failed to store batch of {len(batch_chunks)} chunks "
                        f"(indices {batch_start}-{batch_end}): {str(e)}"
                    )
                    logger.error(error_msg)
                    # Continue with next batch instead of failing
            
            logger.info(
                f"Successfully stored {total_stored}/{len(validated_chunks)} chunks in Chroma collection"
            )
            
            if batch_failures > 0:
                logger.warning(f"{batch_failures} batch(es) failed to store")
            
            return total_stored
            
        except Exception as e:
            error_msg = f"Failed to store chunks in Chroma: {str(e)}"
            logger.error(error_msg)
            raise RuntimeError(error_msg) from e
    
    def query_similarity(
        self,
        query_embedding: list[float],
        k: int = 10,
        min_similarity_score: float | None = None,
        where: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Query the vector store for semantically similar documents.

        An optional Chroma ``where`` metadata filter (e.g. restrict to one
        source_filename or a page_number range) narrows the candidates.
        
        Performs a similarity search on the stored embeddings using the provided
        query embedding vector. Returns the top K most similar documents along
        with their metadata and similarity scores.
        
        Supports optional similarity score filtering to prevent retrieval of
        irrelevant results (e.g., when similarity is below a threshold).
        
        **Returned Result Format:**
        Each result is a dictionary containing:
        - "id": Unique identifier for the chunk (format: "{filename}_{page}_{chunk_seq}")
        - "content": The text content of the chunk
        - "metadata": Dictionary with:
          - source_filename: Original PDF filename
          - page_number: Page number in original document
          - chunk_sequence: Chunk order within document
          - start_char_index: Starting character position in source text
          - end_char_index: Ending character position in source text
        - "similarity_score": Cosine similarity score (0.0 to 1.0)
        
        Args:
            query_embedding: Vector embedding of the query (list of floats)
            k: Number of top results to return (default: 10)
            min_similarity_score: Minimum similarity score threshold for filtering.
                Results below this score will be excluded. If None, all top K results
                are returned regardless of score. Typical range: 0.0 to 1.0
        
        Returns:
            List of dictionaries with search results, sorted by similarity score
            (highest first). Returns empty list if no results found or all results
            filtered below threshold.
        
        Raises:
            RuntimeError: If collection not initialized
            ValueError: If query_embedding is empty or invalid
        """
        if not self.collection:
            raise RuntimeError("Collection not initialized. Call initialize_collection() first.")
        
        if not query_embedding:
            raise ValueError("Query embedding cannot be empty")
        
        try:
            logger.debug(f"Querying vector store for top {k} results (min_similarity={min_similarity_score})")
            
            # Query the collection
            query_kwargs: dict[str, Any] = {
                "query_embeddings": [query_embedding],
                "n_results": k,
            }
            if where:
                query_kwargs["where"] = where
            results = self.collection.query(**query_kwargs)

            # Transform Chroma results into our format
            # Chroma returns results in format:
            # {"ids": [[...]], "documents": [[...]], "metadatas": [[...]], "distances": [[...]]}
            # where distances are cosine distances (we convert to similarity scores)
            
            if not results or not results["ids"] or not results["ids"][0]:
                logger.info("No results found in vector store")
                return []
            
            # Extract single query results (we only sent one query)
            query_results = []
            ids = results["ids"][0]
            documents = results["documents"][0]
            metadatas = results["metadatas"][0]
            distances = results["distances"][0]  # Cosine distances
            
            for chunk_id, document, metadata, distance in zip(ids, documents, metadatas, distances):
                # Convert cosine distance to similarity score (1 - distance)
                similarity_score = 1 - distance
                
                # Filter by minimum similarity threshold if specified
                if min_similarity_score is not None:
                    if similarity_score < min_similarity_score:
                        logger.debug(
                            f"Filtered result {chunk_id} (similarity={similarity_score:.4f} "
                            f"below threshold={min_similarity_score})"
                        )
                        continue
                
                # Build result dictionary
                result = {
                    "id": chunk_id,
                    "content": document,
                    "metadata": metadata,
                    "similarity_score": similarity_score,
                }
                query_results.append(result)
            
            logger.info(
                f"Query returned {len(query_results)} results "
                f"(retrieved {len(ids)}, after filtering)"
            )
            
            return query_results
            
        except Exception as e:
            error_msg = f"Failed to query vector store: {str(e)}"
            logger.error(error_msg)
            raise RuntimeError(error_msg) from e

    def hybrid_search(
        self,
        query_text: str,
        query_embedding: list[float],
        k: int = 10,
        min_similarity_score: float | None = None,
        where: dict[str, Any] | None = None,
        alpha: float = 0.6,
        candidates: int = 30,
        part_boost: float = 0.3,
        bm25_saturation: float = 10.0,
        specific_part_max: int = 20,
    ) -> list[dict[str, Any]]:
        """
        Dense + lexical (BM25 and exact part-number) search, blended.

        Candidates are the union of the top `candidates` dense hits, the top
        `candidates` BM25 hits, and every chunk containing a *specific* part
        number from the query. Each gets

            score = alpha * cosine + (1 - alpha) * bm25 / (bm25 + bm25_saturation)
                    + boost

        The BM25 term saturates instead of being scaled to the best hit, so an
        off-topic query whose best keyword match is weak stays weak.

        Part-number keys (src/utils/part_numbers.part_keys) count as
        *specific* when at most `specific_part_max` chunks contain them
        ("45791570X", "E1"); those chunks get the full `part_boost`, bypass the
        cutoff, and at least one chunk per specific key is always returned.
        Broad keys, such as a manual-wide "457915" or "CCC2" that tag every
        chunk of a manual, only add a quarter boost to steer towards the
        right manual.

        Cutoff: a chunk is kept when its cosine OR its blended score reaches
        min_similarity_score, so nothing a dense-only search would return is
        lost. If the lexical index cannot be built, this falls back to
        query_similarity.

        Returns query_similarity-shaped dicts, best first, with
        similarity_score set to the blended score plus "dense_score",
        "bm25_score", "match_type" ("exact_part" | "hybrid" | "dense" |
        "lexical") and "matched_parts" (query part numbers found in the chunk).
        """
        if not self.collection:
            raise RuntimeError("Collection not initialized. Call initialize_collection() first.")

        dense = self.query_similarity(query_embedding, k=max(candidates, k), where=where)

        def _dense_only() -> list[dict[str, Any]]:
            out = [
                {**r, "dense_score": r["similarity_score"], "bm25_score": 0.0,
                 "match_type": "dense", "matched_parts": []}
                for r in dense
                if min_similarity_score is None or r["similarity_score"] >= min_similarity_score
            ]
            return out[:k]

        if not (query_text or "").strip():
            return _dense_only()
        try:
            from src.query.lexical import get_lexical_index
            index = get_lexical_index(self.collection, (self.persist_directory, self.collection_name))
            allowed = set(self.collection.get(where=where, include=[])["ids"]) if where else None
            lexical = dict(index.bm25_search(query_text, candidates, allowed))
            query_parts = extract_part_numbers(query_text)
            key_to_part: dict[str, str] = {}
            for part in query_parts:
                for key in (normalize_part(part), part_family(part)):
                    if key:
                        key_to_part.setdefault(key, part)
            exact = index.exact_part_hits(list(key_to_part), allowed)
            specific = {key for key in key_to_part if len(index.parts.get(key, ())) <= specific_part_max}
        except Exception as e:
            logger.warning(f"hybrid_search: lexical search unavailable, using dense only: {e}")
            return _dense_only()

        # Gather every candidate; fetch the ones dense search did not return
        by_id: dict[str, dict[str, Any]] = {r["id"]: dict(r) for r in dense}
        wanted = set(lexical) | {cid for cid, keys in exact.items() if specific.intersection(keys)}
        missing = [cid for cid in wanted if cid not in by_id]
        if missing:
            data = self.collection.get(ids=missing, include=["documents", "metadatas", "embeddings"])
            for cid, doc, meta, emb in zip(data["ids"], data["documents"], data["metadatas"], data["embeddings"]):
                by_id[cid] = {
                    "id": cid, "content": doc, "metadata": meta,
                    "similarity_score": _cosine(query_embedding, emb),
                }
        dense_ids = {r["id"] for r in dense}

        results: list[dict[str, Any]] = []
        for cid, r in by_id.items():
            cosine = r["similarity_score"]
            raw_bm25 = lexical.get(cid, 0.0)
            keys = exact.get(cid, [])
            is_specific = bool(specific.intersection(keys))
            boost = part_boost if is_specific else (part_boost / 4 if keys else 0.0)
            score = alpha * cosine + (1 - alpha) * raw_bm25 / (raw_bm25 + bm25_saturation) + boost

            if (not is_specific and min_similarity_score is not None
                    and cosine < min_similarity_score and score < min_similarity_score):
                continue
            if is_specific:
                match_type = "exact_part"
            elif cid in dense_ids and raw_bm25 > 0:
                match_type = "hybrid"
            else:
                match_type = "dense" if cid in dense_ids else "lexical"
            results.append({
                **r,
                "similarity_score": score,
                "dense_score": cosine,
                "bm25_score": raw_bm25,
                "match_type": match_type,
                "matched_parts": sorted({key_to_part[key] for key in keys if key in specific}),
            })

        results.sort(key=lambda r: r["similarity_score"], reverse=True)
        top = results[:k]
        # Guarantee: every specific part number in the query is represented
        for key in specific:
            if not any(key_to_part[key] in r["matched_parts"] for r in top):
                best = next((r for r in results if key_to_part[key] in r["matched_parts"]), None)
                if best is not None:
                    top.append(best)

        logger.info(
            f"hybrid_search: {len(top)} results from {len(by_id)} candidates "
            f"({len(dense)} dense, {len(lexical)} bm25, specific parts={sorted(specific)})"
        )
        return top

    def get_chunks(self, where: dict[str, Any]) -> list[dict[str, Any]]:
        """
        Fetch stored chunks by metadata filter alone (no similarity search).

        Used to read whole pages and to fetch neighbouring chunks. Results use
        the same shape as query_similarity (similarity_score is 0.0 because no
        query is involved) and are returned in reading order: by page, then
        chunk_sequence.

        Args:
            where: Chroma metadata filter (e.g. filename and page range)

        Raises:
            RuntimeError: If the collection is not initialized or the query fails
            ValueError: If where is empty (refuses to dump the whole collection)
        """
        if not self.collection:
            raise RuntimeError("Collection not initialized. Call initialize_collection() first.")
        if not where:
            raise ValueError("A metadata filter is required")
        try:
            data = self.collection.get(where=where, include=["documents", "metadatas"])
        except Exception as e:
            error_msg = f"Failed to fetch chunks from vector store: {str(e)}"
            logger.error(error_msg)
            raise RuntimeError(error_msg) from e

        items = [
            {"id": chunk_id, "content": document, "metadata": metadata, "similarity_score": 0.0}
            for chunk_id, document, metadata in zip(
                data.get("ids") or [], data.get("documents") or [], data.get("metadatas") or []
            )
        ]
        items.sort(key=lambda r: (
            r["metadata"].get("page_number", 0),
            r["metadata"].get("chunk_sequence", 0),
        ))
        return items

    def source_filenames(self) -> list[str]:
        """Every stored document's source_filename (from the cached lexical index)."""
        if not self.collection:
            raise RuntimeError("Collection not initialized. Call initialize_collection() first.")
        from src.query.lexical import get_lexical_index
        return list(get_lexical_index(self.collection, (self.persist_directory, self.collection_name)).filenames)

    def get_chunks_containing(
        self, text: str, where: dict[str, Any], query_embedding: list[float] | None = None
    ) -> list[dict[str, Any]]:
        """
        Stored chunks matching a metadata filter whose text contains `text`
        (Chroma's case-sensitive substring match; callers check whole words).

        With a query embedding, similarity_score is each chunk's cosine
        similarity to it; otherwise 0.0. Same dict shape as get_chunks.

        Raises:
            RuntimeError: If the collection is not initialized or the query fails
            ValueError: If where or text is empty
        """
        if not self.collection:
            raise RuntimeError("Collection not initialized. Call initialize_collection() first.")
        if not where or not text:
            raise ValueError("A metadata filter and search text are required")
        include = ["documents", "metadatas"] + (["embeddings"] if query_embedding else [])
        try:
            data = self.collection.get(where=where, where_document={"$contains": text}, include=include)
        except Exception as e:
            error_msg = f"Failed to search chunk text in vector store: {str(e)}"
            logger.error(error_msg)
            raise RuntimeError(error_msg) from e

        ids = data.get("ids") or []
        embeddings = data.get("embeddings") if query_embedding else None
        items = []
        for i, (chunk_id, document, metadata) in enumerate(
            zip(ids, data.get("documents") or [], data.get("metadatas") or [])
        ):
            score = _cosine(query_embedding, embeddings[i]) if embeddings is not None else 0.0
            items.append({"id": chunk_id, "content": document, "metadata": metadata, "similarity_score": score})
        return items

    def get_stored_hash(self, filename: str) -> str | None:
        """
        Return the file hash stored in Chroma for a document, if any.
        
        Chroma is the source of truth for change detection: a hash only exists
        here if the document's vectors were actually stored.
        
        Args:
            filename: Source PDF filename
        
        Returns:
            SHA256 hash string, or None if the document is not stored
            (or was stored before hashes were persisted).
        """
        stored = self.get_stored_metadata(filename)
        return (stored or {}).get("file_hash") or None

    def get_stored_metadata(self, filename: str) -> dict[str, Any] | None:
        """
        Metadata of one stored chunk of a document (file_hash, parser_version, ...), or None if not stored.

        Every chunk of a document carries the same file_hash and parser_version.
        """
        if self.collection is None:
            raise RuntimeError("Collection not initialized. Call initialize_collection() first.")

        results = self.collection.get(
            where={"source_filename": {"$eq": filename}},
            limit=1,
            include=["metadatas"],
        )
        metadatas = results.get("metadatas") or []
        if not metadatas or not metadatas[0]:
            return None
        return dict(metadatas[0])
    
    def delete_document(self, filename: str) -> int:
        """
        Delete every chunk belonging to a document.
        
        Args:
            filename: Source PDF filename
        
        Returns:
            Number of chunks deleted
        """
        if self.collection is None:
            raise RuntimeError("Collection not initialized. Call initialize_collection() first.")
        
        where = {"source_filename": {"$eq": filename}}
        existing = self.collection.get(where=where, include=[])
        count = len(existing.get("ids", []))
        if count:
            self.collection.delete(where=where)
        return count


class DocumentHasher:
    """Calculate content-based hashes for change detection."""
    
    @staticmethod
    def calculate_file_hash(file_path: Path) -> str:
        """
        Calculate SHA256 hash of file content.
        
        Args:
            file_path: Path to file
        
        Returns:
            SHA256 hash as hex string
        """
        import hashlib
        sha256_hash = hashlib.sha256()
        with open(file_path, "rb") as f:
            for byte_block in iter(lambda: f.read(4096), b""):
                sha256_hash.update(byte_block)
        return sha256_hash.hexdigest()


class TableExtractor:
    """Extract tables from PDFs using pdfplumber."""
    
    def __init__(self) -> None:
        """Initialize table extractor. Requires pdfplumber."""
        if pdfplumber is None:
            raise ImportError("pdfplumber is not installed. Install it with: pip install pdfplumber")
    
    def extract_tables_from_pdf(self, file_path: Path) -> list[TableData]:
        """
        Extract all tables from PDF and return as structured data.
        
        Args:
            file_path: Path to PDF file
        
        Returns:
            List of TableData objects with markdown formatting
        """
        tables = []
        
        try:
            with pdfplumber.open(file_path) as pdf:
                for page_num, page in enumerate(pdf.pages):
                    for table_idx, table in enumerate(page.find_tables()):
                        table_data = table.extract()
                        # Skip empty tables
                        if not table_data:
                            continue

                        # Convert to markdown format
                        markdown_table = self._convert_to_markdown(table_data)

                        tables.append(TableData(
                            content=markdown_table,
                            page=page_num,
                            page_position=table_idx,
                            row_count=len(table_data),
                            col_count=len(table_data[0]) if table_data else 0,
                            raw_data=table_data,
                            bbox=tuple(float(v) for v in table.bbox),
                        ))
        
        except Exception as e:
            logger.error(f"Error extracting tables from {file_path.name}: {e}")
            # Return empty list on error, don't fail the pipeline
        
        return tables
    
    @staticmethod
    def _convert_to_markdown(table_data: list[list[str]]) -> str:
        """
        Convert table to markdown format for embedding.

        Args:
            table_data: 2D list of table cells

        Returns:
            Markdown-formatted table string
        """
        return markdown_table(table_data)


def markdown_table(rows: list[list[Any]]) -> str:
    """
    Render rows as a markdown table: the first row, a separator, then the rest.

    Further header rows (multi-level headers) follow the separator as ordinary
    rows, so the result stays a valid markdown table.
    """
    if not rows:
        return ""
    lines = [markdown_row(rows[0]), "|" + "|".join(["---"] * len(rows[0])) + "|"]
    lines.extend(markdown_row(row) for row in rows[1:])
    return "\n".join(lines)


def markdown_row(row: list[Any]) -> str:
    """One markdown table line: "| a | b |"."""
    return "| " + " | ".join(str(cell).strip() if cell else "" for cell in row) + " |"


# Docling and its model packages log every page at INFO; keep them quiet.
_DOCLING_LOGGERS = ("docling", "docling_core", "docling_ibm_models", "docling_parse", "RapidOCR")


class DoclingConverter:
    """
    Runs Docling once per document and settings, and caches the result.

    The converted DoclingDocument is saved as JSON in the cache directory,
    keyed by the file hash, the Docling version and the conversion settings,
    and reloaded when they match. Everything that uses Docling (tables, and
    later OCR) shares one conversion per document through this class.
    """

    OCR_ENGINES = ("rapidocr", "easyocr", "tesseract")

    def __init__(
        self, cache_dir: Path | str = "./.docling_cache", table_mode: str = "accurate", ocr_engine: str = "rapidocr",
        document_timeout: float = 600.0,
    ) -> None:
        if importlib.util.find_spec("docling") is None:
            raise ImportError("docling is not installed. Install it with: pip install docling")
        if table_mode not in ("accurate", "fast"):
            raise ValueError(f"table_mode must be 'accurate' or 'fast', got {table_mode!r}")
        if ocr_engine not in self.OCR_ENGINES:
            raise ValueError(f"ocr_engine must be one of {self.OCR_ENGINES}, got {ocr_engine!r}")
        self.cache_dir = Path(cache_dir)
        self.table_mode = table_mode
        self.ocr_engine = ocr_engine
        self.document_timeout = document_timeout  # seconds; 0 = no limit
        self._converters: dict[str, Any] = {}  # by settings key, built on first use (loads the models)
        self.cache_hits = 0
        self.conversions = 0
        self.seconds = 0.0
        self.ocr_conversions = 0
        self.ocr_seconds = 0.0

    @staticmethod
    def docling_version() -> str:
        try:
            return importlib.metadata.version("docling")
        except importlib.metadata.PackageNotFoundError:
            return "unknown"

    def settings_key(self, do_ocr: bool = False, full_page_ocr: bool = False) -> str:
        """The conversion settings, as part of the cache file name (OCR and non-OCR never collide)."""
        if not do_ocr:
            ocr = "noocr"
        else:
            ocr = f"ocr-{self.ocr_engine}" + ("-fullpage" if full_page_ocr else "")
        return f"docling{self.docling_version()}-tables-{self.table_mode}-{ocr}"

    def cache_path(self, file_hash: str, do_ocr: bool = False, full_page_ocr: bool = False) -> Path:
        return self.cache_dir / f"{file_hash}_{self.settings_key(do_ocr, full_page_ocr)}.json"

    def _ocr_options(self, full_page_ocr: bool) -> Any:
        from docling.datamodel import pipeline_options as po

        if self.ocr_engine == "easyocr":
            return po.EasyOcrOptions(force_full_page_ocr=full_page_ocr)
        if self.ocr_engine == "tesseract":
            return po.TesseractCliOcrOptions(force_full_page_ocr=full_page_ocr)
        return po.RapidOcrOptions(force_full_page_ocr=full_page_ocr)

    def _build_converter(self, do_ocr: bool = False, full_page_ocr: bool = False) -> Any:
        import logging
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
        from docling.document_converter import DocumentConverter, PdfFormatOption

        for name in _DOCLING_LOGGERS:
            logging.getLogger(name).setLevel(logging.WARNING)

        options = PdfPipelineOptions(do_ocr=do_ocr, do_table_structure=True)
        options.table_structure_options.mode = (
            TableFormerMode.ACCURATE if self.table_mode == "accurate" else TableFormerMode.FAST
        )
        options.table_structure_options.do_cell_matching = True
        if self.document_timeout and self.document_timeout > 0:
            # A pathological PDF must not hang the pipeline: Docling stops and returns a partial result
            options.document_timeout = self.document_timeout
        if do_ocr:
            options.ocr_options = self._ocr_options(full_page_ocr)
        return DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})

    def convert(
        self, file_path: Path, file_hash: str | None = None, do_ocr: bool = False, full_page_ocr: bool = False,
    ) -> Any:
        """
        The DoclingDocument for a PDF, from the cache when possible.

        Args:
            do_ocr: OCR bitmap regions (scanned pages); the text layer is kept elsewhere
            full_page_ocr: OCR every page in full, ignoring the text layer (needs do_ocr)

        Raises on conversion failure (the caller falls back to another parser).
        """
        from docling_core.types.doc import DoclingDocument

        file_hash = file_hash or DocumentHasher.calculate_file_hash(file_path)
        key = self.settings_key(do_ocr, full_page_ocr)
        path = self.cache_path(file_hash, do_ocr, full_page_ocr)
        if path.exists():
            try:
                document = DoclingDocument.load_from_json(path)
                self.cache_hits += 1
                return document
            except Exception as e:
                logger.warning(f"Unreadable Docling cache file {path.name}, converting again: {e}")

        if key not in self._converters:
            self._converters[key] = self._build_converter(do_ocr, full_page_ocr)

        from docling.datamodel.base_models import ConversionStatus

        started = time.monotonic()
        result = self._converters[key].convert(file_path, raises_on_error=True)
        elapsed = time.monotonic() - started
        self.seconds += elapsed
        self.conversions += 1
        if do_ocr:
            self.ocr_seconds += elapsed
            self.ocr_conversions += 1
        if result.status not in (ConversionStatus.SUCCESS, ConversionStatus.PARTIAL_SUCCESS):
            raise RuntimeError(f"Docling conversion of {file_path.name} ended with status {result.status}")
        document = result.document
        if result.status == ConversionStatus.PARTIAL_SUCCESS:
            # e.g. DOCLING_DOCUMENT_TIMEOUT reached: use what was converted, but don't
            # cache it, so the next re-ingest of this document tries again in full
            logger.warning(
                f"Docling converted {file_path.name} only partially after {elapsed:.0f}s "
                f"(timeout {self.document_timeout:.0f}s); not cached: {result.errors}"
            )
            return document
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            document.save_as_json(tmp)
            tmp.replace(path)  # atomic: a crash never leaves a half-written cache file
        except Exception as e:
            logger.warning(f"Could not cache the Docling result for {file_path.name}: {e}")
        return document


class DoclingTableExtractor:
    """
    Extract tables from PDFs with Docling's TableFormer model.

    Same return type as TableExtractor (list[TableData], pages 0-indexed, bbox
    (x0, top, x1, bottom) in PDF points with a top-left origin), so
    extract_metadata and chunk_text treat both alike. OCR is off: TableFormer
    reads the PDF text layer. Unlike TableExtractor, failures raise, so the
    caller can fall back to pdfplumber for that document.
    """

    def __init__(self, converter: DoclingConverter | None = None) -> None:
        self.converter = converter or DoclingConverter()
        self.skipped_no_candidates = 0  # documents where no table candidate was found

    @staticmethod
    def has_table_candidates(file_path: Path) -> bool:
        """
        True if pdfplumber or PyMuPDF finds at least one table on any page.

        This is the cheap trigger for running Docling at all: documents with
        no table candidates are never converted.
        """
        if pdfplumber is not None:
            try:
                with pdfplumber.open(file_path) as pdf:
                    if any(page.find_tables() for page in pdf.pages):
                        return True
            except Exception as e:
                logger.debug(f"pdfplumber table check failed for {file_path.name}: {e}")
        try:
            import pymupdf
            with pymupdf.open(file_path) as mu_doc:
                return any(page.find_tables().tables for page in mu_doc)
        except Exception as e:
            logger.debug(f"PyMuPDF table check failed for {file_path.name}: {e}")
            return False

    def extract_tables_from_pdf(self, file_path: Path, file_hash: str | None = None) -> list[TableData]:
        """
        Extract all tables from a PDF.

        Args:
            file_path: Path to PDF file
            file_hash: SHA256 of the file (cache key); calculated when omitted

        Returns:
            List of TableData objects with markdown formatting
        """
        if not self.has_table_candidates(file_path):
            self.skipped_no_candidates += 1
            return []
        document = self.converter.convert(file_path, file_hash)
        return self.tables_from_document(document, file_path.name)

    @staticmethod
    def _cell_text(text: str) -> str:
        """One line per cell: multi-line cells must not break markdown rows."""
        return " ".join(str(text or "").split()).replace("|", "\\|")

    @staticmethod
    def header_row_count(data: Any) -> int:
        """
        Leading rows whose filled cells are all column headers (2 for a two-level header).

        A header cell that spans down through the data rows (e.g. one value
        for every model) does not make those rows headers. At least 1,
        because a markdown table always has a header line.
        """
        count = 0
        for row in data.grid:
            filled = [cell for cell in row if str(cell.text or "").strip()]
            if not filled or not all(cell.column_header for cell in filled):
                break
            count += 1
        return min(max(count, 1), max(data.num_rows, 1))

    @staticmethod
    def table_items(document: Any) -> list[tuple[Any, int, int]]:
        """
        (table item, 0-indexed page, position on page) for every data table, in document order.

        Tables of contents (label "document_index") and tables without a
        position or cells are left out. page_position counts only the tables
        kept, so it matches TableData.page_position and the table_id.
        """
        items: list[tuple[Any, int, int]] = []
        per_page: dict[int, int] = defaultdict(int)
        for table in document.tables:
            if not table.prov or str(getattr(table.label, "value", table.label)) != "table":
                continue
            grid = table.data.grid
            if not grid or not grid[0]:
                continue
            page = table.prov[0].page_no - 1  # Docling pages are 1-indexed, TableData.page is 0-indexed
            items.append((table, page, per_page[page]))
            per_page[page] += 1
        return items

    @classmethod
    def tables_from_document(
        cls, document: Any, name: str = "", pages: set[int] | None = None, ocr_pages: set[int] | None = None,
    ) -> list[TableData]:
        """
        TableData for every table in a DoclingDocument.

        Args:
            document: converted DoclingDocument
            name: file name for log messages
            pages: only tables on these 0-indexed pages (all when None)
            ocr_pages: 0-indexed scanned pages; their tables get text_source "ocr"
        """
        tables: list[TableData] = []
        for table, page, position in cls.table_items(document):
            prov = table.prov[0]
            if len(table.prov) > 1:
                logger.info(
                    f"Table on pages {[p.page_no for p in table.prov]} of {name} spans several regions; "
                    f"using the first for page and position"
                )
            if pages is not None and page not in pages:
                continue
            rows = [[cls._cell_text(cell.text) for cell in row] for row in table.data.grid]

            bbox = None
            page_item = document.pages.get(prov.page_no)
            if page_item is not None and page_item.size is not None:
                # Docling usually reports a bottom-left origin; layout analysis
                # (heading paths) works in PyMuPDF's top-left coordinates
                box = prov.bbox.to_top_left_origin(page_height=page_item.size.height)
                bbox = tuple(float(v) for v in box.as_tuple())

            tables.append(TableData(
                content=markdown_table(rows),
                page=page,
                page_position=position,
                row_count=len(rows),
                col_count=len(rows[0]),
                raw_data=rows,
                bbox=bbox,
                header_rows=cls.header_row_count(table.data),
                text_source="ocr" if ocr_pages and page in ocr_pages else "pdf",
            ))
        return tables


class DiagramExtractor:
    """
    Extract diagrams from PDFs as viewable image files.
    
    Two sources are combined:
    - Embedded raster images, extracted with pypdf (tiny ones are dropped).
    - Vector drawings, which pypdf cannot see. PyMuPDF groups a page's vector
      paths into figure regions and each region is rendered to a cropped PNG.
    
    Each figure gets a caption built from the text inside its region
    (e.g. "FIG. 5 Roof Opening Dimensions Are Nominal"), so diagram chunks can
    be found by what they show.
    """
    
    MIN_RASTER_PIXELS = 50      # drop embedded images smaller than this (px, either side)
    MIN_REGION_POINTS = 40      # drop vector regions smaller than this (pt, either side)
    REGION_MARGIN_POINTS = 6    # padding around a vector figure crop
    RENDER_DPI = 150
    MAX_CAPTION_CHARS = 300
    
    def __init__(self, output_dir: Path = Path("./extracted_diagrams")):
        """
        Initialize diagram extractor.
        
        Args:
            output_dir: Directory to save extracted images
        """
        self.output_dir = output_dir
        self.output_dir.mkdir(exist_ok=True, parents=True)
    
    @staticmethod
    def image_prefix(file_path: Path, document_name: str | None = None) -> str:
        """
        Start of a document's image filenames. All images share one folder, so a
        document in a subfolder ("folder/a.pdf") gets a short hash of that path
        to keep it apart from other files named "a.pdf". Standalone images always
        get the hash, so "a.png" never clears the diagrams of "a.pdf".
        """
        if document_name and ("/" in document_name or media_kind(document_name) == "image"):
            digest = hashlib.sha1(document_name.encode("utf-8")).hexdigest()[:8]
            return f"{file_path.stem}-{digest}"
        return file_path.stem

    def clear_document_diagrams(self, file_path: Path, document_name: str | None = None) -> int:
        """
        Delete previously extracted diagram files for a document.
        
        Called before re-extracting so files from an older version (or from an
        older extraction method) don't linger.
        
        Returns:
            Number of files removed
        """
        files = self.document_diagram_files(file_path, document_name)
        for existing in files:
            existing.unlink()
        return len(files)

    def document_diagram_files(self, file_path: Path, document_name: str | None = None) -> list[Path]:
        """Diagram files in output_dir named for this document ({prefix}_p{N}_img|fig{N}.{ext})."""
        prefix = self.image_prefix(file_path, document_name)
        pattern = re.compile(rf"^{re.escape(prefix)}_p\d+_(img|fig)\d+\.\w+$")
        return sorted(p for p in self.output_dir.iterdir() if p.is_file() and pattern.match(p.name))

    def owns(self, path: str | Path) -> bool:
        """True when path is a file directly inside output_dir (safe to delete)."""
        try:
            resolved = Path(path).resolve()
        except (OSError, ValueError):
            return False
        return resolved.parent == self.output_dir.resolve() and resolved.is_file()
    
    def store_image_file(self, file_path: Path, document_name: str | None = None) -> list[DiagramMetadata]:
        """
        Store a standalone image file (not inside a PDF) as the document's one diagram.

        The file is copied unchanged into output_dir under the same naming
        scheme as extracted images, so re-ingesting replaces it. With no text
        to read, the folder path and filename are what make it searchable.

        Returns:
            A one-item list: DiagramMetadata with kind "image_file" on page 0
        """
        import shutil

        name = document_name or file_path.name
        ext = file_path.suffix.lower().lstrip(".")
        self.clear_document_diagrams(file_path, document_name)
        target = self.output_dir / f"{self.image_prefix(file_path, document_name)}_p0_img1.{ext}"
        shutil.copyfile(file_path, target)
        folders = folder_path(name)
        return [DiagramMetadata(
            page=0,
            position_index=0,
            image_path=str(target),
            type=ext,
            kind="image_file",
            label=TextChunker.document_title(name),
            context=f"Image in folder {folders}" if folders else "",
        )]

    def extract_all_diagrams(self, file_path: Path, document_name: str | None = None) -> list[DiagramMetadata]:
        """
        Extract every diagram (embedded raster images and vector figures).

        Args:
            file_path: Path to PDF file
            document_name: Stored name ("folder/a.pdf"); keeps image names
                unique when the file is in a subfolder

        Returns:
            List of DiagramMetadata objects ordered by page then position
        """
        prefix = self.image_prefix(file_path, document_name)
        removed = self.clear_document_diagrams(file_path, document_name)
        if removed:
            logger.debug(f"Removed {removed} stale diagram files for {file_path.name}")
        
        diagrams: list[DiagramMetadata] = []
        
        try:
            import pymupdf
        except ImportError:
            pymupdf = None
            logger.warning("pymupdf not installed: vector figures will not be extracted")
        
        try:
            reader = PdfReader(file_path)
            mu_doc = pymupdf.open(file_path) if pymupdf else None
        except Exception as e:
            logger.error(f"Error opening {file_path.name} for diagram extraction: {e}")
            return diagrams

        repair = None
        if mu_doc is not None:
            try:
                repair = TextRepair(mu_doc)
            except Exception as e:
                logger.debug(f"Text repair unavailable for {file_path.name}: {e}")

        try:
            for page_num in range(len(reader.pages)):
                if mu_doc is not None:
                    page_diagrams = self._extract_raster_positioned(mu_doc, file_path, page_num, prefix)
                    page_diagrams.extend(
                        self._extract_vector_figures(mu_doc, file_path, page_num, prefix, repair)
                    )
                else:
                    page_diagrams = self._extract_raster(reader, file_path, page_num, prefix)
                for position, diagram in enumerate(page_diagrams):
                    diagram.position_index = position
                diagrams.extend(page_diagrams)
        finally:
            if mu_doc is not None:
                mu_doc.close()
        
        return diagrams
    
    def _extract_raster(
        self, reader: PdfReader, file_path: Path, page_number: int, prefix: str
    ) -> list[DiagramMetadata]:
        """Extract embedded raster images from one page using pypdf."""
        diagrams: list[DiagramMetadata] = []
        
        try:
            images = reader.pages[page_number].images
        except Exception as e:
            logger.debug(f"Could not list images on page {page_number} of {file_path.name}: {e}")
            return diagrams
        
        for image in images:
            try:
                # pypdf names images like "Im8.jpg" / "Im0.png" with the real format
                ext = Path(image.name).suffix.lower() or ".png"
                
                width, height = image.image.size
                if min(width, height) < self.MIN_RASTER_PIXELS:
                    logger.debug(
                        f"Skipping {width}x{height} image on page {page_number} of {file_path.name}"
                    )
                    continue
                
                name = f"{prefix}_p{page_number}_img{len(diagrams)}{ext}"
                image_path = self.output_dir / name
                image_path.write_bytes(image.data)
                
                diagrams.append(DiagramMetadata(
                    page=page_number,
                    position_index=len(diagrams),
                    image_path=str(image_path),
                    caption="",
                    type=ext.lstrip("."),
                    kind="raster",
                ))
            except Exception as e:
                logger.debug(f"Skipping image on page {page_number} of {file_path.name}: {e}")
        
        return diagrams
    
    def _extract_raster_positioned(
        self, mu_doc: Any, file_path: Path, page_number: int, prefix: str
    ) -> list[DiagramMetadata]:
        """
        Extract embedded raster images from one page using PyMuPDF.

        Unlike the pypdf path this also records where each image sits on the
        page, which layout analysis needs to find the heading above it.
        """
        diagrams: list[DiagramMetadata] = []
        page = mu_doc[page_number]

        try:
            images = page.get_images(full=True)
        except Exception as e:
            logger.debug(f"Could not list images on page {page_number} of {file_path.name}: {e}")
            return diagrams

        seen_xrefs: set[int] = set()
        for image in images:
            xref = image[0]
            if xref in seen_xrefs:
                continue
            seen_xrefs.add(xref)
            try:
                info = mu_doc.extract_image(xref)
                width, height = info.get("width", 0), info.get("height", 0)
                if min(width, height) < self.MIN_RASTER_PIXELS:
                    logger.debug(
                        f"Skipping {width}x{height} image on page {page_number} of {file_path.name}"
                    )
                    continue

                rects = page.get_image_rects(xref)
                bbox = tuple(float(v) for v in rects[0]) if rects else None

                ext = "." + {"jpeg": "jpg"}.get(info["ext"], info["ext"])
                name = f"{prefix}_p{page_number}_img{len(diagrams)}{ext}"
                image_path = self.output_dir / name
                image_path.write_bytes(info["image"])

                diagrams.append(DiagramMetadata(
                    page=page_number,
                    position_index=len(diagrams),
                    image_path=str(image_path),
                    caption="",
                    type=ext.lstrip("."),
                    kind="raster",
                    bbox=bbox,
                ))
            except Exception as e:
                logger.debug(f"Skipping image on page {page_number} of {file_path.name}: {e}")

        return diagrams

    def _extract_vector_figures(
        self, mu_doc: Any, file_path: Path, page_number: int, prefix: str,
        repair: "TextRepair | None" = None,
    ) -> list[DiagramMetadata]:
        """Render each vector-drawing region on one page to a cropped PNG."""
        import pymupdf
        
        diagrams: list[DiagramMetadata] = []
        
        try:
            page = mu_doc[page_number]
            regions = [
                r for r in page.cluster_drawings()
                if r.width >= self.MIN_REGION_POINTS and r.height >= self.MIN_REGION_POINTS
            ]
            # Reading order: top to bottom, then left to right
            regions.sort(key=lambda r: (round(r.y0), r.x0))
        except Exception as e:
            logger.debug(f"Could not detect vector figures on page {page_number} of {file_path.name}: {e}")
            return diagrams
        
        margin = self.REGION_MARGIN_POINTS
        for region in regions:
            try:
                clip = pymupdf.Rect(
                    region.x0 - margin, region.y0 - margin,
                    region.x1 + margin, region.y1 + margin,
                ) & page.rect
                
                pixmap = page.get_pixmap(clip=clip, dpi=self.RENDER_DPI)
                name = f"{prefix}_p{page_number}_fig{len(diagrams)}.png"
                image_path = self.output_dir / name
                pixmap.save(str(image_path))
                
                if repair is not None:
                    text = repair.clip_text(page, page_number, clip)
                else:
                    text = " ".join(page.get_text(clip=clip).split())
                # Text that is still unreadable (e.g. unknown font encoding) is left out
                caption = "" if looks_garbled(text) else text[: self.MAX_CAPTION_CHARS]

                diagrams.append(DiagramMetadata(
                    page=page_number,
                    position_index=len(diagrams),
                    image_path=str(image_path),
                    caption=caption,
                    type="png",
                    kind="vector_figure",
                    bbox=(float(clip.x0), float(clip.y0), float(clip.x1), float(clip.y1)),
                ))
            except Exception as e:
                logger.debug(f"Skipping vector figure on page {page_number} of {file_path.name}: {e}")
        
        return diagrams
