"""Application configuration loaded strictly from environment variables.

Keeping configuration in environment variables (and `.env` locally) prevents
hardcoding passwords or machine-specific URLs in source code.
"""

from functools import lru_cache
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed application settings validated on startup."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- FastAPI Application ---
    app_name: str = Field(default="University Student FAQ System")
    app_env: str = Field(default="development")
    app_host: str = Field(default="127.0.0.1")
    app_port: int = Field(default=8000, ge=1, le=65535)
    log_level: str = Field(default="INFO")
    cors_origins: str = Field(default="http://localhost:5173,http://127.0.0.1:5173")

    # --- Neo4j Database ---
    neo4j_uri: str = Field(default="bolt://127.0.0.1:7687")
    neo4j_user: str = Field(default="neo4j")
    # Default is empty so unit tests can import the app without a .env file;
    # readiness checks fail clearly if NEO4J_PASSWORD is unset.
    neo4j_password: str = Field(default="")
    neo4j_database: str = Field(default="neo4j")
    neo4j_connect_timeout_seconds: float = Field(default=5.0, gt=0.0, le=60.0)
    neo4j_max_retries: int = Field(default=2, ge=0, le=5)

    # --- Ollama Local LLM & Embeddings ---
    ollama_base_url: str = Field(default="http://127.0.0.1:11434")
    ollama_llm_model: str = Field(default="qwen2.5:3b")
    ollama_embed_model: str = Field(default="nomic-embed-text")
    ollama_embed_dimensions: int = Field(default=768, ge=64, le=4096)
    ollama_timeout_seconds: float = Field(default=10.0, gt=0.0, le=120.0)
    ollama_embed_timeout_seconds: float = Field(default=120.0, gt=0.0, le=300.0)
    ollama_chat_timeout_seconds: float = Field(default=90.0, gt=0.0, le=600.0)
    ollama_max_retries: int = Field(default=2, ge=0, le=5)

    # --- Local Storage, Auth & Ingestion ---
    sqlite_db_path: str = Field(default="data/app.db")
    upload_dir: str = Field(default="data/uploads")
    max_upload_mb: int = Field(default=20, ge=1, le=100)
    max_pdf_pages: int = Field(default=250, ge=1, le=2000)
    admin_session_ttl_minutes: int = Field(default=480, ge=5, le=10080)
    login_rate_limit_max_attempts: int = Field(default=5, ge=1, le=100)
    login_rate_limit_window_seconds: int = Field(default=120, ge=10, le=86400)
    chunk_size_chars: int = Field(default=1000, ge=200, le=4000)
    chunk_overlap_chars: int = Field(default=150, ge=0, le=1000)
    max_table_chunk_chars: int = Field(default=2500, ge=400, le=8000)
    retrieval_top_k: int = Field(default=5, ge=1, le=20)

    # --- OCR & Background Ingestion Jobs (Milestone 2) ---
    tesseract_cmd: str = Field(default="")
    ocr_dpi: int = Field(default=250, ge=150, le=400)
    ocr_confidence_threshold: float = Field(default=60.0, ge=0.0, le=100.0)
    job_artifacts_dir: str = Field(default="data/jobs")

    # --- Knowledge Graph Extraction & Traversal (Milestone 4) ---
    graph_extraction_enabled: bool = Field(default=True)
    graph_max_hops: int = Field(default=2, ge=1, le=3)
    graph_max_extra_chunks: int = Field(default=3, ge=1, le=10)
    ollama_graph_timeout_seconds: float = Field(default=180.0, gt=0.0, le=300.0)

    @field_validator("ollama_base_url")
    @classmethod
    def strip_trailing_slash(cls, value: str) -> str:
        """Remove trailing slash so URL path joins are always consistent."""
        return value.rstrip("/")

    @field_validator("log_level")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        """Ensure log level is uppercase and one of Python's standard levels."""
        upper = value.strip().upper()
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if upper not in allowed:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(allowed)}")
        return upper

    @property
    def cors_origins_list(self) -> list[str]:
        """Parse comma-separated CORS origins into a clean list."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance (can be cleared in tests)."""
    return Settings()
