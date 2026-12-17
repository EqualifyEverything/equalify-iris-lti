"""Routes for an instructor's Canvas authorization (OAuth2).

* ``GET /canvas/oauth/authorize`` needs an LTI session. It stores a random
  state with the platform, session and return URL, then sends the browser
  to Canvas's ``/login/oauth2/auth`` page.
* ``GET /canvas/oauth/callback`` is where Canvas sends the browser back,
  with ``code`` and ``state``. It checks the state, exchanges the code for
  tokens (``user_oauth.exchange_code``), stores them and returns to the
  return URL.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from redis.asyncio import Redis

from ..campus.scope import current, enter
from ..campus.store import get_campus
from ..canvas.identity import same_canvas_user
from ..canvas.user_oauth import (
    USER_SCOPES,
    OAuthState,
    UserOAuthError,
    authorization_url,
    exchange_code,
    new_oauth_state_token,
    put_oauth_state,
    put_user_token,
    take_oauth_state,
)
from ..config import settings
from ..dependencies import get_redis_client
from ..lti.platform import PlatformInstall
from ..lti.platform_store import (
    claim_course_owner_if_unset,
    get_platform,
    get_platform_for_course,
)
from ..lti.session import SESSION_COOKIE, get_session, open_session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/canvas/oauth", tags=["canvas-oauth"])


# The same list the refresh sends (see ``user_oauth``), so the two can't
# drift apart.
_USER_SCOPES = USER_SCOPES


def _build_redirect_uri(request: Request) -> str:
    """Compute the absolute callback URL Canvas should redirect to.

    Uses ``LTI_PUBLIC_URL`` when it is set, as the launch does: behind a
    proxy or tunnel the URL the request implies can say http.
    """
    public_url = (settings.lti_public_url or "").rstrip("/")
    if public_url:
        return f"{public_url}/canvas/oauth/callback"
    return str(request.url_for("canvas_oauth_callback"))


async def _platform_for_session(redis: Redis, session) -> PlatformInstall | None:
    """The Canvas install of the session's course, recorded at launch."""
    if not session.course_id:
        return None
    platform_id = await get_platform_for_course(redis, session.course_id)
    if not platform_id:
        return None
    return await get_platform(redis, platform_id)


def _problem_page(title: str, text: str, *, status_code: int) -> HTMLResponse:
    from ..lti.html import esc, new_nonce, page

    body = f'<main><h1>{esc(title)}</h1><p class="lede">{esc(text)}</p></main>'
    return page("Equalify Iris", body, nonce=new_nonce(), status_code=status_code)


async def _discard_token(platform: PlatformInstall, token: Any) -> None:
    """Best effort: revoke a token Canvas issued for an authorization this
    tool refused (``DELETE /login/oauth2/token``, Instructure's OAuth2
    endpoints), so it is not left on that person's approved integrations."""
    import httpx

    base = str(getattr(platform, "canvas_api_base", "") or "").rstrip("/")
    if base.endswith("/api/v1"):
        base = base[: -len("/api/v1")]
    if not base:
        return
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.delete(
                f"{base}/login/oauth2/token",
                headers={"Authorization": f"Bearer {token.access_token}"},
            )
    except Exception:  # nothing stored it; this is tidying up
        logger.warning("Could not revoke a refused Canvas authorization's token")


def _not_set_up() -> HTMLResponse:
    """For a campus whose Canvas API key the tool doesn't have yet."""
    return _problem_page(
        "Equalify Iris isn't set up yet",
        f"Equalify Iris can't connect to Canvas at {current().label} until a Canvas "
        "administrator adds the tool's Canvas API key on the Iris administration page.",
        status_code=409,
    )


def _open_from_your_course() -> HTMLResponse:
    """For a session Iris can't be connected from: one with no course (from
    Admin > Equalify Iris), or one without the Canvas user id the callback
    checks (a key whose privacy level isn't public)."""
    return _problem_page(
        "Open Equalify Iris from your course",
        "Open Equalify Iris from your course navigation in Canvas, then connect it from there.",
        status_code=409,
    )


def _safe_return_url(return_url: str, platform: PlatformInstall) -> str:
    """Where the callback may send the browser: this tool's own pages, or the
    institution's Canvas. Anything else (a link someone crafted with
    ``return_url=https://elsewhere``) goes to the Canvas home page instead."""
    from urllib.parse import urlsplit

    from ..canvas.disclaimer import safe_next

    value = (return_url or "").strip()
    domain = str(getattr(platform, "canvas_domain", "") or "").strip().lower()
    parts = urlsplit(value)
    if (
        domain
        and parts.scheme == "https"
        and (parts.netloc or "").lower() == domain
        and not any(ord(ch) <= 0x20 or ch == "\\" for ch in value)
    ):
        return value
    fallback = f"https://{domain}/" if domain else "/canvas/review"
    return safe_next(value, default=fallback)


@router.get("/authorize")
async def authorize(
    request: Request,
    return_url: str = Query("/", description="Where to redirect after consent"),
    popup: int = Query(0, description="1 when opened in a popup window"),
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> Response:
    """Send the instructor to Canvas to authorize Iris."""

    if not iris_lti_session:
        raise HTTPException(status_code=401, detail="No LTI session")
    session = await open_session(redis, iris_lti_session)
    if session is None:
        raise HTTPException(status_code=401, detail="LTI session expired")
    if not session.course_id:
        return _open_from_your_course()

    # Only course staff connect the tool to Canvas, and only after the Iris
    # disclaimer: someone who has not accepted it reads it first and then
    # comes straight back here (in the overlay's popup too).
    from ..canvas.disclaimer import disclaimer_url, has_accepted
    from ..lti.roles import is_staff

    if not is_staff(session.roles):
        raise HTTPException(
            status_code=403, detail="Only course staff can connect Equalify Iris to Canvas.",
        )
    if not await has_accepted(redis, session.user_id):
        here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(url=disclaimer_url(here), status_code=302)
    # The approval is checked against the Canvas account that launched the
    # tool (see the callback).
    if not session.canvas_user_id:
        return _open_from_your_course()

    platform = await _platform_for_session(redis, session)
    if platform is None:
        return _open_from_your_course()
    campus = current()
    if not campus.api_client_id or not campus.api_secret():
        return _not_set_up()

    is_popup = bool(popup)
    state = new_oauth_state_token()
    await put_oauth_state(
        redis,
        state,
        OAuthState(
            platform_id=platform.platform_id,
            session_id=iris_lti_session,
            return_url=_safe_return_url(return_url, platform),
            popup=is_popup,
        ),
    )

    redirect_uri = _build_redirect_uri(request)
    url = authorization_url(
        platform,
        redirect_uri=redirect_uri,
        state=state,
        scopes=_USER_SCOPES,
    )
    logger.info(
        "OAuth authorize: user=%s course=%s platform=%s popup=%s",
        session.user_id, session.course_id, platform.platform_id, is_popup,
    )

    # A short page rather than a redirect. Canvas's authorization page
    # refuses to be framed, so the script moves the top window there. In the
    # popup, this request may end the disclaimer's form post, and that page's
    # CSP (form-action 'self') would stop a redirect on to Canvas; a new
    # navigation started by script is not covered.
    import html as _h
    safe_url = _h.escape(url, quote=True)
    body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Authorizing Iris...</title>
<style>body{{font:14px system-ui,sans-serif;padding:2rem;color:#1d1d1d;}}
a{{color:#0a5fb5;}}</style></head><body>
<p>Redirecting to Canvas for one-time authorization...</p>
<p>If you are not redirected automatically,
<a href="{safe_url}" target="_top" rel="noopener">click here to continue</a>.</p>
<script>
  try {{
    if (window.top && window.top !== window.self) {{
      window.top.location.href = {repr(url)};
    }} else {{
      window.location.href = {repr(url)};
    }}
  }} catch (e) {{
    window.location.href = {repr(url)};
  }}
</script>
</body></html>"""
    return HTMLResponse(content=body, status_code=200)


@router.get("/callback", name="canvas_oauth_callback")
async def callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
    redis: Redis = Depends(get_redis_client),
) -> RedirectResponse:
    """Canvas redirects here after the user approves consent."""

    if error:
        logger.warning(
            "OAuth callback received error: %s (%s)", error, error_description,
        )
        # Show Canvas's own error, so the instructor can pass it on to
        # whoever runs the tool.
        raise HTTPException(
            status_code=400,
            detail=f"Canvas OAuth declined: {error} ({error_description})",
        )
    if not code or not state:
        raise HTTPException(status_code=400, detail="Missing code or state")

    stashed = await take_oauth_state(redis, state)
    if stashed is None:
        raise HTTPException(status_code=400, detail="Unknown or expired state")

    # The session that started the authorization names the campus.
    session = await get_session(redis, stashed.session_id)
    campus = await get_campus(redis, session.campus) if session else None
    if session is None or campus is None:
        # User let too much time pass between launch and consent; the
        # launch session cookie has aged out. Send them back through.
        raise HTTPException(
            status_code=401,
            detail="LTI session expired during OAuth handshake; please re-launch.",
        )
    await enter(redis, campus)

    platform = await get_platform(redis, stashed.platform_id)
    if platform is None:
        raise HTTPException(status_code=400, detail="Unknown platform in state")

    redirect_uri = _build_redirect_uri(request)
    try:
        token = await exchange_code(platform, code=code, redirect_uri=redirect_uri)
    except UserOAuthError as exc:
        logger.exception("Canvas code exchange failed for user=%s", session.user_id)
        raise HTTPException(
            status_code=502,
            detail=f"Canvas token exchange failed: {exc}",
        ) from exc

    # The authorization belongs to the person who started it. Canvas's token
    # response names the account that approved it (``user.id``); it must be
    # the account that launched the tool (``$Canvas.user.id``, kept in the
    # session). Otherwise someone could start an authorization in their own
    # session and get another faculty member to approve it, and that
    # person's Canvas access would be stored under the first person here.
    # This holds whichever browser finishes the flow, so it needs no cookie
    # (a cookie set in Canvas's iframe is not sent to this top-level page in
    # browsers that keep third-party cookies apart, such as Firefox).
    if not same_canvas_user(session.canvas_user_id, token.canvas_user_id):
        logger.warning(
            "OAuth callback refused: Canvas user %s approved an authorization that Canvas "
            "user %s started (user=%s course=%s)",
            token.canvas_user_id or "?", session.canvas_user_id or "?",
            session.user_id, session.course_id,
        )
        await _discard_token(platform, token)
        return _problem_page(
            "Equalify Iris was not connected",
            "The Canvas account that approved this is not the one that opened Equalify Iris. "
            "Open Equalify Iris from your course in Canvas, signed in as yourself, and connect "
            "it from there.",
            status_code=403,
        )

    await put_user_token(
        redis, platform.platform_id, session.user_id, token,
    )
    logger.info(
        "OAuth callback: stored user_token for platform=%s user=%s scopes=%d",
        platform.platform_id, session.user_id, len(_USER_SCOPES),
    )

    # The first instructor or TA of the course to authorize becomes its
    # owner; the watcher scans the course with the owner's token. (Course
    # roles only: someone who teaches elsewhere does not own this course.)
    from ..lti.roles import is_teacher

    if is_teacher(session.roles) and session.course_id:
        claimed = await claim_course_owner_if_unset(
            redis, course_id=session.course_id, user_id=session.user_id,
        )
        if claimed:
            logger.info(
                "Course %s owner claimed by user=%s; watcher will use their token",
                session.course_id, session.user_id,
            )

    # Popup mode: the overlay opened this flow in a small window. Tell the
    # opener (the Canvas page running the overlay) that it worked, then
    # close. The opener checks again and redraws its badges. The message
    # goes to "*" because the opener is on Canvas's origin; it carries no
    # data, and the overlay checks its ``type``.
    if stashed.popup:
        body = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Iris authorized</title>
<style>body{font:14px system-ui,sans-serif;padding:2rem;color:#1d1d1d;text-align:center;}</style>
</head><body>
<p>✓ Iris is authorized. You can close this window.</p>
<script>
  try {
    if (window.opener && !window.opener.closed) {
      window.opener.postMessage({ type: "iris-oauth", ok: true }, "*");
    }
  } catch (e) {}
  setTimeout(function () { try { window.close(); } catch (e) {} }, 300);
</script>
</body></html>"""
        return HTMLResponse(content=body, status_code=200)

    return RedirectResponse(url=stashed.return_url or "/", status_code=302)
