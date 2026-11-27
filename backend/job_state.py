"""Atomic job transitions; PostgreSQL is authoritative, Celery is delivery only."""
from dataclasses import dataclass
from typing import Any, Callable
from uuid import UUID, uuid4

from psycopg import Cursor
from psycopg.types.json import Jsonb

from backend.config import settings
from backend.db import get_connection


@dataclass(frozen=True)
class Attempt:
    job_id: UUID
    attempt_id: UUID
    job_type: str
    payload: dict
    number: int
    max_attempts: int


def claim_job(job_id):
    """Claim and create the attempt in one transaction, including its lease.

    Broker redelivery is not evidence of worker death. Duplicate deliveries for
    running or terminal jobs do nothing; expired leases are recovered separately.
    """
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT job_type, payload, status, attempt_count, max_attempts
                FROM jobs WHERE id = %s FOR UPDATE""", (job_id,)
            )
            row = cursor.fetchone()
            if row is None or row[2] != "queued":
                return None
            job_type, payload, _, count, maximum = row
            if count >= maximum:
                cursor.execute(
                    """UPDATE jobs SET status = 'failed', last_error = 'Attempt limit reached',
                    worker_id = NULL, lease_expires_at = NULL WHERE id = %s""", (job_id,)
                )
                return None
            attempt_id = uuid4()
            cursor.execute(
                """UPDATE jobs SET status = 'running', attempt_count = attempt_count + 1,
                worker_id = %s, lease_expires_at = NOW() + %s * INTERVAL '1 second'
                WHERE id = %s""", (attempt_id, settings.lease_seconds, job_id)
            )
            cursor.execute(
                """INSERT INTO job_attempts (id, job_id, attempt_number)
                VALUES (%s, %s, %s)""", (attempt_id, job_id, count + 1)
            )
            return Attempt(job_id, attempt_id,
                           job_type, payload, count + 1, maximum)


def _enqueue(cursor, job_id, delay):
    cursor.execute(
        """INSERT INTO outbox_events (id, job_id, available_at)
        VALUES (%s, %s, NOW() + %s * INTERVAL '1 second')""",
        (uuid4(), job_id, delay),
    )


def finish_attempt(attempt, *, result=None, error=None,
                   persist: Callable[[Cursor, Attempt, Any], None] | None = None):
    """Finish only the current, unexpired attempt; persist retries with the state.

    worker_id holds the unique attempt ownership token, not a process-wide ID.
    An expired/replaced worker cannot overwrite a newer attempt's result.
    """
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT attempt_count, max_attempts FROM jobs
                WHERE id = %s AND status = 'running' AND worker_id = %s
                AND lease_expires_at > NOW() FOR UPDATE""",
                (attempt.job_id, attempt.attempt_id),
            )
            row = cursor.fetchone()
            if row is None:
                return False
            count, maximum = row
            # Product writes share both the ownership check and completion commit.
            # Never invoke this hook from the unfenced network execution phase.
            if error is None and persist is not None:
                persist(cursor, attempt, result)
            retry = error is not None and count < maximum
            status = "succeeded" if error is None else "queued" if retry else "failed"
            cursor.execute(
                """UPDATE job_attempts SET status = %s, finished_at = NOW(), error = %s
                WHERE id = %s AND status = 'running'""",
                ("succeeded" if error is None else "failed", error, attempt.attempt_id),
            )
            cursor.execute(
                """UPDATE jobs SET status = %s, result = %s, last_error = %s,
                worker_id = NULL, lease_expires_at = NULL WHERE id = %s""",
                (status, Jsonb(result) if error is None else None, error, attempt.job_id),
            )
            if retry:
                _enqueue(cursor, attempt.job_id, settings.retry_delay)
            return True


def recover_stale_jobs():
    """Recover lost deliveries/workers, including legacy claims without attempts."""
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT id, attempt_count, max_attempts FROM jobs
                WHERE status = 'running' AND (lease_expires_at <= NOW() OR lease_expires_at IS NULL)
                ORDER BY lease_expires_at NULLS FIRST LIMIT %s FOR UPDATE SKIP LOCKED""",
                (settings.recovery_batch_size,),
            )
            jobs = cursor.fetchall()
            for job_id, count, maximum in jobs:
                error = "Worker lease expired"
                cursor.execute(
                    """UPDATE job_attempts SET status = 'failed', finished_at = NOW(), error = %s
                    WHERE job_id = %s AND status = 'running'""", (error, job_id)
                )
                retry = count < maximum
                cursor.execute(
                    """UPDATE jobs SET status = %s, last_error = %s, result = NULL,
                    worker_id = NULL, lease_expires_at = NULL WHERE id = %s""",
                    ("queued" if retry else "failed", error, job_id),
                )
                if retry:
                    _enqueue(cursor, job_id, settings.retry_delay)
            return len(jobs)
