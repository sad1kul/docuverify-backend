"""Verify built API/worker images against an ephemeral, guarded Neon schema."""

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import httpx
from redis import Redis
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from tests.guard import checked_url, endpoint
from tests.migrations import migrate
from tests.synthetic import formats


def docker(*args):
    result = subprocess.run(["docker", *args], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed (details suppressed to protect configuration)")
    return result.stdout.strip()


def verify():
    target = checked_url()
    tag = "test-" + uuid4().hex
    schema = "test_" + uuid4().hex
    engine = create_engine(
        target,
        poolclass=NullPool,
        connect_args={
            "connect_timeout": 8,
            "options": f"-c search_path={schema},pg_catalog",
        },
    )
    created = False
    containers = []
    volume = None
    redis = Redis.from_url("redis://127.0.0.1:6379/0", socket_connect_timeout=3)
    try:
        with engine.begin() as conn:
            identity = conn.execute(
                text(
                    "SELECT current_database(),current_user,"
                    "current_setting('neon.endpoint_id',true)"
                )
            ).one()
            assert identity == ("docuverify", "docuverify_test", endpoint(target))
            conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        created = True
        with engine.begin() as conn:
            migrate(conn)
        api_id = docker("compose", "ps", "-q", "api")
        worker_id = docker("compose", "ps", "-q", "worker")
        api = json.loads(docker("inspect", api_id))[0]
        worker = json.loads(docker("inspect", worker_id))[0]
        network = next(iter(api["NetworkSettings"]["Networks"]))
        volume = docker("volume", "create", tag)
        query = dict(target.query) | {"options": f"-c search_path={schema},pg_catalog"}
        with tempfile.TemporaryDirectory(prefix="docuverify-runtime-") as temp:
            env = Path(temp) / "runtime.env"
            fd = os.open(env, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w") as file:
                file.write(
                    "DATABASE_URL="
                    + target.set(query=query).render_as_string(hide_password=False)
                    + "\n"
                )
                file.write("REDIS_URL=redis://redis:6379/0\nSTORAGE_ROOT=/srv/documents\n")
                file.write("RQ_QUEUE=" + tag + "\n")
            for service, image in [
                ("api", api["Config"]["Image"]),
                ("worker", worker["Config"]["Image"]),
            ]:
                args = [
                    "run",
                    "-d",
                    "--name",
                    f"{tag}-{service}",
                    "--network",
                    network,
                    "--env-file",
                    str(env),
                    "--mount",
                    f"type=volume,src={volume},dst=/srv/documents",
                ]
                if service == "api":
                    args += ["-p", "127.0.0.1::8000"]
                args += [image]
                if service == "worker":
                    args += ["python", "-m", "app.workers.run"]
                containers.append(docker(*args))
            info = json.loads(docker("inspect", containers[0]))[0]
            port = info["NetworkSettings"]["Ports"]["8000/tcp"][0]["HostPort"]
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
                deadline = time.monotonic() + 60
                while True:
                    try:
                        if client.get("/health").status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    assert time.monotonic() < deadline, "Test API startup timeout"
                    time.sleep(0.5)
                for route in ["/health", "/health/db", "/health/redis", "/docs", "/openapi.json"]:
                    assert client.get(route).status_code == 200, route
                fixtures = formats()
                upload = client.build_request(
                    "POST",
                    "/api/v1/documents",
                    files=[
                        ("files", (f"synthetic.{kind}", data, "application/octet-stream"))
                        for kind, (data, _) in fixtures.items()
                    ],
                )
                response = client.post(
                    "/api/v1/documents",
                    headers={"content-type": upload.headers["content-type"]},
                    content=(block for block in upload.stream),
                )
                assert "content-length" not in response.request.headers
                assert response.status_code == 202
                results = response.json()["results"]
                for (kind, (_, count)), result in zip(fixtures.items(), results, strict=True):
                    assert result["outcome"] == "accepted"
                    doc = result["document_id"]
                    deadline = time.monotonic() + 180
                    while True:
                        status = client.get(f"/api/v1/documents/{doc}/status").json()
                        if status["status"] in {"inspected", "failed"}:
                            break
                        assert time.monotonic() < deadline, "Inspection timeout"
                        time.sleep(1)
                    assert status["status"] == "inspected", kind
                    assert status["job"]["attempts"] == 1
                    pages = client.get(f"/api/v1/documents/{doc}/pages").json()
                    assert pages["total"] == count, kind
                    assert client.get(f"/api/v1/documents/{doc}").status_code == 200
                    assert client.post(f"/api/v1/documents/{doc}/retry").status_code == 409
                    print(f"Docker pipeline {kind}: inspected; {count} pages; one attempt")
                assert client.get("/api/v1/documents?limit=2").json()["total"] == 7
                duplicate = client.post(
                    "/api/v1/documents", files={"files": ("duplicate.csv", fixtures["csv"][0])}
                )
                assert duplicate.status_code == 409
            for cid in containers:
                info = json.loads(docker("inspect", cid))[0]
                env_keys = {value.split("=", 1)[0] for value in info["Config"]["Env"]}
                assert not env_keys & {
                    "DATABASE_URL_DIRECT",
                    "TEST_DATABASE_URL",
                    "TEST_NEON_ENDPOINT_ID",
                }
                assert info["State"]["Running"]
                assert info["Config"]["User"] == "app"
                assert (
                    docker("exec", cid, "sh", "-c", "test -w /srv/documents && echo writable")
                    == "writable"
                )
            files = docker("exec", containers[0], "sh", "-c", "find /srv/documents -type f | wc -l")
            assert int(files) == 7
            print("Docker storage: seven files, shared writable volume, non-root API/worker")
            print("Docker credential isolation: passed (testing runtime only)")
            print("Docker multipart streaming without Content-Length: passed")
    finally:
        workers = redis.smembers(f"rq:workers:{tag}")
        for cid in reversed(containers):
            docker("rm", "-f", cid)
        if volume:
            docker("volume", "rm", volume)
        keys = list(redis.scan_iter(match=f"*{tag}*"))
        if keys:
            redis.delete(*keys)
        redis.srem("rq:queues", f"rq:queue:{tag}")
        # Registrations contain random worker names, independent of the queue name.
        for member in workers:
            redis.srem("rq:workers", member)
            redis.delete(member)
        redis.delete(f"rq:workers:{tag}")
        redis.close()
        if created:
            with engine.begin() as conn:
                conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
                assert not conn.scalar(
                    text("SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=:s)"),
                    {"s": schema},
                )
            print("Docker test schema removed")
        engine.dispose()


if __name__ == "__main__":
    verify()
