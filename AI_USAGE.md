# AI assistance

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
