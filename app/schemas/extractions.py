from datetime import date, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class SegmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    document_id: UUID
    segment_index: int
    page_start: int
    page_end: int
    status: str
    confidence: str
    reasons: list[str]
    invoice_number_hint: str | None
    source: str


class IssueResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    code: str
    severity: str
    field: str | None
    related_extraction_id: UUID | None
    detail: dict[str, Any]
    created_at: datetime


class SuggestionResponse(BaseModel):
    rule_id: str
    field_key: str
    current_value: Any
    proposed_value: Any
    reason: str
    kind: str


class AiSuggestionItem(BaseModel):
    field_key: str
    current_value: Any
    proposed_value: Any
    reason: str
    confidence: str
    evidence: str
    applicable: bool


class AiSuggestionsResponse(BaseModel):
    items: list[AiSuggestionItem]
    dropped_count: int
    model: str


class ExtractionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    segment_id: UUID
    record_index: int
    status: str
    error_code: str | None
    source: str
    fields: dict[str, Any]
    additional_fields: dict[str, Any]
    original_fields: dict[str, Any] | None
    review_status: str
    invoice_number_norm: str | None
    supplier_name_norm: str | None
    invoice_date: date | None
    currency: str | None
    total_amount: str | None
    created_at: datetime
    updated_at: datetime


class ExtractionList(BaseModel):
    items: list[ExtractionResponse]
    total: int
    limit: int
    offset: int


class DocumentExtractionList(ExtractionList):
    summary: dict[str, int]


class ExtractionDetail(ExtractionResponse):
    issues: list[IssueResponse]
    suggestions: list[SuggestionResponse] = []


class PatchResponse(ExtractionDetail):
    pass


class RetryJobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    document_id: UUID
    job_type: str
    status: str
    attempts: int
    max_attempts: int
