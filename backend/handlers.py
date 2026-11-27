"""Product handlers: validation, execution and optional ownership-checked persistence."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Callable, TYPE_CHECKING

from psycopg import Cursor

if TYPE_CHECKING:
    from backend.job_state import Attempt


@dataclass(frozen=True)
class JobHandler:
    validate: Callable[[dict], dict]
    execute: Callable[[dict], Any]
    persist: Callable[[Cursor, Attempt, Any], None] | None = None


HANDLERS: dict[str, JobHandler] = {}


def _register_builtin_handlers() -> None:
    from backend.crawler.handler import process_page, validate_payload
    from backend.crawler.store import persist_page
    HANDLERS["process_page"] = JobHandler(validate_payload, process_page, persist_page)


_register_builtin_handlers()
