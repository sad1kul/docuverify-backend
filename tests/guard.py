"""Validate that integration tests can use only the configured test database."""

from __future__ import annotations

import os
import re

from dotenv import dotenv_values
from pydantic import SecretStr
from sqlalchemy.engine import URL

from app.core.config import postgres_url

KNOWN_PRODUCTION_ENDPOINT_IDS = frozenset({"ep-red-mountain-bik7j50p"})
TEST_SETTINGS = ("TEST_DATABASE_URL", "TEST_EXPECTED_HOST")


def endpoint(url: URL) -> str:
    return (url.host or "").lower().split(".")[0].removesuffix("-pooler")


def test_settings(environ=None, dotenv_path: str = ".env.test") -> dict[str, str]:
    """Read only the two test settings from the environment or dedicated test file."""
    environment = os.environ if environ is None else environ
    values = {name: environment.get(name) for name in TEST_SETTINGS}
    missing = [name for name, value in values.items() if not value or not value.strip()]
    if missing:
        file_values = dotenv_values(dotenv_path)
        for name in missing:
            values[name] = file_values.get(name)
    missing = [name for name, value in values.items() if not value or not value.strip()]
    if missing:
        raise ValueError("Missing test configuration: " + ", ".join(missing))
    return {name: value.strip() for name, value in values.items() if value is not None}


def assert_not_production_endpoint(target: URL) -> None:
    if endpoint(target) in {
        value.lower().removesuffix("-pooler") for value in KNOWN_PRODUCTION_ENDPOINT_IDS
    }:
        raise ValueError("Test endpoint matches a known production endpoint")


def validate(target: URL, expected_host: str) -> None:
    host = (target.host or "").lower()
    expected = expected_host.strip().lower()
    if host in {"127.0.0.1", "localhost"} and target.port == 55432:
        raise ValueError("Local development database is forbidden for integration tests")
    if "-pooler" in host:
        raise ValueError("Use the direct Neon testing endpoint, not a pooler host")
    if host != expected:
        raise ValueError("Test database host does not match TEST_EXPECTED_HOST")
    assert_not_production_endpoint(target)
    if not re.fullmatch(r"ep-[a-z0-9-]+(?:\.c-\d+\.)?[a-z0-9-]+\.aws\.neon\.tech", host):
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
    settings = test_settings()
    target = postgres_url(SecretStr(settings["TEST_DATABASE_URL"]))
    validate(target, settings["TEST_EXPECTED_HOST"])
    return target


if __name__ == "__main__":
    try:
        checked_url()
    except ValueError as error:
        raise SystemExit(str(error)) from None
