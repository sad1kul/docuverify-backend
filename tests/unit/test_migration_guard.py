from types import SimpleNamespace

import pytest
from sqlalchemy.engine import make_url

from migrations.guard import command_name, validate_migration_request

URL = make_url("postgresql://neondb_owner@migration.example.invalid/docuverify")


def validate(target="production", command="upgrade", confirm_host=None, url=URL):
    return validate_migration_request(target, url, command, confirm_host)


def test_missing_migration_target_fails():
    with pytest.raises(ValueError, match="Set MIGRATION_TARGET=production explicitly"):
        validate(target=None)


def test_wrong_migration_target_fails():
    with pytest.raises(ValueError, match="Set MIGRATION_TARGET=production explicitly"):
        validate(target="testing")


def test_write_command_requires_confirm_host():
    with pytest.raises(ValueError, match="MIGRATION_CONFIRM_HOST is required"):
        validate(command="upgrade")


def test_missing_command_is_treated_as_write():
    with pytest.raises(ValueError, match="MIGRATION_CONFIRM_HOST is required"):
        validate(command=None)


def test_pooler_host_fails():
    url = make_url("postgresql://neondb_owner@neondb-pooler.invalid/docuverify")
    with pytest.raises(ValueError, match="does not match the required direct owner database"):
        validate_migration_request("production", url, "upgrade", url.host)


def test_wrong_username_fails():
    url = make_url("postgresql://other_owner@migration.example.invalid/docuverify")
    with pytest.raises(ValueError, match="does not match the required direct owner database"):
        validate_migration_request("production", url, "upgrade", url.host)


def test_wrong_confirm_host_fails_without_disclosing_host():
    with pytest.raises(ValueError, match="does not match") as error:
        validate(confirm_host="wrong.example.invalid")
    assert "wrong.example.invalid" not in str(error.value)
    assert URL.host not in str(error.value)


def test_read_only_command_does_not_require_confirm_host():
    assert validate(command="current") == URL


def test_write_with_correct_values_passes():
    assert validate(confirm_host=URL.host) == URL


def test_command_name_reads_alembic_command_options():
    assert command_name(SimpleNamespace(cmd=(SimpleNamespace(__name__="current"), [], []))) == (
        "current"
    )
    assert command_name(None) is None
