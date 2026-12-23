from importlib import import_module

from alembic.migration import MigrationContext
from alembic.operations import Operations

revision = import_module("migrations.versions.0002_document_ingestion")
extraction_revision = import_module("migrations.versions.0003_document_extraction")
segmentation_revision = import_module("migrations.versions.0004_invoice_segments")


def migrate(connection, direction="upgrade"):
    with Operations.context(MigrationContext.configure(connection)):
        if direction == "upgrade":
            revision.upgrade()
            extraction_revision.upgrade()
            segmentation_revision.upgrade()
        else:
            segmentation_revision.downgrade()
            extraction_revision.downgrade()
            revision.downgrade()
