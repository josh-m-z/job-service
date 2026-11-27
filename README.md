# Distributed Website Auditing Platform — core crawler

FastAPI, PostgreSQL, Redis and Celery provide a working asynchronous HTML crawler.
Submit a URL to `/crawls`; individual page jobs discover same-origin links and
persist observations. This is Day 1.1: shared pacing and reliable crawl completion
are deliberately deferred. No JavaScript rendering, reports, frontend or authentication.

## Execution

1. `POST /crawls` validates the URL, limits and public DNS answers. One transaction
   inserts a crawl, seed page, `process_page` job and outbox event. Generic job
   validation continues to use `backend/handlers.py`.
2. Job creation and its outbox event commit in one PostgreSQL transaction.
3. The dispatcher locks an eligible outbox row, publishes to Redis, and marks it
   published only after broker acceptance. Multiple dispatchers use `SKIP LOCKED`.
4. Celery locks the job and commits its running state, lease, attempt counter and
   attempt record together. Transient database failures before a claim reject and
   requeue the broker delivery. Duplicate deliveries for running/terminal jobs do nothing.
5. The page handler fetches robots and HTML outside database transactions. Its
   persistence callback runs only after completion rechecks attempt ownership.
   In the same transaction it saves observations and links, creates new pages
   with their jobs/outbox events, and completes the original job/attempt. Failed attempts
   either exhaust the budget or requeue with a delayed outbox event in that same
   transaction. PostgreSQL controls retry budgets, rather than Celery retry counts.
6. On each pass, the dispatcher recovers expired leases: it closes interrupted
   attempts and either fails exhausted jobs or requeues them with another outbox
   event. Recovery also tolerates legacy running jobs missing an attempt or lease.

`jobs.worker_id` stores the current attempt UUID as an ownership token. Only that
attempt, while its lease remains valid, may commit completion. Broker redelivery
alone never interrupts an active attempt. The dispatcher must keep running for
both dispatch and recovery. Soft limit < hard limit < lease duration is enforced;
future long tasks must be split or this configuration increased together.

Delivery is **at least once**. Database fencing prevents stale workers from
replacing results; it cannot undo an external side effect. Product handlers must
make their own writes/side effects idempotent. Redis broker durability is an
operational requirement: broker data loss after outbox publication can strand a
queued job. The default development Redis container has no persistent volume.
Retry delay controls outbox eligibility; an already-delivered duplicate can claim
a newly queued retry before that delay.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/crawls` | Submit a bounded same-origin crawl |
| GET | `/crawls/{crawl_id}` | Crawl configuration and job progress |
| GET | `/crawls/{crawl_id}/pages` | Page metadata, outcomes, links and job status |
| POST | `/jobs` | Create a registered job with optional idempotency key |
| GET | `/jobs` | List jobs |
| GET | `/jobs/{job_id}` | Status, result, error and attempt count |
| POST | `/jobs/{job_id}/cancel` | Atomically cancel a queued job |

Creation, replay and reads return job objects. Reusing an idempotency key with
a different validated type/payload returns 409. Cancellation racing a claim returns
409 if the claim wins; cancelled jobs never execute. Running and terminal jobs
cannot be cancelled. Document/batch routes and the old mutating GET cancel route
have been removed. The list endpoint is unpaginated; add pagination before exposing
large histories to clients.


### Submit a crawl

```bash
curl -X POST http://localhost:8000/crawls \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com/","max_pages":10,"max_depth":3}'
```

Responses use typed Pydantic models. The default page limit is 10, configurable
up to `CRAWL_MAX_PAGES` (hard ceiling 100), and depth is bounded to 0..10. A page
is one normalized discovered URL, including the seed, blocked URLs and permanent
HTTP errors. Redirect hops and robots requests do not consume separate page slots.
The page list is bounded by the crawl's page limit. Internal page jobs are created
by discovery; callers should submit crawls through `/crawls`, not construct page
jobs themselves. A page job must match the page's stored job ID to persist results.

`progress` counts **job** states. `succeeded` includes successfully observed 404s,
non-HTML responses and safety/robots blocks; inspect each page's `outcome`,
`http_status`, `error_kind` and `error`. Timeouts, DNS/transport errors, HTTP
408/425/429 and 5xx use the existing durable retry budget. Exhausted transient
failures have job error history and no final page observation.

A crawl remains `active` and `completion_verified` is always false, even after
all currently known jobs finish. This avoids claiming a completion protocol that
does not exist yet. Crawl submissions have no idempotency key in this chunk;
retrying after a lost HTTP response can create another crawl. Generic `/jobs`
idempotency remains unchanged.

## Crawler safety and boundaries

- Only HTTP/HTTPS; no URL credentials, controls, backslashes or IPv6 zone IDs.
  Traversal and redirects must retain the seed scheme, hostname and effective port.
- Every request resolves and validates **all** DNS answers. Non-public, multicast,
  reserved and local addresses, IPv4-mapped IPv6 and transition/tunneling addresses
  are rejected. A validated IP literal is passed to HTTPX; HTTP Host and TLS SNI
  retain the original host. Certificate verification stays enabled and environment
  proxies are ignored. A client is closed after each hop to avoid cross-host TLS
  pooling. Each hop revalidates; a DNS answer checked by the API is never trusted
  later by the worker. Network egress controls remain useful defense in depth.
- Robots uses Protego's wildcard/allow precedence and the configured bot identity.
  Rules are fetched before each page hop. 404/410 mean no rules, other permanent
  non-2xx outcomes fail closed, and transient failures retry without fetching the
  page. **Sites requiring crawl-delay, request-rate or visit-time are blocked with
  `robots_pacing_required` until shared scheduling exists.** No shared robots cache
  or shared request rate limit is implemented in Day 1.1.
- HTTP requests have operation timeouts and a streaming deadline, a maximum of
  five redirects by default, and bounded body reads (2 MiB HTML, 500 KiB robots).
  DNS resolution uses the system resolver; the enclosing Celery time limits also
  bound worker execution. Requests ask for identity encoding and reject compressed
  responses to avoid decompression bombs. Tests inject DNS answers and a controlled
  HTTP transport; there is no production local-address exemption or safety switch.
- URL identity lowercases scheme/IDNA host, removes default ports and fragments,
  and preserves path case, encoded separators, trailing slashes, query order and
  empty query delimiters. Relative links and the HTML base element are resolved;
  off-origin links are not scheduled. Canonicals are observations, never a reason
  to merge pages or follow a new origin. URL identities are bounded to 2048 UTF-8
  bytes to fit their PostgreSQL uniqueness indexes.
- Metadata extraction uses the standard-library HTMLParser. Links per HTML page
  are capped at 1000 by default. The first discovery determines depth; distributed
  ordering can affect which URLs fill the budget and does not promise shortest paths.

The IP/Host/SNI approach follows [HTTPX's documented extension](https://www.python-httpx.org/advanced/extensions/).
Robots matching uses [Protego](https://github.com/scrapy/protego), without adopting Scrapy.

### Database ownership and concurrency

`crawls` owns `crawl_pages`, each of which has one unique execution job. Links
reference their source page and store the normalized target, including targets
that exceed depth/page budgets. PostgreSQL enforces unique `(crawl_id, url)` and
unique `(source_page_id, target_url)` identities. Initial submission and child
creation use the same transaction-scoped `db.insert_job()` helper as generic jobs.

`JobHandler.persist` is optional, so existing generic handlers keep their original
interface. `finish_attempt()` invokes it only while holding the current job lock,
with the matching unexpired attempt token. Any persistence failure rolls back
observations, links, child pages/jobs/events and completion together; the generic
failure path then records a failed attempt/retry. A stale completion skips the
callback entirely. Network requests may still repeat, as expected for at-least-once
execution, but stale attempts cannot publish crawler state.

The persistence lock order is job -> crawl -> page. Holding the crawl row lock
serializes the page-count check with discovery inserts across workers. Tests cover
concurrent discoveries sharing URLs and enforce the total page cap. This is a total
crawl-size bound, **not** bounded active concurrency or fair distributed scheduling.
No completion transitions are inferred from aggregate counts.

### Day 1.2 remaining work

Shared per-origin request pacing and robots caching; bounded active scheduling and
backpressure; reliable completion/quiescence detection and terminal crawl states;
coordinated retries and cancellation behavior at crawl level. Cross-crawl fairness,
robots timing directives and redirect alias/shortest-depth policies need explicit
coordination decisions. Redis broker durability remains an operational requirement.

## Local development

Python 3.11+; pinned runtime dependencies were originally verified on Python 3.14.3.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env  # only on first setup; preserve any existing .env
# Edit credentials and runtime settings in .env.
docker compose up -d
python -m backend.manage_db init
```

Run these in separate terminals:

```bash
uvicorn backend.main:app --reload
celery -A backend.celery_app.celery_app worker --loglevel=info
python -m backend.dispatcher
```

Use `http://localhost:8000/docs` for the API. `.env.example` lists runtime settings;
process environment variables take precedence over `.env`. Changing Compose
credentials does not change users/passwords in an existing PostgreSQL volume.

## Existing databases and schema setup

API startup performs **no DDL**. Stop API, dispatcher and workers before upgrading,
back up the database, then explicitly run `python -m backend.manage_db init`.
This repeatable setup creates missing generic/crawler tables and indexes and adds
`outbox_events.available_at` for durable retry scheduling. It does not drop or
truncate anything. It is a small explicit additive upgrade, not a migration framework.
Verify nonstandard schema drift separately; `CREATE TABLE IF NOT EXISTS` does not
repair existing column definitions.

Legacy document tables, rows, PDF uploads and previously accepted jobs remain
untouched. Unsupported legacy queued job types will fail through the normal
attempt budget if delivered. Before resuming services, review them and cancel
queued obsolete jobs through the API as appropriate. Historical `failed` jobs
cannot be reliably distinguished from old cancellations and are left unchanged.
The crawler tables are created additively; this command does not backfill legacy jobs.

### Optional development reset — destroys only the named application tables

Use only an expendable development database. Stop all application processes,
inspect `DATABASE_URL`, and back up anything needed first. Reset requires both
an explicit development environment and the exact connected database name:

```bash
APP_ENV=development python -m backend.manage_db reset --confirm-database jobservice
```

This transaction drops the known crawler tables, jobs/attempts/outbox and legacy
batches/documents/document_results tables, then creates the current schema.
Unexpected dependencies cause rollback (`CASCADE` is never used). Other tables,
files and Docker volumes are not removed. Never run this against production;
`APP_ENV` is an operator guard, not proof a database is disposable. No startup
path invokes reset. A real migration tool can be introduced when crawler schema
changes require it.

## Tests

```bash
python -m pytest -q
# Explicit test database; each test creates/drops its own randomly named schema.
TEST_DATABASE_URL=postgresql://user:password@localhost:5432/testdb python -m pytest -q
```

Without `TEST_DATABASE_URL`, PostgreSQL integration tests skip; they never fall
back to the application's `DATABASE_URL`. The test role needs schema creation
permission. Tests cover validation, API compatibility changes, failure/soft timeout
handling, idempotency, transaction rollback, concurrent claims/cancellation,
redelivery, exhausted retries, stale worker fencing, legacy recovery, delayed
outbox publishing, broker failures and repeatable non-destructive initialization.
Crawler tests cover atomic submission/discovery, metadata extraction, duplicate URLs,
public-IP pinning, rebinding, redirects, robots, timeouts/size limits, stale results
and concurrent page caps. The simulation/failure handlers exist only in tests.
An optional process test runs a real Celery worker, including a transient handler
failure and deliberate child-process loss. Another real worker crawls the controlled
interconnected fixture site through a test-only transport, with production safety
checks enabled. Use a disposable Redis instance and
set both broker variables (the test never flushes Redis):

```bash
TEST_DATABASE_URL=postgresql://user:password@localhost:55439/testdb \
TEST_BROKER_URL=redis://localhost:56389/0 \
CELERY_BROKER_URL=redis://localhost:56389/0 python -m pytest -q
```

## Layout

- `backend/routes/jobs.py`, `models.py`: generic API and handler validation
- `backend/db.py`, `schema.sql`, `manage_db.py`: persistence and explicit schema tools
- `backend/job_state.py`: atomic claims, completions, retries and recovery
- `backend/tasks.py`, `celery_app.py`, `dispatcher.py`: delivery and execution
- `backend/handlers.py`: registered page handler and optional persistence callback
- `backend/crawler/`: URL safety, HTTP/robots, HTML parsing, typed models and persistence
- `backend/routes/crawls.py`: typed crawler API
- `backend/config.py`: environment configuration
- `tests/`: regression tests; no production demonstration handlers
