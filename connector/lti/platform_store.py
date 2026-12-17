"""Redis storage for ``PlatformInstall`` records, with the campus's data.

Keys (under the campus's prefix, ``canvas.tenant.ck``)::

  lti:platform:{platform_id}   the record, as JSON
  lti:platforms                set of every platform id
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlparse

from redis.asyncio import Redis

from ..canvas.tenant import ck
from .platform import PlatformInstall, derive_endpoints_from_issuer

logger = logging.getLogger(__name__)

PLATFORM_KEY = ck("lti:platform:{platform_id}")
PLATFORMS_INDEX_KEY = ck("lti:platforms")


def _host_of(url: str | None) -> str:
    return (urlparse(url or "").netloc or "").lower()


def _default_host(issuer: str) -> str:
    """The API host a launch assumes when it knows nothing better."""
    try:
        return derive_endpoints_from_issuer(issuer).canvas_domain.lower()
    except ValueError:
        return ""


async def put_platform(redis: Redis, install: PlatformInstall) -> PlatformInstall:
    """Insert or update a platform record and return what was stored.

    A stored record keeps its ``first_seen_at``. It also keeps its API host
    when this launch only knows the default host that follows from the
    issuer; a host from ``CANVAS_API_URL`` or from the launch's
    ``canvas_api_domain`` replaces it.
    """

    pid = install.platform_id
    existing = await get_platform(redis, pid)
    if existing is not None:
        install.first_seen_at = existing.first_seen_at or install.first_seen_at

        existing_host = _host_of(existing.canvas_api_base)
        incoming_host = _host_of(install.canvas_api_base)
        if (
            existing_host
            and existing_host != incoming_host
            and incoming_host == _default_host(install.issuer)
        ):
            install.canvas_api_base = existing.canvas_api_base
            install.canvas_domain = existing.canvas_domain or existing_host

        # Token endpoints changed on the stored record stay as they are.
        existing_token_host = _host_of(existing.auth_token_url)
        incoming_token_host = _host_of(install.auth_token_url)
        if existing_token_host and existing_token_host != incoming_token_host:
            install.auth_token_url = existing.auth_token_url
            install.auth_login_url = existing.auth_login_url or install.auth_login_url
            install.jwks_url = existing.jwks_url or install.jwks_url

    await redis.set(
        PLATFORM_KEY.format(platform_id=pid),
        json.dumps(install.to_json()),
    )
    await redis.sadd(PLATFORMS_INDEX_KEY.format(), pid)
    logger.info(
        "platform upsert: platform_id=%s issuer=%s deployment_id=%s",
        pid, install.issuer, install.deployment_id,
    )
    return install


async def get_platform(redis: Redis, platform_id: str) -> PlatformInstall | None:
    raw: Any = await redis.get(PLATFORM_KEY.format(platform_id=platform_id))
    if raw is None:
        return None
    return PlatformInstall.from_json(json.loads(raw))


async def list_platforms(redis: Redis) -> list[PlatformInstall]:
    """Every known platform."""
    raw_ids: Any = await redis.smembers(PLATFORMS_INDEX_KEY.format())
    if not raw_ids:
        return []
    out: list[PlatformInstall] = []
    for raw in raw_ids:
        pid = raw.decode() if isinstance(raw, (bytes, bytearray)) else raw
        record = await get_platform(redis, pid)
        if record is not None:
            out.append(record)
    return out


# Which platform each course belongs to, so the watcher knows which
# courses to scan and with whose credentials. Every launch records its
# course.

PLATFORM_COURSES_KEY = ck("lti:platform:{platform_id}:courses")
COURSE_PLATFORM_KEY = ck("lti:course:{course_id}:platform")


async def mark_course_seen(redis: Redis, platform_id: str, course_id: str) -> None:
    """Record that a course on a platform has launched the tool.

    Writes the platform's set of course ids
    (``lti:platform:{pid}:courses``, which the watcher scans) and the
    course's platform (``lti:course:{course_id}:platform``, for jobs
    stored without a ``platform_id``). Safe to repeat.
    """
    if not platform_id or not course_id:
        return
    await redis.sadd(PLATFORM_COURSES_KEY.format(platform_id=platform_id), course_id)
    await redis.set(COURSE_PLATFORM_KEY.format(course_id=course_id), platform_id)


async def get_courses_for_platform(redis: Redis, platform_id: str) -> list[str]:
    """Return the course ids the watcher should scan for this platform."""
    raw: Any = await redis.smembers(
        PLATFORM_COURSES_KEY.format(platform_id=platform_id)
    )
    if not raw:
        return []
    return sorted(
        (m.decode() if isinstance(m, (bytes, bytearray)) else m) for m in raw
    )


async def get_platform_for_course(redis: Redis, course_id: str) -> str | None:
    """Look up which platform a course belongs to. Returns None if unknown."""
    raw: Any = await redis.get(COURSE_PLATFORM_KEY.format(course_id=course_id))
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)


# Course owners. The watcher scans a course with its owner's token: the
# first instructor to authorize Canvas for the course.

COURSE_OWNER_KEY = ck("lti:course:{course_id}:owner")


async def claim_course_owner_if_unset(
    redis: Redis,
    *,
    course_id: str,
    user_id: str,
) -> bool:
    """Make ``user_id`` the course owner unless there already is one.

    Returns True when this call set the owner. ``SET NX`` makes it atomic,
    so of two instructors authorizing at once, the first one wins.
    """
    if not course_id or not user_id:
        return False
    key = COURSE_OWNER_KEY.format(course_id=course_id)
    # No expiry: the owner stays until the key is deleted.
    set_result = await redis.set(key, user_id, nx=True)
    return bool(set_result)


async def get_course_owner(redis: Redis, course_id: str) -> str | None:
    """Return the user_id of the course's first owner, or None."""
    if not course_id:
        return None
    raw: Any = await redis.get(COURSE_OWNER_KEY.format(course_id=course_id))
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)
