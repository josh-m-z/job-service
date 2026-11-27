import logging

from backend.crawler.html import extract_html
from backend.crawler.models import PagePayload
from backend.crawler.network import FetchPolicyError, SafeHTTP
from backend.crawler.store import get_page_context
from backend.crawler.urls import UnsafeURL

logger = logging.getLogger(__name__)


def validate_payload(payload: dict) -> dict:
    return PagePayload.model_validate(payload).model_dump(mode="json")


def process_page(payload: dict) -> dict:
    page = get_page_context(PagePayload.model_validate(payload).page_id)
    try:
        response = SafeHTTP().fetch(page["url"], page["origin"])
    except (UnsafeURL, FetchPolicyError) as error:
        kind = error.kind if isinstance(error, FetchPolicyError) else "unsafe_destination"
        logger.info("Page blocked", extra={"page_id": str(page["id"]), "error_kind": kind})
        return {"outcome": "blocked", "error_kind": kind, "error": str(error)}
    result = {"final_url": response.url, "http_status": response.status, "links": []}
    if not 200 <= response.status < 300:
        return dict(result, outcome="http_error", error_kind="permanent_http",
                    error=f"HTTP {response.status}")
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type not in {"text/html", "application/xhtml+xml"}:
        return dict(result, outcome="non_html")
    return dict(result, outcome="html", **extract_html(response.text, response.url, page["origin"]))
