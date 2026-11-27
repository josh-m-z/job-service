from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import psycopg
import pytest

from backend import db, dispatcher, job_state, tasks
from backend.handlers import HANDLERS, JobHandler

pytestmark = pytest.mark.integration


def scalar(database, statement, args=()):
    with database() as connection:
        return connection.execute(statement, args).fetchone()[0]


def expire(database, job_id):
    with database() as connection:
        connection.execute("UPDATE jobs SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE id = %s", (job_id,))


def make_due(database):
    with database() as connection:
        connection.execute("UPDATE outbox_events SET available_at = NOW()")


def test_create_is_atomic_and_idempotency_is_unique(database):
    job = db.create_job("test_only", {"x": 1}, "same")
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.create_job("test_only", {"x": 1}, "same")
    assert db.get_job_by_idempotency_key("same") == job
    assert scalar(database, "SELECT count(*) FROM jobs") == 1
    assert scalar(database, "SELECT count(*) FROM outbox_events") == 1
    with database() as connection:
        connection.execute("ALTER TABLE outbox_events ADD CONSTRAINT reject_insert CHECK (FALSE) NOT VALID")
    with pytest.raises(psycopg.errors.CheckViolation):
        db.create_job("test_only", {})
    assert scalar(database, "SELECT count(*) FROM jobs") == 1


def test_claim_attempt_rollback_and_concurrent_delivery(database):
    job = db.create_job("test_only", {})
    with database() as connection:
        connection.execute("ALTER TABLE job_attempts ADD CONSTRAINT reject_attempt CHECK (attempt_number < 1)")
    with pytest.raises(psycopg.errors.CheckViolation):
        job_state.claim_job(job["id"])
    assert db.find_job(job["id"])["status"] == "queued"
    assert db.find_job(job["id"])["attempt_count"] == 0
    with database() as connection:
        connection.execute("ALTER TABLE job_attempts DROP CONSTRAINT reject_attempt")
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(job_state.claim_job, [job["id"], job["id"]]))
    assert sum(a is not None for a in attempts) == 1
    assert scalar(database, "SELECT count(*) FROM job_attempts") == 1


def test_success_and_terminal_duplicate(database, test_handler):
    job = db.create_job("test_only", {"answer": 42})
    tasks.execute_job.run(str(job["id"]))
    tasks.execute_job.run(str(job["id"]))
    result = db.find_job(job["id"])
    assert result["status"] == "succeeded" and result["result"] == {"answer": 42}
    assert result["attempt_count"] == 1
    assert scalar(database, "SELECT status FROM job_attempts") == "succeeded"


def test_failure_then_success_and_exhaustion(database, monkeypatch, test_handler):
    execute = Mock(side_effect=[RuntimeError("temporary"), {"ok": True}])
    monkeypatch.setitem(HANDLERS, "test_only", JobHandler(lambda p: p, execute))
    job = db.create_job("test_only", {})
    tasks.execute_job.run(str(job["id"]))
    assert db.find_job(job["id"])["status"] == "queued"
    assert scalar(database, "SELECT count(*) FROM outbox_events WHERE available_at > NOW()") == 1
    tasks.execute_job.run(str(job["id"]))
    assert db.find_job(job["id"])["status"] == "succeeded"
    execute.side_effect = RuntimeError("permanent failure")
    other = db.create_job("test_only", {})
    with database() as connection:
        connection.execute("UPDATE jobs SET max_attempts = 1 WHERE id = %s", (other["id"],))
    tasks.execute_job.run(str(other["id"]))
    assert db.find_job(other["id"])["status"] == "failed"
    assert scalar(database, "SELECT count(*) FROM outbox_events WHERE job_id = %s", (other["id"],)) == 1


def test_retry_transition_rolls_back_if_event_insert_fails(database):
    job = db.create_job("test_only", {})
    attempt = job_state.claim_job(job["id"])
    with database() as connection:
        connection.execute("ALTER TABLE outbox_events ADD CONSTRAINT reject_retry CHECK (FALSE) NOT VALID")
    with pytest.raises(psycopg.errors.CheckViolation):
        job_state.finish_attempt(attempt, error="failure")
    assert db.find_job(job["id"])["status"] == "running"
    assert scalar(database, "SELECT status FROM job_attempts") == "running"


def test_cancellation_and_claim_race(database):
    for _ in range(5):
        job = db.create_job("test_only", {})
        with ThreadPoolExecutor(max_workers=2) as pool:
            claim = pool.submit(job_state.claim_job, job["id"])
            cancel = pool.submit(db.cancel_job, job["id"])
            attempt, cancelled = claim.result(), cancel.result()
        assert (attempt is None) == (cancelled is not None)
        assert db.find_job(job["id"])["status"] in {"running", "cancelled"}
        if cancelled:
            assert job_state.claim_job(job["id"]) is None


def test_redelivery_does_not_interrupt_live_attempt(database):
    job = db.create_job("test_only", {})
    attempt = job_state.claim_job(job["id"])
    tasks.execute_job.apply(args=[str(job["id"])], delivery_info={"redelivered": True}).get()
    assert db.find_job(job["id"])["attempt_count"] == 1
    assert job_state.finish_attempt(attempt, result={"ok": True})


def test_recovery_and_stale_worker_fencing(database):
    job = db.create_job("test_only", {})
    old = job_state.claim_job(job["id"])
    expire(database, job["id"])
    assert not job_state.finish_attempt(old, result="too late")
    assert job_state.recover_stale_jobs() == 1
    assert job_state.recover_stale_jobs() == 0
    new = job_state.claim_job(job["id"])
    assert new.number == 2
    assert not job_state.finish_attempt(old, error="stale")
    assert job_state.finish_attempt(new, result="new result")
    assert db.find_job(job["id"])["result"] == "new result"
    assert scalar(database, "SELECT status FROM job_attempts WHERE id = %s", (old.attempt_id,)) == "failed"


def test_recovery_exhaustion_and_legacy_missing_attempt(database):
    job = db.create_job("test_only", {})
    with database() as connection:
        connection.execute("UPDATE jobs SET status = 'running', attempt_count = max_attempts WHERE id = %s", (job["id"],))
    assert job_state.recover_stale_jobs() == 1
    assert db.find_job(job["id"])["status"] == "failed"
    assert scalar(database, "SELECT count(*) FROM outbox_events") == 1
    legacy = db.create_job("test_only", {})
    with database() as connection:
        connection.execute("UPDATE jobs SET status = 'running' WHERE id = %s", (legacy["id"],))
    assert job_state.recover_stale_jobs() == 1
    assert job_state.claim_job(legacy["id"]).number == 1


def test_publisher_failure_and_delayed_events(database, monkeypatch):
    job = db.create_job("test_only", {})
    publish = Mock(side_effect=RuntimeError("broker down"))
    monkeypatch.setattr(dispatcher.execute_job, "apply_async", publish)
    with pytest.raises(RuntimeError):
        dispatcher.publish_next_event()
    assert not scalar(database, "SELECT published FROM outbox_events")
    publish.side_effect = None
    assert dispatcher.publish_next_event()
    assert not dispatcher.publish_next_event()
    attempt = job_state.claim_job(job["id"])
    job_state.finish_attempt(attempt, error="temporary")
    assert not dispatcher.publish_next_event()
    make_due(database)
    assert dispatcher.publish_next_event()


def test_duplicate_publish_is_safe(database, monkeypatch, test_handler):
    job = db.create_job("test_only", {"value": 1})
    monkeypatch.setattr(dispatcher.execute_job, "apply_async", lambda args, **kw: tasks.execute_job.run(*args))
    assert dispatcher.publish_next_event()
    with database() as connection:
        connection.execute("UPDATE outbox_events SET published = FALSE")
    assert dispatcher.publish_next_event()
    assert db.find_job(job["id"])["attempt_count"] == 1


def test_schema_init_is_repeatable_and_preserves_legacy_data(database):
    job = db.create_job("test_only", {})
    with database() as connection:
        connection.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO documents VALUES (1)")
        connection.execute("ALTER TABLE outbox_events DROP COLUMN available_at")
    db.initialize_database()
    db.initialize_database()
    assert db.find_job(job["id"]) is not None
    assert scalar(database, "SELECT count(*) FROM documents") == 1
    assert scalar(database, "SELECT available_at IS NOT NULL FROM outbox_events")


def test_reset_recreates_only_known_tables(database, monkeypatch):
    from backend import manage_db
    job = db.create_job("test_only", {})
    job_state.claim_job(job["id"])
    with database() as connection:
        name = connection.execute("SELECT current_database()").fetchone()[0]
        connection.execute("CREATE TABLE keep_me (id INTEGER)")
        connection.execute("INSERT INTO keep_me VALUES (1)")
        connection.execute("CREATE TABLE batches (id INTEGER PRIMARY KEY)")
        connection.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY, batch_id INTEGER REFERENCES batches)")
        connection.execute("CREATE TABLE document_results (id INTEGER REFERENCES documents)")
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setattr("sys.argv", ["manage_db", "reset", "--confirm-database", name])
    manage_db.main()
    assert scalar(database, "SELECT count(*) FROM jobs") == 0
    assert scalar(database, "SELECT count(*) FROM keep_me") == 1
    assert db.create_job("test_only", {})["status"] == "queued"


def test_reset_rolls_back_on_unexpected_dependencies(database, monkeypatch):
    from backend import manage_db
    job = db.create_job("test_only", {})
    with database() as connection:
        name = connection.execute("SELECT current_database()").fetchone()[0]
        connection.execute("CREATE TABLE future_product (job_id UUID REFERENCES jobs)")
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setattr("sys.argv", ["manage_db", "reset", "--confirm-database", name])
    with pytest.raises(psycopg.errors.DependentObjectsStillExist):
        manage_db.main()
    assert db.find_job(job["id"]) is not None
    assert scalar(database, "SELECT count(*) FROM outbox_events") == 1


def test_concurrent_dispatchers_publish_different_events(database, monkeypatch):
    from threading import Barrier
    db.create_job("test_only", {})
    db.create_job("test_only", {})
    barrier = Barrier(2)
    published = []

    def publish(args, **kwargs):
        published.append(args[0])
        barrier.wait(timeout=5)

    monkeypatch.setattr(dispatcher.execute_job, "apply_async", publish)
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(dispatcher.publish_next_event) for _ in range(2)]
        assert all(call.result() for call in calls)
    assert len(set(published)) == 2
    assert scalar(database, "SELECT count(*) FROM outbox_events WHERE published") == 2
