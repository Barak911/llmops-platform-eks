"""In-process single-flight: coalesce concurrent work for the same key.

When N identical cache-miss requests arrive at once, you don't want N calls to
the upstream LLM (N times the cost + latency, and N duplicate cache writes). Single-flight
serializes callers on a per-key lock so the first computes the answer and the
rest, on acquiring the lock, re-check the cache and find it already populated.

asyncio is single-threaded, so the synchronous lock-map bookkeeping between
awaits is atomic. Locks are reference-counted and dropped when the last waiter
leaves, so the map can't grow without bound across distinct keys over time.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class SingleFlight:
    """Per-key mutual exclusion for coroutines in one event loop."""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._waiters: dict[str, int] = {}

    @asynccontextmanager
    async def __call__(self, key: str) -> AsyncIterator[None]:
        # No await between get/create and the waiter increment, so this whole
        # block is atomic w.r.t. other coroutines — no check-then-create race.
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        self._waiters[key] = self._waiters.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            self._waiters[key] -= 1
            if self._waiters[key] <= 0:
                self._waiters.pop(key, None)
                self._locks.pop(key, None)

    @property
    def tracked_keys(self) -> int:
        """Number of keys currently holding a lock (for tests/observability)."""
        return len(self._locks)
