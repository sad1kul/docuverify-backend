from importlib import import_module

from alembic.migration import MigrationContext
from alembic.operations import Operations

revision = import_module("migrations.versions.0002_document_ingestion")
extraction_revision = import_module("migrations.versions.0003_document_extraction")
segmentation_revision = import_module("migrations.versions.0004_invoice_segments")
structured_revision = import_module("migrations.versions.0005_structured_extraction")
variable_fields_revision = import_module("migrations.versions.0006_variable_invoice_fields")
processing_states_revision = import_module("migrations.versions.0007_document_processing_states")


def migrate(connection, direction="upgrade"):
    with Operations.context(MigrationContext.configure(connection)):
        if direction == "upgrade":
            revision.upgrade()
            extraction_revision.upgrade()
            segmentation_revision.upgrade()
            structured_revision.upgrade()
            variable_fields_revision.upgrade()
            processing_states_revision.upgrade()
        else:
            processing_states_revision.downgrade()
            variable_fields_revision.downgrade()
            structured_revision.downgrade()
            segmentation_revision.downgrade()
            extraction_revision.downgrade()
            revision.downgrade()
