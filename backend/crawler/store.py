"""Crawler persistence; discovery and job creation always share a transaction."""
from uuid import UUID, uuid4

from psycopg import Cursor
from psycopg.rows import dict_row

from backend import db
from backend.crawler.models import CrawlCreate
from backend.job_state import Attempt
from backend.crawler.urls import origin


def _insert_page(cursor: Cursor, crawl_id: UUID, url: str, depth: int) -> UUID:
    page_id = uuid4()
    job_id = db.insert_job(cursor, "process_page", {"page_id": str(page_id)})
    cursor.execute(
        """INSERT INTO crawl_pages (id, crawl_id, job_id, url, depth)
        VALUES (%s, %s, %s, %s, %s)""", (page_id, crawl_id, job_id, url, depth)
    )
    return page_id


def create_crawl(request: CrawlCreate) -> UUID:
    crawl_id = uuid4()
    with db.get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO crawls (id, seed_url, origin, max_pages, max_depth)
                VALUES (%s, %s, %s, %s, %s)""",
                (crawl_id, request.url, origin(request.url), request.max_pages, request.max_depth),
            )
            _insert_page(cursor, crawl_id, request.url, 0)
    return crawl_id


def get_crawl(crawl_id: UUID) -> dict | None:
    with db.get_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """SELECT c.*, count(p.id)::int AS discovered,
                count(*) FILTER (WHERE j.status = 'queued')::int AS queued,
                count(*) FILTER (WHERE j.status = 'running')::int AS running,
                count(*) FILTER (WHERE j.status = 'succeeded')::int AS succeeded,
                count(*) FILTER (WHERE j.status = 'failed')::int AS failed,
                count(*) FILTER (WHERE j.status = 'cancelled')::int AS cancelled
                FROM crawls c LEFT JOIN crawl_pages p ON p.crawl_id = c.id
                LEFT JOIN jobs j ON j.id = p.job_id WHERE c.id = %s GROUP BY c.id""", (crawl_id,)
            )
            row = cursor.fetchone()
            if row is None:
                return None
            row["progress"] = {key: row.pop(key) for key in
                               ("discovered", "queued", "running", "succeeded", "failed", "cancelled")}
            row["limit_reached"] = row["progress"]["discovered"] >= row["max_pages"]
            row["completion_verified"] = False
            return row


def get_pages(crawl_id: UUID) -> list[dict]:
    with db.get_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """SELECT p.*, j.status, j.attempt_count, COALESCE(p.error, j.last_error) AS error,
                COALESCE((SELECT array_agg(l.target_url ORDER BY l.target_url)
                          FROM crawl_links l WHERE l.source_page_id = p.id), ARRAY[]::text[]) AS links
                FROM crawl_pages p JOIN jobs j ON j.id = p.job_id
                WHERE p.crawl_id = %s ORDER BY p.created_at, p.id""", (crawl_id,)
            )
            return cursor.fetchall()


def get_page_context(page_id: UUID) -> dict:
    with db.get_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """SELECT p.*, c.origin FROM crawl_pages p JOIN crawls c ON c.id = p.crawl_id
                WHERE p.id = %s""", (page_id,)
            )
            row = cursor.fetchone()
            if row is None:
                raise ValueError("Page not found")
            return row


def persist_page(cursor: Cursor, attempt: Attempt, result: dict) -> None:
    """Called only inside finish_attempt's locked, ownership-checked transaction.

    Lock order is job -> crawl -> page. The crawl lock serializes total-page
    budgeting and discovery deduplication across workers. Network I/O is finished.
    """
    page_id = UUID(attempt.payload["page_id"])
    cursor.execute(
        """SELECT p.crawl_id, p.depth, c.max_pages, c.max_depth FROM crawl_pages p
        JOIN crawls c ON c.id = p.crawl_id WHERE p.id = %s AND p.job_id = %s
        FOR UPDATE OF c""", (page_id, attempt.job_id)
    )
    row = cursor.fetchone()
    if row is None:
        raise ValueError("Page does not belong to this execution job")
    crawl_id, depth, max_pages, max_depth = row
    cursor.execute(
        """UPDATE crawl_pages SET outcome = %s, final_url = %s, http_status = %s,
        title = %s, meta_description = %s, canonical_url = %s, error_kind = %s, error = %s,
        processed_attempt_id = %s, processed_at = NOW() WHERE id = %s""",
        (result["outcome"], result.get("final_url"), result.get("http_status"), result.get("title"),
         result.get("meta_description"), result.get("canonical_url"), result.get("error_kind"),
         result.get("error"), attempt.attempt_id, page_id),
    )
    cursor.execute("SELECT count(*) FROM crawl_pages WHERE crawl_id = %s", (crawl_id,))
    count = cursor.fetchone()[0]
    for url in result.get("links", []):
        cursor.execute(
            "INSERT INTO crawl_links (source_page_id, target_url) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (page_id, url),
        )
        if count >= max_pages or depth >= max_depth:
            continue
        cursor.execute("SELECT id FROM crawl_pages WHERE crawl_id = %s AND url = %s", (crawl_id, url))
        if cursor.fetchone() is None:
            _insert_page(cursor, crawl_id, url, depth + 1)
            count += 1
