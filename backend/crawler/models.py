from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.config import settings
from backend.crawler.urls import normalize_url


class CrawlCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=2048)
    max_pages: int = Field(default=min(10, settings.crawl_max_pages), ge=1, le=settings.crawl_max_pages, strict=True)
    max_depth: int = Field(default=3, ge=0, le=10, strict=True)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return normalize_url(value)


class CrawlProgress(BaseModel):
    discovered: int
    queued: int
    running: int
    succeeded: int
    failed: int
    cancelled: int


class CrawlResponse(BaseModel):
    id: UUID
    seed_url: str
    origin: str
    status: Literal["active"]
    max_pages: int
    max_depth: int
    created_at: datetime
    completion_verified: Literal[False] = False
    limit_reached: bool
    progress: CrawlProgress


class PageResponse(BaseModel):
    id: UUID
    crawl_id: UUID
    job_id: UUID
    url: str
    depth: int
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"]
    attempt_count: int
    outcome: Literal["html", "non_html", "http_error", "blocked"] | None
    links: list[str]
    final_url: str | None
    http_status: int | None
    title: str | None
    meta_description: str | None
    canonical_url: str | None
    error_kind: str | None
    error: str | None
    processed_at: datetime | None
    processed_attempt_id: UUID | None


class PagePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_id: UUID
