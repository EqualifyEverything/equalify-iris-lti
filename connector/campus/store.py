"""Where campuses are kept, in keys the whole deployment shares::

  eq-pdf:svc:campus:{slug}   a campus, as JSON
  eq-pdf:svc:campuses        the slug of every stored campus

The home campus comes from ``.env``; its stored record holds only what the
operator sets on the page (``model.home_campus``). Other campuses count only
while ``MULTI_CAMPUS`` is on.

Reads go through a copy kept in memory for half a minute: the CORS check
runs for every request and cannot wait for Redis. A change made here clears
the copy at once.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from redis.asyncio import Redis

from ..canvas.tenant import HOME, tk
from ..config import settings
from .model import Campus, home_campus

logger = logging.getLogger(__name__)

_CAMPUS_KEY = tk("svc:campus:{slug}")
_INDEX_KEY = tk("svc:campuses")
_MAX_AGE_SECONDS = 30.0

# The stored records last read, by slug, and which Redis they came from.
_records: dict[str, Campus] = {}
_read_at = 0.0
_read_from: int | None = None

_HOME_FIELDS = ("name", "status", "extra_origins", "monthly_cap_usd", "created_at", "note")


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _source(redis: Redis) -> int:
    return id(getattr(redis, "connection_pool", redis))


def forget() -> None:
    """Drop the copy in memory, so the next read goes to Redis."""
    global _read_at
    _read_at = 0.0


async def _read(redis: Redis) -> dict[str, Campus]:
    global _records, _read_at, _read_from
    found: dict[str, Campus] = {}
    for raw in await redis.smembers(_INDEX_KEY):
        slug = _text(raw)
        data = await redis.get(_CAMPUS_KEY.format(slug=slug))
        if data is None:
            continue
        try:
            found[slug] = Campus.from_json(json.loads(_text(data)))
        except (TypeError, ValueError):
            logger.warning("Campus record %r is not readable; leaving it out", slug)
    _records, _read_at, _read_from = found, time.monotonic(), _source(redis)
    return found


async def _stored(redis: Redis, *, fresh: bool = False) -> dict[str, Campus]:
    if fresh or _read_from != _source(redis) or time.monotonic() - _read_at > _MAX_AGE_SECONDS:
        return await _read(redis)
    return _records


def _assemble(records: dict[str, Campus]) -> list[Campus]:
    out = [home_campus(records.get(HOME))]
    if settings.multi_campus:
        others = [c for slug, c in records.items() if slug != HOME]
        out.extend(sorted(others, key=lambda c: (c.label.lower(), c.slug)))
    return out


async def list_campuses(redis: Redis, *, fresh: bool = False) -> list[Campus]:
    """Every campus, the home campus first."""
    return _assemble(await _stored(redis, fresh=fresh))


def known_campuses() -> list[Campus]:
    """Every campus as last read from Redis, without asking it again."""
    return _assemble(_records)


async def get_campus(redis: Redis, slug: str | None, *, fresh: bool = False) -> Campus | None:
    slug = slug or HOME
    return next((c for c in await list_campuses(redis, fresh=fresh) if c.slug == slug), None)


async def campus_for_client(redis: Redis, client_id: str | None) -> Campus | None:
    """The campus one of whose LTI keys is ``client_id``."""
    if not client_id:
        return None
    return next((c for c in await list_campuses(redis) if c.key_kind(client_id)), None)


async def put_campus(redis: Redis, campus: Campus) -> None:
    data = campus.to_json()
    if campus.is_home:
        data = {name: data[name] for name in ("slug", *_HOME_FIELDS)}
    await redis.set(_CAMPUS_KEY.format(slug=campus.slug), json.dumps(data))
    await redis.sadd(_INDEX_KEY, campus.slug)
    forget()


async def note_deployment(redis: Redis, campus: Campus, client_id: str, deployment_id: str) -> None:
    """Record a deployment of one of a campus's keys the first time it launches."""
    if campus.is_home or not deployment_id or deployment_id in campus.deployments.get(client_id, []):
        return
    latest = await get_campus(redis, campus.slug, fresh=True)
    if latest is None or latest.key_kind(client_id) is None:
        return
    seen = latest.deployments.setdefault(client_id, [])
    if deployment_id not in seen:
        seen.append(deployment_id)
        await put_campus(redis, latest)
        logger.info("Campus %s: first launch from deployment %s of key %s", campus.slug, deployment_id, client_id)
