"""Add document extraction state and page retry counters."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

OLD = (
    "'uploaded','queued','inspecting','inspected','extracting',"
    "'validating','review_required','completed','failed'"
)
NEW = (
    "'uploaded','queued','inspecting','inspected','extracting',"
    "'extracted','partially_extracted','validating','review_required','completed','failed'"
)


def upgrade():
    op.drop_constraint("ck_documents_status", "documents", type_="check")
    op.create_check_constraint("ck_documents_status", "documents", f"status IN ({NEW})")
    op.add_column(
        "document_pages", sa.Column("attempts", sa.Integer(), server_default="0", nullable=False)
    )
    op.add_column(
        "document_pages",
        sa.Column("max_attempts", sa.Integer(), server_default="3", nullable=False),
    )
    op.create_check_constraint(
        "ck_document_pages_attempts",
        "document_pages",
        "attempts >= 0 AND max_attempts >= 1 AND attempts <= max_attempts",
    )


def downgrade():
    bind = op.get_bind()
    active = bind.scalar(
        sa.text(
            "SELECT count(*) FROM processing_jobs WHERE job_type='extraction' "
            "AND status IN ('queued','running')"
        )
    )
    if active:
        raise RuntimeError("Cannot downgrade while extraction jobs are active")
    op.execute(
        "UPDATE documents SET status='inspected' "
        "WHERE status IN ('extracted','partially_extracted')"
    )
    op.drop_constraint("ck_document_pages_attempts", "document_pages", type_="check")
    op.drop_column("document_pages", "max_attempts")
    op.drop_column("document_pages", "attempts")
    op.drop_constraint("ck_documents_status", "documents", type_="check")
    op.create_check_constraint("ck_documents_status", "documents", f"status IN ({OLD})")
