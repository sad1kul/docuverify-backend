from uuid import uuid4

from redis import Redis
from rq import Queue

from app.core.config import Settings
from app.workers.tasks import ping


def main() -> None:
    config = Settings()
    with Redis.from_url(config.redis_url.get_secret_value()) as redis:
        job = Queue(config.rq_queue, connection=redis).enqueue(
            ping, job_id=f"smoke-{uuid4().hex}", ttl=60, result_ttl=60
        )
        result = job.latest_result(timeout=30)
        if not result or result.return_value != "pong":
            raise SystemExit("Worker did not return pong. Check the worker logs.")
        print("Worker returned pong")


if __name__ == "__main__":
    main()
