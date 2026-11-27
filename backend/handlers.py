"""Product extension boundary.

Future crawler modules register a JobHandler here, providing payload validation
and execution. Execution must tolerate retries and duplicate external effects.
The infrastructure intentionally ships without production job types.
"""
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class JobHandler:
    validate: Callable[[dict], dict]
    execute: Callable[[dict], Any]


HANDLERS: dict[str, JobHandler] = {}
