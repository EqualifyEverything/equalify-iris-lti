"""What the operator manages from the home campus's admin page: every campus,
and the invites to join. Mounted at ``/canvas/admin/api/campuses`` while
``MULTI_CAMPUS`` is on.

Open to the people in ``SERVICE_OPERATORS`` (or ``TOOL_ADMINS``) with a
session from the home campus (``canvas.admin.is_operator``). Changes need that
session's CSRF token and a request from the connector's own pages or the home
campus's Canvas. A change to a campus is written to that campus's change log,
so its own administrators see it too.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from ..campus.invites import create_invite, list_invites, revoke
from ..campus.model import ACTIVE, PAUSED, Campus, https_origin
from ..campus.scope import using
from ..campus.store import get_campus, list_campuses, put_campus
from ..canvas import admin
from ..canvas.spend_cap import get_campus_spend_cents
from ..config import settings
from ..dependencies import get_redis_client
from ..lti.deep_linking import public_base
from ..lti.session import SessionPayload
from ..origins import campus_trusted_origins, canvas_origins_of, require_trusted_origin
from ..utils.rate_limit import enforce_rate_limit
from .canvas_admin import _Cookies, _require_admin, _who

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/canvas/admin/api/campuses", tags=["campuses"])

NOT_AN_OPERATOR = "This is for the people who run Equalify Iris for every campus."


async def _require_operator(redis: Redis, cookies: _Cookies) -> tuple[SessionPayload, str]:
    if not settings.multi_campus:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    session, cookie = await _require_admin(redis, cookies)
    if not admin.is_operator(session.campus, session.canvas_user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NOT_AN_OPERATOR)
    return session, cookie


async def _require_operator_change(
    request: Request, redis: Redis, cookies: _Cookies, csrf_token: str | None,
) -> SessionPayload:
    from .canvas_panorama import _require_csrf

    session, cookie = await _require_operator(redis, cookies)
    _require_csrf(cookie, csrf_token)
    require_trusted_origin(request)
    await enforce_rate_limit(redis, bucket="operator", actor=session.user_id, limit=30, window_seconds=60)
    return session


def _api_key_set(campus: Campus) -> bool:
    try:
        return bool(campus.api_client_id and campus.api_secret())
    except RuntimeError:  # stored under another TOKEN_ENCRYPTION_KEY
        return False


async def _row(redis: Redis, campus: Campus) -> dict[str, Any]:
    async with using(redis, campus):
        spend = await get_campus_spend_cents(redis)
    return {
        "slug": campus.slug,
        "name": campus.label,
        "home": campus.is_home,
        "status": campus.status,
        "canvas_url": campus.canvas_url,
        "keys": [
            {"client_id": cid, "kind": kind, "deployments": len(campus.deployments.get(cid, []))}
            for cid, kind in campus.lti_keys.items()
        ],
        "api_key": _api_key_set(campus),
        "api_client_id": campus.api_client_id,
        "iris_url": campus.iris_url,
        "iris_token": bool(campus.iris_token),
        "cap_usd": campus.monthly_cap_usd,
        "spend_month_cents": spend,
        "extra_origins": campus.extra_origins,
        "note": campus.note,
        "created_at": campus.created_at,
    }


async def _overview(request: Request, redis: Redis) -> dict[str, Any]:
    base = public_base(request)
    return {
        "campuses": [await _row(redis, c) for c in await list_campuses(redis, fresh=True)],
        "invites": [
            {
                "token": i.token, "name": i.name, "slug": i.slug, "canvas_url": i.canvas_url,
                "created_by": i.created_by, "created_at": i.created_at, "expires_at": i.expires_at,
                "used": i.used, "url": f"{base}/lti/register/{i.token}",
            }
            for i in await list_invites(redis)
        ],
        "shared_iris": str(settings.iris_api_base_url or ""),
    }


@router.get("")
async def api_campuses(
    request: Request,
    redis: Redis = Depends(get_redis_client),
    cookies: _Cookies = Depends(),
) -> JSONResponse:
    await _require_operator(redis, cookies)
    return JSONResponse(await _overview(request, redis))


@router.post("/invites")
async def api_create_invite(
    payload: dict[str, Any],
    request: Request,
    redis: Redis = Depends(get_redis_client),
    cookies: _Cookies = Depends(),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    """``{"name", "canvas_url", "slug"}``: an invite for a campus to join."""
    session = await _require_operator_change(request, redis, cookies, csrf_token)
    try:
        invite = await create_invite(
            redis, name=str(payload.get("name") or ""), canvas_url=str(payload.get("canvas_url") or ""),
            slug=str(payload.get("slug") or ""), by=_who(session),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    logger.info("Operator %s invited %s (%s) at %s", _who(session), invite.name, invite.slug, invite.canvas_url)
    return JSONResponse(await _overview(request, redis))


@router.delete("/invites")
async def api_revoke_invite(
    token: str,
    request: Request,
    redis: Redis = Depends(get_redis_client),
    cookies: _Cookies = Depends(),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    session = await _require_operator_change(request, redis, cookies, csrf_token)
    if not await revoke(redis, token):
        raise HTTPException(status_code=404, detail="That invite has already expired or been revoked.")
    logger.info("Operator %s revoked an invite", _who(session))
    return JSONResponse(await _overview(request, redis))


def _iris_url(value: str) -> str:
    """An Iris address: https, a host name, and an optional port and path."""
    parsed = urlparse(value.strip())
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = -1
    if (
        parsed.scheme != "https" or not host or ":" in host or host.replace(".", "").isdigit()
        or parsed.username or parsed.password or parsed.query or parsed.fragment or port == -1
    ):
        raise ValueError("An Iris address is https://, a host name and an optional port and path, such as "
                         "https://iris.example.edu.")
    return f"https://{host}{f':{port}' if port not in (None, 443) else ''}{parsed.path.rstrip('/')}"


async def _checked_origins(redis: Redis, campus: Campus, raw: Any) -> list[str]:
    items = raw if isinstance(raw, list) else str(raw or "").replace("\n", ",").split(",")
    found: list[str] = []
    for item in (str(i).strip() for i in items):
        if not item:
            continue
        origin = https_origin(item)
        if not origin:
            raise ValueError(f"{item} is not a Canvas address: use https:// and a host name.")
        if origin not in found:
            found.append(origin)
    if len(found) > 10:
        raise ValueError("Give at most ten other Canvas addresses.")
    for other in await list_campuses(redis, fresh=True):
        if other.slug == campus.slug:
            continue
        taken = set(campus_trusted_origins(other)) | set(canvas_origins_of(other.canvas_url))
        clash = next((o for o in found if o in taken), None)
        if clash:
            raise ValueError(f"{clash} is {other.label}'s Canvas.")
    return found


async def _apply(redis: Redis, campus: Campus, payload: dict[str, Any]) -> list[str]:
    """Change ``campus`` as ``payload`` says; what changed, in words for the log.
    ValueError, saying why, for a value that can't be used."""
    said: list[str] = []
    if "status" in payload:
        value = str(payload["status"])
        if value not in (ACTIVE, PAUSED):
            raise ValueError("The status is active or paused.")
        if value != campus.status:
            campus.status = value
            said.append("paused Equalify Iris for this campus" if value == PAUSED else "resumed Equalify Iris")
    if "cap_usd" in payload:
        try:
            cap = int(payload["cap_usd"] or 0)
        except (TypeError, ValueError):
            raise ValueError("The monthly cap is a whole number of dollars.") from None
        if not 0 <= cap <= 100_000:
            raise ValueError("The monthly cap is between 0 and 100,000 dollars.")
        if cap != campus.monthly_cap_usd:
            campus.monthly_cap_usd = cap
            said.append(f"set the campus's monthly cap to ${cap:,}" if cap else "removed the campus's monthly cap")
    if "name" in payload:
        name = " ".join(str(payload["name"] or "").split())
        if not name or len(name) > 120:
            raise ValueError("Enter the campus's name, up to 120 characters.")
        if name != campus.name:
            campus.name = name
            said.append(f"renamed the campus {name}")
    if "note" in payload:
        note = str(payload["note"] or "").strip()
        if len(note) > 500:
            raise ValueError("Keep the note under 500 characters.")
        campus.note = note
    if "extra_origins" in payload:
        origins = await _checked_origins(redis, campus, payload["extra_origins"])
        if origins != campus.extra_origins:
            campus.extra_origins = origins
            said.append("changed the other addresses of the campus's Canvas")
    if "iris_url" in payload:
        if campus.is_home:
            raise ValueError("The home campus converts with the Iris in the server's .env file.")
        url = _iris_url(str(payload["iris_url"])) if str(payload["iris_url"] or "").strip() else ""
        token = str(payload.get("iris_token") or "").strip()
        if url != campus.iris_url or token:
            current = campus.iris() if url and url == campus.iris_url and not token else None
            campus.set_iris(url, current[1] if current else token)
            said.append(f"set the campus's Iris to {url}" if url else "moved the campus to the shared Iris")
    return said


@router.post("/{slug}")
async def api_update_campus(
    slug: str,
    payload: dict[str, Any],
    request: Request,
    redis: Redis = Depends(get_redis_client),
    cookies: _Cookies = Depends(),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    """Change a campus: ``status``, ``cap_usd``, ``name``, ``note``,
    ``extra_origins``, and ``iris_url`` with ``iris_token``."""
    session = await _require_operator_change(request, redis, cookies, csrf_token)
    campus = await get_campus(redis, slug, fresh=True)
    if campus is None:
        raise HTTPException(status_code=404, detail="No such campus.")
    try:
        said = await _apply(redis, campus, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await put_campus(redis, campus)
    by = _who(session)
    async with using(redis, campus):
        for text in said:
            await admin.log_change(redis, by=by, text=text)
    for text in said:
        logger.info("Operator %s %s (campus %s)", by, text, campus.slug)
    return JSONResponse(await _overview(request, redis))
