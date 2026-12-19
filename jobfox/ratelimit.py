"""Small in-process rate limiter for abuse-prone endpoints.

JobFox runs as a single web instance, so an in-memory sliding window is
enough to stop one client from hammering login, CV upload (which calls
Gemini) or checkout. If the API is ever scaled to several instances, move
the counters to Postgres or Redis.

Clients are keyed by IP. Render puts the real client IP first in
X-Forwarded-For.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Callable

from fastapi import HTTPException, Request

_lock = threading.Lock()
_hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def hit(bucket: str, key: str, max_calls: int, window_s: float, now: float | None = None) -> bool:
    """Record one call. Returns False if the caller is over the limit."""
    now = time.monotonic() if now is None else now
    with _lock:
        q = _hits[(bucket, key)]
        while q and now - q[0] >= window_s:
            q.popleft()
        if len(q) >= max_calls:
            return False
        q.append(now)
        return True


def reset() -> None:
    with _lock:
        _hits.clear()


def limit(bucket: str, max_calls: int, window_s: float) -> Callable[[Request], None]:
    """FastAPI dependency: at most `max_calls` per `window_s` seconds per IP."""

    def _dep(request: Request) -> None:
        if not hit(bucket, client_ip(request), max_calls, window_s):
            raise HTTPException(
                status_code=429,
                detail="too many requests, try again later",
                headers={"Retry-After": str(int(window_s))},
            )

    return _dep
