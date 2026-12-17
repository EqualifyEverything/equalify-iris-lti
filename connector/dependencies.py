"""The shared Redis client for routes and workers."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

import redis.asyncio as redis

from .config import settings

# One connection pool for the process, shared by requests and workers.
_redis_pool: redis.ConnectionPool | None = None


def _get_redis_pool() -> redis.ConnectionPool:
    global _redis_pool
    if _redis_pool is None:
        _redis_pool = redis.ConnectionPool.from_url(
            settings.redis_url,
            decode_responses=True,
            max_connections=settings.redis_max_connections,
        )
    return _redis_pool


async def get_redis_client() -> AsyncGenerator[Any, None]:
    """FastAPI dependency: yield a Redis client from the shared pool.

    The client goes back to the pool when the request ends.
    """
    client = redis.Redis(connection_pool=_get_redis_pool())
    yield client
