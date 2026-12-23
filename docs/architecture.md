# DocuVerify architecture

Phase 2 implements document ingestion and structural inspection. Checkpoint A
extracts page text, Checkpoint B assigns deterministic invoice page ranges, and
Checkpoint C extracts and validates structured invoice fields with Groq.

```mermaid
flowchart LR
    Client -->|bounded multipart stream| API[FastAPI]
    API -->|UUID paths, atomic rename| Files[(Shared document volume)]
    API -->|document and job transaction| PG[(Neon PostgreSQL)]
    API -->|after commit| Queue[Redis / RQ]
    Queue --> Worker[RQ worker]
    Worker --> Files
    Worker -->|claim, heartbeat, progress, result| PG
    Worker -->|bounded untrusted text, schema response| Groq[Groq chat completions]
    Worker -->|startup recovery| Queue
    API -->|explicit retry recovery| Queue
```

PostgreSQL owns document state, attempts, progress and errors. Redis transports
execution requests. An RQ job completing is not evidence of successful inspection:
clients must read the database-backed status endpoint.

## Implemented relational model

```mermaid
erDiagram
    documents ||--o{ document_pages : contains
    documents ||--o{ processing_jobs : processes
    documents ||--o{ invoice_segments : segments
    invoice_segments ||--o{ invoice_extractions : records
    invoice_extractions ||--o{ validation_issues : validates
    invoice_extractions o|--o{ validation_issues : duplicate_peer
    documents {
        uuid id PK
        text sha256 UK
        text storage_path
        text status
        integer page_count
    }
    document_pages {
        uuid id PK
        uuid document_id FK
        integer page_number
        text sheet_name
        text status
    }
    processing_jobs {
        uuid id PK
        uuid document_id FK
        text job_type
        text status
        integer attempts
        integer pages_done
        integer pages_total
        text rq_job_id UK
        timestamptz heartbeat_at
    }
    invoice_segments {
        uuid id PK
        uuid document_id FK
        integer segment_index
        integer page_start
        integer page_end
        text status
        text confidence
        text source
    }
    invoice_extractions {
        uuid id PK
        uuid segment_id FK
        integer record_index
        text status
        text source
        jsonb fields
        jsonb original_fields
        text review_status
        text invoice_number_norm
        text supplier_name_norm
        date invoice_date
        text currency
        numeric total_amount
    }
    validation_issues {
        uuid id PK
        uuid extraction_id FK
        text code
        text severity
        uuid related_extraction_id FK
        jsonb detail
    }
```

Revision `0002` creates the original three tables; revision `0004` adds
`invoice_segments`. Checks enforce checksums,
positive sizes/page numbers, processing statuses, confidence bounds and attempt
limits. A partial unique index allows only one queued/running job of a given type
per document. All timestamps are timezone-aware. SQLAlchemy updates `updated_at`
on application writes; raw SQL maintenance must explicitly update it.

## Future logical model (five deferred tables)

The following diagram is a design, **not an implemented migration**. Its future
invoice, item, reconciliation and correction entities remain planned.

```mermaid
erDiagram
    documents ||--o{ document_pages : "implemented"
    documents ||--o{ processing_jobs : "implemented"
    documents ||--o{ invoices : "planned"
    documents ||--o{ document_chunks : "planned"
    invoices ||--o{ invoice_items : "planned"
    invoices ||--o{ validation_issues : "planned"
    invoices ||--o{ reconciliation_results : "planned"
    invoices ||--o{ corrections : "planned"
    invoices {
        uuid id PK
        uuid document_id FK
        integer page_start
        integer page_end
    }
    invoice_items {
        uuid id PK
        uuid invoice_id FK
    }
    validation_issues {
        uuid id PK
        uuid invoice_id FK
        text severity
    }
    reconciliation_results {
        uuid id PK
        uuid invoice_id FK
        text status
    }
    corrections {
        uuid id PK
        uuid invoice_id FK
        jsonb changes
    }
    document_chunks {
        uuid id PK
        uuid document_id FK
        integer page_start
        integer page_end
        text content
        vector embedding
    }
```

An invoice references its source document and inclusive page range. This permits
multiple invoices in one PDF and invoices spanning several pages. Item, issue,
reconciliation and correction ownership will be refined with the Phase 3 domain
contracts; no deferred entity is currently queried or persisted.

## Lifecycle and concurrency

```mermaid
stateDiagram-v2
    [*] --> uploaded
    uploaded --> queued
    queued --> inspecting
    inspecting --> inspected
    inspecting --> failed
    failed --> queued: explicit retry resets attempt budget
    inspecting --> queued: stale heartbeat, attempts remaining
    inspected --> extracting: Phase 3
```

A successful inspection job transitions `queued → running → completed` and creates
the extraction job in the same transaction. The document then enters `extracting`.
Page records begin as `pending`; extraction records text, method, confidence and
the terminal page status.

The API promotes each temporary file and inserts its document and initial job in
one database transaction. `UNIQUE(sha256)` resolves concurrent duplicates. Only
that named constraint is treated as a duplicate. A loser removes its own random
path and returns the winning document ID. Batch transactions are per file.

Workers claim under row locks in document-then-job order. The attempt counter is
incremented only when a queued job is claimed. Every page batch and final state
write checks both the dispatch identity and attempt number. Heartbeats use a
separate thread/connection. A resumed stale worker cannot publish over a newer
attempt. Retrying deletes prior partial page rows at claim time and inserts in
batches of 100. A uniqueness constraint provides an additional page-number guard.

Redis enqueue follows the initial database commit. Dispatch locks the document
and job while checking RQ state and enqueuing with a unique job ID. A healthy
queued entry or active dequeue handoff keeps its token; a missing entry can be
dispatched again without a new attempt. Orphaned or terminal entries and stale
running work receive a new token. An enqueue failure preserves queued state.
Manual retry resets attempts and replaces the token in the same transaction.
Recovery runs on worker startup and targeted retry. Running work with a recent
heartbeat is left alone; exhausted automatic attempts fail. PostgreSQL limits
attempts; RQ automatic retries are not configured. Recovery is event-driven,
not a periodic scheduler.

## Storage and resource boundaries

The API streams multipart bodies directly into private `.incoming` files. It
checks actual request bytes, file bytes, file count and headers during parsing;
`Content-Length` is an early check only. Parsing never uses FastAPI's eager
multipart spool. Parts are processed in at most 1 MiB chunks. Failed validation,
normal transaction rollback, and disconnected/cancelled requests clean up their
temporary files. UUID-derived relative paths are independent of display names.

API and worker share one Docker named volume at `/srv/documents`, owned by the
non-root image user. Native development defaults to `var/documents`. No binaries
are stored in PostgreSQL. The API does not expose internal paths.

Content signatures select parsers. Expensive validation occurs in the worker:
PDF page discovery, decoded image/frame validation, bounded ZIP and XML checking,
worksheet discovery and streaming UTF-8 CSV validation. XLSX limits apply before
workbook parsing; legacy XLS input is bounded to the archive-entry byte limit.
PDFs requiring a password fail without any decryption attempt.

## Trade-offs and limits

- File rename and database commit cannot be one atomic transaction. A hard process
  kill between them can leave an orphan file. An uncertain database commit retains
  the file rather than risking deletion of a committed document. Reconciliation
  of crash orphans is a future operational task; do not delete files blindly.
- Limits bound one request/document, not aggregate disk use or concurrent clients.
  Authentication, tenant isolation, quotas, malware scanning and rate limiting are
  not implemented in this local Phase 2 scope.
- Redis uses the existing local configuration. Startup/explicit retry provide
  recovery; continuous automatic stale-job scanning is intentionally absent.
- RQ jobs have a one-hour execution timeout. A killed worker is recoverable after
  its heartbeat expires. Parsing runs in the RQ child process, not the API process.
- Archive ZIP64/multi-disk and macro-enabled workbooks are rejected. CSV supports
  UTF-8 (optional BOM), comma delimiters, at least two consistent columns, at most
  4,096 columns and 1 MiB physical lines/fields. Animated PNG is rejected.
- Native parser memory is bounded indirectly by file, image and archive limits;
  these are not operating-system CPU/memory quotas. RSS measurements are inspection
  observations, not an OCR or AI performance benchmark.
- The production revision was observed at `0003` on 2026-12-21. No further
  production migration is part of Checkpoint A review.

## Checkpoint A extraction review

Inspection and extraction remain separate RQ job types with independent job
attempt budgets. Inspection creates the queued extraction job in its completion
transaction, and dispatches after commit. Extraction persists page attempts
before processing and checks the job token under row locks when saving results.
Successful pages are skipped on later deliveries. Each page result updates the
job heartbeat and progress. A chunk reaching its time budget queues a new token.
Stale extraction recovery resets interrupted pages or marks exhausted pages
failed. Terminal document states are `extracted`, `partially_extracted`, and
`failed` according to the page results. No later pipeline stage is chained.

The isolated migration test creates its own schema and Alembic version table
after checking the connected Neon database, role, and endpoint. Production was
observed at revision 0003 on 2026-12-21; earlier revision statements above
record historical checkpoints.

## Checkpoint C structured extraction

Revision 0005 adds `invoice_extractions` and `validation_issues` and changes only
`ck_processing_jobs_type` to include `field_extraction`. The existing partial
unique index is on `(document_id, job_type)` with the predicate
`status IN ('queued','running')`; therefore it also limits active field
extraction jobs to one per document. The worker initializes rows idempotently
under the document lock and processes pending rows by segment and record index.
The final pass takes the same lock, reinitializes, and completes the job only
when no pending rows remain. Record writes use no document lock, so key advisory
locks can serialize duplicate validation without reversing the document/key
lock order.

Ledger layout is determined per spreadsheet page from the first non-empty row.
The whole normalized header cell must equal one of the documented invoice
number labels. Checkpoint A serializes cells with Python's quote-aware CSV
writer; `split_cells` uses its matching reader. Ledger rows are sent in stable
chunks with explicit ordinals. Non-ledger sheets remain one invoice record.
Model responses are schema constrained, but every value is grounded and parsed
deterministically before persistence. Missing, ungrounded and ambiguous values
create validation issues rather than failing a structurally valid record.

Duplicate keys are NFKC-normalized supplier and invoice-number pairs. Writes
lock old and new non-null keys in sorted order before changing records and
recompute both affected groups. Groups rank persisted rows by creation time and
ID, then list at most `MAX_DUPLICATE_PEERS` peers. Symmetry is guaranteed only
when group size is at most `MAX_DUPLICATE_PEERS + 1`; the cap still leaves every
duplicate under review. Recreating rows after segmentation can change capped
peer lists. Deleting an automatic segment cascades its extraction rows and
leaves NULL-related duplicate issue markers for peers. Repair runs after the
finish transaction, at field-job start/finalization and in queue recovery. It is
eventually consistent; a stale marker keeps the peer in `needs_review` until
repair succeeds.

Automatic re-segmentation is skipped if any manual segment or manual extraction
exists. Manual corrections retain their record index, copy original fields on
the first edit, and are never overwritten by retries. PUT segments remains
deferred until a policy exists for migrating extraction rows. There is no
frontend, embeddings, semantic search or live model test. Extraction accuracy
has not been measured against real data; that work is deferred to Checkpoint D.
