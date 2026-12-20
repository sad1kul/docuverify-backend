from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from redis.exceptions import ConnectionError
from sqlalchemy.exc import OperationalError

from app.core.config import Settings
from app.main import create_app

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    config = Settings(
        database_url=SecretStr("postgresql://localhost/docuverify"),
        redis_url=SecretStr("redis://localhost:6379"),
    )
    app = create_app(config)
    app.state.engine = MagicMock()
    app.state.redis = AsyncMock()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http, app.state


async def test_liveness_and_docs(client):
    http, state = client
    assert (await http.get("/health")).json() == {"status": "ok"}
    assert (await http.get("/docs")).status_code == 200
    assert "/health/db" in (await http.get("/openapi.json")).json()["paths"]


async def test_db_health(client):
    http, state = client
    conn = state.engine.connect.return_value.__aenter__.return_value
    conn.scalar = AsyncMock(return_value="0.8.7")
    assert (await http.get("/health/db")).json() == {"status": "ok", "pgvector": "0.8.7"}
    conn.scalar.return_value = None
    assert (await http.get("/health/db")).status_code == 503


async def test_db_failure_hides_details(client):
    http, state = client
    state.engine.connect.side_effect = OperationalError(None, None, Exception("secret"))
    response = await http.get("/health/db")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


async def test_redis_health(client):
    http, state = client
    redis = state.redis
    redis.ping.return_value = True
    assert (await http.get("/health/redis")).json() == {"status": "ok"}
    redis.ping.side_effect = ConnectionError("secret")
    response = await http.get("/health/redis")
    assert response.status_code == 503
    assert "secret" not in response.text
