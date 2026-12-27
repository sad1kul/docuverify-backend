"""Safely resolve and optionally start the local API or worker."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
DEV_DATABASE_PORT = 55432
DEV_DATABASE_NAME = "docuverify"
DEV_REDIS_PORT = 56379
DEV_QUEUE = "docuverify-dev"


def prepare_environment() -> None:
    for key in list(os.environ):
        if key.startswith("PG"):
            os.environ.pop(key, None)
    for key in (
        "DATABASE_URL",
        "DATABASE_URL_DIRECT",
        "TEST_DATABASE_URL",
        "REDIS_URL",
        "DEV_DATABASE_URL_OWNER",
        "MIGRATION_TARGET",
        "RQ_QUEUE",
    ):
        os.environ.pop(key, None)
    os.environ["DOCUVERIFY_ENV_FILE"] = str(ROOT / ".env.dev")


def resolved_targets():
    prepare_environment()
    if not (ROOT / ".env.dev").is_file():
        raise RuntimeError(".env.dev is missing; copy .env.dev.example first")
    sys.path.insert(0, str(ROOT))
    from app.core.config import Settings

    settings = Settings()
    database = urlsplit(settings.database_url.get_secret_value())
    redis = urlsplit(settings.redis_url.get_secret_value())
    database_host = database.hostname or ""
    database_port = database.port or 5432
    redis_host = redis.hostname or ""
    redis_port = redis.port or 6379
    database_role = database.username or ""
    database_name = (database.path or "").lstrip("/")
    summary = {
        "database_host": database_host,
        "database_port": database_port,
        "database_role": database_role,
        "database_name": database_name,
        "redis_host": redis_host,
        "redis_port": redis_port,
        "rq_queue": settings.rq_queue,
        "storage_root": str(settings.storage_root),
    }
    from pydantic import SecretStr

    values = [
        value.get_secret_value() if isinstance(value, SecretStr) else str(value)
        for value in settings.__dict__.values()
    ]
    invalid = (
        database_host not in {"localhost", "127.0.0.1"}
        or database_port != DEV_DATABASE_PORT
        or database_role != "docuverify_app"
        or database_name != DEV_DATABASE_NAME
        or redis_host not in {"localhost", "127.0.0.1"}
        or redis_port != DEV_REDIS_PORT
        or settings.rq_queue != DEV_QUEUE
        or any("neon.tech" in value.lower() for value in values)
    )
    if invalid:
        raise RuntimeError(
            "Refusing to start: resolved settings do not target the approved local dev services"
        )
    return settings, summary


def print_targets(summary) -> None:
    print(
        f"Database: host={summary['database_host']} port={summary['database_port']} "
        f"role={summary['database_role']} name={summary['database_name']}"
    )
    print(f"Redis: host={summary['redis_host']} port={summary['redis_port']}")
    print(f"RQ queue: {summary['rq_queue']}")
    print(f"Storage root: {summary['storage_root']}")


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in {"api", "worker"} or args[1:] not in ([], ["--check"]):
        print("Usage: run_dev.py {api|worker} [--check]", file=sys.stderr)
        return 2
    try:
        _, summary = resolved_targets()
    except Exception as error:
        print(f"Refusing to start: {error}", file=sys.stderr)
        return 1
    print_targets(summary)
    if args[1:] == ["--check"]:
        return 0
    command = (
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000"]
        if args[0] == "api"
        else [sys.executable, "-m", "app.workers.run"]
    )
    os.execvpe(command[0], command, os.environ)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
