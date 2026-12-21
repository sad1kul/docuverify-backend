from importlib import import_module

from alembic.migration import MigrationContext
from alembic.operations import Operations

revision = import_module("migrations.versions.0002_document_ingestion")


def migrate(connection, direction="upgrade"):
    with Operations.context(MigrationContext.configure(connection)):
        getattr(revision, direction)()
