from importlib import import_module

from alembic.migration import MigrationContext
from alembic.operations import Operations

revision = import_module("migrations.versions.0002_document_ingestion")
extraction_revision = import_module("migrations.versions.0003_document_extraction")


def migrate(connection, direction="upgrade"):
    with Operations.context(MigrationContext.configure(connection)):
        if direction == "upgrade":
            revision.upgrade()
            extraction_revision.upgrade()
        else:
            extraction_revision.downgrade()
            revision.downgrade()
