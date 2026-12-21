import logging
import sys

from redis import Redis
from rq import SpawnWorker, Worker
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.core.config import Settings, postgres_url
from app.services.jobs import requeue_stale


def main() -> None:
    worker_class = SpawnWorker if sys.platform == "darwin" else Worker
    config = Settings()
    engine = create_engine(
        postgres_url(config.database_url), poolclass=NullPool, connect_args={"connect_timeout": 8}
    )
    try:
        requeue_stale(engine, config)
    except SQLAlchemyError as error:
        logging.getLogger(__name__).warning(
            "Startup recovery unavailable; verify database migration and connectivity (%s)",
            type(error).__name__,
        )
    finally:
        engine.dispose()
    with Redis.from_url(config.redis_url.get_secret_value()) as redis:
        worker_class([config.rq_queue], connection=redis).work()


if __name__ == "__main__":
    main()
