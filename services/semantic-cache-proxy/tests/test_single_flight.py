"""Single-flight coalescing — concurrent identical work runs once."""

from __future__ import annotations

import asyncio

from semantic_cache_proxy.single_flight import SingleFlight


async def test_coalesces_concurrent_identical_work() -> None:
    """N concurrent callers for the same key → exactly one does the expensive work;
    the rest re-check the (now-populated) cache and reuse it. This is the stampede
    guard: N identical cache misses must not become N upstream calls."""
    sf = SingleFlight()
    upstream_calls = 0
    cache: dict[str, str] = {}

    async def worker() -> str:
        nonlocal upstream_calls
        async with sf("k"):
            if "k" in cache:  # a prior holder already populated it
                return cache["k"]
            await asyncio.sleep(0.01)  # simulate the upstream round-trip
            upstream_calls += 1
            cache["k"] = "answer"
            return cache["k"]

    results = await asyncio.gather(*[worker() for _ in range(10)])

    assert results == ["answer"] * 10
    assert upstream_calls == 1  # coalesced — only the first caller hit "upstream"
    assert sf.tracked_keys == 0  # locks cleaned up, no leak


async def test_distinct_keys_do_not_block_each_other() -> None:
    """Different keys run concurrently — single-flight only serializes same-key work."""
    sf = SingleFlight()
    order: list[str] = []

    async def worker(key: str, delay: float) -> None:
        async with sf(key):
            await asyncio.sleep(delay)
            order.append(key)

    # 'b' has a shorter delay; if keys didn't run concurrently, 'a' (started first)
    # would always finish first. Concurrency lets 'b' finish before 'a'.
    await asyncio.gather(worker("a", 0.02), worker("b", 0.001))
    assert order == ["b", "a"]
    assert sf.tracked_keys == 0


async def test_lock_released_on_exception() -> None:
    """An exception inside the critical section must still release + clean up the lock."""
    sf = SingleFlight()

    async def boom() -> None:
        async with sf("k"):
            raise ValueError("boom")

    for _ in range(3):
        try:
            await boom()
        except ValueError:
            pass
    assert sf.tracked_keys == 0  # no leaked lock after exceptions
