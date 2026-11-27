"""Explicit schema setup and guarded, development-only reset."""
import argparse
import os
from pathlib import Path
from typing import LiteralString, cast

from backend.db import get_connection, initialize_database


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "reset"])
    parser.add_argument("--confirm-database", help="Exact development database name for reset")
    args = parser.parse_args()
    if args.action == "init":
        initialize_database()
        return
    if os.getenv("APP_ENV") != "development":
        parser.error("Reset requires APP_ENV=development")
    with get_connection() as connection:
        database = connection.execute("SELECT current_database()").fetchone()[0]
        if not args.confirm_database or args.confirm_database != database:
            parser.error("Reset requires --confirm-database matching the connected database")
        # No CASCADE: unexpected dependencies abort and roll back the whole reset.
        connection.execute("DROP TABLE IF EXISTS crawl_links, crawl_pages, crawls, document_results, documents, batches, outbox_events, job_attempts, jobs")
        connection.execute(cast(LiteralString, Path(__file__).with_name("schema.sql").read_text()))


if __name__ == "__main__":
    main()
