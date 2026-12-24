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
# Production migrations require separate approval; do not run make migrate here.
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
- `make migration-current` reads the current revision after explicit target
  selection. `make migrate` requires an explicit production target and the exact
  direct database host. Revision 0001 installs vector if missing,
  grants runtime access to future public tables and sequences created by
  neondb_owner and protects alembic_version. Downgrade preserves pre-existing
  extension and grant state by leaving both in place.
- `make format` applies Ruff fixes. `make lint` only checks files.

### Migration runbook

Migration settings load only when `MIGRATION_TARGET=production` is present in
the process environment. Before a write, inspect the current revision:

```sh
MIGRATION_TARGET=production make migration-current
```

Review the revision and intended change. For a write, use the hostname from the
direct `DATABASE_URL_DIRECT` URL as the confirmation value; do not use a pooled
hostname or include credentials:

```sh
MIGRATION_TARGET=production MIGRATION_CONFIRM_HOST='<exact-direct-database-host>' make migrate
MIGRATION_TARGET=production make migration-current
```

The migration environment independently checks the `neondb_owner` role, the
`docuverify` database and a non-pooler host. Writes require matching host
confirmation. Read-only `current`, `heads`, `history`, `branches` and `show`
commands require the explicit target but no host confirmation.
This confirmation is an accidental-run safeguard, not access control; anyone who can read .env.migrate can also read the database host and satisfy it.

Health checks use a bounded async pool with connection checks. Ingestion routes
run synchronous transactions off the event loop with NullPool. Jobs open synchronous
sessions inside the worker child with NullPool. This avoids sharing connections
across forks. Both use Psycopg 3 so the Neon connection options are consistent.

## Phase 2: ingestion (historical checkpoint)

Revision `0002_document_ingestion.py` adds documents, pages and processing jobs.
Phase 2 tests originally applied `0002` in UUID-named testing schemas, then
dropped those schemas. Production was later observed at `0003` on 2026-12-21;
new ingestion routes require at least `0002`. Health checks and the worker ping remain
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
| JOB_HEARTBEAT_SECONDS / STALE_JOB_SECONDS | 30 / 120 |
| MAX_ARCHIVE_ENTRIES | 10000 |
| MAX_ARCHIVE_BYTES | 536870912 expanded bytes |
| MAX_ARCHIVE_ENTRY_BYTES | 67108864; also maximum XLS input |
| MAX_ARCHIVE_RATIO | 200 |
| MAX_SPREADSHEET_SHEETS | 2000 |
| RQ_QUEUE | docuverify |
| STORAGE_ROOT (native) | var/documents |
| BLANK_PAGE_INK_RATIO | 0.0005 |
| OCR_MIN_IMAGE_COVERAGE | 0.05 |
| OCR_IMAGE_COVERAGE_RATIO | 0.5 |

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

## Checkpoint A document extraction (under review)

Revision 0003 adds `extracted` and `partially_extracted` document states plus
per-page `attempts` and `max_attempts`. Inspection creates an extraction job in
its completion transaction; dispatch follows commit. The extraction worker
claims one page at a time, records results independently, and resumes pending
pages after a chunk deadline. The API excludes page text unless
`include_text=true` is supplied.

PDF digital text uses PyMuPDF. Scans and images use Tesseract English OCR;
optional OpenCV preprocessing is disabled by default. Worksheets and CSV rows are serialized as quoted CSV,
with configured row, column, cell and UTF-8 output limits. Hidden XLSX sheets
are included with a `[hidden]` marker. XLSX uses cached formula values and does
not evaluate formulas or macros. Native macOS OCR development requires
`brew install tesseract`; the Docker worker installs Tesseract `5.5.0-1+b1` and
English traineddata `1:4.1.0-2` during image build.
Image-heavy PDF pages are OCRed when summed image coverage reaches 50%; blank
scans are accepted when dark-pixel ratio is at most 0.0005, while nonblank scans
that produce no OCR words fail as unreadable.
The ink ratio counts pixels below the page median gray value minus 40. If
digital text has at least 80% as many non-whitespace characters as OCR output,
the digital text is kept; digital text is also kept whenever OCR returns empty.
Sparse-text OCR begins at `OCR_MIN_IMAGE_COVERAGE`; image-heavy OCR uses
`OCR_IMAGE_COVERAGE_RATIO`. Content less than 40 gray levels darker than the
background counts as blank. The blank ratio still needs checking on real scans.

Migration status is verified by the developer. This work did not access
production. Migration round-trip tests use only the guarded testing endpoint
and private UUID-named schemas; they remove those schemas afterward.

## Checkpoint B invoice segmentation

Revision 0004 stores page-range segments. Input pages must be a list numbered
1..N in ascending order without gaps or duplicates; `None` text becomes empty.
The rules receive a bounded 4,000-character window per page (head and tail).
Header detection checks the first 1,500 characters, first 20 non-empty lines,
and lines no longer than 60 characters. Invoice-number labels and page markers
are searched across the whole window.

Number labels supported are `Invoice No`, `Invoice No.`, `Invoice Number`,
`Invoice #`, `Inv No`, `Inv. #`, and `Tax Invoice No`, case-insensitively.
The label and value must be on the same line. Values are trimmed of surrounding
whitespace and punctuation and uppercased; internal `/`, `-`, `.`, and `_` stay
intact (`inv/2026-001.` becomes `INV/2026-001`). Number labels ending in a
letter or dot require a non-letter/non-digit boundary; hash labels accept
attached numbers such as `Invoice #1001` and `Inv. #1001`. A bare `Invoice #`
is not a title header. The header is a title-like line
containing only optional `proforma`, `commercial`, or `tax` followed by
`invoice`, with surrounding punctuation allowed.

Page 1 applies these rules in order: two or more numbers with a header means
review at medium confidence; header plus one number confirms at high confidence;
header without a number needs review at medium confidence. If page 1 has no
header and no page has a header, the document needs review at low confidence; if
page 1 has multiple numbers, its reason is `multiple_numbers_on_page` instead.
When page 1 has multiple numbers but a later header exists, the preamble reason
order is `multiple_numbers_on_page`, `content_before_first_header`; confidence
is low and the hint is null. Preamble before a later first header stays attached
to page 1 and always has low
confidence because page 1 has no header evidence. A single number on the first
header page is stored as the hint; multiple numbers on page 1 or on that first
header page leave the hint null. For multiple numbers on the first header page,
the reason is also `multiple_numbers_on_page`, confidence is low, and the
internal comparison number stays unset. The first header page is not a boundary.
Later pages apply precedence: multiple numbers attach
with review; new header and number starts confirmed; changed number alone starts
review; header without number continues only with a page marker above page 1,
otherwise starts review; same number continues; otherwise content continues.
Blank pages attach without downgrading status. Two invoices beginning on one
page cannot be split.

Confidence is the rule-strength set `high`, `medium`, `low`, not a probability.
Reason codes distinguish boundary/ambiguity (`header_and_number_found`,
`header_and_new_number`, `header_without_number`,
`boundary_header_without_number`, `number_changed_without_header`,
`no_invoice_header_found`, `content_before_first_header`,
`multiple_numbers_on_page`, `no_boundary_detection_for_spreadsheet`) from
informational continuations (`page_marker_continuation`,
`repeated_header_same_number`, `blank_page_attached`). CSV/XLS/XLSX get one
low-confidence review segment. `source` is `automatic` or `manual`; if a manual
segment exists, extraction preserves it and skips automatic rewrite. Boundary
accuracy has not been measured against real data. Blank pages in preamble and
no-header fallback ranges receive `blank_page_attached` without changing status
or confidence. Apply 0004 to production before deploying this code.

The integration guard rejects `ep-red-mountain-bik7j50p` as a known production
endpoint before creating a test schema. It still checks the pinned testing
endpoint and compares it with the runtime URL and any existing
`DATABASE_URL_DIRECT` value. If that variable is absent, the test harness sets a
dummy URL and does not load `.env.migrate`; it never overwrites an existing value.

## Checkpoint C structured extraction

Revision 0005 adds `invoice_extractions` and `validation_issues`, then expands
`ck_processing_jobs_type` with `field_extraction`. Apply 0005 to production before
deploying this code. Downgrade refuses while a field extraction job is queued or
running; terminal field extraction jobs are removed before the tables and type
constraint are restored.

Only documents in `extracted` can be processed. PDFs and images have one record
per segment at index 0. CSV, XLS, and XLSX pages are sheets. Checkpoint A stores
each row using Python's quote-aware CSV writer; `split_cells` reads that exact
format. The first non-empty row is the header. A sheet is a ledger when a whole
header cell, after Unicode normalization and removal of one trailing colon,
equals `Invoice No`, `Invoice No.`, `Invoice Number`, `Invoice #`, `Inv No`,
`Inv. #`, or `Tax Invoice No` without regard to case. Otherwise it is one
single-invoice record. Ledger data rows and single-invoice sheets receive
increasing ordinals across the segment in page order. Ledger calls use chunks of
25 rows. A segment with more than 500 records becomes one skipped row with
`too_many_records`; a PDF segment above 40 pages is skipped with
`segment_too_large`.

The Groq chat-completions request uses the configured model (default
`openai/gpt-oss-120b`), temperature zero, a fixed token bound and a strict JSON schema.
The API key is read from `GROQ_API_KEY`; tests use injected fake transports and
synthetic text. At most eight pages are sent in full. Longer segments up to 40
pages send their first and last four pages. Each page is limited to its first
and last 3,000 characters. Omitted or truncated content creates the
`segment_partially_sent` warning. A wrong JSON type, missing key, invalid JSON,
or wrong ledger ordinals fails a record. Ungrounded or unparseable values remain
completed as null and receive `value_not_found_in_text` plus any applicable
required-field error. Amounts stay decimal strings and are parsed with
`Decimal`; date parsing follows the documented English date forms and rejects
ambiguous day/month values.

Extraction rows are `pending`, `completed`, `failed`, or `skipped`. Failed and
skipped rows carry a fixed error code. Workers preserve completed rows and
continue after record errors; the field job completes once no pending rows
remain. Infrastructure failure fails the job without changing the extracted
document. POST `/api/v1/documents/{id}/extraction/retry` creates a new job after
resetting failed LLM rows. Manual rows, completed rows, and skipped rows remain
untouched. PATCH `/api/v1/extractions/{id}` copies the pre-edit fields on the
first manual edit, applies explicit nulls, and revalidates the record.

The versioned results API provides document segments and extractions, paginated
search/filter results, extraction detail and manual correction. The list limit
is 100. Search uses prefix matches on normalized supplier and invoice number.
`review_status` is derived from errors, segment confidence, and selected
warnings; a missing customer warning alone does not make a row need review.

Duplicate groups contain completed records with the same non-null normalized
supplier and invoice number. Each record lists at most 20 peers in persisted
`(created_at, id)` order. Peer symmetry is guaranteed only through 21 records;
above that size, capped lists can be asymmetric. Every member still receives a
duplicate error, and records differing in amount, currency, or date still
receive a mismatch error. Recreating records after re-segmentation can change
the capped peer lists because their persisted ranks change. Re-segmentation is
skipped if any manual segment or manual extraction exists. When automatic
segments are replaced, extraction rows cascade away and orphan duplicate markers
are repaired after commit, at job start/finalization, and during queue recovery.
This cleanup is eventually consistent: a stale duplicate issue keeps its peer
in `needs_review` until repair succeeds. PUT segments remains deferred until an
extraction migration policy exists.

Extraction accuracy has not been measured against real data. That evaluation is
deferred to Checkpoint D.

### Checkpoint A measured extraction (2026-12-21)

A disposable worker image processed synthetic scans containing the ground-truth
text `Invoice 123456 Total 987.65`. Tesseract baseline and the OpenCV grayscale
plus Otsu threshold pipeline produced these character error rates:

| Scan | Baseline CER | OpenCV CER |
| --- | ---: | ---: |
| Clean | 0.0000 | 0.0000 |
| Skewed 3 degrees | 0.0000 | 0.0000 |
| Noisy (2.5% black pixels) | 0.1111 | 0.1111 |

No measured case improved with preprocessing: clean and skewed scans were 0.0000
CER in both modes, and the noisy scan was 0.1111 in both modes. Preprocessing is
therefore disabled by default and remains opt-in. A single
clean PNG extraction took 0.073 seconds with peak process RSS 187.44 MiB. A
synthetic 1,000-page digital PDF took 2.654 seconds for 1,000 successful pages,
with peak process RSS 192.54 MiB. These are extraction-service measurements in
a disposable Docker process; they exclude PostgreSQL and Redis time. Digital
PDF timing is not OCR timing. The isolated Docker API/worker pipeline extracted
all seven formats and removed its test schema after verification.

On 2026-12-22, the local Tesseract 5.5.6 evaluation was rerun with character
error measured both on raw OCR output and after collapsing whitespace. Raw and
normalized CER were identical for this fixture: clean 0.0370/0.0370, 3-degree
skew 0.0370/0.0370, and 2.5% black-pixel noise 0.1852/0.1852 (baseline/optional
OpenCV preprocessing). This is a separate host run and is not directly
comparable to the disposable Docker measurements above.
