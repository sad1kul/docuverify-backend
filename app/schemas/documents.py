from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

DocumentStatus = Literal[
    "uploaded",
    "queued",
    "inspecting",
    "inspected",
    "extracting",
    "extracted",
    "partially_extracted",
    "validating",
    "review_required",
    "completed",
    "failed",
]


class ErrorResponse(BaseModel):
    error: str


class DocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    original_filename: str
    file_type: str
    mime_type: str
    size_bytes: int
    status: DocumentStatus
    processing_outcome: (
        Literal["extracted", "no_invoice_detected", "failed", "partially_extracted"] | None
    )
    active_stage: Literal["inspecting", "segmenting", "extracting"] | None
    page_count: int | None
    error: str | None
    created_at: datetime
    updated_at: datetime


class JobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    document_id: UUID
    job_type: str
    status: str
    pages_total: int | None
    pages_done: int
    attempts: int
    max_attempts: int
    error: str | None
    started_at: datetime | None
    finished_at: datetime | None
    heartbeat_at: datetime | None


class StatusResponse(BaseModel):
    document_id: UUID
    status: DocumentStatus
    processing_outcome: (
        Literal["extracted", "no_invoice_detected", "failed", "partially_extracted"] | None
    )
    active_stage: Literal["inspecting", "segmenting", "extracting"] | None
    job: JobResponse | None
    total_pages: int = 0
    succeeded_pages: int = 0
    failed_pages: int = 0
    pending_pages: int = 0
    processing_pages: int = 0


class PageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    document_id: UUID
    page_number: int
    sheet_name: str | None
    text: str | None
    extraction_method: str | None
    ocr_confidence: float | None
    attempts: int
    status: str
    error: str | None


class DocumentList(BaseModel):
    items: list[DocumentResponse]
    total: int
    limit: int
    offset: int


class PageList(BaseModel):
    items: list[PageResponse]
    total: int
    limit: int
    offset: int


class UploadOutcome(BaseModel):
    filename: str
    outcome: Literal["accepted", "duplicate", "rejected"]
    http_status: Literal[202, 409, 413, 422, 503] = 202
    document_id: UUID | None = None
    processing_job_id: UUID | None = None
    status: DocumentStatus | None = None
    processing_outcome: (
        Literal["extracted", "no_invoice_detected", "failed", "partially_extracted"] | None
    ) = None
    active_stage: Literal["inspecting", "segmenting", "extracting"] | None = None
    error: str | None = None


class UploadResponse(BaseModel):
    results: list[UploadOutcome]
