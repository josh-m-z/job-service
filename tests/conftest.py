import os
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest

from backend import db, dispatcher, job_state, manage_db
from backend.handlers import HANDLERS, JobHandler


@pytest.fixture
def test_handler(monkeypatch):
    monkeypatch.setitem(HANDLERS, "test_only", JobHandler(lambda payload: payload, lambda payload: payload))


@pytest.fixture
def database(monkeypatch):
    """Never use DATABASE_URL implicitly or touch the application's tables."""
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run isolated PostgreSQL integration tests")
    schema = "job_test_" + uuid4().hex
    with psycopg.connect(url) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

    def connect():
        return psycopg.connect(url, options=f"-csearch_path={schema}")

    try:
        for module in (db, dispatcher, job_state, manage_db):
            monkeypatch.setattr(module, "get_connection", connect)
        db.initialize_database()
        yield connect
    finally:
        with psycopg.connect(url) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
