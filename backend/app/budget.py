"""A time budget for one request (2026-12-03, finals maintenance S5).

A report called the team change model (up to 230 s) and then the local narrative model (up to 180 s) one after the
other, while the nginx in front of the screen cuts a request at 240 s: a slow day lost the whole report. Inside
``time_budget(seconds)`` the narrative waits at most what is left (``remaining``); with too little left it is not asked
and the report keeps the engine's own sentences (same numbers), saying why. Calls that produce numbers (the team change
model) keep their own full limit and are never cut by the budget. Outside a budget nothing changes.
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

_DEADLINE: ContextVar[float | None] = ContextVar("request_deadline", default=None)


@contextmanager
def time_budget(seconds: float) -> Iterator[None]:
    token = _DEADLINE.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def remaining(cap: float) -> float:
    """Seconds an outside call may wait: ``cap``, or less when a budget is running out (never below 0)."""
    deadline = _DEADLINE.get()
    if deadline is None:
        return cap
    return max(0.0, min(cap, deadline - time.monotonic()))
