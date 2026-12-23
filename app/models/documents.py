from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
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
            "job_type IN ('inspection','extraction','validation','indexing')",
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
