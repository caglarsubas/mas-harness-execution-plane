"""What the store, the worker and the api say to each other. No database is needed to read or to test it."""

from dataclasses import dataclass


class KeyConflict(Exception):
    """The same key with another body."""


class Lost(Exception):
    """The task is no longer this worker's."""


class Over(Exception):
    """The task has ended: no further step begins."""


@dataclass(frozen=True)
class NewTask:
    route_id: str
    workflow: object
    asked_by: str
    caller: str
    correlation_id: str
    text: str
    key: str
    seconds: int


@dataclass(frozen=True)
class Submitted:
    task_id: str
    state: str


@dataclass(frozen=True)
class Taken:
    task_id: str
    worker: str
    fence: int
    checkpoint: int
    workflow_digest: str
    asked_by: str
    correlation_id: str
    ends: float  # the task's deadline by time.monotonic() of this process
