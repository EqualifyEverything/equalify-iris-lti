"""A campus's admin page: usage across its courses, and the settings that
apply to all of them (``canvas.admin``). Mounted at ``/canvas/admin``.

Open to root account administrators in the campus's Canvas and to the people
listed in ``TOOL_ADMINS`` (home campus) or added on the page
(``canvas.admin.may_administer``), with the session from Admin > Equalify
Iris in Canvas (its own cookie) or from the tool in a course. The session's
campus is the one the page shows. Changes need that session's CSRF token and
a request from the campus's Canvas or the connector's own pages. The
operator's view of every campus is in ``api.campuses``.
"""

from __future__ import annotations

import html
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response
from redis.asyncio import Redis

from ..campus.scope import current, enter
from ..canvas import admin
from ..config import settings
from ..dependencies import get_redis_client
from ..lti.session import ADMIN_SESSION_COOKIE, SESSION_COOKIE, SessionPayload, open_session
from ..origins import canvas_origins_of, frame_ancestors, require_trusted_origin
from ..utils.rate_limit import enforce_rate_limit

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/canvas/admin", tags=["canvas-admin"])

_TEMPLATE = Path(__file__).parent.parent / "web" / "canvas_review" / "admin.html"

_NOT_AN_ADMIN_PAGE = (
    "<!doctype html><html lang='en'><head><meta charset='utf-8'><title>Iris administration</title></head>"
    "<body style='font-family:system-ui;padding:2rem;max-width:40rem;'>"
    f"<h1>Iris administration</h1><p>{html.escape(admin.NOT_AN_ADMIN)}</p></body></html>"
)


class _Cookies:
    """The two sessions that can open this page: the admin launch's, then the
    course launch's."""

    def __init__(
        self,
        admin_cookie: str | None = Cookie(default=None, alias=ADMIN_SESSION_COOKIE),
        course_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    ) -> None:
        self.values = [value for value in (admin_cookie, course_cookie) if value]


async def _admin_session(redis: Redis, cookies: _Cookies) -> tuple[SessionPayload, str] | None:
    """The first session that may open this page, and its cookie value. Its
    campus is the one the page shows and changes."""
    for cookie in cookies.values:
        session = await open_session(redis, cookie)
        if session is not None and await admin.may_administer(
            redis, root_admin=session.root_admin, canvas_user_id=session.canvas_user_id, login_id=session.login_id,
        ):
            return session, cookie
    return None


async def _require_admin(redis: Redis, cookies: _Cookies) -> tuple[SessionPayload, str]:
    if not cookies.values:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="No LTI session")
    found = await _admin_session(redis, cookies)
    if found is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=admin.NOT_AN_ADMIN)
    return found


def _framed(response: Response) -> Response:
    response.headers["Content-Security-Policy"] = f"frame-ancestors {' '.join(frame_ancestors())}"
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("", response_class=HTMLResponse)
async def admin_page(
    redis: Redis = Depends(get_redis_client),
    cookies: _Cookies = Depends(),
) -> Response:
    found = await _admin_session(redis, cookies)
    if found is None:
        return _framed(HTMLResponse(_NOT_AN_ADMIN_PAGE, status_code=status.HTTP_403_FORBIDDEN))
    from .canvas_panorama import _csrf_token_for
    from .canvas_review import _fill

    session, cookie = found
    campus = current()
    operator = bool(settings.multi_campus) and admin.is_operator(
        session.campus, session.canvas_user_id,
    )
    page = _fill(
        _TEMPLATE.read_text(encoding="utf-8"),
        html={"csrf_token": _csrf_token_for(cookie), "campus_name": campus.label},
        js={
            "canvas_origin": (canvas_origins_of(campus.canvas_url) or [""])[0],
            "is_operator": "1" if operator else "",
        },
    )
    return _framed(HTMLResponse(page))


@router.get("/api/usage")
async def api_usage(
    redis: Redis = Depends(get_redis_client),
    cookies: _Cookies = Depends(),
) -> JSONResponse:
    await _require_admin(redis, cookies)
    return JSONResponse(await admin.usage(redis))


@router.get("/api/settings")
async def api_settings(
    redis: Redis = Depends(get_redis_client),
    cookies: _Cookies = Depends(),
) -> JSONResponse:
    await _require_admin(redis, cookies)
    return JSONResponse(await admin.describe(redis))


@router.post("/api/settings")
async def api_save_settings(
    payload: dict[str, Any],
    request: Request,
    redis: Redis = Depends(get_redis_client),
    cookies: _Cookies = Depends(),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    """Save ``{"settings": {name: value, ...}}``; answers with the settings
    as they now stand."""
    session = await _require_change(request, redis, cookies, csrf_token, bucket="admin_settings")
    changes = payload.get("settings")
    if not isinstance(changes, dict) or not changes:
        raise HTTPException(status_code=400, detail="Send the settings to change.")
    try:
        await admin.save(redis, changes, by=_who(session))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(await admin.describe(redis))


def _who(session: SessionPayload) -> str:
    return session.user_name or session.user_email or f"Canvas user {session.canvas_user_id}"


async def _require_change(
    request: Request, redis: Redis, cookies: _Cookies, csrf_token: str | None, *, bucket: str,
) -> SessionPayload:
    """An administrator's session, its CSRF token, a trusted origin, and room
    in the rate limit: what every change on this page needs."""
    from .canvas_panorama import _require_csrf

    session, cookie = await _require_admin(redis, cookies)
    _require_csrf(cookie, csrf_token)
    require_trusted_origin(request)
    await enforce_rate_limit(redis, bucket=bucket, actor=session.user_id, limit=20, window_seconds=60)
    return session


@router.post("/api/api-key")
async def api_set_api_key(
    payload: dict[str, Any],
    request: Request,
    redis: Redis = Depends(get_redis_client),
    cookies: _Cookies = Depends(),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    """The campus's Canvas API key: ``{"client_id", "client_secret"}``. The
    home campus's is in the server's ``.env`` instead."""
    from ..campus.store import get_campus, put_campus
    from ..lti.registration import checked_api_key

    session = await _require_change(request, redis, cookies, csrf_token, bucket="admin_settings")
    campus = current()
    if campus.is_home:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This campus's API key is set in the server's .env file "
                   "(CANVAS_OAUTH_CLIENT_ID and CANVAS_OAUTH_CLIENT_SECRET).",
        )
    try:
        client_id, secret = checked_api_key(
            str(payload.get("client_id") or ""), str(payload.get("client_secret") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not client_id:
        raise HTTPException(status_code=422, detail="Enter the API key's client ID and key.")
    latest = await get_campus(redis, campus.slug, fresh=True)
    if latest is None:
        raise HTTPException(status_code=404, detail="This campus is no longer registered.")
    latest.set_api_key(client_id, secret)
    await put_campus(redis, latest)
    await enter(redis, latest)
    await admin.log_change(redis, by=_who(session), text=f"set the Canvas API key (client ID {client_id})")
    logger.info("Admin %s set the Canvas API key of campus %s", _who(session), latest.slug)
    return JSONResponse(await admin.describe(redis))


@router.post("/api/people")
async def api_add_person(
    payload: dict[str, Any],
    request: Request,
    redis: Redis = Depends(get_redis_client),
    cookies: _Cookies = Depends(),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    """Let someone open this page: ``{"kind": "login_id" or "canvas_user_id",
    "value": "...", "name": "..."}``. Answers with the settings, the people
    and the change log."""
    session = await _require_change(request, redis, cookies, csrf_token, bucket="admin_people")
    try:
        await admin.add_person(
            redis, str(payload.get("kind") or ""), str(payload.get("value") or ""),
            str(payload.get("name") or ""), by=_who(session),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(await admin.describe(redis))


@router.delete("/api/people")
async def api_remove_person(
    key: str,
    request: Request,
    redis: Redis = Depends(get_redis_client),
    cookies: _Cookies = Depends(),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    """Take someone added on this page off it, by the ``key`` the list gives."""
    session = await _require_change(request, redis, cookies, csrf_token, bucket="admin_people")
    if not await admin.remove_person(redis, key, by=_who(session)):
        raise HTTPException(status_code=404, detail="That person was not added on this page.")
    return JSONResponse(await admin.describe(redis))
