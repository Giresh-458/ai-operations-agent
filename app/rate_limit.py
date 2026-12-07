"""Per-identity request rate limiting.

Two interchangeable backends, chosen with RATE_LIMIT_BACKEND:

* ``memory``: an exact sliding window kept in this process. Each worker enforces
  its own limits and counters reset on restart; fine for a single process.
* ``database``: counters in the shared database, so every worker and replica
  enforces one combined limit. It uses the sliding-window approximation (the
  previous minute's count weighted by how much of it still overlaps the window),
  and rejected requests also count, so a client that keeps retrying stays limited
  until it backs off.
"""
import hashlib
import logging
import threading
import time
from collections import deque

from sqlalchemy import delete

from app.database import SessionLocal, engine
from app.models.database_models import RateLimitCounter

logger = logging.getLogger(__name__)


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


def _dialect_insert():
    if engine.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif engine.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:  # pragma: no cover - only PostgreSQL and SQLite are supported
        raise RuntimeError(f"Database rate limiting is not supported on {engine.dialect.name}")
    return insert


class DatabaseRateLimiter:
    WINDOW_SECONDS = 60

    def __init__(self, clock=time.time):
        self._clock = clock

    @staticmethod
    def _key(identity: str) -> str:
        # Store a digest so identity names are not written to the counter table.
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def check(self, identity: str, bucket: str, limit: int) -> float | None:
        """Record a hit; return None when allowed, or seconds to wait before retrying."""
        if limit <= 0:
            return None
        now = self._clock()
        window = int(now // self.WINDOW_SECONDS)
        elapsed = now - window * self.WINDOW_SECONDS
        key = self._key(identity)
        insert = _dialect_insert()
        # One atomic upsert per hit, so concurrent workers never lose a count.
        statement = (
            insert(RateLimitCounter)
            .values(identity=key, bucket=bucket, window_start=window, count=1)
            .on_conflict_do_update(
                index_elements=["identity", "bucket", "window_start"],
                set_={"count": RateLimitCounter.count + 1},
            )
            .returning(RateLimitCounter.count)
        )
        db = SessionLocal()
        try:
            current = db.execute(statement).scalar_one()
            previous = db.query(RateLimitCounter.count).filter(
                RateLimitCounter.identity == key,
                RateLimitCounter.bucket == bucket,
                RateLimitCounter.window_start == window - 1,
            ).scalar() or 0
            db.commit()
        except Exception:
            db.rollback()
            # Fail open: a database outage already fails the request itself, and
            # the limiter must not turn a brief hiccup into a full outage.
            logger.exception("Rate limit check failed; allowing the request")
            return None
        finally:
            db.close()
        overlap = (self.WINDOW_SECONDS - elapsed) / self.WINDOW_SECONDS
        if previous * overlap + current > limit:
            return self.WINDOW_SECONDS - elapsed
        return None

    def prune(self) -> int:
        """Delete counters older than the previous window; returns rows removed."""
        current_window = int(self._clock() // self.WINDOW_SECONDS)
        db = SessionLocal()
        try:
            removed = db.execute(
                delete(RateLimitCounter).where(RateLimitCounter.window_start < current_window - 1)
            ).rowcount
            db.commit()
            return removed or 0
        finally:
            db.close()

    def reset(self) -> None:
        db = SessionLocal()
        try:
            db.execute(delete(RateLimitCounter))
            db.commit()
        finally:
            db.close()


memory_rate_limiter = SlidingWindowRateLimiter()
database_rate_limiter = DatabaseRateLimiter()


def get_rate_limiter(backend: str):
    return database_rate_limiter if backend == "database" else memory_rate_limiter
