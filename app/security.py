"""Lightweight thread-safe sliding-window rate limiter and IP helper."""
from collections import deque
import math
import threading
import time
from typing import Dict, Tuple

from fastapi import Request


def client_ip(request: Request) -> str:
    """Return the client IP, honoring the leftmost X-Forwarded-For entry behind a proxy."""
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class RateLimiter:
    """In-memory sliding-window rate limiter keyed by (bucket, key)."""

    def __init__(self, max_buckets: int = 10_000) -> None:
        self._lock = threading.Lock()
        self._hits: Dict[Tuple[str, str], deque] = {}
        self._max_buckets = max_buckets

    def check(self, bucket: str, key: str, limit: int, window_s: float = 60.0) -> Tuple[bool, int]:
        """Record a hit if allowed. Returns (allowed, retry_after_seconds)."""
        if limit <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - window_s
        bk = (bucket, key)
        with self._lock:
            if len(self._hits) > self._max_buckets:
                self._prune(now, window_s)
            q = self._hits.get(bk)
            if q is None:
                q = deque()
                self._hits[bk] = q
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                retry_after = max(1, math.ceil(window_s - (now - q[0])))
                return False, retry_after
            q.append(now)
            return True, 0

    def _prune(self, now: float, window_s: float) -> None:
        cutoff = now - window_s
        stale = [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]
        for k in stale:
            self._hits.pop(k, None)
