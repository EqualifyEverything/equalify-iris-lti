"""Invites to join: the links an operator sends a campus's Canvas
administrator. Keys the whole deployment shares::

  eq-pdf:svc:invite:{token}   an invite, as JSON, until it expires
  eq-pdf:svc:invites          the token of every invite

An invite names the campus (its name and slug) and its Canvas. Registration
works only from that Canvas, until the invite expires (``CAMPUS_INVITE_DAYS``).
A tool can register again with it, as when Canvas left a registration
pending; ``used`` records the last key each tool registered.
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import asdict, dataclass, field, fields
from typing import Any

from redis.asyncio import Redis

from ..canvas.tenant import tk
from ..config import settings
from .model import https_origin, slug_from_name, valid_slug
from .store import list_campuses

_INVITE_KEY = tk("svc:invite:{token}")
_INDEX_KEY = tk("svc:invites")


@dataclass
class Invite:
    token: str
    slug: str
    name: str
    canvas_url: str
    created_by: str = ""
    created_at: float = 0.0
    expires_at: float = 0.0
    # Tool kind ("course" or "admin") to the client id it registered.
    used: dict[str, str] = field(default_factory=dict)

    @property
    def expired(self) -> bool:
        return time.time() >= self.expires_at

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Invite:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def _save(redis: Redis, invite: Invite) -> None:
    ttl = max(1, int(invite.expires_at - time.time()))
    await redis.set(_INVITE_KEY.format(token=invite.token), json.dumps(asdict(invite)), ex=ttl)
    await redis.sadd(_INDEX_KEY, invite.token)


async def create_invite(redis: Redis, *, name: str, canvas_url: str, slug: str = "", by: str) -> Invite:
    """A new invite. ValueError, saying why, for a name, address or short name
    that can't be used."""
    name = " ".join(str(name or "").split())
    if not name or len(name) > 120:
        raise ValueError("Enter the campus's name, up to 120 characters.")
    origin = https_origin(canvas_url)
    if not origin:
        raise ValueError("Enter the campus's Canvas address, such as https://school.instructure.com.")
    slug = str(slug or "").strip().lower() or slug_from_name(name)
    if not valid_slug(slug):
        raise ValueError(
            "The short name is 2 to 40 lower-case letters, digits and single hyphens, such as "
            "example-state. It can't be home or default."
        )
    for campus in await list_campuses(redis, fresh=True):
        same_canvas = https_origin(campus.canvas_url) == origin
        if campus.slug == slug and not same_canvas:
            raise ValueError(f"The short name {slug} belongs to {campus.label}, at another Canvas.")
        if same_canvas and campus.slug != slug:
            raise ValueError(f"{campus.label} already uses that Canvas.")
    now = time.time()
    invite = Invite(
        token=secrets.token_urlsafe(24),
        slug=slug,
        name=name,
        canvas_url=origin,
        created_by=by,
        created_at=now,
        expires_at=now + int(settings.campus_invite_days) * 86400,
    )
    await _save(redis, invite)
    return invite


async def get_invite(redis: Redis, token: str | None) -> Invite | None:
    """The invite, or None when there is none or it has expired."""
    if not token or len(token) > 64:
        return None
    raw = await redis.get(_INVITE_KEY.format(token=token))
    if raw is None:
        return None
    try:
        invite = Invite.from_json(json.loads(_text(raw)))
    except (TypeError, ValueError):
        return None
    return None if invite.expired else invite


async def list_invites(redis: Redis) -> list[Invite]:
    """Every invite still open, the newest first. Expired ones are dropped."""
    found: list[Invite] = []
    for raw in await redis.smembers(_INDEX_KEY):
        token = _text(raw)
        invite = await get_invite(redis, token)
        if invite is None:
            await redis.srem(_INDEX_KEY, token)
        else:
            found.append(invite)
    return sorted(found, key=lambda i: -i.created_at)


async def mark_used(redis: Redis, invite: Invite, kind: str, client_id: str) -> None:
    invite.used[kind] = client_id
    await _save(redis, invite)


async def revoke(redis: Redis, token: str) -> bool:
    removed = await redis.delete(_INVITE_KEY.format(token=token))
    await redis.srem(_INDEX_KEY, token)
    return bool(removed)
