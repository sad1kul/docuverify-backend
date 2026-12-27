import os
from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="forbid", hide_input_in_errors=True)

    def __init__(self, **values):
        if "_env_file" not in values:
            selected_file = os.environ.get("DOCUVERIFY_ENV_FILE")
            if selected_file is not None:
                if not Path(selected_file).is_file():
                    raise FileNotFoundError(f"DOCUVERIFY_ENV_FILE does not exist: {selected_file}")
                values["_env_file"] = selected_file
        super().__init__(**values)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        def runtime_dotenv_settings():
            values = dotenv_settings()
            values.pop("dev_database_url_owner", None)
            return values

        return init_settings, env_settings, runtime_dotenv_settings, file_secret_settings

    database_url: SecretStr
    redis_url: SecretStr = SecretStr("redis://127.0.0.1:6379/0")
    storage_root: Path = Path("var/documents")
    max_upload_bytes: int = Field(default=524288000, gt=0)
    max_request_bytes: int = Field(default=1073741824, gt=0)
    max_files_per_request: int = Field(default=20, ge=1, le=100)
    max_pdf_pages: int = Field(default=2000, gt=0)
    max_tiff_frames: int = Field(default=2000, gt=0)
    max_image_pixels: int = Field(default=40000000, gt=0)
    upload_chunk_bytes: int = Field(default=1048576, gt=0, le=1048576)
    max_job_attempts: int = Field(default=3, gt=0)
    job_heartbeat_seconds: int = Field(default=30, gt=0)
    stale_job_seconds: int = Field(default=120, gt=0)
    ocr_render_dpi: int = Field(default=300, gt=0)
    ocr_fallback_dpi: int = Field(default=200, gt=0)
    ocr_min_dpi: int = Field(default=100, gt=0)
    ocr_max_image_pixels: int = Field(default=40000000, gt=0)
    ocr_timeout_seconds: int = Field(default=60, gt=0)
    ocr_language: str = "eng"
    ocr_preprocessing: bool = False
    blank_page_ink_ratio: float = Field(default=0.0005, ge=0, le=1)
    ocr_min_image_coverage: float = Field(default=0.05, gt=0, le=1)
    ocr_image_coverage_ratio: float = Field(default=0.5, gt=0, le=1)
    ocr_concurrent_pages: int = Field(default=1, gt=0)
    omp_thread_limit: int = Field(default=1, gt=0)
    digital_text_threshold: int = Field(default=30, gt=0)
    chunk_time_budget_seconds: int = Field(default=600, gt=0)
    extraction_max_attempts: int = Field(default=3, gt=0)
    max_sheet_rows: int = Field(default=100000, gt=0)
    max_row_columns: int = Field(default=4096, gt=0)
    max_sheet_cells: int = Field(default=1000000, gt=0)
    max_cell_characters: int = Field(default=65536, gt=0)
    max_page_text_bytes: int = Field(default=1048576, gt=0)
    max_archive_entries: int = Field(default=10000, gt=0)
    max_archive_bytes: int = Field(default=536870912, gt=0)
    max_archive_entry_bytes: int = Field(default=67108864, gt=0)
    max_archive_ratio: int = Field(default=200, gt=0)
    max_spreadsheet_sheets: int = Field(default=2000, gt=0)
    rq_queue: str = Field(default="docuverify", pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    groq_api_key: SecretStr | None = None
    groq_model: str = "openai/gpt-oss-120b"
    llm_request_timeout_seconds: int = Field(default=45, gt=0)
    llm_max_retries: int = Field(default=3, ge=0, le=5)
    ai_suggestions_enabled: bool = False

    @model_validator(mode="after")
    def heartbeat_window(self):
        if self.stale_job_seconds <= self.job_heartbeat_seconds * 2:
            raise ValueError("STALE_JOB_SECONDS must exceed twice JOB_HEARTBEAT_SECONDS")
        if self.stale_job_seconds <= self.ocr_timeout_seconds + self.job_heartbeat_seconds:
            raise ValueError("STALE_JOB_SECONDS must exceed OCR timeout plus heartbeat margin")
        if not self.ocr_render_dpi >= self.ocr_fallback_dpi >= self.ocr_min_dpi:
            raise ValueError("OCR DPI must satisfy render >= fallback >= minimum")
        return self


def postgres_url(secret: SecretStr) -> URL:
    try:
        url = make_url(secret.get_secret_value())
    except (ArgumentError, ValueError):
        raise ValueError("Invalid PostgreSQL URL") from None
    if url.drivername not in {"postgresql", "postgresql+psycopg"} or not url.host:
        raise ValueError("Expected a PostgreSQL connection string")
    return url.set(drivername="postgresql+psycopg")
