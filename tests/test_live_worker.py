"""Optional process-level smoke test against explicitly supplied disposable services."""
import os
import subprocess
import sys
import time
from uuid import uuid4

import pytest
from psycopg.conninfo import make_conninfo

from backend import db, dispatcher, job_state
from backend.celery_app import celery_app

pytestmark = pytest.mark.integration

WORKER = '''
import os
from backend.celery_app import celery_app
from backend.db import get_job_by_idempotency_key
from backend.handlers import HANDLERS, JobHandler

def execute(payload):
    count = get_job_by_idempotency_key(payload['key'])['attempt_count']
    if count == 1 and payload.get('lose_worker'):
        os._exit(11)
    if count <= payload.get('fail_first', 0):
        raise RuntimeError('test-only transient failure')
    return {'attempt': count}

HANDLERS['live_test_only'] = JobHandler(lambda payload: payload, execute)
celery_app.worker_main(['worker', '--loglevel=info', '--concurrency=1',
    '--pool=prefork', '--without-gossip', '--without-mingle',
    '--without-heartbeat', '-Q', os.environ['TEST_QUEUE']])
'''


def test_real_worker_delivery_retry_and_process_loss(database, monkeypatch, tmp_path):
    broker = os.getenv("TEST_BROKER_URL")
    if not broker:
        pytest.skip("Set TEST_BROKER_URL to a disposable Redis broker for the process smoke test")
    # Use the isolated schema created by the database fixture in the worker too.
    with database() as connection:
        dsn = make_conninfo(os.environ["TEST_DATABASE_URL"], options=connection.info.options)
    queue = "smoke_" + uuid4().hex
    env = dict(os.environ, DATABASE_URL=dsn, CELERY_BROKER_URL=broker,
               JOB_SOFT_TIME_LIMIT="1", JOB_TIME_LIMIT="2", JOB_LEASE_SECONDS="3",
               JOB_RETRY_DELAY="0", TEST_QUEUE=queue)
    # The test runner must use the explicitly supplied broker before establishing
    # any producer connections. No purge/flush is performed on any broker.
    assert celery_app.conf.broker_url == broker, "Set CELERY_BROKER_URL=$TEST_BROKER_URL for live tests"
    publish = dispatcher.execute_job.apply_async
    monkeypatch.setattr(dispatcher.execute_job, "apply_async",
                        lambda **kwargs: publish(queue=queue, **kwargs))
    with (tmp_path / "worker.log").open("w+") as log:
        worker = subprocess.Popen([sys.executable, "-c", WORKER], env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            for mode in ({}, {"fail_first": 1}, {"lose_worker": True}):
                key = uuid4().hex
                job = db.create_job("live_test_only", dict(mode, key=key), key)
                deadline = time.monotonic() + 40
                while time.monotonic() < deadline:
                    job_state.recover_stale_jobs()
                    # Speed up only this schema's delayed retry events.
                    with database() as connection:
                        connection.execute("UPDATE outbox_events SET available_at = NOW() WHERE NOT published")
                    dispatcher.publish_next_event()
                    current = db.find_job(job["id"])
                    if current["status"] in {"failed", "succeeded"}:
                        break
                    if worker.poll() is not None:
                        pytest.fail("Worker exited unexpectedly")
                    time.sleep(0.1)
                else:
                    log.seek(0)
                    pytest.fail("Worker timed out:\n" + log.read())
                assert current["status"] == "succeeded"
                assert current["attempt_count"] == (2 if mode else 1)
                assert current["result"] == {"attempt": current["attempt_count"]}
        finally:
            worker.terminate()
            try:
                worker.wait(timeout=15)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=5)


def test_real_worker_crawls_controlled_site(database, monkeypatch, tmp_path):
    from backend.crawler import store
    from backend.crawler.models import CrawlCreate
    broker = os.getenv("TEST_BROKER_URL")
    if not broker:
        pytest.skip("Set TEST_BROKER_URL to a disposable Redis broker")
    assert celery_app.conf.broker_url == broker
    with database() as connection:
        dsn = make_conninfo(os.environ["TEST_DATABASE_URL"], options=connection.info.options)
    queue = "crawl_" + uuid4().hex
    env = dict(os.environ, DATABASE_URL=dsn, CELERY_BROKER_URL=broker, TEST_QUEUE=queue)
    publish = dispatcher.execute_job.apply_async
    monkeypatch.setattr(dispatcher.execute_job, "apply_async", lambda **kwargs: publish(queue=queue, **kwargs))
    code = "from tests.site_fixture import configure; configure();\n" + WORKER
    with (tmp_path / "crawler-worker.log").open("w+") as log:
        worker = subprocess.Popen([sys.executable, "-c", code], env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            crawl_id = store.create_crawl(CrawlCreate(url="https://crawl.test/"))
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                dispatcher.publish_next_event()
                progress = store.get_crawl(crawl_id)["progress"]
                if progress["discovered"] == 4 and progress["succeeded"] == 4:
                    break
                time.sleep(0.1)
            else:
                log.seek(0)
                pytest.fail("Crawler worker timed out:\n" + log.read())
            pages = store.get_pages(crawl_id)
            assert all(p["processed_attempt_id"] is not None for p in pages)
            assert {p["title"] for p in pages if p["outcome"] == "html"} == {"Test Home", "About", "Contact"}
            assert len([p for p in pages if p["error_kind"] == "robots_denied"]) == 1
        finally:
            worker.terminate()
            try:
                worker.wait(timeout=15)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=5)
