# DocuVerify backend

FastAPI serves HTTP requests. A separate RQ worker consumes jobs from Redis.
PostgreSQL lives on Neon. Phase 1 covers service health, connectivity, migrations
and a worker smoke test. Invoice processing and application tables come later.

## Run on macOS

Install Docker Desktop with Compose v2, start it, then install the host tools.

```sh
brew install uv gitleaks
uv python install 3.12
make setup
make check
```

Setup installs the locked dependencies and creates three private files from
templates. Running setup again preserves your values. To enable the staged
secret check on each commit, run `uv run pre-commit install`.

### Connect to Neon

Choose **docuverify** in the Neon connection dialog for each row. Copy the
PostgreSQL URL as supplied, including TLS and channel binding. Use single quotes
around the value in each file. Never paste credentials into Git or a ticket.

| File | Key | Branch | Role | Pooling |
| --- | --- | --- | --- | --- |
| .env | DATABASE_URL | production | docuverify_app | On |
| .env.migrate | DATABASE_URL_DIRECT | production | neondb_owner | Off |
| .env.test | TEST_DATABASE_URL | testing | docuverify_test | Off |

Confirm `TEST_NEON_ENDPOINT_ID` in .env.test matches the first label of the
direct testing host. Keep the supplied local REDIS_URL for host commands.
Compose passes only DATABASE_URL and its internal Redis address to both services.

For a fresh project, provision the three roles first. The migration role owns
the database, the runtime role has no DDL privileges, and the testing role needs
CONNECT and CREATE on the testing database without CREATE on public. Enable
vector before branching or install it separately on the testing branch.
Use a test branch without real data and rotate credentials inherited from its parent.

### Start the services

```sh
make migrate
make up
curl -fsS http://localhost:8000/health
curl -fsS http://localhost:8000/health/db
curl -fsS http://localhost:8000/health/redis
make smoke
make integration
```

[Swagger UI](http://localhost:8000/docs) lists the routes. Liveness returns
HTTP 200 even if a dependency fails. The DB check reads the installed vector
version. A dependency check returns HTTP 503 if unavailable. Retry after a
cold Neon start. The worker smoke test expects pong within 30 seconds.

Use `docker compose logs api worker` to inspect startup and `make down` to stop.
For native development, run `docker compose up -d redis`, then run
`uv run uvicorn app.main:app --reload` and `uv run python -m app.workers.run`
in separate terminals. The worker uses SpawnWorker on macOS and Worker on Linux.

## Tests and permissions

- `make test` runs offline unit tests. `make check` adds Ruff and Gitleaks.
- `make integration` runs live database checks. Both the command and the pytest
  fixture validate the direct test URL against both production endpoints.
  Tests also verify the connected Neon endpoint, role and database before DDL.
  Each test uses a schema named test_ plus a random UUID, omits public from
  the search path and removes the schema on fixture teardown.
- `make migrate` runs on the host. Revision 0001 installs vector if missing,
  grants runtime access to future public tables and sequences created by
  neondb_owner and protects alembic_version. Downgrade preserves pre-existing
  extension and grant state by leaving both in place.
- `make format` applies Ruff fixes. `make lint` only checks files.

The API uses a bounded async pool with connection checks. Jobs open synchronous
sessions inside the worker child with NullPool. This avoids sharing connections
across forks. Both use Psycopg 3 so the Neon connection options are consistent.
