# AI assistance

Checkpoint B invoice segmentation is deterministic rule-based processing. It
does not call an LLM, extract fields, or validate invoice values. Boundary
accuracy has not been measured against real data; same-page invoice starts
cannot be separated.

Phase 1 used ChatGPT (Codex) for architecture review, implementation, tests
and documentation. No customer documents or model inference were involved.

## Prompt excerpts

- “We eill be working on local first no push. set up db on live env.”
- “Tests use the direct connection, not the pooler.”
- “The first migration should set `ALTER DEFAULT PRIVILEGES` for `docuverify_app`”
- “Keep migration credentials out of containers by having `make migrate` read
  `DATABASE_URL_DIRECT` on the host only.”
- “Keep one commit and give me the local Git bundle to push”

## Decisions and checks

The developer reviewed the architecture and approved Psycopg 3, isolated
Neon testing, role separation and an engine per worker job. Codex wrote the
scaffold and exercised the endpoints, migrations, SQL permissions and RQ
with local services. A separate Neon connector check exercised temporary
schema creation and cleanup on the testing branch. The developer owns final
review, Docker startup, live Python integration testing and publication.

## Phase 2 instructions and implementation

The developer requested database foundation and document ingestion in two gated
checkpoints, with exactly two local commits and no pushes. Production migration,
production uploads/data changes and additional infrastructure were prohibited.
All database behavior had to be tested on the existing testing branch inside
UUID-named schemas; migration 0001 and endpoint guards were to remain unchanged.

Codex inspected the Phase 1 repository and implemented typed SQLAlchemy models,
revision 0002, streaming multipart ingestion, local shared storage, Pydantic API
contracts, structural inspection, database-owned queue recovery, synthetic tests
and architecture documentation. No OCR, LLM processing, embeddings or deferred
application tables were implemented. The developer retains technical review and
production migration approval.

### Engineering decisions

- Exactly three tables, named checks and indexes, text status columns, and database
  uniqueness. The tests invoke the actual 0002 upgrade/downgrade through Alembic's
  migration context; they never substitute metadata creation or execute 0001.
- Direct multipart callbacks enforce actual byte/header/file-count limits before
  eager form buffering. Content signatures select canonical formats independently
  of filenames and MIME claims. UUID paths and private temporary files separate
  display names from storage locations.
- API ingestion uses synchronous transactions in FastAPI's thread pool so API and
  worker share the same transaction/recovery logic. Existing async health checks
  are preserved. Worker engines use NullPool and are created in child execution;
  startup recovery disposes its engine before the RQ worker forks/spawns.
- Dispatch happens after database commit. Row locks and dispatch/attempt fencing
  protect progress and results. Attempts are owned by PostgreSQL, not independent
  RQ retry configuration. Recovery is paginated and runs at startup and retry.
- A separate heartbeat thread keeps long inspection work alive. File/database
  commits cannot be atomic together; ambiguous commits retain files safely, and
  crash-orphan cleanup remains a documented operational limitation.
- PDF/image/CSV checks and bounded ZIP/XML/spreadsheet parsing run in the worker.
  Encrypted PDFs fail clearly without attempting decryption. The non-root API and
  worker use one persistent Docker volume.
- Test queues, schemas and storage are namespaced and removed. A separate Docker
  harness points test API/worker containers at the guarded testing schema and
  never submits documents to the production-connected API.

### Verification performed

Checkpoint 1 passed formatting, Ruff, secret scans, 16 unit tests and 6 integration
tests. Production was read-only verified at revision 0001 with no application
tables; no testing schemas remained. Local commit: `7296ddd`.

A first Phase 2 run passed 36 unit tests and 14 integration tests, including all
seven formats, four parallel identical uploads, enqueue failure, lost-queue
recovery and a real macOS SpawnWorker. Four additional focused tests passed for
stalled-worker fencing, heartbeat timing, rollback cleanup, HTTP limits and the
1,000-page measurement (several checks share one test).

The measured 1,000-page synthetic PDF inspection took 16.481 seconds including
Neon page inserts, with exactly 1,000 page records. Sampled pytest-process RSS
peaked at 146.98 MiB and grew 0.97 MiB during the interval (10 ms sampling). This is
structural inspection performance, not OCR or AI extraction performance, and is
not an isolated worker-memory benchmark.

The isolated Docker pipeline inspected PDF, JPEG, PNG, TIFF, XLSX, XLS and CSV,
using seven stored files, one attempt each, a shared writable volume and non-root
API/worker containers. Test containers, volume and schema were removed afterward.
The ordinary worker smoke command returned pong after rebuilding the images.

One checkpoint 1 test initially expected a different CHECK constraint for a
negative total that violates two checks; the expectation was corrected. The
first threaded test harness exposed a Python fork warning, so SpawnWorker testing
was moved to a fresh subprocess. Third-party PyMuPDF/Starlette deprecation warnings
and a deliberately malformed TIFF fixture warning remain visible rather than
being suppressed. Production-connected worker recovery warns while 0002 is
intentionally unapplied.

### Post-review fixes (`fix/csv-intake-and-retry-reset`)

- Relaxed CSV intake via shared `detect_csv()` (`utf-8-sig`/`cp1252`/`latin-1`, `,`/`;`/tab/`|` delimiters, ragged rows).
- Updated manual `POST /retry` to reset `attempts` to `0` for `failed` and stale `running` jobs while keeping the attempt cap in `requeue_stale`.

### Queue recovery and encrypted PDF review fixes

- Preserved healthy RQ entries, serialized dispatch with database row locks and
  unique RQ job IDs, and fenced old tokens when resetting manual retries.
- Rejected owner-only encrypted PDFs through the PDF trailer encryption entry.
- The isolated review copy passed Ruff, formatting and 63 unit tests. The
  23 integration tests were collected but require the guarded Neon test branch
  and local Redis; they were not executed in the review environment.
- Final local verification on `fix/csv-intake-and-retry-reset` (`rq>=2.8,<3`):
  `make check` passed Ruff, formatting, Gitleaks, and 63 unit tests; previously
  verified queue and ingestion regression passed 16 tests; `test_models.py` and
  `test_large_pdf.py` passed 5 tests against the guarded Neon test schema. The
  full integration suite was not rerun in a single session after these final
  adjustments.

### Checkpoint A implementation assistance (2026-12-21)

Codex added migration 0003, per-page extraction services, an extraction worker,
API progress fields, Docker OCR dependencies, and guarded migration round-trip
tests. The production migration was inadvertently applied by an earlier
`alembic upgrade head` invocation, because Alembic reads `.env.migrate`.
Subsequent work made no production DDL changes. A read-only check found
production at revision 0003 and confirmed the runtime role cannot read
`public.alembic_version` (SQLSTATE 42501), as migration 0001 intended.
The private testing endpoint identity was verified before isolated test DDL.
Only test outcomes explicitly reported from executed commands should be treated
as verified; extraction and Docker runtime review is ongoing.

The 2026-12-21 disposable Docker benchmark measured CER of 0/0 for clean,
0/0 for 3-degree skewed, and 0.1111/0.1111 for noisy baseline/OpenCV scans.
One clean PNG took 0.073 seconds; 1,000 digital PDF pages took 2.654 seconds.
Peak process RSS was 187.44 MiB after the scan and 192.54 MiB after the PDF.
These numbers exclude database and queue time.

### Checkpoint A follow-up verification (2026-12-22)

The complete unit suite passed 84 tests with six warnings. The guarded Neon
integration suite passed 33 tests with six warnings. Docker runtime verification
passed all seven supported formats, non-root API/worker checks, shared storage,
multipart streaming, and credential isolation; its UUID test schema was removed.
The guard received a dummy `DATABASE_URL_DIRECT` environment value so it did not
read `.env.migrate`. Production migration status is being verified by the
developer; no production migration or database operation was run here.

The local Tesseract 5.5.6 CER rerun measured raw/whitespace-normalized values of
0.0370/0.0370 for clean and 3-degree skew scans, and 0.1852/0.1852 for the
2.5%-noise scan, each with baseline/optional preprocessing equal. Docker runtime
verification did not measure RQ worker-process RSS.

### Migration guard and OCR documentation (2026-12-22)

Implemented an explicit migration target and write-host confirmation guard with
pure unit-testable validation. The production URL settings loader is reached
only after the process environment contains `MIGRATION_TARGET=production`.
Read-only Alembic commands do not require host confirmation. `MigrationSettings`
still reads `.env.migrate` when the explicit target is present; this task did
not set that target or access production. Migration 0003 was not changed.

Verified Alembic 1.20.1 exposes `Config.cmd_opts` and that parsed `current` and
`upgrade` commands identify their command functions there. `env -u
MIGRATION_TARGET -u MIGRATION_CONFIRM_HOST make migrate` exited 2 with usage
text before invoking Alembic. `make check` passed with 91 unit tests and six
warnings; Ruff, formatting and Gitleaks passed.

Blank scanned pages: ink is the share of pixels darker than the page median gray
minus 40; at or below `BLANK_PAGE_INK_RATIO` (default 0.0005), a page succeeds
with empty text. Image-heavy PDF pages keep digital text when it has at least
80% of the OCR character count or when OCR returns nothing. `OCR_MIN_IMAGE_COVERAGE`
(default 0.05) triggers OCR on sparse-text pages; `OCR_IMAGE_COVERAGE_RATIO`
(default 0.5) triggers OCR regardless of digital text. Content less than 40 gray
levels darker than the background counts as blank; the blank ratio is unvalidated
on real scans.

The migration guard checks the explicit target, command type, direct owner
identity and matching host confirmation for writes. `make check` passed with 94
unit tests and six warnings; Ruff, formatting and all Gitleaks scans passed.

### Empty OCR fallback review (2026-12-22)

`make check` passed with 84 unit tests. Ruff, formatting, and all Gitleaks scans
passed. Six warnings were printed: five PyMuPDF deprecation warnings and one
Pillow corrupt EXIF warning.

### Checkpoint C structured extraction

Structured extraction sends synthetic or user-provided invoice text to Groq's
chat-completions API using the configured model (default `gpt-oss-120b`). The
request contains the selected page windows for ordinary invoices or serialized
ledger rows in bounded chunks. Text is delimited as untrusted data, tools are
disabled, temperature is zero, and the response uses a strict JSON schema. The
Groq key is read from `GROQ_API_KEY` and is not logged. Unit and integration
tests inject fake transports and use synthetic invoice text only; they never
call Groq. No model accuracy has been measured against real invoices; that
evaluation is deferred to Checkpoint D.
