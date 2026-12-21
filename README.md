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
# Migration 0002 is pending review; do not run make migrate here.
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
- `make migrate` runs on the host and now targets revision 0002; use it only
  after explicit migration approval. Revision 0001 installs vector if missing,
  grants runtime access to future public tables and sequences created by
  neondb_owner and protects alembic_version. Downgrade preserves pre-existing
  extension and grant state by leaving both in place.
- `make format` applies Ruff fixes. `make lint` only checks files.

Health checks use a bounded async pool with connection checks. Ingestion routes
run synchronous transactions off the event loop with NullPool. Jobs open synchronous
sessions inside the worker child with NullPool. This avoids sharing connections
across forks. Both use Psycopg 3 so the Neon connection options are consistent.

## Phase 2: ingestion (migration pending production review)

Revision `0002_document_ingestion.py` adds documents, pages and processing jobs.
**Do not run `make migrate` against the current production environment until
technical review explicitly approves it.** Phase 2 tests apply only `0002` in
UUID-named testing schemas, then drop those schemas. Production remains on `0001`;
new ingestion routes require `0002`. Health checks and the worker ping remain
available without it. Worker startup logs a recovery warning when tables are absent.

Run `uv sync --locked` after pulling changes. The locked parsers are PyMuPDF,
Pillow, openpyxl, xlrd, python-multipart and defusedxml. Test-only xlwt generates
synthetic XLS files and psutil samples inspection memory. API and worker share the
`documents` Docker volume. The image initializes `/srv/documents` for its non-root
user. Do not remove this volume to rebuild images. Native processes use
`STORAGE_ROOT=var/documents` and must share the same root.

### Resource settings

Settings are documented in `.env.example`; existing private files need not be
rewritten because defaults apply. Compose explicitly passes these settings, the
runtime database URL and internal Redis URL. It never passes migration/testing
credentials. Compose fixes the storage root to the shared volume mount.

| Setting | Default |
| --- | ---: |
| MAX_UPLOAD_BYTES | 524288000 (500 MiB per file) |
| MAX_REQUEST_BYTES | 1073741824 (1 GiB including multipart overhead) |
| MAX_FILES_PER_REQUEST | 20 |
| MAX_PDF_PAGES / MAX_TIFF_FRAMES | 2000 each |
| MAX_IMAGE_PIXELS | 40000000 per frame |
| UPLOAD_CHUNK_BYTES | 1048576 (maximum configurable chunk) |
| MAX_JOB_ATTEMPTS | 3 |
| JOB_HEARTBEAT_SECONDS / STALE_JOB_SECONDS | 30 / 300 |
| MAX_ARCHIVE_ENTRIES | 10000 |
| MAX_ARCHIVE_BYTES | 536870912 expanded bytes |
| MAX_ARCHIVE_ENTRY_BYTES | 67108864; also maximum XLS input |
| MAX_ARCHIVE_RATIO | 200 |
| MAX_SPREADSHEET_SHEETS | 2000 |
| RQ_QUEUE | docuverify |
| STORAGE_ROOT (native) | var/documents |

### API contract

Use these examples only with a **test-configured API** or after approved migration.
Do not upload test documents to the currently production-connected port 8000.

```sh
# TEST_API must point to an API configured for the isolated testing schema.
curl -F 'files=@synthetic.pdf' -F 'files=@synthetic.csv' "$TEST_API/api/v1/documents"
curl "$TEST_API/api/v1/documents?limit=20&offset=0"
curl "$TEST_API/api/v1/documents/$DOCUMENT_ID"
curl "$TEST_API/api/v1/documents/$DOCUMENT_ID/status"
curl "$TEST_API/api/v1/documents/$DOCUMENT_ID/pages?limit=100&offset=0"
curl -X POST "$TEST_API/api/v1/documents/$DOCUMENT_ID/retry"
```

The multipart field is `files`, repeated for multiple files. No other fields are
accepted. Detection uses content, not supplied extensions or MIME types. Supported
formats are PDF, JPEG/JPG, PNG, TIFF/TIF, XLSX, XLS and CSV. CSV intake accepts
UTF-8 (with or without BOM), `cp1252`, and `latin-1`, auto-detects `,`, `;`, tab,
or `|` delimiters, and allows ragged rows, title lines, and footers (rejecting
empty files, plain text without delimiters, binary control characters, lines over
1 MiB, and rows over 4,096 fields). Expensive validation is asynchronous: a
structurally malformed or encrypted document may be accepted first and then
transition to `failed` with a safe explanation.

Upload responses contain `results`, one outcome per file in submission order:

```json
{"results":[{"filename":"synthetic.pdf","outcome":"accepted","http_status":202,
"document_id":"<uuid>","processing_job_id":"<uuid>","status":"queued","error":null}]}
```

Each outcome is `accepted`, `duplicate`, or `rejected`. Accepted outcomes include
document/job IDs. Duplicates identify the existing document; rejected items include
a safe reason. A single duplicate returns 409. Any batch containing accepted work
returns 202 and preserves those successes. An all-duplicate batch returns 409;
other batches with no accepted work return 503 for storage unavailability, 413
for oversized files, or 422 for validation rejection. Each item includes its
`http_status` so mixed-batch outcomes remain explicit. Request-wide size/file-count limits
return 413 before any database acceptance; malformed multipart returns 400.
Pagination accepts limits 1–100 and offsets 0–1,000,000. Unknown IDs return 404.
Non-upload errors have an `error` string. No filesystem paths or driver exceptions
are returned. OpenAPI is available at `/docs` and `/openapi.json`.

Document lifecycle: `uploaded → queued → inspecting → inspected`. Successful jobs
are `completed`; successful documents are **not** `completed`. Pages remain
`pending`, with extraction fields unset. Inspect `/status` for progress and attempts.
Manual `POST /retry` returns 202 and resets `attempts` to `0` for `failed` (including
attempt-exhausted) or stale `running` jobs, keeps `attempts` unchanged for healthy
`queued` work, and returns 409 for `completed`, fresh `running`, or missing jobs.
Automatic recovery (`requeue_stale`) still enforces the attempt cap. It preserves
healthy RQ entries and recovers missing or stale work on retry or worker startup.
Manual retry replaces the dispatch token atomically with the attempt reset.
Queued work survives Redis enqueue failure in PostgreSQL. Encrypted PDFs,
including those with an empty open password, fail inspection. PDFs with any
encryption, including owner-only protection, are rejected by design.

### Phase 2 verification

```sh
make format
make check
# Redis must be running locally; all test queues/keys have unique names.
make integration
# See actual 1,000-page inspection measurements:
uv run --locked pytest -q -s tests/integration/test_large_pdf.py
# After make up: test the built images with temporary containers/schema/volume.
uv run --locked python -m tests.runtime_verify
```

Tests generate synthetic fixtures only. Actual migration `0002`, concurrent uploads,
worker attempts/recovery and API behavior use private testing schemas and temporary
storage. Redis tests delete only their own namespaced keys, never flush a database.
The large-document measurement includes structural inspection and database page
insertion, with sampled pytest-process RSS; it excludes OCR and AI extraction.

See [architecture](docs/architecture.md) for diagrams, the six deferred tables,
recovery fencing, crash-orphan limitations and local-only security boundaries.
