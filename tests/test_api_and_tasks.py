from unittest.mock import Mock
from uuid import uuid4

from billiard.exceptions import SoftTimeLimitExceeded
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from backend import manage_db, tasks
from backend.config import Settings
from backend.handlers import HANDLERS, JobHandler
from backend.job_state import Attempt
from backend.main import app
from backend.models import JobCreate
from backend.routes import jobs


@pytest.mark.parametrize("job_type", ["simulate_work", "sum_numbers", "fail_then_succeed", "process_document", "crawl"])
def test_unregistered_types_are_rejected(job_type):
    with pytest.raises(ValidationError, match="Unsupported job type"):
        JobCreate(job_type=job_type, payload={})


def test_product_validator_is_used(monkeypatch):
    def validate(payload):
        if "url" not in payload:
            raise ValueError("url required")
        return payload
    monkeypatch.setitem(HANDLERS, "test_only", JobHandler(validate, lambda payload: payload))
    with pytest.raises(ValidationError, match="url required"):
        JobCreate(job_type="test_only", payload={})
    assert JobCreate(job_type="test_only", payload={"url": "example"}).payload == {"url": "example"}


def test_api_surface_and_no_startup_ddl(monkeypatch):
    from backend import db
    monkeypatch.setattr(db, "initialize_database", Mock(side_effect=AssertionError("Unexpected DDL")))
    with TestClient(app) as client:
        paths = client.get("/openapi.json").json()["paths"]
        assert set(paths) == {"/jobs", "/jobs/{job_id}", "/jobs/{job_id}/cancel",
                              "/crawls", "/crawls/{crawl_id}", "/crawls/{crawl_id}/pages"}
        assert set(paths["/jobs/{job_id}/cancel"]) == {"post"}
        assert client.post("/jobs", json={"job_type": "sum_numbers", "payload": {"numbers": [1]}}).status_code == 422


def test_idempotency_replay_returns_job_and_conflict(test_handler, monkeypatch):
    from psycopg.errors import UniqueViolation
    record = {"id": str(uuid4()), "job_type": "test_only", "payload": {"value": 1}}
    monkeypatch.setattr(jobs, "create_job", Mock(side_effect=UniqueViolation()))
    monkeypatch.setattr(jobs, "get_job_by_idempotency_key", lambda key: record)
    with TestClient(app) as client:
        body = {"job_type": "test_only", "payload": {"value": 1}, "idempotency_key": "key"}
        assert client.post("/jobs", json=body).json() == record
        body["payload"] = {"value": 2}
        assert client.post("/jobs", json=body).status_code == 409


def test_cancellation_reports_lost_race(monkeypatch):
    monkeypatch.setattr(jobs, "cancel_job", lambda job_id: None)
    monkeypatch.setattr(jobs, "find_job", lambda job_id: {"status": "running"})
    with TestClient(app) as client:
        assert client.post(f"/jobs/{uuid4()}/cancel").status_code == 409


@pytest.mark.parametrize("failure", [RuntimeError("temporary failure"), SoftTimeLimitExceeded()])
def test_task_records_failure_for_retry(test_handler, monkeypatch, failure):
    attempt = Attempt(uuid4(), uuid4(), "test_only", {}, 1, 3)
    monkeypatch.setattr(tasks, "claim_job", lambda job_id: attempt)
    monkeypatch.setitem(HANDLERS, "test_only", JobHandler(lambda p: p, Mock(side_effect=failure)))
    finish = Mock()
    monkeypatch.setattr(tasks, "finish_attempt", finish)
    tasks.execute_job.run(str(attempt.job_id))
    finish.assert_called_once_with(attempt, error=str(failure))


def test_task_success_and_duplicate_delivery(test_handler, monkeypatch):
    attempt = Attempt(uuid4(), uuid4(), "test_only", {"answer": 42}, 1, 3)
    claim = Mock(side_effect=[attempt, None])
    finish = Mock()
    monkeypatch.setattr(tasks, "claim_job", claim)
    monkeypatch.setattr(tasks, "finish_attempt", finish)
    tasks.execute_job.run(str(attempt.job_id))
    tasks.execute_job.run(str(attempt.job_id))
    finish.assert_called_once_with(attempt, result={"answer": 42})


def test_reset_is_guarded_before_connecting(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setattr("sys.argv", ["manage_db", "reset", "--confirm-database", "production"])
    connect = Mock(side_effect=AssertionError("Must not connect"))
    monkeypatch.setattr(manage_db, "get_connection", connect)
    with pytest.raises(SystemExit) as exc:
        manage_db.main()
    assert exc.value.code == 2
    connect.assert_not_called()


def test_reset_requires_matching_database(monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setattr("sys.argv", ["manage_db", "reset", "--confirm-database", "wrong"])
    connection = Mock()
    connection.execute.return_value.fetchone.return_value = ("actual",)
    context = Mock()
    context.__enter__ = Mock(return_value=connection)
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(manage_db, "get_connection", lambda: context)
    with pytest.raises(SystemExit):
        manage_db.main()
    connection.execute.assert_called_once_with("SELECT current_database()")


@pytest.mark.parametrize("overrides", [dict(time_limit=120), dict(retry_delay=-1), dict(max_attempts=0), dict(visibility_timeout=60)])
def test_invalid_runtime_configuration(overrides):
    with pytest.raises(ValueError):
        Settings(**overrides)


def test_database_outage_before_claim_keeps_delivery(monkeypatch):
    from celery.exceptions import Reject
    from psycopg import OperationalError
    monkeypatch.setattr(tasks, "claim_job", Mock(side_effect=OperationalError("database offline")))
    with pytest.raises(Reject) as exc:
        tasks.execute_job.run(str(uuid4()))
    assert exc.value.requeue is True
