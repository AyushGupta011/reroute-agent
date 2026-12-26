"""Simple fixed-window rate limiter using Redis with in-memory fallback."""

from __future__ import annotations

import threading
import time
from typing import Any


class RateLimiter:
    def __init__(self, *, requests_per_minute: int, redis_client: Any = None) -> None:
        self._limit = requests_per_minute
        self._redis = redis_client
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, int], int] = {}

    def allow(self, key: str) -> bool:
        window = int(time.time() // 60)
        if self._redis is not None:
            redis_key = f"ratelimit:{key}:{window}"
            try:
                count = int(self._redis.incr(redis_key))
                if count == 1:
                    self._redis.expire(redis_key, 70)
                return count <= self._limit
            except Exception:
                # Fall back to local limiter if Redis is transiently unreachable.
                pass

        with self._lock:
            stale = [k for k in self._buckets if k[1] < window]
            for k in stale:
                del self._buckets[k]
            bucket = (key, window)
            count = self._buckets.get(bucket, 0) + 1
            self._buckets[bucket] = count
            return count <= self._limit
