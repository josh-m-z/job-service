# Day 1.1 — Core Crawler Engineering Change Report

Report date: November 27, 2026 (America/New_York).

Implementation branch: `refactor/auditing-infrastructure`.
Implementation snapshot: `92254e7`.

This report archives the complete Day 1.1 implementation report, with file-level
changes, execution flow, decisions, syntax, transaction boundaries, test evidence,
and remaining work. It also includes a confirmed normalization edge case found
while checking the report against the implementation. Saving this report did not
change application code or rerun the database/worker regression suite.

## 1. Delivered functionality and scope

Implemented a working asynchronous crawler using the existing FastAPI,
PostgreSQL/psycopg, Redis, Celery, transactional outbox, atomic claims, attempt
ownership, durable retries, and expired-lease recovery infrastructure.

The crawler accepts a website URL, schedules individual page jobs, checks robots
and destination safety, extracts HTML metadata and internal links, and persists
observations and additional eligible page jobs.

The new endpoints are:

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/crawls` | Submit a bounded same-origin crawl. |
| GET | `/crawls/{crawl_id}` | Return configuration and basic job progress. |
| GET | `/crawls/{crawl_id}/pages` | Return page observations, discovered links and job states. |

The page limit defaults to 10, or a smaller configured ceiling, and cannot exceed
100. Depth defaults to 3 and accepts 0 through 10. The seed consumes a page slot;
blocked URLs and permanent HTTP outcomes also consume slots. Robots requests and
redirect hops do not create separate page records.

No advanced audit reports, exports, frontend, JavaScript rendering, authentication,
proxy rotation, or replacement execution framework were implemented.

**Day 1.1 does not implement reliable crawl completion or shared rate limiting.**
Crawls remain `active`, and `completion_verified` is always false.

## 2. Git history and implementation milestones

| Commit | Message | Scope |
| --- | --- | --- |
| `15c1041` | Preserve reliable jobs and retire document demos | Records the previously uncommitted cleanup foundation separately. Its original 35 tests were verified in an isolated copy before committing. |
| `112a9cb` | Add bounded HTTP fetching and crawler safety policies | URL normalization, public-address checks, IP pinning, redirects, robots, bounded HTTP, HTML parsing, settings, dependencies and targeted tests. |
| `92254e7` | Implement atomic crawl submission and page processing | Crawler schema/API, registered page jobs, fenced persistence, discovery, end-to-end tests, documentation and additional safety coverage. |

Existing Git history was preserved. No commits were pushed. The original
pre-cleanup code remains available on
`checkpoint/before-auditing-cleanup-20261023` at `fad3889`.

The cleanup prerequisite had already been implemented and reviewed in the earlier
conversation; it was not combined into the crawler feature commit. Its removals
were `backend/document_processor.py`, `backend/worker.py`, and
`backend/seed_50k_jobs.py`. The useful state-management responsibilities of the old
worker were retained in the generic job infrastructure. Existing PDF uploads were
not deleted.

## 3. Complete Day 1.1 file inventory

The inventory below is relative to the cleanup foundation, `15c1041`: **12 files
added, 14 modified, and no additional files removed**. Paths link to the repository
source. The archived report itself is a subsequent documentation addition, not
part of that 26-file implementation count.

| File | Change | Description |
| --- | --- | --- |
| [backend/crawler/__init__.py](../../backend/crawler/__init__.py) | Added | Crawler package boundary. |
| [backend/crawler/urls.py](../../backend/crawler/urls.py) | Added | `normalize_url()`, `origin()`, `resolve_addresses()`, `public_addresses()`, `validate_destination()` and `UnsafeURL`. |
| [backend/crawler/network.py](../../backend/crawler/network.py) | Added | `SafeHTTP`, `FetchResponse`, `TransientFetchError`, and structured policy failures; bounded requests, IP pinning, redirects and robots. |
| [backend/crawler/html.py](../../backend/crawler/html.py) | Added | `PageParser` and `extract_html()` for bounded metadata/link extraction. |
| [backend/crawler/models.py](../../backend/crawler/models.py) | Added | Typed crawl requests, progress, responses, page observations and page-job payloads. |
| [backend/crawler/handler.py](../../backend/crawler/handler.py) | Added | `validate_payload()` and `process_page()` for registered page jobs. |
| [backend/crawler/store.py](../../backend/crawler/store.py) | Added | Atomic submission, page/job creation, observations, links, discovery, progress and page-budget enforcement. |
| [backend/routes/crawls.py](../../backend/routes/crawls.py) | Added | `submit_crawl()`, `read_crawl()`, and `read_pages()` with Pydantic response models. |
| [backend/config.py](../../backend/config.py) | Modified | Validated crawler settings, including the hard 100-page ceiling. |
| [backend/db.py](../../backend/db.py) | Modified | Extracted transaction-scoped `insert_job()` for both generic and crawler creation. |
| [backend/handlers.py](../../backend/handlers.py) | Modified | Registered `process_page`; added optional `JobHandler.persist`. |
| [backend/job_state.py](../../backend/job_state.py) | Modified | `finish_attempt()` invokes product persistence inside its ownership-checked completion transaction. |
| [backend/tasks.py](../../backend/tasks.py) | Modified | Connects handler execution to optional persistence while retaining generic failure/retry behavior. |
| [backend/main.py](../../backend/main.py) | Modified | Includes crawler routes. |
| [backend/schema.sql](../../backend/schema.sql) | Modified | Additive `crawls`, `crawl_pages`, and `crawl_links` tables and constraints. |
| [backend/manage_db.py](../../backend/manage_db.py) | Modified | Adds known crawler tables to the existing guarded development reset command. |
| [.env.example](../../.env.example) | Modified | Documents all new crawler runtime settings. |
| [requirements.txt](../../requirements.txt) | Modified | Adds runtime dependencies `httpx==0.28.1` and `protego==0.6.2`. |
| [requirements-dev.txt](../../requirements-dev.txt) | Modified | Removes the duplicate development-only HTTPX declaration. |
| [tests/__init__.py](../../tests/__init__.py) | Added | Makes test fixtures importable by Celery subprocesses. |
| [tests/site_fixture.py](../../tests/site_fixture.py) | Added | Controlled interconnected website and test-only DNS/HTTP transport injection. |
| [tests/test_crawler_network.py](../../tests/test_crawler_network.py) | Added | URL, public-address, rebinding, redirect, robots, timeout, encoding and size tests. |
| [tests/test_crawler_integration.py](../../tests/test_crawler_integration.py) | Added | Atomicity, observations, discovery, duplicates, stale attempts and concurrent page limits. |
| [tests/test_api_and_tasks.py](../../tests/test_api_and_tasks.py) | Modified | Adapts expected API paths while preserving existing regressions. |
| [tests/test_live_worker.py](../../tests/test_live_worker.py) | Modified | Real Celery worker crawls the controlled website; retains generic worker-loss/retry tests. |
| [README.md](../../README.md) | Modified | Setup, architecture, safety, transactions, testing, semantics and deferred work. |

## 4. Complete execution path

1. `backend/routes/crawls.py::submit_crawl()` receives `CrawlCreate`. Pydantic
   validates types, limits and URL syntax. `validate_destination()` checks that
   DNS answers are public destinations. Invalid/prohibited input returns 422;
   seed DNS resolution failure returns 503.
2. `backend/crawler/store.py::create_crawl()` opens a PostgreSQL transaction and
   inserts the crawl. `_insert_page()` creates its seed page using
   `backend/db.py::insert_job()` for the execution job and outbox event. These four
   records commit together.
3. `backend/dispatcher.py::publish_next_event()` publishes the outbox event to
   Redis and marks it published after broker acceptance. The event is locked with
   `FOR UPDATE SKIP LOCKED`, allowing concurrent dispatchers to select other work.
4. Celery invokes `backend/tasks.py::execute_job()`. The existing
   `backend/job_state.py::claim_job()` locks the job and atomically records its
   running state, lease, ownership token, incremented count and attempt row.
5. The registered `JobHandler` invokes
   `backend/crawler/handler.py::process_page()`. It loads durable page context and
   performs network operations outside database transactions.
6. `SafeHTTP.fetch()` restricts traversal to the exact seed origin and checks
   robots before each page hop. `SafeHTTP.request()` resolves and validates every
   DNS answer, connects to a validated IP literal, preserves Host/TLS hostname,
   and applies timeouts and bounded streaming reads.
7. Permanent HTTP outcomes, non-HTML responses and policy blocks produce terminal
   observations. Transient DNS/transport errors, timeouts, HTTP 408/425/429 and
   5xx raise `TransientFetchError` and use the existing job retry budget.
8. `extract_html()` extracts title, meta description, canonical URL and normalized
   same-origin links. Relative URLs and the HTML base element are handled without
   executing scripts or fetching assets.
9. `finish_attempt()` rechecks the job's current unexpired ownership token while
   holding its row lock. Only a matching attempt may invoke `persist_page()`.
10. `persist_page()` verifies that the page belongs to this job, locks the crawl,
    writes the observation and links, and creates new eligible pages with their
    jobs/outbox events within the same transaction. It enforces total page and
    depth limits.
11. That transaction also completes the original job and attempt. Later dispatcher
    passes publish the discovered page jobs. A failure rolls back product writes
    and completion together; generic failure handling then records a failed
    attempt and, when budget remains, a durable retry event.
12. `read_crawl()` returns configuration and aggregate job counts. `read_pages()`
    returns typed page metadata, observations, links and job status.

## 5. Database model and authoritative state

- `crawls` stores seed URL, exact origin, page/depth limits, creation time, and
  the intentionally nonterminal `active` status.
- `crawl_pages` references its crawl and one unique execution job. It stores URL,
  discovery depth, observation fields and the attempt that committed the result.
  PostgreSQL enforces unique `(crawl_id, url)` identities.
- `crawl_links` references its source page and stores normalized targets. Its
  primary key prevents duplicate `(source_page_id, target_url)` links. Links may
  remain recorded even when their targets exceed the scheduling budget.
- Page execution status and attempt counts come from `jobs`; the crawler does
  not maintain a competing copy of that lifecycle.
- URL identity columns are limited to 2048 UTF-8 bytes, keeping their uniqueness
  indexes within practical PostgreSQL B-tree entry sizes.

Schema setup remains explicit and additive through
`python -m backend.manage_db init`; API startup performs no DDL. The existing
reset command still requires `APP_ENV=development` and the exact connected
name, avoids `CASCADE`, and rolls back on unexpected dependencies. No application
reset or migration was executed during implementation or report archival.

## 6. Engineering decisions, alternatives and tradeoffs

| Decision | Rationale | Alternative / tradeoff |
| --- | --- | --- |
| Existing Celery job per page | Retains independent attempts, retries, ownership and recovery. | A crawl-wide loop would reduce job overhead but obscure page-level recovery and durable progress. |
| Optional `JobHandler.persist` callback | Product writes share completion's ownership check and commit. Existing generic handlers keep their original execution interface. | Writing directly from the fetching handler could allow stale results and partially committed children. |
| Transaction-scoped `insert_job()` | Reuses the generic job/outbox invariant from crawler transactions. | Calling the connection-owning `create_job()` would split a logically atomic operation across transactions. |
| PostgreSQL crawl-row lock | Serializes counting and inserting discovered pages, enforcing a hard total-page cap. | Redis counters introduce another coordination source. The lock reduces per-crawl write throughput, acceptable at the initial limit. |
| IP-pinned HTTP connections | Prevents a second hostname lookup from changing the checked destination. | DNS validation followed by ordinary hostname connection is vulnerable to rebinding. |
| New client per hop | Avoids pooling TLS connections across hostname identities when targeting IP literals. | Adds connection/TLS overhead compared with a carefully keyed shared pool. |
| HTTPX and Protego | Maintained HTTP client plus robots wildcard/allow matching, without another crawler framework. | Standard `RobotFileParser` has less complete matching behavior for modern robots conventions. |
| Conservative identity | Intended to retain potentially meaningful path/query distinctions and observe canonicals without merging pages. | Aggressive canonicalization could collapse distinct resources. A confirmed edge case is recorded below. |
| Re-fetch robots for page hops | Avoids introducing a shared cache before coordination exists. | Adds requests; caching and shared pacing are Day 1.2 work. |
| Block requested robots timing | Avoids silently violating crawl-delay, request-rate or visit-time directives. | Those sites cannot be crawled in this chunk; shared scheduling is required. |
| Do not infer completion | Avoids declaring a crawl complete using counts alone. | Status remains `active` even after currently known work drains. |

The IP/Host/SNI mechanism follows the
[HTTPX extension interface](https://www.python-httpx.org/advanced/extensions/).
Robots matching uses [Protego](https://github.com/scrapy/protego), not the Scrapy
execution framework.

## 7. Safety policy and resource limits

- Only HTTP and HTTPS are accepted. URL credentials, controls, backslashes,
  malformed hosts, ambiguous abbreviated numeric hosts and IPv6 zone IDs are
  rejected.
- The seed origin includes scheme, hostname and effective port. Cross-origin
  redirects are blocked, including a change from HTTP to HTTPS; submit the final
  HTTPS origin when appropriate.
- All DNS answers must pass the public-unicast policy. Mixed public/private
  answers are rejected, as are private, loopback, link-local, multicast,
  unspecified, reserved, site-local, IPv4-mapped and specified transition/tunneling
  address forms.
- Each request validates again. The worker never relies on DNS validation done
  during API submission. Connections use an IP literal with the original Host and
  SNI hostname; TLS verification remains enabled. Environment proxies are ignored.
- Robots rules are checked before every page request, including page redirect
  targets. Robots 404/410 permit fetching; other permanent non-2xx responses fail
  closed. Transient robots failures retry without fetching the page.
- Sites requiring robots timing directives are recorded as blocked with
  `robots_pacing_required`. Shared timing is not simulated by per-worker sleeps.
- Default request timeout is 10 seconds, redirect limit 5, HTML body limit 2 MiB,
  robots body limit 500 KiB, and extracted href limit 1000 per page. Settings are
  listed in `.env.example`.
- HTTPX operation timeouts and streaming deadline checks bound HTTP work. System
  DNS resolution is not separately deadline-controlled; the enclosing Celery
  soft/hard time limits bound worker execution.
- Requests ask for identity content encoding and reject compressed responses,
  avoiding unbounded decompression. Compatibility with sites that require
  compressed responses is intentionally limited.
- Test-only resolver and transport injection retain the actual destination,
  robots, redirect and size checks. There is no production setting that allows
  loopback/private destinations just to make tests pass.

Application checks do not replace network egress controls. The deterministic test
suite is not proof against every network deployment or routing configuration.

## 8. Python syntax, libraries and patterns introduced

| Construct | Meaning in this implementation |
| --- | --- |
| `ConfigDict(extra="forbid")` | Rejects unexpected request/payload fields. |
| `Field(..., strict=True)` | Prevents booleans and other coercible values from silently becoming integer crawl limits. |
| `@field_validator("url")` with `@classmethod` | Validates/normalizes one Pydantic field before submission. |
| `Literal[...]` response fields | Enumerates supported status/outcome values and exposes those values in the API schema. |
| `model_validate()` / `model_dump(mode="json")` | Validates the page payload and serializes UUIDs into JSON-compatible strings. |
| `TYPE_CHECKING` / future annotations | Keeps useful callback type hints without a runtime import cycle. |
| `Callable[[Cursor, Attempt, Any], None] \| None` | Optional persistence function receiving the existing transaction cursor, attempt and result. |
| `@dataclass(frozen=True)` | Groups fetch response fields; this was already used by the cleanup foundation for settings/handlers/attempts. |
| `@property` | Exposes decoded `FetchResponse.text` while keeping decoding logic inside the response object. |
| `HTMLParser` callbacks | Parses tags/text through overridden methods without executing page code. |
| HTTPX streaming context managers | Ensures responses/clients close and reads are size-bounded. |
| `dict(result, outcome=..., **observations)` | Combines shared response fields with the extracted observation dictionary. |
| `urllib.parse`, IDNA and `ipaddress` | Resolves relative links, handles hostname identity and classifies network addresses. |
| SQL `FILTER` | Counts each job state in one progress query. |
| SQL `array_agg` | Returns discovered links with each page observation. |
| SQL `ON CONFLICT DO NOTHING` | Deduplicates persisted source/target links. |
| MockTransport, monkeypatch and subprocess fixtures | Tests deterministic HTTP/DNS while exercising actual PostgreSQL and Celery behavior. |

Example callback annotation:

```python
persist: Callable[[Cursor, Attempt, Any], None] | None = None
```

This is an optional function that takes the current cursor, attempt and result,
then returns nothing. The callback performs database work only after ownership
has been checked; `execute()` performs network work before that transaction.

`frozen=True` is shallow immutability: it prevents ordinary field reassignment,
not mutation of a dictionary stored inside a field. Python type hints describe
interfaces; Pydantic performs the request/response validation at runtime.

## 9. Transactions, ownership, concurrency and failure windows

### Atomic boundaries

1. **Submission:** crawl + seed page + job + outbox event commit together.
2. **Claim:** running state + lease/token + incremented count + attempt commit together.
3. **Successful observation:** ownership check + observation + links + new pages +
   their jobs/events + original job/attempt completion commit together.
4. **Failed attempt:** attempt failure + queued/failed job transition + any delayed
   retry event commit together through the existing generic mechanism.
5. **Expired-lease recovery:** interrupted attempt cleanup, job transition and any
   recovery delivery event use the existing durable recovery transaction.

### Ownership and locking

`jobs.worker_id` holds the current attempt UUID, not a process-wide worker ID.
`finish_attempt()` requires the job to be running, that token to match, and its
lease to be unexpired before invoking `persist_page()`. Stale completions skip the
callback entirely and cannot save observations or create children.

The persistence lock order is job -> crawl -> page. The crawl-row lock serializes
discovery counts and inserts. Independent database-connection concurrency tests
cover overlapping discovery and the hard page cap. This establishes the tested
storage invariants; it does not establish an entire distributed crawl coordinator.

### Failure windows and semantics

| Window / condition | Behavior or limitation |
| --- | --- |
| Submission/discovery insertion fails | Entire transaction rolls back; no orphan page/job/event is accepted. |
| Crash after database commit, before publication | Unpublished outbox work remains available to the dispatcher. |
| Crash after publication, before marking published | Duplicate delivery is possible; claims and ownership prevent duplicate durable completion. |
| Worker dies or times out during fetching | Attempts recover through the existing lease/retry mechanisms. |
| Fetch succeeds, worker dies before persistence | A retry may fetch again; no result has committed. |
| Product persistence fails | Observation/child creation/completion roll back together; generic failure handling handles the attempt. |
| An old worker returns after recovery | Its ownership token fails the completion check; no crawler writes occur. |
| API response is lost after submission commit | Resubmission can create another crawl; crawl submission idempotency is not implemented. Generic `/jobs` idempotency is preserved. |
| Redis loses already accepted broker data | Published queued work can be stranded; broker durability remains an operational requirement. |
| Duplicate arrives during a queued retry delay | Existing job semantics allow it to claim before delayed outbox eligibility. |

Delivery remains **at least once**, not exactly once. Network requests may repeat.
No cross-crawl fairness, global request-rate guarantee, bounded active concurrency,
or reliable completion/quiescence protocol is claimed.

## 10. Tests executed and actual results

These are the recorded implementation runs, not new runs performed while saving
this report:

| Check | Actual result |
| --- | --- |
| Cleanup foundation verified separately in a temporary copy | **35 passed**. |
| Full crawler + infrastructure suite with disposable PostgreSQL/Redis and real Celery subprocesses | **106 passed in 19.47 seconds**. |
| Network-policy suite after removing an unused import | **59 passed in 0.08 seconds**. |
| `python3 -m compileall -q backend tests` | Passed. |
| `git diff --check` | Passed. |
| `.venv/bin/python -m pip check` | No broken requirements found. |

The full suite used explicitly supplied `TEST_DATABASE_URL`, `TEST_BROKER_URL`,
and `CELERY_BROKER_URL` pointing to disposable local services on separate ports.
Tests created unique PostgreSQL schemas rather than using the application's
persistent tables. The two task-created containers used temporary storage and
were removed afterward; existing application databases, uploads and Docker volumes
were not modified.

Coverage includes:

- Atomic crawl submission and rollback on outbox failure.
- A controlled interconnected website, successful asynchronous page processing,
  metadata extraction, relative links, HTML base handling and duplicate URLs.
- Page/depth limits and concurrent discoveries enforcing the hard page ceiling.
- Invalid URLs; private, loopback, link-local, site-local and other prohibited
  destinations; mixed DNS answers; and rebinding between checks.
- Pinned IP requests retaining Host/SNI, unsafe redirects, redirect count limits,
  and robots checks before following page redirects.
- Robots allow/disallow/wildcard behavior, timing-policy refusal and HTTP policy.
- Transient HTTP statuses, permanent HTTP outcomes, DNS failures, timeouts,
  streaming deadlines, response limits and unsupported encoding.
- Duplicate execution, stale-attempt fencing, and rollback of observations and
  children when persistence fails.
- Existing generic idempotency, claim/cancellation races, retry rollback,
  concurrent dispatchers, worker loss, recovery and guarded reset behavior.

### What was not verified

PostgreSQL, Redis and Celery were real. Website responses and DNS answers were
controlled fixtures through a test-only HTTP transport. The suite did not exercise
public-site compatibility, a real public TLS handshake, a deployed network-egress
policy, or multi-host distributed scheduling. Host/SNI request configuration and
application destination policy were checked deterministically. Passing tests do
not prove that all URL-normalization edge cases are covered.

## 11. Confirmed normalization limitation found during archival

While checking the report against the saved source, the following no-network
probe was executed:

```python
normalize_url("https://example.com/a?x?")
# Actual: "https://example.com/a?"
# Required conservative behavior: retain the nonempty query "x?".
```

`backend/crawler/urls.py::normalize_url()` identifies an empty query using
`reference.endswith("?")`. That also matches a nonempty query whose final
character happens to be `?`, then clears it. Consequently, the implementation can
merge distinct resources in this edge case. The 106-test implementation suite
did not cover this example.

This is a **confirmed correctness issue**, not a tested guarantee. It needs a
focused normalization fix and regression test before claiming preservation of
arbitrary query strings. The archival request changed documentation only; the
bug was not silently fixed as part of saving the report. Earlier broad statements
about conservative identity should be read with this explicit qualification.

## 12. Five mechanisms to study

1. [store.py::create_crawl()](../../backend/crawler/store.py): how the initial
   crawl, page, job and outbox event share one transaction.
2. [network.py::SafeHTTP.request()](../../backend/crawler/network.py): how DNS
   validation becomes an IP-pinned connection with original Host/SNI and bounds.
3. [handler.py::process_page()](../../backend/crawler/handler.py): how a page
   becomes either an observation or a transient retryable failure.
4. [job_state.py::finish_attempt()](../../backend/job_state.py): where attempt
   ownership authorizes persistence and completion.
5. [store.py::persist_page()](../../backend/crawler/store.py): how observations,
   links, discovery and budgets stay consistent across concurrent workers.

Suggested reading order: models -> routes -> store submission -> task/handler ->
network/HTML -> ownership-checked completion -> discovery persistence.

## 13. Remaining work and Day 1.2 boundaries

- Fix the confirmed query-normalization edge case and add a regression test.
- Implement shared per-origin request pacing and shared robots caching.
- Support robots timing directives through coordinated scheduling rather than
  recording `robots_pacing_required` blocks.
- Bound active scheduling and introduce backpressure/fairness; the current limit
  bounds total pages per crawl, not total concurrency across crawls.
- Implement reliable completion/quiescence detection and terminal crawl states.
- Define crawl-level cancellation and coordinated retry policies.
- Decide redirect alias and shortest-depth policies. Current first discovery
  determines depth; scheduling order can affect which URLs consume the budget.
- Consider crawl-submission idempotency and operational Redis durability.
- Validate real TLS/network behavior and deployment egress policy in a controlled
  environment without disabling application safety checks.

A job's `succeeded` state means an observation was recorded successfully; that can
include a 404, non-HTML content or a safety/robots block. Exhausted transient
failures retain job/attempt error history and have no final page observation.

The implementation is a tested core-crawler vertical slice, not a completed
production distributed auditing platform. The preserved job infrastructure and
atomic crawler persistence provide a foundation for the next chunk, subject to
the explicit correctness issue and coordination limitations above.
