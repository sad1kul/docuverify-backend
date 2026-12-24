import os
import re

from dotenv import dotenv_values
from pydantic import SecretStr
from sqlalchemy.engine import URL

from app.core.config import postgres_url

KNOWN_PRODUCTION_ENDPOINT_IDS = frozenset({"ep-red-mountain-bik7j50p"})


def setting(name: str, path: str) -> str:
    value = os.environ[name] if name in os.environ else dotenv_values(path).get(name)
    if not value:
        raise ValueError(f"Missing {name} in {path}")
    return value


def endpoint(url: URL) -> str:
    return url.host.lower().split(".")[0].removesuffix("-pooler")


def assert_not_production_endpoint(target: URL) -> None:
    if endpoint(target) in {
        value.lower().removesuffix("-pooler") for value in KNOWN_PRODUCTION_ENDPOINT_IDS
    }:
        raise ValueError("Test endpoint matches a known production endpoint")


def validate(target: URL, expected: str, runtime: URL, migration: URL) -> None:
    if endpoint(target) in {endpoint(runtime), endpoint(migration)}:
        raise ValueError("Test endpoint matches a production connection")
    if not re.fullmatch(r"ep-[a-z0-9-]+", expected) or expected.endswith("-pooler"):
        raise ValueError("Invalid test endpoint ID")
    if not re.fullmatch(rf"{expected}\.(?:c-\d+\.)?[a-z0-9-]+\.aws\.neon\.tech", target.host):
        raise ValueError("Use the direct Neon testing endpoint")
    if target.username != "docuverify_test" or target.database != "docuverify":
        raise ValueError("Unexpected test identity")
    if not target.password or target.port not in (5432, None):
        raise ValueError("Missing test password or invalid port")
    if set(target.query) - {"sslmode", "channel_binding"}:
        raise ValueError("Unexpected connection options")
    if target.query.get("sslmode") not in ("require", "verify-full"):
        raise ValueError("Test connections require TLS")


def checked_url() -> URL:
    target = postgres_url(SecretStr(setting("TEST_DATABASE_URL", ".env.test")))
    assert_not_production_endpoint(target)
    validate(
        target,
        setting("TEST_NEON_ENDPOINT_ID", ".env.test"),
        postgres_url(SecretStr(setting("DATABASE_URL", ".env"))),
        postgres_url(SecretStr(setting("DATABASE_URL_DIRECT", ".env.migrate"))),
    )
    return target


if __name__ == "__main__":
    try:
        checked_url()
    except ValueError as error:
        raise SystemExit(str(error)) from None
