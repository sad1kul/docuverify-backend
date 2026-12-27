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

The field-extraction worker calls Groq only after local page extraction and
segmentation have produced pending LLM-backed invoice records. Inspection,
page extraction, segmentation, and the `no_invoice_detected` decision are not
LLM calls. OCR uses the local `tesseract` executable; page images are not sent
to an OCR provider by this code.

The transport sends an HTTPS POST to Groq's OpenAI-compatible chat-completions
endpoint. The configured model is `groq_model`, whose default is
`openai/gpt-oss-120b`. The request uses temperature zero, a strict JSON schema,
and no tools. The system prompt treats supplied document data as untrusted.
`GROQ_API_KEY` is loaded into the `groq_api_key` `SecretStr` setting and used as
the bearer authorization value. If it is absent, the request fails as
`llm_unavailable`. The key is not included in application log messages.

For a regular invoice record, the worker sends page numbers and extracted page
text from that segment, plus the record index, evidence page, and planned record
text. At most eight pages are sent: all pages for segments of up to eight pages,
otherwise the first four and last four. Each page's text is limited to 6,000
characters by retaining its beginning and end. A PDF segment longer than 40
pages is rejected before a request. For ledger-like input, requests contain at
most 25 rows, each with a record index, evidence page, and up to 6,000
characters of row text (the first and last 3,000 characters when truncated).
The request contains extracted text, not the original file or page image.

The request timeout defaults to 45 seconds. `llm_max_retries` defaults to 3
retries after the initial attempt, with bounded backoff; therefore one worker
request may make up to four HTTP attempts. HTTP 429 and 5xx responses and
transport timeouts are retried. Other HTTP errors and invalid structured
responses become extraction failures. The code does not log request text,
response bodies, or the API key. Its provider log records the HTTP status;
worker logs record extraction identifiers and failure codes or exception types.

After structural and evidence validation, the application stores normalized
fields, additional fields, model name, and prompt version in the
`invoice_extractions` row, and stores validation issues in the associated issue
records. Failed rows store an error code. The inspected path does not create a
separate request/response transcript log.

### Stage 1 processing states verification (2026-12-26)

The reported backend unit suite passed 286 tests; Ruff and the Ruff format
check passed. The reported full backend integration suite had 89 passed, 6
failed, 0 errors, and 0 skipped. Four failures involved database connection
timeouts or their resulting storage-unavailable response; one spawned-worker
test timed out; one fixture failure passed in a targeted rerun after correction.
The full integration suite was not rerun after that correction, so its result
remains unresolved. It did not establish a clean full-suite pass.

The reported frontend lint and typecheck passed, 58 tests passed, and the
production build passed. The reported test runs and the current idle-worker
check made no external provider calls. During an earlier interrupted local
worker start, the worker picked up three existing jobs; whether that run made
provider calls is unknown. No claim is made here that a video verified stage
progression or HTTP 409 behavior.

## Stage 1 test runs and retry semantics

- Earlier run before the dedicated test-environment guard: 89 passed, 6 failed (database timeouts).
- A run that failed at setup (3 failed, 92 errors) because TEST_EXPECTED_HOST was unset; no database was reached, so it says nothing about the code.
- An interrupted run stopped at 39 of 95 tests: 38 passed, 1 failed (segmentation-status mismatch fixed by commit bda5016), 56 not run.
- After the fix, the three targeted segmentation tests passed against the Neon testing branch.
- The retry test (commit 1c19c26) passed, run twice, against the Neon testing branch.
- Full integration run on the committed code: 91 passed, 2 failed, 4 errors in about 59 minutes. Causes: Neon connection timeouts (segmentation rollback test, claiming/heartbeat test, exhausted recovery test, all-formats test) and local Redis not running (2 queue tests).
- Rerun of those failures: 4 passed; the 2 queue tests errored because Redis was not running.
- After starting a local Redis container, the 2 queue tests passed (2 passed).
- Net: every test that failed in the full run passed on a later targeted run. No single uninterrupted full run was green. The failures were environmental, not assertion failures.
- Retry semantics: retrying a failed document resumes at segmentation; a successful retry replaces automatic segments, discards extractions tied to them, and re-runs field extraction (provider cost applies). Manual segments and user-edited extractions are preserved by the guard at app/workers/extraction.py:197.
- Commits: guard 9c1d7a5, segmentation fix bda5016, retry test and docs 1c19c26 (backend), bb4ff53 (frontend).

## Stage 2: deterministic rule-based suggestions

Stage 2 adds read-only, computed suggestions for ISO currency codes, unambiguous dates, and invoice arithmetic. Suggestions are derived from one extraction's standard and additional fields, returned on extraction detail reads, and never persisted. Arithmetic uses an explicit two-decimal currency allowlist: AUD, CAD, CHF, CNY, EUR, GBP, HKD, INR, NZD, SGD, USD, and ZAR; the app had no currency precision table.

Applying a suggestion refetches the extraction and checks the current field value before using the existing single-field PATCH path. A simultaneous edit between that refetch and PATCH is not prevented.

Checks run: backend Ruff check and format check; 290 unit tests; one isolated PostgreSQL PATCH round trip (1 passed); frontend lint, typecheck, and 61 tests (all passed).

## Stage 3: On-Demand AI Suggestions

- **On-demand design:** `POST /api/v1/extractions/{extraction_id}/ai-suggestions` runs only when explicitly triggered by the user. It is disabled by default (`AI_SUGGESTIONS_ENABLED=false`) and returns suggestions in the response body only.
- **No persistence:** No database migrations, new tables, or stored AI outputs were added. Results live strictly in frontend component state and clear on navigation or reload.
- **Validation and evidence rules:** Document text is sent inside delimited untrusted blocks with an instruction to ignore embedded instructions. Every returned item is validated against a strict JSON schema, allowed `field_key` values (standard PATCH-writable fields plus existing `additional_fields` keys), PATCH value validators, whitespace-normalized presence of `evidence` in the extraction text, non-equality with the current value, max one item per field, and a hard item cap (10). Invalid items are dropped silently and counted in `dropped_count`. Prompts, document text, and model outputs are never logged.
- **Precedence over rules:** Any field covered by a deterministic Stage 2 suggestion or warning is dropped from AI results. For records with `source="manual"`, items are returned with `applicable: false` (read-only, no Apply button).
- **In-memory cooldown limitation:** Concurrent-call rejection and the 30-second per-extraction cooldown are held in process memory (`threading.Lock`, `_in_flight`, `_last_call`). They do not coordinate across multiple worker processes or survive restarts.
- **Testing:** All automated tests run with `GROQ_API_KEY` unset and a fake provider transport; zero real provider calls are made during development or tests.
