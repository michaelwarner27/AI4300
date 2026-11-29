"""
Configuration loader for the ingestion and query pipelines.
Reads environment variables from .env file and provides type-safe access.

Query-only settings that are read directly from the environment (not stored
here): LLM_REASONING_EFFORT (src/query/tools.py) and SEARCH_MIN_SIMILARITY
(src/query/nodes.py).
"""

from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv
import os


@dataclass
class IngestionConfig:
    """Configuration for the vector ingestion pipeline."""
    
    # Embedding service configuration
    embedding_base_url: str
    embedding_model: str
    embedding_api_key: str
    
    # Retry logic configuration
    embedding_max_retries: int = 3
    embedding_retry_backoff_base: float = 2.0
    
    # LLM service configuration (required by the query pipeline, unused by ingestion)
    llm_base_url: str = ""
    llm_model: str = ""
    llm_api_key: str = ""

    # Chunking configuration (characters, including the "Section: ..." line)
    chunk_size: int = 1000
    chunk_overlap: int = 100
    
    # Table extraction configuration
    enable_table_extraction: bool = True
    table_extractor: str = "docling"  # "docling" (TableFormer) or "pdfplumber"
    table_structure_mode: str = "accurate"  # Docling TableFormer mode: "accurate" or "fast"
    table_chunk_size: int = 2500  # max characters per table chunk; 0 = use chunk_size
    docling_cache_dir: str = "./.docling_cache"  # converted Docling documents, by file hash
    docling_document_timeout: float = 600.0  # seconds per Docling conversion; 0 = no limit

    # OCR for scanned pages (Docling OCR conversion; only documents with scanned pages)
    enable_ocr: bool = True
    ocr_engine: str = "rapidocr"  # "rapidocr" (bundled models), "easyocr" or "tesseract"
    ocr_min_text_chars: int = 20  # a page with images and fewer non-whitespace text-layer chars is scanned
    ocr_on_textrepair_failure: bool = False  # also full-page OCR pages whose text stays garbled

    # OCR of figure crops (text that exists only as pixels), same OCR_ENGINE
    enable_figure_ocr: bool = True
    figure_ocr_min_side: int = 24  # px; smaller crops are skipped
    figure_ocr_min_area: int = 4000  # px²; smaller crops are skipped
    figure_ocr_min_confidence: float = 0.5  # OCR lines below this are dropped
    figure_ocr_max_repeat_pages: int = 3  # images repeated on more pages keep OCR text on the first only

    # Batched ingestion: page budget per batch, each batch in a fresh process; 0 = single pass
    ingest_batch_pages: int = 150

    # Change detection configuration
    enable_change_detection: bool = True
    change_detection_log_level: str = "critical"
    
    # Progress tracking configuration
    show_progress_bar: bool = True
    
    # Vector database configuration
    chroma_persist_directory: str = "./chroma_db"
    chroma_collection_name: str = "vector_ingestion_collection"
    
    # Document processing configuration
    document_input_dir: str = "./documents"

    @property
    def effective_table_chunk_size(self) -> int:
        """TABLE_CHUNK_SIZE (default 2500), or CHUNK_SIZE when it is set to 0."""
        return self.table_chunk_size if self.table_chunk_size > 0 else self.chunk_size


def load_config(env_file: str | None = None) -> IngestionConfig:
    """
    Load configuration from environment variables.
    
    Args:
        env_file: Path to .env file. If None, looks for .env in current directory.
    
    Returns:
        IngestionConfig object with all configuration values.
    
    Raises:
        FileNotFoundError: If .env file not found.
        ValueError: If required environment variables are missing.
    """
    # Determine .env file path
    if env_file is None:
        env_path = Path(".env")
    else:
        env_path = Path(env_file)
    
    if not env_path.exists():
        raise FileNotFoundError(f".env file not found at {env_path.absolute()}")
    
    # Load environment variables
    load_dotenv(env_path)
    
    # Required environment variables
    required_vars = {
        "EMBEDDING_BASE_URL": "EMBEDDING_BASE_URL",
        "EMBEDDING_MODEL": "EMBEDDING_MODEL",
        "EMBEDDING_API_KEY": "EMBEDDING_API_KEY",
    }
    
    # Optional environment variables with defaults
    optional_vars = {
        "LLM_BASE_URL": ("LLM_BASE_URL", ""),
        "LLM_MODEL": ("LLM_MODEL", ""),
        "LLM_API_KEY": ("LLM_API_KEY", ""),
        "CHUNK_SIZE": ("CHUNK_SIZE", "1000"),
        "CHUNK_OVERLAP": ("CHUNK_OVERLAP", "100"),
        "EMBEDDING_MAX_RETRIES": ("EMBEDDING_MAX_RETRIES", "3"),
        "EMBEDDING_RETRY_BACKOFF_BASE": ("EMBEDDING_RETRY_BACKOFF_BASE", "2.0"),
        "ENABLE_TABLE_EXTRACTION": ("ENABLE_TABLE_EXTRACTION", "true"),
        "TABLE_EXTRACTOR": ("TABLE_EXTRACTOR", "docling"),
        "TABLE_STRUCTURE_MODE": ("TABLE_STRUCTURE_MODE", "accurate"),
        "TABLE_CHUNK_SIZE": ("TABLE_CHUNK_SIZE", "2500"),
        "DOCLING_CACHE_DIR": ("DOCLING_CACHE_DIR", "./.docling_cache"),
        "DOCLING_DOCUMENT_TIMEOUT": ("DOCLING_DOCUMENT_TIMEOUT", "600"),
        "ENABLE_OCR": ("ENABLE_OCR", "true"),
        "OCR_ENGINE": ("OCR_ENGINE", "rapidocr"),
        "OCR_MIN_TEXT_CHARS": ("OCR_MIN_TEXT_CHARS", "20"),
        "OCR_ON_TEXTREPAIR_FAILURE": ("OCR_ON_TEXTREPAIR_FAILURE", "false"),
        "INGEST_BATCH_PAGES": ("INGEST_BATCH_PAGES", "150"),
        "ENABLE_FIGURE_OCR": ("ENABLE_FIGURE_OCR", "true"),
        "FIGURE_OCR_MIN_SIDE": ("FIGURE_OCR_MIN_SIDE", "24"),
        "FIGURE_OCR_MIN_AREA": ("FIGURE_OCR_MIN_AREA", "4000"),
        "FIGURE_OCR_MIN_CONFIDENCE": ("FIGURE_OCR_MIN_CONFIDENCE", "0.5"),
        "FIGURE_OCR_MAX_REPEAT_PAGES": ("FIGURE_OCR_MAX_REPEAT_PAGES", "3"),
        "ENABLE_CHANGE_DETECTION": ("ENABLE_CHANGE_DETECTION", "true"),
        "CHANGE_DETECTION_LOG_LEVEL": ("CHANGE_DETECTION_LOG_LEVEL", "critical"),
        "SHOW_PROGRESS_BAR": ("SHOW_PROGRESS_BAR", "true"),
        "CHROMA_PERSIST_DIRECTORY": ("CHROMA_PERSIST_DIRECTORY", "./chroma_db"),
        "CHROMA_COLLECTION_NAME": ("CHROMA_COLLECTION_NAME", "vector_ingestion_collection"),
        "DOCUMENT_INPUT_DIR": ("DOCUMENT_INPUT_DIR", "./documents"),
    }
    
    # Retrieve required values
    missing_vars = []
    config_values: dict[str, str | int | float | bool] = {}
    
    for key, env_var in required_vars.items():
        value = os.getenv(env_var)
        if value is None:
            missing_vars.append(env_var)
        else:
            config_values[key] = value
    
    if missing_vars:
        raise ValueError(
            f"Missing required environment variables: {', '.join(missing_vars)}"
        )
    
    # Retrieve optional values
    for key, (env_var, default) in optional_vars.items():
        value = os.getenv(env_var, default)
        config_values[key] = value
    
    # Convert numeric values
    config_values["CHUNK_SIZE"] = int(config_values["CHUNK_SIZE"])
    config_values["CHUNK_OVERLAP"] = int(config_values["CHUNK_OVERLAP"])
    config_values["EMBEDDING_MAX_RETRIES"] = int(config_values["EMBEDDING_MAX_RETRIES"])
    config_values["EMBEDDING_RETRY_BACKOFF_BASE"] = float(config_values["EMBEDDING_RETRY_BACKOFF_BASE"])
    config_values["TABLE_CHUNK_SIZE"] = int(config_values["TABLE_CHUNK_SIZE"] or 0)
    config_values["OCR_MIN_TEXT_CHARS"] = int(config_values["OCR_MIN_TEXT_CHARS"])
    config_values["DOCLING_DOCUMENT_TIMEOUT"] = float(config_values["DOCLING_DOCUMENT_TIMEOUT"])
    config_values["ENABLE_OCR"] = config_values["ENABLE_OCR"].lower() == "true"
    config_values["OCR_ON_TEXTREPAIR_FAILURE"] = config_values["OCR_ON_TEXTREPAIR_FAILURE"].lower() == "true"
    config_values["INGEST_BATCH_PAGES"] = int(config_values["INGEST_BATCH_PAGES"])
    if config_values["INGEST_BATCH_PAGES"] < 0:
        raise ValueError("INGEST_BATCH_PAGES must be 0 (single pass) or a positive page budget")
    config_values["ENABLE_FIGURE_OCR"] = config_values["ENABLE_FIGURE_OCR"].lower() == "true"
    config_values["FIGURE_OCR_MIN_SIDE"] = int(config_values["FIGURE_OCR_MIN_SIDE"])
    config_values["FIGURE_OCR_MIN_AREA"] = int(config_values["FIGURE_OCR_MIN_AREA"])
    config_values["FIGURE_OCR_MIN_CONFIDENCE"] = float(config_values["FIGURE_OCR_MIN_CONFIDENCE"])
    config_values["FIGURE_OCR_MAX_REPEAT_PAGES"] = int(config_values["FIGURE_OCR_MAX_REPEAT_PAGES"])
    config_values["OCR_ENGINE"] = config_values["OCR_ENGINE"].strip().lower()
    if config_values["OCR_ENGINE"] not in ("rapidocr", "easyocr", "tesseract"):
        raise ValueError(
            f"OCR_ENGINE must be 'rapidocr', 'easyocr' or 'tesseract', got {config_values['OCR_ENGINE']!r}"
        )

    # Validate choices
    config_values["TABLE_EXTRACTOR"] = config_values["TABLE_EXTRACTOR"].strip().lower()
    if config_values["TABLE_EXTRACTOR"] not in ("docling", "pdfplumber"):
        raise ValueError(f"TABLE_EXTRACTOR must be 'docling' or 'pdfplumber', got {config_values['TABLE_EXTRACTOR']!r}")
    config_values["TABLE_STRUCTURE_MODE"] = config_values["TABLE_STRUCTURE_MODE"].strip().lower()
    if config_values["TABLE_STRUCTURE_MODE"] not in ("accurate", "fast"):
        raise ValueError(
            f"TABLE_STRUCTURE_MODE must be 'accurate' or 'fast', got {config_values['TABLE_STRUCTURE_MODE']!r}"
        )

    # Convert boolean values
    config_values["ENABLE_TABLE_EXTRACTION"] = config_values["ENABLE_TABLE_EXTRACTION"].lower() == "true"
    config_values["ENABLE_CHANGE_DETECTION"] = config_values["ENABLE_CHANGE_DETECTION"].lower() == "true"
    config_values["SHOW_PROGRESS_BAR"] = config_values["SHOW_PROGRESS_BAR"].lower() == "true"
    
    # Create and return config object
    return IngestionConfig(
        embedding_base_url=config_values["EMBEDDING_BASE_URL"],
        embedding_model=config_values["EMBEDDING_MODEL"],
        embedding_api_key=config_values["EMBEDDING_API_KEY"],
        embedding_max_retries=config_values["EMBEDDING_MAX_RETRIES"],
        embedding_retry_backoff_base=config_values["EMBEDDING_RETRY_BACKOFF_BASE"],
        llm_base_url=config_values["LLM_BASE_URL"],
        llm_model=config_values["LLM_MODEL"],
        llm_api_key=config_values["LLM_API_KEY"],
        chunk_size=config_values["CHUNK_SIZE"],
        chunk_overlap=config_values["CHUNK_OVERLAP"],
        enable_table_extraction=config_values["ENABLE_TABLE_EXTRACTION"],
        table_extractor=config_values["TABLE_EXTRACTOR"],
        table_structure_mode=config_values["TABLE_STRUCTURE_MODE"],
        table_chunk_size=config_values["TABLE_CHUNK_SIZE"],
        docling_cache_dir=config_values["DOCLING_CACHE_DIR"],
        docling_document_timeout=config_values["DOCLING_DOCUMENT_TIMEOUT"],
        enable_ocr=config_values["ENABLE_OCR"],
        ocr_engine=config_values["OCR_ENGINE"],
        ocr_min_text_chars=config_values["OCR_MIN_TEXT_CHARS"],
        ocr_on_textrepair_failure=config_values["OCR_ON_TEXTREPAIR_FAILURE"],
        ingest_batch_pages=config_values["INGEST_BATCH_PAGES"],
        enable_figure_ocr=config_values["ENABLE_FIGURE_OCR"],
        figure_ocr_min_side=config_values["FIGURE_OCR_MIN_SIDE"],
        figure_ocr_min_area=config_values["FIGURE_OCR_MIN_AREA"],
        figure_ocr_min_confidence=config_values["FIGURE_OCR_MIN_CONFIDENCE"],
        figure_ocr_max_repeat_pages=config_values["FIGURE_OCR_MAX_REPEAT_PAGES"],
        enable_change_detection=config_values["ENABLE_CHANGE_DETECTION"],
        change_detection_log_level=config_values["CHANGE_DETECTION_LOG_LEVEL"],
        show_progress_bar=config_values["SHOW_PROGRESS_BAR"],
        chroma_persist_directory=config_values["CHROMA_PERSIST_DIRECTORY"],
        chroma_collection_name=config_values["CHROMA_COLLECTION_NAME"],
        document_input_dir=config_values["DOCUMENT_INPUT_DIR"],
    )


if __name__ == "__main__":
    # Quick test
    config = load_config()
    print(f"Config loaded successfully!")
    print(f"Embedding Model: {config.embedding_model}")
    print(f"Chunk Size: {config.chunk_size}")
    print(f"Document Input Dir: {config.document_input_dir}")
