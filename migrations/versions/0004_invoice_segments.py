"""Add automatically and manually managed invoice page segments."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "invoice_segments",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), primary_key=True),
        sa.Column(
            "document_id",
            sa.Uuid(),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("segment_index", sa.Integer(), nullable=False),
        sa.Column("page_start", sa.Integer(), nullable=False),
        sa.Column("page_end", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Text(), nullable=False),
        sa.Column("reasons", sa.ARRAY(sa.Text()), nullable=False),
        sa.Column("invoice_number_hint", sa.Text()),
        sa.Column("source", sa.Text(), server_default="automatic", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint(
            "document_id", "segment_index", name="uq_invoice_segments_document_index"
        ),
        sa.CheckConstraint("page_start >= 1", name="ck_invoice_segments_page_start"),
        sa.CheckConstraint("page_end >= page_start", name="ck_invoice_segments_page_range"),
        sa.CheckConstraint(
            "status IN ('confirmed','needs_review')", name="ck_invoice_segments_status"
        ),
        sa.CheckConstraint(
            "confidence IN ('high','medium','low')", name="ck_invoice_segments_confidence"
        ),
        sa.CheckConstraint("source IN ('automatic','manual')", name="ck_invoice_segments_source"),
        sa.CheckConstraint("cardinality(reasons) >= 1", name="ck_invoice_segments_reasons"),
    )


def downgrade():
    op.drop_table("invoice_segments")
