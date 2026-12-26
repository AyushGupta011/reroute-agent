"""Redis queue adapter for outbox relay and worker consumers."""

from __future__ import annotations

import json
from typing import Any

import redis


class RedisJobQueue:
    def __init__(self, redis_url: str, *, queue_key: str = "travel:jobs") -> None:
        self._client = redis.Redis.from_url(redis_url, decode_responses=True)
        self._queue_key = queue_key

    @property
    def client(self) -> redis.Redis:
        return self._client

    def ping(self) -> bool:
        return bool(self._client.ping())

    def enqueue(self, job: dict[str, Any]) -> None:
        self._client.rpush(self._queue_key, json.dumps(job))

    def dequeue(self, *, timeout_seconds: int = 1) -> dict[str, Any] | None:
        item = self._client.blpop(self._queue_key, timeout=timeout_seconds)
        if item is None:
            return None
        _, raw = item
        return json.loads(raw)

    def length(self) -> int:
        return int(self._client.llen(self._queue_key))
