from typing import Literal

from pydantic import BaseModel


class Health(BaseModel):
    status: Literal["ok", "unavailable"] = "ok"


class DatabaseHealth(Health):
    pgvector: str
