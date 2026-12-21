from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import Settings
from app.main import create_app


@pytest.fixture
def runtime(schema_db, tmp_path, monkeypatch):
    engine, schema = schema_db
    query = dict(engine.url.query) | {"options": f"-c search_path={schema},pg_catalog"}
    config = Settings(
        _env_file=None,
        database_url=SecretStr(engine.url.set(query=query).render_as_string(hide_password=False)),
        storage_root=tmp_path / "documents",
        rq_queue=f"test-{uuid4().hex}",
    )
    monkeypatch.setattr("app.services.documents.dispatch", lambda *args: True)
    monkeypatch.setattr("app.services.jobs.dispatch", lambda *args: True)
    with TestClient(create_app(config)) as client:
        yield engine, config, client
