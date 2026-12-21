from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="forbid", hide_input_in_errors=True)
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
    stale_job_seconds: int = Field(default=300, gt=0)
    max_archive_entries: int = Field(default=10000, gt=0)
    max_archive_bytes: int = Field(default=536870912, gt=0)
    max_archive_entry_bytes: int = Field(default=67108864, gt=0)
    max_archive_ratio: int = Field(default=200, gt=0)
    max_spreadsheet_sheets: int = Field(default=2000, gt=0)
    rq_queue: str = Field(default="docuverify", pattern=r"^[a-zA-Z0-9_-]{1,100}$")

    @model_validator(mode="after")
    def heartbeat_window(self):
        if self.stale_job_seconds <= self.job_heartbeat_seconds * 2:
            raise ValueError("STALE_JOB_SECONDS must exceed twice JOB_HEARTBEAT_SECONDS")
        return self


def postgres_url(secret: SecretStr) -> URL:
    try:
        url = make_url(secret.get_secret_value())
    except (ArgumentError, ValueError):
        raise ValueError("Invalid PostgreSQL URL") from None
    if url.drivername not in {"postgresql", "postgresql+psycopg"} or not url.host:
        raise ValueError("Expected a PostgreSQL connection string")
    return url.set(drivername="postgresql+psycopg")
