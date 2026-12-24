"""Structured invoice extraction and validation issues.

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_processing_jobs_type", "processing_jobs", type_="check")
    op.create_check_constraint(
        "ck_processing_jobs_type",
        "processing_jobs",
        "job_type IN ('inspection','extraction','validation','indexing','field_extraction')",
    )
    op.create_table(
        "invoice_extractions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("segment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("record_index", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), server_default="llm", nullable=False),
        sa.Column(
            "fields", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column("original_fields", postgresql.JSONB(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("prompt_version", sa.Text(), nullable=True),
        sa.Column("review_status", sa.Text(), server_default="needs_review", nullable=False),
        sa.Column("invoice_number_norm", sa.Text(), nullable=True),
        sa.Column("supplier_name_norm", sa.Text(), nullable=True),
        sa.Column("invoice_date", sa.Date(), nullable=True),
        sa.Column("currency", sa.Text(), nullable=True),
        sa.Column("total_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["segment_id"], ["invoice_segments.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "segment_id", "record_index", name="uq_invoice_extractions_segment_record"
        ),
        sa.CheckConstraint("record_index >= 0", name="ck_invoice_extractions_record_index"),
        sa.CheckConstraint(
            "status IN ('pending','completed','failed','skipped')",
            name="ck_invoice_extractions_status",
        ),
        sa.CheckConstraint("source IN ('llm','manual')", name="ck_invoice_extractions_source"),
        sa.CheckConstraint(
            "review_status IN ('valid','needs_review')", name="ck_invoice_extractions_review_status"
        ),
        sa.CheckConstraint(
            "status <> 'completed' OR source <> 'llm' OR "
            "(model IS NOT NULL AND prompt_version IS NOT NULL)",
            name="ck_invoice_extractions_completed_model",
        ),
        sa.CheckConstraint(
            "(status IN ('failed','skipped')) = (error_code IS NOT NULL)",
            name="ck_invoice_extractions_error_presence",
        ),
        sa.CheckConstraint(
            "error_code IS NULL OR error_code IN ('llm_invalid_response','llm_rate_limited',"
            "'llm_unavailable','llm_timeout','segment_too_large','too_many_records')",
            name="ck_invoice_extractions_error_code",
        ),
    )
    for name, columns in (
        ("ix_invoice_extractions_supplier_invoice", ["supplier_name_norm", "invoice_number_norm"]),
        ("ix_invoice_extractions_invoice_date", ["invoice_date"]),
        ("ix_invoice_extractions_currency", ["currency"]),
        ("ix_invoice_extractions_total_amount", ["total_amount"]),
        ("ix_invoice_extractions_review_status", ["review_status"]),
    ):
        op.create_index(name, "invoice_extractions", columns)
    op.create_table(
        "validation_issues",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("extraction_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("severity", sa.Text(), nullable=False),
        sa.Column("field", sa.Text(), nullable=True),
        sa.Column("related_extraction_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("detail", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["extraction_id"], ["invoice_extractions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["related_extraction_id"], ["invoice_extractions.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "code IN ('missing_required_field','invalid_currency','totals_mismatch',"
            "'line_items_sum_mismatch','duplicate_invoice','duplicate_invoice_value_mismatch',"
            "'missing_customer_name','line_amount_mismatch','negative_amount','ambiguous_date',"
            "'value_not_found_in_text','segment_partially_sent','low_ocr_confidence',"
            "'segment_needs_review')",
            name="ck_validation_issues_code",
        ),
        sa.CheckConstraint("severity IN ('error','warning')", name="ck_validation_issues_severity"),
    )
    op.create_index("ix_validation_issues_extraction", "validation_issues", ["extraction_id"])
    op.create_index(
        "ix_validation_issues_orphan_duplicates",
        "validation_issues",
        ["extraction_id"],
        postgresql_where=sa.text(
            "related_extraction_id IS NULL AND code IN "
            "('duplicate_invoice','duplicate_invoice_value_mismatch')"
        ),
    )


def downgrade() -> None:
    connection = op.get_bind()
    active = connection.execute(
        sa.text(
            "SELECT 1 FROM processing_jobs WHERE job_type='field_extraction' "
            "AND status IN ('queued','running') LIMIT 1"
        )
    ).first()
    if active:
        raise RuntimeError("Cannot downgrade while a field_extraction job is queued or running")
    connection.execute(sa.text("DELETE FROM processing_jobs WHERE job_type='field_extraction'"))
    op.drop_table("validation_issues")
    op.drop_table("invoice_extractions")
    op.drop_constraint("ck_processing_jobs_type", "processing_jobs", type_="check")
    op.create_check_constraint(
        "ck_processing_jobs_type",
        "processing_jobs",
        "job_type IN ('inspection','extraction','validation','indexing')",
    )
