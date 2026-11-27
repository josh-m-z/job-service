import logging
import time

from backend.config import settings
from backend.db import get_connection
from backend.job_state import recover_stale_jobs
from backend.tasks import execute_job

logger = logging.getLogger(__name__)


def publish_next_event():
    """Serialize publishers per event, acknowledging only after broker acceptance.

    A crash after publishing but before commit can duplicate a delivery. Claims
    and attempt ownership make that safe; this is at-least-once delivery.
    """
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT id, job_id FROM outbox_events
                WHERE published = FALSE AND available_at <= NOW()
                ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED"""
            )
            event = cursor.fetchone()
            if event is None:
                return False
            event_id, job_id = event
            execute_job.apply_async(args=[str(job_id)], retry=False)
            cursor.execute(
                """UPDATE outbox_events SET published = TRUE, published_at = NOW()
                WHERE id = %s""", (event_id,)
            )
            return True


def run_dispatcher():
    while True:
        try:
            recover_stale_jobs()
            if publish_next_event():
                continue
        except Exception:
            logger.exception("Dispatch/recovery failed; will retry")
        time.sleep(settings.dispatcher_poll_seconds)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_dispatcher()
