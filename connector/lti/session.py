"""Short-lived session state for LTI launches, backed by Redis.

The OIDC handshake needs a place to store the ``state`` nonce between the
``/lti/login`` redirect and the ``/lti/launch`` callback. After launch,
the validated claims also live here so the review UI can read identity
without re-validating the JWT on every request. These keys are the
deployment's, not a campus's: each record names its campus.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from dataclasses import asdict, dataclass
from typing import Any

from redis.asyncio import Redis

from ..canvas.tenant import HOME, tk
from .config import get_lti_settings

logger = logging.getLogger(__name__)

STATE_KEY = tk("canvas:state:{nonce}")
SESSION_KEY = tk("canvas:session:{session_id}")
SESSION_TTL_SECONDS = 8 * 3600

# A launch whose state cookie was blocked waits here while the browser
# confirms the state through Canvas's platform storage.
PENDING_LAUNCH_KEY = tk("canvas:launch:pending:{token}")
PENDING_LAUNCH_TTL_SECONDS = 300

# One cookie per login, named after its state, so two launches started in
# the same browser at once don't overwrite each other's. Path-scoped to
# /lti and gone within the state TTL.
STATE_COOKIE_PREFIX = "iris_lti_state_"
STATE_COOKIE_PATH = "/lti"
_STATE_SHAPE = re.compile(r"[A-Za-z0-9_-]{16,128}")

# The cookie that carries the LTI session id from the launch to the review,
# overlay and OAuth endpoints.
SESSION_COOKIE = "iris_lti_session"
# Admin > Equalify Iris starts a session with no course. It has a cookie of
# its own, sent only to the admin page, so it doesn't replace the course
# session that the course pages and the Files overlay use.
ADMIN_SESSION_COOKIE = "iris_lti_admin"


@dataclass
class StatePayload:
    """Data persisted across the OIDC redirect."""

    nonce: str
    login_hint: str
    lti_message_hint: str | None
    target_link_uri: str
    issuer: str
    client_id: str
    # The OIDC ``state`` sent with this login.
    state: str
    # Canvas's ``lti_storage_target`` when it offered platform storage.
    storage_target: str | None = None
    environment: str = "production"
    # The campus whose key the login was for.
    campus: str = HOME


@dataclass
class SessionPayload:
    """Identity established after a successful launch."""

    user_id: str
    user_name: str | None
    user_email: str | None
    course_id: str
    roles: list[str]
    # The launching user's Canvas id (``LaunchClaims.canvas_user_id``). The
    # Canvas authorization must be approved by this same account.
    canvas_user_id: str | None = None
    # A root account administrator in Canvas (``LaunchClaims.is_root_admin``).
    root_admin: bool = False
    # The username the user signs in to Canvas with (``LaunchClaims.login_id``).
    login_id: str | None = None
    # The campus the launch came from.
    campus: str = HOME


def new_state_token() -> str:
    return secrets.token_urlsafe(32)


def new_session_id() -> str:
    return secrets.token_urlsafe(32)


async def put_state(redis: Redis, state: StatePayload) -> None:
    cfg = get_lti_settings()
    await redis.set(
        STATE_KEY.format(nonce=state.nonce),
        json.dumps(asdict(state)),
        ex=cfg.state_ttl_seconds,
    )


async def take_state(redis: Redis, nonce: str) -> StatePayload | None:
    """Read and delete the state in one step, so it can be used only once."""

    raw: Any = await redis.getdel(STATE_KEY.format(nonce=nonce))
    if raw is None:
        return None
    data = json.loads(raw)
    return StatePayload(**data)


def state_cookie_name(state: str) -> str | None:
    """The cookie that ties ``state`` to the browser, or None for a value
    that is not shaped like a state this tool issued."""
    if not isinstance(state, str) or not _STATE_SHAPE.fullmatch(state):
        return None
    return f"{STATE_COOKIE_PREFIX}{state}"


async def put_pending_launch(redis: Redis, token: str, data: dict[str, Any]) -> None:
    await redis.set(
        PENDING_LAUNCH_KEY.format(token=token),
        json.dumps(data),
        ex=PENDING_LAUNCH_TTL_SECONDS,
    )


async def take_pending_launch(redis: Redis, token: str) -> dict[str, Any] | None:
    """Read and delete a pending launch: each confirmation works once."""
    if not isinstance(token, str) or not _STATE_SHAPE.fullmatch(token):
        return None
    key = PENDING_LAUNCH_KEY.format(token=token)
    raw: Any = await redis.get(key)
    if raw is None:
        return None
    await redis.delete(key)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


async def put_session(redis: Redis, session_id: str, session: SessionPayload) -> None:
    await redis.set(
        SESSION_KEY.format(session_id=session_id),
        json.dumps(asdict(session)),
        ex=SESSION_TTL_SECONDS,
    )


async def get_session(redis: Redis, session_id: str) -> SessionPayload | None:
    raw: Any = await redis.get(SESSION_KEY.format(session_id=session_id))
    if raw is None:
        return None
    return SessionPayload(**json.loads(raw))


async def open_session(redis: Redis, session_id: str | None) -> SessionPayload | None:
    """The session ``session_id`` names, with its campus entered for the rest
    of the request (``campus.scope.enter``). None when there is no such
    session or its campus is gone.

    A request from a page on some other site than the campus's Canvas or this
    tool gets a 403: a page on one campus's Canvas cannot act with, or read
    through, a session from another's.
    """
    if not session_id:
        return None
    session = await get_session(redis, session_id)
    if session is None:
        return None
    from fastapi import HTTPException

    from ..campus.scope import enter, request_origin
    from ..campus.store import get_campus
    from ..origins import origin_allowed

    campus = await get_campus(redis, session.campus)
    if campus is None:
        return None
    origin = request_origin()
    if origin and not origin_allowed(origin, campus):
        logger.warning("A session of campus %s was sent from %s; refused", campus.slug, origin)
        raise HTTPException(status_code=403, detail=f"Origin not allowed (got {origin!r})")
    await enter(redis, campus)
    return session
