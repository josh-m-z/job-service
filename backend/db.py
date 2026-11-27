from pathlib import Path
from typing import LiteralString, cast
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from backend.config import settings

JOB_COLUMNS = "id, job_type, payload, status, created_at, idempotency_key, attempt_count, max_attempts, result, last_error"


def get_connection():
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL is not set")
    return psycopg.connect(settings.database_url)


def initialize_database():
    """Explicit, additive setup; never drops existing data or legacy tables."""
    schema = Path(__file__).with_name("schema.sql").read_text()
    with get_connection() as connection:
        connection.execute(cast(LiteralString, schema))


def insert_job(cursor, job_type, payload, idempotency_key=None):
    """Insert a job and delivery event using the caller's transaction."""
    job_id = uuid4()
    cursor.execute(
        """INSERT INTO jobs (id, job_type, payload, status, idempotency_key, max_attempts)
        VALUES (%s, %s, %s, 'queued', %s, %s)""",
        (job_id, job_type, Jsonb(payload), idempotency_key, settings.max_attempts),
    )
    cursor.execute("INSERT INTO outbox_events (id, job_id) VALUES (%s, %s)", (uuid4(), job_id))
    return job_id


def create_job(job_type, payload, idempotency_key=None):
    with get_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            job_id = insert_job(cursor, job_type, payload, idempotency_key)
            cursor.execute(f"SELECT {JOB_COLUMNS} FROM jobs WHERE id = %s", (job_id,))
            return cursor.fetchone()


def find_job(job_id):
    with get_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(f"SELECT {JOB_COLUMNS} FROM jobs WHERE id = %s", (job_id,))
            return cursor.fetchone()


def get_job_by_idempotency_key(key):
    with get_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(f"SELECT {JOB_COLUMNS} FROM jobs WHERE idempotency_key = %s", (key,))
            return cursor.fetchone()


def list_all():
    with get_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(f"SELECT {JOB_COLUMNS} FROM jobs ORDER BY created_at, id")
            return cursor.fetchall()


def cancel_job(job_id):
    with get_connection() as connection:
        return connection.execute(
            """UPDATE jobs SET status = 'cancelled', worker_id = NULL, lease_expires_at = NULL
            WHERE id = %s AND status = 'queued' RETURNING id""", (job_id,)
        ).fetchone()
