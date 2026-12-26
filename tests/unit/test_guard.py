from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy.engine import make_url

from app.core.config import postgres_url
from tests.guard import assert_not_production_endpoint, checked_url, validate

region = "c-5.ap-southeast-1.aws.neon.tech"
test_host = f"ep-tests.{region}"
test_url = f"postgresql://docuverify_test:fixture@{test_host}/docuverify?sslmode=require"
target = make_url(test_url)


@pytest.mark.parametrize("missing", ["TEST_DATABASE_URL", "TEST_EXPECTED_HOST"])
@pytest.mark.parametrize("empty", [False, True])
def test_missing_or_empty_required_test_setting_names_only(monkeypatch, tmp_path, missing, empty):
    monkeypatch.chdir(tmp_path)
    for name in ("TEST_DATABASE_URL", "TEST_EXPECTED_HOST"):
        monkeypatch.delenv(name, raising=False)
    present = "TEST_EXPECTED_HOST" if missing == "TEST_DATABASE_URL" else "TEST_DATABASE_URL"
    monkeypatch.setenv(present, test_host if present == "TEST_EXPECTED_HOST" else test_url)
    if empty:
        monkeypatch.setenv(missing, "")

    with pytest.raises(ValueError, match=f"Missing test configuration: {missing}"):
        checked_url()


def test_pooler_host_is_rejected():
    pooler = target.set(host=f"ep-tests-pooler.{region}")
    with pytest.raises(ValueError, match="pooler"):
        validate(pooler, pooler.host)


def test_host_mismatch_is_rejected():
    with pytest.raises(ValueError, match="TEST_EXPECTED_HOST"):
        validate(target, f"ep-other.{region}")


def test_local_development_database_is_rejected():
    local = make_url(
        "postgresql://docuverify_test:fixture@127.0.0.1:55432/docuverify?sslmode=require"
    )
    with pytest.raises(ValueError, match="Local development database"):
        validate(local, "127.0.0.1")


def test_env_file_is_ignored_when_test_file_is_present(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (Path(".env")).write_text(
        "TEST_DATABASE_URL=postgresql://wrong:wrong@ep-other.invalid/docuverify\n"
        "TEST_EXPECTED_HOST=ep-other.invalid\n"
    )
    (Path(".env.test")).write_text(
        f"TEST_DATABASE_URL={test_url}\nTEST_EXPECTED_HOST={test_host}\n"
    )
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.delenv("TEST_EXPECTED_HOST", raising=False)

    checked = checked_url()

    assert checked.host == test_host
    assert checked.username == "docuverify_test"
    assert checked.database == "docuverify"


def test_valid_test_endpoint_uses_environment(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TEST_DATABASE_URL", test_url)
    monkeypatch.setenv("TEST_EXPECTED_HOST", test_host)

    checked = checked_url()

    assert checked.drivername == "postgresql+psycopg"
    assert checked.host == test_host
    assert checked.username == "docuverify_test"
    assert checked.database == "docuverify"
    assert checked.query == {"sslmode": "require"}


@pytest.mark.parametrize(
    "changes",
    [
        {"username": "neondb_owner"},
        {"database": "neondb"},
        {"password": ""},
        {"port": 6543},
        {"query": {"sslmode": "disable"}},
        {"query": {"sslmode": "require", "options": "-c search_path=public"}},
    ],
)
def test_existing_identity_and_connection_checks_remain(changes):
    with pytest.raises(ValueError):
        validate(target.set(**changes), test_host)


def test_known_production_endpoint_is_rejected_without_connection():
    production = target.set(host=f"ep-red-mountain-bik7j50p.{region}")
    with pytest.raises(ValueError, match="known production endpoint"):
        assert_not_production_endpoint(production)


def test_postgres_url_preserves_test_tls_options():
    checked = postgres_url(SecretStr(target.render_as_string(hide_password=False)))
    assert checked.query == target.query
