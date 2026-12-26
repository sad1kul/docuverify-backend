from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Timestamps:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Document(Timestamps, Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("sha256", name="uq_documents_sha256"),
        CheckConstraint("size_bytes > 0", name="ck_documents_size_bytes"),
        CheckConstraint("page_count > 0", name="ck_documents_page_count"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_documents_sha256"),
        CheckConstraint(
            "storage_path ~ '^[0-9a-f]{2}/[0-9a-f]{32}\\.(pdf|jpg|png|tiff|xlsx|xls|csv)$'",
            name="ck_documents_storage_path",
        ),
        CheckConstraint(
            "file_type IN ('pdf','jpg','png','tiff','xlsx','xls','csv')",
            name="ck_documents_file_type",
        ),
        CheckConstraint(
            "status IN ('uploaded','queued','inspecting','inspected','extracting',"
            "'extracted','partially_extracted','validating','review_required','completed','failed')",
            name="ck_documents_status",
        ),
        CheckConstraint(
            "processing_outcome IS NULL OR processing_outcome IN "
            "('extracted','no_invoice_detected','failed','partially_extracted')",
            name="ck_documents_processing_outcome",
        ),
        CheckConstraint(
            "active_stage IS NULL OR active_stage IN ('inspecting','segmenting','extracting')",
            name="ck_documents_active_stage",
        ),
        Index("ix_documents_created_at_id", "created_at", "id"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    original_filename: Mapped[str] = mapped_column(Text)
    file_type: Mapped[str] = mapped_column(Text)
    mime_type: Mapped[str] = mapped_column(Text)
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(Text)
    storage_path: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="uploaded")
    processing_outcome: Mapped[str | None] = mapped_column(Text)
    active_stage: Mapped[str | None] = mapped_column(Text)
    page_count: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)


class DocumentPage(Timestamps, Base):
    __tablename__ = "document_pages"
    __table_args__ = (
        UniqueConstraint("document_id", "page_number", name="uq_document_pages_number"),
        CheckConstraint("page_number >= 1", name="ck_document_pages_number"),
        CheckConstraint(
            "attempts >= 0 AND max_attempts >= 1 AND attempts <= max_attempts",
            name="ck_document_pages_attempts",
        ),
        CheckConstraint(
            "extraction_method IN ('digital','ocr','spreadsheet')",
            name="ck_document_pages_extraction_method",
        ),
        CheckConstraint("ocr_confidence BETWEEN 0 AND 1", name="ck_document_pages_confidence"),
        CheckConstraint(
            "status IN ('pending','extracting','extracted','failed')",
            name="ck_document_pages_status",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", name="fk_document_pages_document", ondelete="CASCADE")
    )
    page_number: Mapped[int] = mapped_column(Integer)
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, server_default="3")
    sheet_name: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str | None] = mapped_column(Text)
    extraction_method: Mapped[str | None] = mapped_column(Text)
    ocr_confidence: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    error: Mapped[str | None] = mapped_column(Text)


class ProcessingJob(Timestamps, Base):
    __tablename__ = "processing_jobs"
    __table_args__ = (
        CheckConstraint(
            "job_type IN ('inspection','extraction','validation','indexing','field_extraction')",
            name="ck_processing_jobs_type",
        ),
        CheckConstraint(
            "status IN ('queued','running','completed','failed')", name="ck_processing_jobs_status"
        ),
        CheckConstraint("pages_total >= 0", name="ck_processing_jobs_total"),
        CheckConstraint(
            "pages_done >= 0 AND (pages_total IS NULL OR pages_done <= pages_total)",
            name="ck_processing_jobs_progress",
        ),
        CheckConstraint(
            "max_attempts > 0 AND attempts BETWEEN 0 AND max_attempts",
            name="ck_processing_jobs_attempts",
        ),
        UniqueConstraint("rq_job_id", name="uq_processing_jobs_rq_job_id"),
        Index("ix_processing_jobs_document", "document_id"),
        Index("ix_processing_jobs_recovery", "status", "heartbeat_at"),
        Index(
            "uq_processing_jobs_active",
            "document_id",
            "job_type",
            unique=True,
            postgresql_where=text("status IN ('queued','running')"),
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", name="fk_processing_jobs_document", ondelete="CASCADE")
    )
    job_type: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="queued")
    pages_total: Mapped[int | None] = mapped_column(Integer)
    pages_done: Mapped[int] = mapped_column(Integer, server_default="0")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, server_default="3")
    error: Mapped[str | None] = mapped_column(Text)
    rq_job_id: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InvoiceSegment(Timestamps, Base):
    __tablename__ = "invoice_segments"
    __table_args__ = (
        UniqueConstraint("document_id", "segment_index", name="uq_invoice_segments_document_index"),
        CheckConstraint("page_start >= 1", name="ck_invoice_segments_page_start"),
        CheckConstraint("page_end >= page_start", name="ck_invoice_segments_page_range"),
        CheckConstraint(
            "status IN ('confirmed','needs_review')", name="ck_invoice_segments_status"
        ),
        CheckConstraint(
            "confidence IN ('high','medium','low')", name="ck_invoice_segments_confidence"
        ),
        CheckConstraint("source IN ('automatic','manual')", name="ck_invoice_segments_source"),
        CheckConstraint("cardinality(reasons) >= 1", name="ck_invoice_segments_reasons"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    segment_index: Mapped[int] = mapped_column(Integer)
    page_start: Mapped[int] = mapped_column(Integer)
    page_end: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text)
    confidence: Mapped[str] = mapped_column(Text)
    reasons: Mapped[list[str]] = mapped_column(ARRAY(Text))
    invoice_number_hint: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, server_default="automatic")


class InvoiceExtraction(Timestamps, Base):
    __tablename__ = "invoice_extractions"
    __table_args__ = (
        UniqueConstraint(
            "segment_id", "record_index", name="uq_invoice_extractions_segment_record"
        ),
        CheckConstraint("record_index >= 0", name="ck_invoice_extractions_record_index"),
        CheckConstraint(
            "status IN ('pending','completed','failed','skipped')",
            name="ck_invoice_extractions_status",
        ),
        CheckConstraint("source IN ('llm','manual')", name="ck_invoice_extractions_source"),
        CheckConstraint(
            "review_status IN ('valid','needs_review')", name="ck_invoice_extractions_review_status"
        ),
        CheckConstraint(
            "status <> 'completed' OR source <> 'llm' OR "
            "(model IS NOT NULL AND prompt_version IS NOT NULL)",
            name="ck_invoice_extractions_completed_model",
        ),
        CheckConstraint(
            "(status IN ('failed','skipped')) = (error_code IS NOT NULL)",
            name="ck_invoice_extractions_error_presence",
        ),
        CheckConstraint(
            "error_code IS NULL OR error_code IN ('llm_invalid_response','llm_rate_limited',"
            "'llm_unavailable','llm_timeout','segment_too_large','too_many_records')",
            name="ck_invoice_extractions_error_code",
        ),
        Index(
            "ix_invoice_extractions_supplier_invoice", "supplier_name_norm", "invoice_number_norm"
        ),
        Index("ix_invoice_extractions_invoice_date", "invoice_date"),
        Index("ix_invoice_extractions_currency", "currency"),
        Index("ix_invoice_extractions_total_amount", "total_amount"),
        Index("ix_invoice_extractions_review_status", "review_status"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    segment_id: Mapped[UUID] = mapped_column(ForeignKey("invoice_segments.id", ondelete="CASCADE"))
    record_index: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    error_code: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, server_default="llm")
    fields: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    additional_fields: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    original_fields: Mapped[dict | None] = mapped_column(JSONB)
    model: Mapped[str | None] = mapped_column(Text)
    prompt_version: Mapped[str | None] = mapped_column(Text)
    review_status: Mapped[str] = mapped_column(Text, server_default="needs_review")
    invoice_number_norm: Mapped[str | None] = mapped_column(Text)
    supplier_name_norm: Mapped[str | None] = mapped_column(Text)
    invoice_date: Mapped[object | None] = mapped_column(Date)
    currency: Mapped[str | None] = mapped_column(Text)
    total_amount: Mapped[object | None] = mapped_column(Numeric(18, 4))


class AdditionalFieldLabel(Base):
    __tablename__ = "invoice_additional_field_labels"
    __table_args__ = (
        CheckConstraint(
            "key ~ '^[a-z][a-z0-9_]{0,63}$'", name="ck_invoice_additional_field_labels_key"
        ),
    )
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    label: Mapped[str] = mapped_column(String(100))


class ValidationIssue(Base):
    __tablename__ = "validation_issues"
    __table_args__ = (
        CheckConstraint(
            "code IN ('missing_required_field','invalid_currency','totals_mismatch',"
            "'line_items_sum_mismatch','duplicate_invoice','duplicate_invoice_value_mismatch',"
            "'missing_customer_name','line_amount_mismatch','negative_amount','ambiguous_date',"
            "'value_not_found_in_text','segment_partially_sent','low_ocr_confidence',"
            "'segment_needs_review')",
            name="ck_validation_issues_code",
        ),
        CheckConstraint("severity IN ('error','warning')", name="ck_validation_issues_severity"),
        Index("ix_validation_issues_extraction", "extraction_id"),
        Index(
            "ix_validation_issues_orphan_duplicates",
            "extraction_id",
            postgresql_where=text(
                "related_extraction_id IS NULL AND code IN "
                "('duplicate_invoice','duplicate_invoice_value_mismatch')"
            ),
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    extraction_id: Mapped[UUID] = mapped_column(
        ForeignKey("invoice_extractions.id", ondelete="CASCADE")
    )
    code: Mapped[str] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(Text)
    field: Mapped[str | None] = mapped_column(Text)
    related_extraction_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("invoice_extractions.id", ondelete="SET NULL")
    )
    detail: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
