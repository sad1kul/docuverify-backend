import os

from alembic import context
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app import models  # noqa: F401
from app.core.config import postgres_url
from app.db.base import Base
from migrations.guard import command_name, require_production_target, validate_migration_request


class MigrationSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env.migrate", hide_input_in_errors=True)
    database_url_direct: SecretStr


def migration_url():
    target = os.environ.get("MIGRATION_TARGET")
    require_production_target(target)
    command = command_name(getattr(context.config, "cmd_opts", None))
    url = postgres_url(MigrationSettings().database_url_direct)
    return validate_migration_request(
        target,
        url,
        command,
        os.environ.get("MIGRATION_CONFIRM_HOST"),
    )


url = migration_url()

if context.is_offline_mode():
    context.configure(url=url, target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = create_engine(url, poolclass=NullPool)
    with engine.connect() as connection:
        context.configure(
            connection=connection, target_metadata=Base.metadata, version_table_schema="public"
        )
        with context.begin_transaction():
            context.run_migrations()
