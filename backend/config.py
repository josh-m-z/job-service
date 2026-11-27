"""Environment-based runtime configuration shared by every process."""
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")


@dataclass(frozen=True)
class Settings:
    database_url: str | None = os.getenv("DATABASE_URL")
    broker_url: str = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
    soft_time_limit: int = int(os.getenv("JOB_SOFT_TIME_LIMIT", "60"))
    time_limit: int = int(os.getenv("JOB_TIME_LIMIT", "90"))
    lease_seconds: int = int(os.getenv("JOB_LEASE_SECONDS", "120"))
    retry_delay: int = int(os.getenv("JOB_RETRY_DELAY", "20"))
    max_attempts: int = int(os.getenv("JOB_MAX_ATTEMPTS", "3"))
    dispatcher_poll_seconds: float = float(os.getenv("DISPATCHER_POLL_SECONDS", "1"))
    recovery_batch_size: int = int(os.getenv("RECOVERY_BATCH_SIZE", "100"))
    visibility_timeout: int = int(os.getenv("CELERY_VISIBILITY_TIMEOUT", "3600"))

    crawl_max_pages: int = int(os.getenv("CRAWL_MAX_PAGES", "100"))
    crawl_request_timeout: float = float(os.getenv("CRAWL_REQUEST_TIMEOUT", "10"))
    crawl_response_bytes: int = int(os.getenv("CRAWL_RESPONSE_BYTES", "2097152"))
    crawl_robots_bytes: int = int(os.getenv("CRAWL_ROBOTS_BYTES", "512000"))
    crawl_redirect_limit: int = int(os.getenv("CRAWL_REDIRECT_LIMIT", "5"))
    crawl_links_per_page: int = int(os.getenv("CRAWL_LINKS_PER_PAGE", "1000"))
    crawl_user_agent: str = os.getenv("CRAWL_USER_AGENT", "WebsiteAuditBot/0.1")

    def __post_init__(self):
        if not 1 <= self.crawl_max_pages <= 100:
            raise ValueError("CRAWL_MAX_PAGES must be between 1 and 100")
        if min(self.crawl_request_timeout, self.crawl_response_bytes, self.crawl_robots_bytes, self.crawl_links_per_page) <= 0:
            raise ValueError("Crawler timeouts and size limits must be positive")
        if not 0 <= self.crawl_redirect_limit <= 10 or not self.crawl_user_agent.strip():
            raise ValueError("Crawler redirect limit must be 0..10 and user agent must be nonempty")
        if not 0 < self.soft_time_limit < self.time_limit < self.lease_seconds:
            raise ValueError("Require 0 < soft time limit < hard time limit < lease seconds")
        if min(self.max_attempts, self.recovery_batch_size, self.dispatcher_poll_seconds) <= 0:
            raise ValueError("Attempt, recovery batch and polling settings must be positive")
        if self.retry_delay < 0 or self.visibility_timeout <= self.lease_seconds:
            raise ValueError("Retry delay must be nonnegative and visibility timeout must exceed lease")


settings = Settings()
