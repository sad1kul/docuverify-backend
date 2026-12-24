import pytest
from pydantic import SecretStr
from sqlalchemy.engine import make_url

from app.core.config import postgres_url
from tests.guard import assert_not_production_endpoint, checked_url, validate

region = "c-5.ap-southeast-1.aws.neon.tech"
direct = make_url(f"postgresql://neondb_owner@ep-main.{region}/docuverify")
pooled = direct.set(host=f"ep-main-pooler.{region}", username="docuverify_app")
target = direct.set(
    host=f"ep-tests.{region}",
    username="docuverify_test",
    password="fixture",
    query={"sslmode": "require", "channel_binding": "require"},
)


def test_libpq_options_survive():
    url = postgres_url(SecretStr(target.render_as_string(hide_password=False)))
    assert url.drivername == "postgresql+psycopg"
    assert url.query == target.query
    validate(url, "ep-tests", pooled, direct)


@pytest.mark.parametrize(
    "changes",
    [
        {"host": f"ep-tests-pooler.{region}"},
        {"host": f"ep-other.{region}"},
        {"host": f"ep-tests.{region}.example.org"},
        {"username": "neondb_owner"},
        {"database": "neondb"},
        {"query": {"sslmode": "disable"}},
        {"query": {"sslmode": "require", "host": "other"}},
        {"query": {"sslmode": "require", "options": "-c search_path=public"}},
    ],
)
def test_unsafe_targets(changes):
    with pytest.raises(ValueError):
        validate(target.set(**changes), "ep-tests", pooled, direct)


@pytest.mark.parametrize(
    "runtime,migration",
    [
        (pooled, direct.set(host="another")),
        (pooled.set(host="another"), direct),
    ],
)
def test_production_endpoint_rejected(runtime, migration):
    with pytest.raises(ValueError, match="production"):
        validate(target.set(host=direct.host), "ep-main", runtime, migration)


def test_missing_connection(monkeypatch):
    monkeypatch.setenv("TEST_DATABASE_URL", "")
    with pytest.raises(ValueError, match="TEST_DATABASE_URL"):
        checked_url()


@pytest.mark.parametrize(
    "host",
    [
        "ep-red-mountain-bik7j50p.c-5.ap-southeast-1.aws.neon.tech",
        "ep-red-mountain-bik7j50p-pooler.c-5.ap-southeast-1.aws.neon.tech",
        "EP-RED-MOUNTAIN-BIK7J50P.c-5.ap-southeast-1.aws.neon.tech",
    ],
)
def test_known_production_endpoint_is_rejected_without_connection(host):
    synthetic = target.set(host=host)
    with pytest.raises(ValueError, match="known production endpoint"):
        assert_not_production_endpoint(synthetic)


def test_different_endpoint_passes_denylist_only():
    assert_not_production_endpoint(target.set(host=f"ep-unrelated.{region}"))


@pytest.mark.parametrize("changes", [{"username": "wrong_role"}, {"database": "wrong_db"}])
def test_dummy_migration_url_does_not_bypass_identity_checks(changes):
    dummy = make_url("postgresql://guard-only.invalid/docuverify")
    with pytest.raises(ValueError, match="Unexpected test identity"):
        validate(target.set(**changes), "ep-tests", pooled, dummy)
