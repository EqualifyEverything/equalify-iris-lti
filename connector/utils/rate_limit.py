"""A fixed-window rate limiter in Redis.

Keeps scripts and runaway pages from hammering the state-changing endpoints
(approve, reject, edit, privacy decision, unpublish, settings). Each call
increments a counter keyed by ``(bucket, actor, window)``, where the window
is ``now // window_seconds``; the key expires after the window. ``INCR`` is
atomic, so there is no race.

A burst across a window boundary can briefly reach twice the limit. The
limits sit far above what an instructor does by hand, so this catches abuse
rather than enforcing an exact quota. Each endpoint sets its own limit.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import HTTPException, status

logger = logging.getLogger(__name__)


async def enforce_rate_limit(
    redis: Any,
    *,
    bucket: str,
    actor: str,
    limit: int,
    window_seconds: int,
) -> None:
    """Allow ``limit`` requests per ``actor`` in each ``window_seconds`` for
    one ``bucket`` (an endpoint, such as ``"approve"``); past that, raise 429
    with ``Retry-After``. A missing actor counts as ``"_anon"``."""
    safe_actor = actor or "_anon"
    window_id = int(time.time() // window_seconds)
    key = f"eq-pdf:rl:{bucket}:{safe_actor}:{window_id}"
    count = await redis.incr(key)
    if count == 1:
        # First request in this window: expire the key a little after the
        # window closes.
        await redis.expire(key, window_seconds + 5)
    if count > limit:
        next_boundary = (window_id + 1) * window_seconds
        retry_after = max(1, next_boundary - int(time.time()))
        logger.warning(
            "rate limit exceeded: bucket=%s actor=%s count=%d limit=%d window=%ds",
            bucket,
            safe_actor,
            count,
            limit,
            window_seconds,
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Too many '{bucket}' requests. The limit is {limit} per "
                f"{window_seconds} seconds. Try again in {retry_after}s."
            ),
            headers={"Retry-After": str(retry_after)},
        )
