from celery import Celery

from backend.config import settings

celery_app = Celery("job-service", broker=settings.broker_url, include=["backend.tasks"])
celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_transport_options={"visibility_timeout": settings.visibility_timeout},
    broker_connection_retry_on_startup=True,
)
