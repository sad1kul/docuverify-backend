"""Pure validation for explicit Alembic migration targets."""

from sqlalchemy.engine import URL

READ_ONLY_COMMANDS = frozenset({"current", "heads", "history", "branches", "show"})


def require_production_target(target: str | None) -> None:
    if target != "production":
        raise ValueError("Set MIGRATION_TARGET=production explicitly")


def command_name(command_options) -> str | None:
    command = getattr(command_options, "cmd", None)
    if isinstance(command, tuple) and command:
        command = command[0]
    name = getattr(command, "__name__", command)
    return name if isinstance(name, str) else None


def validate_migration_request(
    target: str | None,
    url: URL,
    command: str | None,
    confirm_host: str | None,
) -> URL:
    require_production_target(target)
    if url.username != "neondb_owner" or url.database != "docuverify" or "-pooler" in url.host:
        raise ValueError("Migration target does not match the required direct owner database")
    if command not in READ_ONLY_COMMANDS:
        if not confirm_host:
            raise ValueError("MIGRATION_CONFIRM_HOST is required for write commands")
        if confirm_host.lower() != url.host.lower():
            raise ValueError("MIGRATION_CONFIRM_HOST does not match the database host")
    return url
