"""Run guard.py's production denylist before DDL; existing identity checks are unchanged."""

import os

from pydantic import SecretStr

from app.core.config import postgres_url
from tests.guard import assert_not_production_endpoint, checked_url, setting

os.environ.setdefault("DATABASE_URL_DIRECT", "postgresql://guard-only.invalid/docuverify")
target = postgres_url(SecretStr(setting("TEST_DATABASE_URL", ".env.test")))
assert_not_production_endpoint(target)
checked_url()
