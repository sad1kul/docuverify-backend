from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.api.v1.documents import router as documents_router
from app.api.v1.extractions import router as extractions_router
from app.api.v1.health import router
from app.core.config import Settings, postgres_url
from app.db.session import api_engine
from app.services.storage import IngestionError


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings or Settings()
        engine = api_engine(postgres_url(config.database_url))
        app.state.engine = engine
        app.state.settings = config
        app.state.document_engine = create_engine(
            postgres_url(config.database_url),
            poolclass=NullPool,
            connect_args={"connect_timeout": 8},
        )
        try:
            async with Redis.from_url(
                config.redis_url.get_secret_value(), socket_connect_timeout=3, socket_timeout=3
            ) as redis:
                app.state.redis = redis
                yield
        finally:
            await engine.dispose()
            app.state.document_engine.dispose()

    app = FastAPI(title="DocuVerify", lifespan=lifespan)
    app.include_router(router)
    app.include_router(documents_router)
    app.include_router(extractions_router)

    @app.exception_handler(IngestionError)
    async def ingestion_error(request, error):
        return JSONResponse({"error": error.message}, status_code=error.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        return JSONResponse({"error": "Invalid request parameters"}, status_code=422)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request, error):
        return JSONResponse({"error": "Document database unavailable"}, status_code=503)

    return app


app = create_app()
