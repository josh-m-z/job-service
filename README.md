# Distributed Website Auditing Platform — job infrastructure

FastAPI, PostgreSQL, Redis and Celery provide the execution foundation for a future
website auditing platform. Crawling, page processing, audit reports and their
schema are deliberately not implemented. No production job types are currently
registered, so `POST /jobs` rejects every type until product handlers are added.

## Execution

1. API validation uses `backend/handlers.py`. Each future handler supplies payload
   validation and execution; register it in every API/worker process.
2. Job creation and its outbox event commit in one PostgreSQL transaction.
3. The dispatcher locks an eligible outbox row, publishes to Redis, and marks it
   published only after broker acceptance. Multiple dispatchers use `SKIP LOCKED`.
4. Celery locks the job and commits its running state, lease, attempt counter and
   attempt record together. Transient database failures before a claim reject and
   requeue the broker delivery. Duplicate deliveries for running/terminal jobs do nothing.
5. Completion updates both the job and attempt in one transaction. Failed attempts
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
This repeatable setup creates missing generic tables/indexes and adds
`outbox_events.available_at` for durable retry scheduling. It does not drop or
truncate anything. It is a small explicit additive upgrade, not a migration framework.
Verify nonstandard schema drift separately; `CREATE TABLE IF NOT EXISTS` does not
repair existing column definitions.

Legacy document tables, rows, PDF uploads and previously accepted jobs remain
untouched. Unsupported legacy queued job types will fail through the normal
attempt budget if delivered. Before resuming services, review them and cancel
queued obsolete jobs through the API as appropriate. Historical `failed` jobs
cannot be reliably distinguished from old cancellations and are left unchanged.
Future crawler tables and migrations should be added separately.

### Optional development reset — destroys only the named application tables

Use only an expendable development database. Stop all application processes,
inspect `DATABASE_URL`, and back up anything needed first. Reset requires both
an explicit development environment and the exact connected database name:

```bash
APP_ENV=development python -m backend.manage_db reset --confirm-database jobservice
```

This transaction drops the known jobs/attempts/outbox and legacy
batches/documents/document_results tables, then creates the generic schema.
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
The simulation/failure handlers exist only in tests. An optional process test runs a real Celery worker, including a transient handler
failure and deliberate child-process loss. Use a disposable Redis instance and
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
- `backend/handlers.py`: future crawler integration boundary
- `backend/config.py`: environment configuration
- `tests/`: regression tests; no production demonstration handlers
