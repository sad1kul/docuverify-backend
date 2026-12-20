"""Enable vector and grant runtime access to future application tables."""

from alembic import op

revision = "0001"
down_revision = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("GRANT USAGE ON SCHEMA public TO docuverify_app")
    op.execute("""
        ALTER DEFAULT PRIVILEGES FOR ROLE neondb_owner IN SCHEMA public
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO docuverify_app
    """)
    op.execute("""
        ALTER DEFAULT PRIVILEGES FOR ROLE neondb_owner IN SCHEMA public
        GRANT USAGE, SELECT ON SEQUENCES TO docuverify_app
    """)
    op.execute("REVOKE ALL ON TABLE public.alembic_version FROM docuverify_app")


def downgrade() -> None:
    # The extension and grants may predate this migration.
    pass
