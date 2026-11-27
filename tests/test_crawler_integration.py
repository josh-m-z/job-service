from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import psycopg
import pytest

from backend import db, job_state, tasks
from backend.crawler import handler, network, store
from backend.crawler.models import CrawlCreate
from backend.main import app
from tests.site_fixture import configure

pytestmark = pytest.mark.integration


@pytest.fixture
def site(monkeypatch):
    return configure(monkeypatch)


def submit(**kwargs):
    return store.create_crawl(CrawlCreate(url="https://crawl.test/", **kwargs))


def drain(crawl_id):
    # Deterministic worker execution: Celery task body + real database transitions.
    for _ in range(20):
        queued = [p for p in store.get_pages(crawl_id) if p["status"] == "queued"]
        if not queued:
            return
        for page in queued:
            tasks.execute_job.run(str(page["job_id"]))
    pytest.fail("Fixture did not drain within its bounded job budget")


def scalar(database, statement):
    with database() as connection:
        return connection.execute(statement).fetchone()[0]


def test_submission_api_and_atomic_rollback(database, site):
    with TestClient(app) as client:
        response = client.post("/crawls", json={"url": "https://crawl.test/#top", "max_pages": 5})
        assert response.status_code == 201
        crawl = response.json()
        assert crawl["seed_url"] == "https://crawl.test/"
        assert crawl["progress"] == {"discovered": 1, "queued": 1, "running": 0, "succeeded": 0, "failed": 0, "cancelled": 0}
        assert crawl["completion_verified"] is False
        assert client.get(f"/crawls/{crawl['id']}/pages").status_code == 200

        assert client.get(f"/crawls/{uuid4()}").status_code == 404
        for bad in ({"url": "file:///etc/passwd"}, {"url": "https://127.0.0.1/"},
                    {"url": "https://crawl.test/", "max_pages": 101},
                    {"url": "https://crawl.test/", "max_pages": True}):
            assert client.post("/crawls", json=bad).status_code == 422
    with database() as connection:
        connection.execute("ALTER TABLE outbox_events ADD CONSTRAINT reject_event CHECK (FALSE) NOT VALID")
    with pytest.raises(psycopg.errors.CheckViolation):
        submit()
    for table in ("crawls", "crawl_pages", "jobs", "outbox_events"):
        assert scalar(database, f"SELECT count(*) FROM {table}") == 1


def test_interconnected_site_metadata_links_and_duplicates(database, site):
    crawl_id = submit()
    drain(crawl_id)
    pages = store.get_pages(crawl_id)
    by_url = {p["url"]: p for p in pages}
    assert len(pages) == 4
    home = by_url["https://crawl.test/"]
    assert home["title"] == "Test Home"
    assert home["meta_description"] == "Home description"
    assert home["canonical_url"] == "https://crawl.test/"
    assert home["http_status"] == 200
    with TestClient(app) as client:
        observations = client.get(f"/crawls/{crawl_id}/pages").json()
        assert any(p["title"] == "Test Home" and len(p["links"]) == 3 for p in observations)
    assert home["processed_attempt_id"] is not None
    assert by_url["https://crawl.test/private"]["outcome"] == "blocked"
    assert "/private" not in site
    assert scalar(database, "SELECT count(*) FROM crawl_links") == 6
    assert scalar(database, "SELECT count(*) FROM jobs") == 4
    assert scalar(database, "SELECT count(*) FROM outbox_events") == 4
    assert all(p["attempt_count"] == 1 for p in pages)
    tasks.execute_job.run(str(home["job_id"]))
    assert store.get_crawl(crawl_id)["progress"]["succeeded"] == 4
    assert store.get_crawl(crawl_id)["status"] == "active"  # Completion deliberately unverified.
    assert scalar(database, "SELECT count(*) FROM job_attempts") == 4
    with database() as connection:
        with pytest.raises(psycopg.errors.UniqueViolation):
            # Independent SQL writers still cannot create a duplicate URL.
            connection.execute("UPDATE crawl_pages SET url = %s WHERE id = %s",
                               (home["url"], by_url["https://crawl.test/about"]["id"]))


def test_page_and_depth_limits(database, site):
    crawl_id = submit(max_pages=2)
    drain(crawl_id)
    assert len(store.get_pages(crawl_id)) == 2
    assert store.get_crawl(crawl_id)["limit_reached"] is True
    depth_zero = submit(max_depth=0)
    drain(depth_zero)
    assert len(store.get_pages(depth_zero)) == 1


def test_child_discovery_rolls_back_with_completion(database, site):
    crawl_id = submit()
    page = store.get_pages(crawl_id)[0]
    attempt = job_state.claim_job(page["job_id"])
    result = handler.process_page(attempt.payload)
    with database() as connection:
        connection.execute("ALTER TABLE outbox_events ADD CONSTRAINT reject_child CHECK (FALSE) NOT VALID")
    with pytest.raises(psycopg.errors.CheckViolation):
        job_state.finish_attempt(attempt, result=result, persist=store.persist_page)
    assert store.get_pages(crawl_id)[0]["processed_at"] is None
    assert db.find_job(page["job_id"])["status"] == "running"
    assert scalar(database, "SELECT count(*) FROM crawl_pages") == 1
    assert scalar(database, "SELECT count(*) FROM crawl_links") == 0


def test_stale_attempt_cannot_persist_or_discover(database, site):
    crawl_id = submit()
    page = store.get_pages(crawl_id)[0]
    old = job_state.claim_job(page["job_id"])
    old_result = handler.process_page(old.payload)
    with database() as connection:
        connection.execute("UPDATE jobs SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE id = %s", (old.job_id,))
    assert not job_state.finish_attempt(old, result=old_result, persist=store.persist_page)
    assert len(store.get_pages(crawl_id)) == 1
    assert job_state.recover_stale_jobs() == 1
    new = job_state.claim_job(page["job_id"])
    assert job_state.finish_attempt(new, result=dict(old_result, title="New title"), persist=store.persist_page)
    assert not job_state.finish_attempt(old, result=old_result, persist=store.persist_page)
    home = next(p for p in store.get_pages(crawl_id) if p["id"] == page["id"])
    assert home["title"] == "New title"
    assert home["processed_attempt_id"] == new.attempt_id


def test_concurrent_discovery_enforces_hard_cap(database, site):
    crawl_id = submit(max_pages=4)
    seed = store.get_pages(crawl_id)[0]
    attempt = job_state.claim_job(seed["job_id"])
    result = {"outcome": "html", "links": ["https://crawl.test/a", "https://crawl.test/b"]}
    job_state.finish_attempt(attempt, result=result, persist=store.persist_page)
    children = [p for p in store.get_pages(crawl_id) if p["depth"] == 1]
    attempts = [job_state.claim_job(p["job_id"]) for p in children]
    discovery = {"outcome": "html", "links": ["https://crawl.test/shared", "https://crawl.test/extra"]}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(job_state.finish_attempt, a, result=discovery, persist=store.persist_page) for a in attempts]
        assert all(f.result() for f in futures)
    assert len(store.get_pages(crawl_id)) == 4
    assert scalar(database, "SELECT count(*) FROM jobs") == 4
    assert scalar(database, "SELECT count(*) FROM outbox_events") == 4


@pytest.mark.parametrize("mode", ["timeout", "temporary_http", "permanent_http", "non_html", "redirect"])
def test_page_failure_classification(database, site, monkeypatch, mode):
    def serve(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if mode == "timeout":
            raise httpx.ReadTimeout("fixture timeout")
        status = {"temporary_http": 503, "permanent_http": 404, "non_html": 200, "redirect": 302}[mode]
        headers = {"content-type": "application/pdf"} if mode == "non_html" else {"location": "http://127.0.0.1/"}
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(b""))
    monkeypatch.setattr(handler, "SafeHTTP", lambda: network.SafeHTTP(httpx.MockTransport(serve)))
    crawl_id = submit()
    page = store.get_pages(crawl_id)[0]
    tasks.execute_job.run(str(page["job_id"]))
    current = store.get_pages(crawl_id)[0]
    if mode in {"timeout", "temporary_http"}:
        assert current["status"] == "queued"
        assert current["outcome"] is None
        assert current["error"]
        assert scalar(database, "SELECT count(*) FROM outbox_events") == 2
    else:
        assert current["status"] == "succeeded"
        assert current["outcome"] == {"permanent_http": "http_error", "non_html": "non_html", "redirect": "blocked"}[mode]
        if mode == "permanent_http":
            assert current["http_status"] == 404
