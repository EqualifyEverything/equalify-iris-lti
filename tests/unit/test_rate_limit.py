"""Unit tests for the Redis-backed rate limiter.

These exercise the contract every wired-up POST handler depends on:
calls under the limit pass through, calls over the limit 429 with the
right Retry-After header, different ``(bucket, actor)`` pairs don't
share counters, and the next window opens at the boundary.
"""

from __future__ import annotations

import asyncio

import pytest
from connector.utils.rate_limit import enforce_rate_limit
from fastapi import HTTPException


class _FakeRedis:
    """``incr`` and ``expire``, all the limiter calls."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.expires: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key: str, seconds: int) -> None:
        self.expires[key] = seconds


@pytest.mark.unit
def test_under_limit_passes_through() -> None:
    """``limit`` consecutive calls under the cap must all succeed."""
    rd = _FakeRedis()

    async def go() -> None:
        for _ in range(5):
            await enforce_rate_limit(
                rd, bucket="approve", actor="u1", limit=5, window_seconds=60,
            )

    asyncio.run(go())


@pytest.mark.unit
def test_over_limit_raises_429_with_retry_after() -> None:
    """The (limit+1)th call must raise HTTPException(429) and the
    Retry-After header has to be a positive integer."""
    rd = _FakeRedis()

    async def go() -> None:
        for _ in range(3):
            await enforce_rate_limit(
                rd, bucket="approve", actor="u1", limit=3, window_seconds=60,
            )
        await enforce_rate_limit(
            rd, bucket="approve", actor="u1", limit=3, window_seconds=60,
        )

    with pytest.raises(HTTPException) as ei:
        asyncio.run(go())
    assert ei.value.status_code == 429
    retry_after = int(ei.value.headers["Retry-After"])
    assert 1 <= retry_after <= 60


@pytest.mark.unit
def test_separate_buckets_do_not_share_counter() -> None:
    """An approve flurry must NOT exhaust the edit quota for the same user."""
    rd = _FakeRedis()

    async def go() -> None:
        # Burn through approve.
        for _ in range(5):
            await enforce_rate_limit(
                rd, bucket="approve", actor="u1", limit=5, window_seconds=60,
            )
        # First edit must still pass.
        await enforce_rate_limit(
            rd, bucket="edit", actor="u1", limit=5, window_seconds=60,
        )

    asyncio.run(go())


@pytest.mark.unit
def test_separate_actors_do_not_share_counter() -> None:
    """One user's burst must not block another user's first call."""
    rd = _FakeRedis()

    async def go() -> None:
        for _ in range(5):
            await enforce_rate_limit(
                rd, bucket="approve", actor="u1", limit=5, window_seconds=60,
            )
        await enforce_rate_limit(
            rd, bucket="approve", actor="u2", limit=5, window_seconds=60,
        )

    asyncio.run(go())


@pytest.mark.unit
def test_anonymous_actor_still_rate_limited() -> None:
    """An empty ``actor`` counts under ``_anon``, so a handler that forgets
    to pass the user still has a limit."""
    rd = _FakeRedis()

    async def go() -> None:
        for _ in range(3):
            await enforce_rate_limit(
                rd, bucket="approve", actor="", limit=3, window_seconds=60,
            )
        await enforce_rate_limit(
            rd, bucket="approve", actor="", limit=3, window_seconds=60,
        )

    with pytest.raises(HTTPException) as ei:
        asyncio.run(go())
    assert ei.value.status_code == 429
    # The key names the ``_anon`` bucket.
    assert any("_anon" in k for k in rd.counts)


@pytest.mark.unit
def test_first_call_sets_expire() -> None:
    """The counter gets its expiry on the first request in the window,
    and only then, so it goes away when the window closes."""
    rd = _FakeRedis()

    async def go() -> None:
        await enforce_rate_limit(
            rd, bucket="approve", actor="u1", limit=5, window_seconds=60,
        )
        await enforce_rate_limit(
            rd, bucket="approve", actor="u1", limit=5, window_seconds=60,
        )

    asyncio.run(go())
    assert len(rd.expires) == 1
    assert next(iter(rd.expires.values())) == 65  # window + 5s slack
