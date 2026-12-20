from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool


@contextmanager
def job_session(url: URL) -> Iterator[Session]:
    # Open connections in the job process, after RQ forks.
    engine = create_engine(url, poolclass=NullPool, connect_args={"connect_timeout": 5})
    try:
        with Session(engine) as session, session.begin():
            yield session
    finally:
        engine.dispose()
