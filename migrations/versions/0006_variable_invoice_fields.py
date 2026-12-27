"""Store normalized variable invoice fields separately from fixed fields."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006_variable_invoice_fields"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "invoice_additional_field_labels",
        sa.Column("key", sa.String(length=64), primary_key=True),
        sa.Column("label", sa.String(length=100), nullable=False),
        sa.CheckConstraint(
            "key ~ '^[a-z][a-z0-9_]{0,63}$'", name="ck_invoice_additional_field_labels_key"
        ),
    )
    op.add_column(
        "invoice_extractions",
        sa.Column(
            "additional_fields",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("invoice_extractions", "additional_fields")
    op.drop_table("invoice_additional_field_labels")
