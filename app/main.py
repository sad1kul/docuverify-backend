from contextlib import asynccontextmanager

from fastapi import FastAPI
from redis.asyncio import Redis

from app.api.v1.health import router
from app.core.config import Settings, postgres_url
from app.db.session import api_engine


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings or Settings()
        engine = api_engine(postgres_url(config.database_url))
        app.state.engine = engine
        try:
            async with Redis.from_url(
                config.redis_url.get_secret_value(), socket_connect_timeout=3, socket_timeout=3
            ) as redis:
                app.state.redis = redis
                yield
        finally:
            await engine.dispose()

    app = FastAPI(title="DocuVerify", lifespan=lifespan)
    app.include_router(router)
    return app


app = create_app()
