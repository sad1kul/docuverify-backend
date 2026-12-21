from alembic import context
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app import models  # noqa: F401
from app.core.config import postgres_url
from app.db.base import Base


class MigrationSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env.migrate", hide_input_in_errors=True)
    database_url_direct: SecretStr


url = postgres_url(MigrationSettings().database_url_direct)
if url.username != "neondb_owner" or url.database != "docuverify" or "-pooler" in url.host:
    raise ValueError("Migrations require a direct docuverify connection as neondb_owner")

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
