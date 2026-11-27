from celery.exceptions import Reject
from psycopg import InterfaceError, OperationalError

from backend.celery_app import celery_app
from backend.config import settings
from backend.handlers import HANDLERS
from backend.job_state import claim_job, finish_attempt


@celery_app.task(
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=settings.soft_time_limit,
    time_limit=settings.time_limit,
)
def execute_job(job_id):
    try:
        attempt = claim_job(job_id)
    except (OperationalError, InterfaceError) as error:
        # No durable attempt exists yet. Retain the broker delivery instead of
        # acknowledging a transient database outage and stranding a queued job.
        raise Reject(str(error), requeue=True) from error
    if attempt is None:
        return
    try:
        handler = HANDLERS[attempt.job_type]
        result = handler.execute(attempt.payload)
        if handler.persist is None:
            finish_attempt(attempt, result=result)
        else:
            finish_attempt(attempt, result=result, persist=handler.persist)
    except Exception as error:
        # Retry state and its delayed outbox event commit together. There is no
        # broker publish between two database transitions to lose accepted work.
        finish_attempt(attempt, error=str(error))
