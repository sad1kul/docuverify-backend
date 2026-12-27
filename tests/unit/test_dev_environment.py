from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import Settings
from scripts import dev_local_db, run_dev


def test_settings_without_override_keeps_dotenv_behavior(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOCUVERIFY_ENV_FILE", raising=False)
    (tmp_path / ".env").write_text(
        "DATABASE_URL=postgresql://from-dotenv/db\nRQ_QUEUE=from-dotenv\n"
    )
    settings = Settings()
    assert settings.rq_queue == "from-dotenv"


def test_settings_override_loads_only_selected_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("DATABASE_URL=postgresql://wrong/db\nRQ_QUEUE=wrong\n")
    (tmp_path / "chosen.env").write_text(
        "DATABASE_URL=postgresql://selected/db\nRQ_QUEUE=selected\n"
    )
    monkeypatch.setenv("DOCUVERIFY_ENV_FILE", "chosen.env")
    settings = Settings()
    assert settings.database_url.get_secret_value() == "postgresql://selected/db"
    assert settings.rq_queue == "selected"


def test_override_does_not_fall_back_to_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("DATABASE_URL=postgresql://wrong/db\nRQ_QUEUE=wrong\n")
    (tmp_path / "chosen.env").write_text("DATABASE_URL=postgresql://selected/db\n")
    monkeypatch.setenv("DOCUVERIFY_ENV_FILE", "chosen.env")
    assert Settings().rq_queue == "docuverify"


def test_missing_override_file_fails_clearly(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("DATABASE_URL=postgresql://wrong/db\n")
    monkeypatch.setenv("DOCUVERIFY_ENV_FILE", "absent.env")
    with pytest.raises(FileNotFoundError, match="DOCUVERIFY_ENV_FILE does not exist"):
        Settings()


def test_process_environment_wins_over_selected_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "chosen.env").write_text("DATABASE_URL=postgresql://selected/db\nRQ_QUEUE=file\n")
    monkeypatch.setenv("DOCUVERIFY_ENV_FILE", "chosen.env")
    monkeypatch.setenv("RQ_QUEUE", "process")
    assert Settings().rq_queue == "process"


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://neondb_owner:pw@prod.example.com:55432/docuverify",
        "postgresql://neondb_owner:pw@ep-test-pooler.us-east-2.aws.neon.tech:55432/docuverify",
        "postgresql://docuverify_app:pw@127.0.0.1:55432/docuverify",
        "postgresql://neondb_owner:pw@127.0.0.1:5432/docuverify",
    ],
)
def test_migration_url_rejects_remote_wrong_role_or_wrong_port(url):
    with pytest.raises(RuntimeError):
        dev_local_db.validate_url(url)


class FakeResult:
    def __init__(self, scalar=None, rows=()):
        self.value = scalar
        self.rows = rows

    def scalar(self):
        return self.value

    def scalars(self):
        return self

    def all(self):
        return list(self.rows)


class FakeConnection:
    def __init__(self, version_exists=False, versions=()):
        self.version_exists = version_exists
        self.versions = versions

    def scalar(self, statement):
        return self.version_exists

    def execute(self, statement):
        return FakeResult(rows=self.versions)


def test_local_db_refuses_nonempty_version_state(monkeypatch):
    monkeypatch.setattr(
        dev_local_db,
        "inspect",
        lambda connection: type(
            "I", (), {"get_table_names": lambda *_args, **_kwargs: ["alembic_version"]}
        )(),
    )
    with pytest.raises(RuntimeError, match="no resume path"):
        dev_local_db.check_fresh(FakeConnection(True, ["0002"]))


def test_local_db_refuses_multiple_version_rows(monkeypatch):
    with pytest.raises(RuntimeError, match="Multiple alembic_version rows"):
        dev_local_db.check_fresh(FakeConnection(True, ["0002", "0003"]))


def test_local_db_refuses_existing_application_tables(monkeypatch):
    monkeypatch.setattr(
        dev_local_db,
        "inspect",
        lambda connection: type(
            "I", (), {"get_table_names": lambda *_args, **_kwargs: ["documents"]}
        )(),
    )
    with pytest.raises(RuntimeError, match="Application tables already exist"):
        dev_local_db.check_fresh(FakeConnection())


def write_dev_env(monkeypatch, tmp_path: Path, database_url: str, redis_url: str, queue: str):
    env_file = tmp_path / ".env.dev"
    env_file.write_text(
        f"DATABASE_URL={database_url}\nREDIS_URL={redis_url}\nRQ_QUEUE={queue}\nSTORAGE_ROOT=var/dev-documents\n"
    )
    monkeypatch.setattr(run_dev, "ROOT", tmp_path)
    return env_file


@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql://docuverify_app:pw@production.example.com:55432/docuverify",
        "postgresql://docuverify_app:pw@ep-test-pooler.aws.neon.tech:55432/docuverify",
    ],
)
def test_launcher_rejects_remote_and_neon_database_urls(monkeypatch, tmp_path, database_url):
    write_dev_env(
        monkeypatch, tmp_path, database_url, "redis://127.0.0.1:56379/0", "docuverify-dev"
    )
    with pytest.raises(RuntimeError, match="Refusing to start"):
        run_dev.resolved_targets()


@pytest.mark.parametrize(
    "redis_url,queue",
    [("redis://127.0.0.1:6379/0", "docuverify-dev"), ("redis://127.0.0.1:56379/0", "docuverify")],
)
def test_launcher_rejects_legacy_redis_port_and_queue(monkeypatch, tmp_path, redis_url, queue):
    write_dev_env(
        monkeypatch,
        tmp_path,
        "postgresql://docuverify_app:pw@127.0.0.1:55432/docuverify",
        redis_url,
        queue,
    )
    with pytest.raises(RuntimeError, match="Refusing to start"):
        run_dev.resolved_targets()


def test_launcher_does_not_fall_back_to_dotenv(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text(
        "DATABASE_URL=postgresql://docuverify_app:pw@127.0.0.1:55432/docuverify\n"
        "REDIS_URL=redis://127.0.0.1:56379/0\nRQ_QUEUE=docuverify-dev\n"
    )
    (tmp_path / ".env.dev").write_text(
        "DATABASE_URL=postgresql://docuverify_app:pw@127.0.0.1:55432/docuverify\n"
    )
    monkeypatch.setattr(run_dev, "ROOT", tmp_path)
    with pytest.raises(RuntimeError, match="Refusing to start"):
        run_dev.resolved_targets()


def test_launcher_clears_inherited_sensitive_and_libpq_variables(monkeypatch, tmp_path):
    write_dev_env(
        monkeypatch,
        tmp_path,
        "postgresql://docuverify_app:pw@127.0.0.1:55432/docuverify",
        "redis://127.0.0.1:56379/0",
        "docuverify-dev",
    )
    for key in (
        "DATABASE_URL",
        "DATABASE_URL_DIRECT",
        "TEST_DATABASE_URL",
        "REDIS_URL",
        "DEV_DATABASE_URL_OWNER",
        "MIGRATION_TARGET",
        "RQ_QUEUE",
        "PGSERVICE",
        "PGPASSWORD",
        "PGOPTIONS",
        "PGHOST",
    ):
        monkeypatch.setenv(key, "unexpected")
    _, summary = run_dev.resolved_targets()
    assert summary["database_role"] == "docuverify_app"
    assert summary["redis_port"] == 56379
    assert all(not key.startswith("PG") for key in __import__("os").environ)
