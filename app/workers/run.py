import sys

from redis import Redis
from rq import SpawnWorker, Worker

from app.core.config import Settings


def main() -> None:
    worker_class = SpawnWorker if sys.platform == "darwin" else Worker
    with Redis.from_url(Settings().redis_url.get_secret_value()) as redis:
        worker_class(["docuverify"], connection=redis).work()


if __name__ == "__main__":
    main()
