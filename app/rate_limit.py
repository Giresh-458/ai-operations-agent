"""In-process sliding-window rate limiting.

Counters live in this process's memory: each worker enforces its own limits and
counters reset on restart. Put a shared limiter (for example at the reverse
proxy) in front of the service if it runs as several processes.
"""
import threading
import time
from collections import deque


class SlidingWindowRateLimiter:
    def __init__(self, window_seconds: float = 60.0):
        self.window_seconds = window_seconds
        self._hits: dict[tuple[str, str], deque] = {}
        self._lock = threading.Lock()

    def check(self, identity: str, bucket: str, limit: int) -> float | None:
        """Record a hit; return None when allowed, or seconds until a slot frees up."""
        if limit <= 0:
            return None
        now = time.monotonic()
        key = (identity, bucket)
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= self.window_seconds:
                hits.popleft()
            if len(hits) >= limit:
                return max(self.window_seconds - (now - hits[0]), 0.0)
            hits.append(now)
            return None

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


rate_limiter = SlidingWindowRateLimiter()
