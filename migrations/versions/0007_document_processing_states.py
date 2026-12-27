"""Separate terminal processing outcome from document lifecycle status."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006_variable_invoice_fields"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("processing_outcome", sa.Text(), nullable=True))
    op.add_column("documents", sa.Column("active_stage", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_documents_processing_outcome",
        "documents",
        "processing_outcome IS NULL OR processing_outcome IN "
        "('extracted','no_invoice_detected','failed','partially_extracted')",
    )
    op.create_check_constraint(
        "ck_documents_active_stage",
        "documents",
        "active_stage IS NULL OR active_stage IN ('inspecting','segmenting','extracting')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_documents_active_stage", "documents", type_="check")
    op.drop_constraint("ck_documents_processing_outcome", "documents", type_="check")
    op.drop_column("documents", "active_stage")
    op.drop_column("documents", "processing_outcome")
