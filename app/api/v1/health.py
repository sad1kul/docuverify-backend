import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.logging import log_dependency_error
from app.schemas.health import DatabaseHealth, Health

router = APIRouter(prefix="/health", tags=["health"])
unavailable = {503: {"model": Health}}


def failure() -> JSONResponse:
    return JSONResponse(Health(status="unavailable").model_dump(), status_code=503)


@router.get("")
async def health() -> Health:
    return Health()


@router.get("/db", response_model=DatabaseHealth, responses=unavailable)
async def database(request: Request):
    try:
        async with asyncio.timeout(8), request.app.state.engine.connect() as conn:
            version = await conn.scalar(
                text("SELECT extversion FROM pg_catalog.pg_extension WHERE extname = 'vector'")
            )
    except (SQLAlchemyError, OSError) as error:
        log_dependency_error("PostgreSQL", error)
        return failure()
    return DatabaseHealth(pgvector=version) if version else failure()


@router.get("/redis", response_model=Health, responses=unavailable)
async def redis(request: Request):
    try:
        async with asyncio.timeout(5):
            if await request.app.state.redis.ping():
                return Health()
    except (RedisError, OSError) as error:
        log_dependency_error("Redis", error)
        return failure()
    return failure()
