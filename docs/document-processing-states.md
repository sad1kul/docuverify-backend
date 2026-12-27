# Document processing states

`documents.status` remains the existing lifecycle field. The additive `processing_outcome` and
`active_stage` fields answer different questions and do not replace or rename a status:

- `processing_outcome` is null until the document reaches a terminal result. It then contains
  `extracted`, `no_invoice_detected`, `partially_extracted`, or `failed`.
- `active_stage` names the current pipeline phase. It is null while initial inspection waits in the
  queue. It reflects actual `inspecting`, page `extracting`, or `segmenting` work while those phases
  run. It remains `extracting` while the follow-up field-extraction job is queued or running, then
  clears when the document's field records reach a terminal state or when processing fails.

The existing document status inventory is `uploaded`, `queued`, `inspecting`, `inspected`,
`extracting`, `extracted`, `partially_extracted`, `validating`, `review_required`, `completed`,
and `failed`. The lifecycle values and their historical meanings remain unchanged. The new
columns are nullable and constrained to the values above by migration `0007`.

## Positive evidence for no invoice

`no_invoice_detected` is assigned only after inspection and page extraction complete for every
page without a page failure. Empty OCR output is not accepted as proof of a blank page. Raster
pages require the pixel ink check to confirm blankness; content-bearing textless PDFs receive the
same rendered pixel check, while a PDF with no page content is structurally blank. An empty result
that cannot pass an affirmative check is an `unreadable_page` failure and cannot lead to a
no-invoice result.

After every page succeeds, segmentation may yield no segments or exactly the conservative fallback
segment with `no_invoice_header_found` (and its informational `blank_page_attached` reason). That
result sets `status: "extracted"` and `processing_outcome: "no_invoice_detected"`. It does not
create invoice extraction records or enqueue a field extraction job. Spreadsheet boundary fallback,
ambiguous invoice structure, any page failure, and segmentation exceptions do not qualify.

## Worker stages and stale jobs

Inspection sets `active_stage` to `inspecting`; extraction sets it to `extracting`; segmentation
sets it to `segmenting` before running the segmenter. Workers clear the stage when they return to a
queued continuation or reach a terminal result. Failure sets `processing_outcome: "failed"`, except
page-level partial completion, which sets `partially_extracted` when at least one page succeeded.

Workers heartbeat running jobs. The existing worker performs stale-job reconciliation at startup,
and retry requests can also invoke it. Reconciliation uses a running job's heartbeat/start time,
not queue wait time. A stale executing job is requeued while attempts remain; at the attempt limit
it becomes failed and clears the active stage. Queued jobs remain queued, including jobs waiting in
an RQ backlog. This uses the existing worker and does not add a daemon.

A segmentation exception sets both `status` and `processing_outcome` to `failed`, clears
`active_stage`, and keeps the retryable error `Segmentation failed; retry available`. The failed
segmentation transaction preserves existing segments and extraction records, and creates no field
extraction job. Retrying a document with completed page extraction resumes at segmentation without
rerunning OCR or provider extraction.

Retrying a failed document resumes at segmentation without re-OCRing completed pages. A successful
retry replaces automatic segments, discards extractions tied to those segments, and reruns field
extraction, which may incur provider cost; manual segments and user-edited extractions are preserved.

Invoice extraction records use four statuses: `pending` is non-terminal; `completed` is success;
`failed` and `skipped` are terminal failures. `failed` stores one of the existing error codes;
`skipped` is used for deterministic cases such as `segment_too_large` and `too_many_records`.
Field-extraction jobs scan pending records for their document rather than storing a direct
job-to-record foreign key. The database's partial unique index permits at most one queued/running
field-extraction job per document. Aggregation covers sibling extraction records handled by that
job; it does not combine multiple concurrent field-extraction jobs. While that job is queued or
running, `active_stage` remains `extracting`. When the job exhausts its attempts, remaining pending
LLM records are failed with the existing `llm_unavailable` record error contract, then record
results are aggregated. All completed records produce `extracted`; a completed/failure mix
produces `partially_extracted`; only failed/skipped records produce `failed`. Documents with no
extraction records retain their existing outcome, including `no_invoice_detected`.

## Deliberate rescan

`POST /api/v1/documents/{id}/rescan` queues a full inspection followed by extraction and
segmentation. It is only user-triggered. The request locks the document row with `SELECT ... FOR
UPDATE`, checks for queued/running inspection, extraction, or field-extraction jobs, and creates one
inspection job inside the same transaction. A concurrent request sees the active job and returns HTTP 409 with
`Processing is already in progress`. The existing partial unique index remains a second database
guard against duplicate active jobs of the same type. A completed prior run may be rescanned.

Migration `0007` adds nullable `processing_outcome` and `active_stage` columns to `documents` and
their check constraints. The isolated PostgreSQL migration test chain includes this revision; the
development database is not part of that test path.
