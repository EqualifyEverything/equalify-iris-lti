"""LTI 1.3 endpoints: the launch (``/lti/login``, ``/lti/launch`` and
``/lti/launch/verified``), what Canvas reads when a key is set up
(``/lti/jwks``, ``/lti/config.json``, ``/lti/admin-config.json``,
``/lti/icon.png``) and the editor button's picker (``/lti/deep-link``).
The pages a launch opens are in ``connector.api``; campuses joining by
Dynamic Registration use ``connector.lti.registration``.

Every login and launch belongs to the campus whose key it names
(``client_id``): its issuer, endpoints and deployments are checked, and the
session it starts works on that campus's data.
"""

from __future__ import annotations

import hmac
import logging
import re
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from redis.asyncio import Redis

from ..campus.model import ADMIN_KEY, Campus
from ..campus.scope import enter
from ..campus.store import campus_for_client, get_campus, note_deployment
from ..config import settings
from ..dependencies import get_redis_client
from ..origins import origin_of
from . import brand, deep_linking, platform_storage
from .config import get_lti_settings
from .environments import SANDBOXES, environment_for_issuer, environment_named, environments
from .html import esc, new_nonce, page
from .jwt_validation import (
    LaunchClaims,
    LtiValidationError,
    claims_from_raw,
    unverified_audience,
    validate_launch_jwt,
)
from .keys import jwks_document
from .platform import build_install_from_launch
from .platform_store import claim_course_owner_if_unset, mark_course_seen, put_platform
from .roles import is_staff, is_teacher
from .session import (
    ADMIN_SESSION_COOKIE,
    SESSION_COOKIE,
    STATE_COOKIE_PATH,
    SessionPayload,
    StatePayload,
    new_session_id,
    new_state_token,
    put_pending_launch,
    put_session,
    put_state,
    state_cookie_name,
    take_pending_launch,
    take_state,
)

logger = logging.getLogger(__name__)

_STORAGE_TARGET_SHAPE = re.compile(r"[A-Za-z0-9_-]{1,64}")

router = APIRouter(prefix="/lti", tags=["lti"])

ADMIN_PATH = "/canvas/admin"

# What Canvas sends with each launch, by Instructure's variable substitutions.
# The same for a key set up by hand (``/lti/config.json``) and one that
# registers itself (``lti.registration``).
COURSE_CUSTOM_FIELDS = {
    "course_id": "$Canvas.course.id",
    "user_id": "$Canvas.user.id",
    # The school's own Canvas host, such as school.instructure.com. Every
    # Canvas Cloud school shares the LTI issuer, so this says which school a
    # launch is from.
    "canvas_api_domain": "$Canvas.api.domain",
    # Who may open the admin page: "true" for root account admins, and the
    # username the user signs in with, for people added there by login ID.
    "root_admin": "$Canvas.user.isRootAccountAdmin",
    "login_id": "$Canvas.user.loginId",
}
ADMIN_CUSTOM_FIELDS = {
    "user_id": "$Canvas.user.id",
    "root_admin": "$Canvas.user.isRootAccountAdmin",
    "login_id": "$Canvas.user.loginId",
}


def _require_enabled() -> None:
    if not get_lti_settings().enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="LTI integration disabled",
        )


@router.post("/login")
@router.get("/login")
async def login(
    request: Request,
    redis: Redis = Depends(get_redis_client),
) -> Response:
    """OIDC login initiation.

    Canvas calls this either as GET (with query params) or POST (form
    body) depending on the placement. Both shapes carry the same fields.

    The ``state`` sent on to Canvas is tied to this browser: a cookie named
    after it, and, when Canvas offers ``lti_storage_target``, Canvas's
    platform storage too (for iframes where the cookie is blocked). The
    launch checks one or the other.
    """

    _require_enabled()
    params: dict[str, str] = {}
    if request.method == "POST":
        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
    else:
        params = dict(request.query_params)

    iss = params.get("iss", "")
    login_hint = params.get("login_hint", "")
    lti_message_hint = params.get("lti_message_hint")
    target_link_uri = params.get("target_link_uri", "")
    client_id = params.get("client_id", "")

    cfg = get_lti_settings()
    # The key names the campus. Canvas sends client_id with every login; a
    # login without one is taken as the home campus's course key.
    campus = await campus_for_client(redis, client_id) if client_id else await get_campus(redis, None)
    if campus is None:
        raise HTTPException(status_code=400, detail="Unexpected client_id")
    client_id = client_id or campus.course_client_id()
    env = environment_for_issuer(iss, campus)
    if env is None:
        logger.warning(
            "LTI login issuer mismatch: got=%r expected one of %r (campus=%s client_id=%r)",
            iss, [e.issuer for e in environments(campus)], campus.slug, client_id,
        )
        raise HTTPException(status_code=400, detail="Unknown issuer")
    await enter(redis, campus)

    storage_target = (params.get("lti_storage_target") or "").strip()
    if not _STORAGE_TARGET_SHAPE.fullmatch(storage_target):
        storage_target = ""

    state = new_state_token()
    nonce = new_state_token()
    payload = StatePayload(
        nonce=nonce,
        login_hint=login_hint,
        lti_message_hint=lti_message_hint,
        target_link_uri=target_link_uri,
        issuer=iss,
        client_id=client_id,
        state=state,
        storage_target=storage_target or None,
        environment=env.name,
        campus=campus.slug,
    )
    await put_state(redis, payload)

    # Build the redirect_uri from LTI_PUBLIC_URL when it is set. Behind a
    # proxy or tunnel that doesn't forward the scheme, request.url_for()
    # gives an http:// URL and Canvas rejects the mismatch.
    public_url = (settings.lti_public_url or "").rstrip("/")
    if public_url:
        redirect_uri = f"{public_url}/lti/launch"
    else:
        redirect_uri = str(request.url_for("lti_launch"))

    query = urlencode(
        {
            "scope": "openid",
            "response_type": "id_token",
            "response_mode": "form_post",
            "prompt": "none",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "nonce": nonce,
            "login_hint": login_hint,
            "lti_message_hint": lti_message_hint or "",
        }
    )
    auth_url = f"{env.auth_login_url}?{query}"
    resp: Response
    if cfg.state_check and storage_target:
        resp = platform_storage.login_page(
            auth_url=auth_url, state=state, target=storage_target, oidc_origin=env.oidc_origin,
        )
    else:
        resp = RedirectResponse(url=auth_url, status_code=302)
    if cfg.state_check:
        resp.set_cookie(
            state_cookie_name(state) or "",
            "1",
            max_age=cfg.state_ttl_seconds,
            path=STATE_COOKIE_PATH,
            httponly=True,
            secure=True,
            samesite="none",
        )
    return resp


@router.post("/launch", name="lti_launch")
async def launch(
    request: Request,
    id_token: str = Form(...),
    state: str = Form(...),
    redis: Redis = Depends(get_redis_client),
) -> Response:
    """Receive the signed launch token from Canvas, validate, hand off."""

    _require_enabled()
    if not state:
        raise HTTPException(status_code=400, detail="Missing state")

    try:
        campus = await campus_for_client(redis, unverified_audience(id_token))
        if campus is None:
            raise LtiValidationError("Unexpected audience")
        claims = await validate_launch_jwt(id_token, campus)
    except LtiValidationError as exc:
        logger.warning("LTI launch validation failed: %s", exc)
        raise HTTPException(status_code=401, detail="Invalid LTI launch") from exc
    await enter(redis, campus)

    nonce = claims.raw.get("nonce", "")
    stored = await take_state(redis, nonce) if nonce else None
    if stored is None:
        raise HTTPException(status_code=400, detail="Unknown or expired state")

    if stored.issuer != claims.issuer:
        # A login for one Canvas environment answered by another's token.
        logger.warning(
            "LTI launch rejected: login issuer %r, token issuer %r", stored.issuer, claims.issuer,
        )
        raise HTTPException(status_code=400, detail="Issuer mismatch")
    if stored.campus != campus.slug or stored.client_id != claims.audience:
        # A login for one key answered by a token for another.
        logger.warning(
            "LTI launch rejected: login for %s key %s, token for %s key %s",
            stored.campus, stored.client_id, campus.slug, claims.audience,
        )
        raise HTTPException(status_code=400, detail="Key mismatch")

    cfg = get_lti_settings()
    if not hmac.compare_digest(stored.state, state):
        logger.warning("LTI launch rejected: state does not match its login")
        raise HTTPException(status_code=400, detail="State mismatch")
    if cfg.state_check and not _state_cookie_present(request, state):
        if stored.storage_target:
            # The cookie was blocked (Safari in Canvas's iframe): confirm
            # the state through Canvas's platform storage instead.
            token = new_state_token()
            await put_pending_launch(
                redis, token,
                {"raw": claims.raw, "environment": claims.environment, "campus": campus.slug},
            )
            env = environment_named(claims.environment, campus)
            return platform_storage.check_page(
                token=token,
                state=state,
                target=stored.storage_target,
                oidc_origin=env.oidc_origin if env else "",
            )
        logger.warning(
            "LTI launch rejected: no state cookie and no platform storage (issuer=%r)",
            claims.issuer,
        )
        raise HTTPException(
            status_code=400,
            detail=(
                "This launch could not be confirmed in this browser. "
                "Open the tool again from Canvas."
            ),
        )

    resp = await _finish_launch(request, redis, claims, campus)
    if cfg.state_check:
        name = state_cookie_name(state)
        if name:
            resp.delete_cookie(
                name, path=STATE_COOKIE_PATH, secure=True, httponly=True, samesite="none",
            )
    return resp


@router.post("/launch/verified", name="lti_launch_verified")
async def launch_verified(
    request: Request,
    token: str = Form(...),
    redis: Redis = Depends(get_redis_client),
) -> Response:
    """Finish a launch whose state the browser confirmed through Canvas's
    platform storage (see ``platform_storage.check_page``)."""

    _require_enabled()
    # Only the check page, on this tool's own origin, posts here. Another
    # site's form posting someone else's token would sign this browser in as
    # that someone (whose disclaimer acceptance, Canvas connection and
    # actions would then be this browser's).
    _require_own_origin(request)
    pending = await take_pending_launch(redis, token)
    campus = await get_campus(redis, str(pending.get("campus") or "")) if pending else None
    if pending is None or campus is None or not isinstance(pending.get("raw"), dict):
        raise HTTPException(
            status_code=400, detail="This launch has expired. Open the tool again from Canvas.",
        )
    await enter(redis, campus)
    claims = claims_from_raw(
        pending["raw"], environment=str(pending.get("environment") or "production"), campus=campus.slug,
    )
    return await _finish_launch(request, redis, claims, campus)


def _require_own_origin(request: Request) -> None:
    """The request came from a page on this tool's own origin: its Origin
    header says so, or, when a browser sends none, its Referer does."""
    own = origin_of(str(settings.lti_public_url or ""))
    if not own:
        return
    origin = (request.headers.get("origin") or "").rstrip("/")
    if origin:
        ok = origin == own
    else:
        referer = request.headers.get("referer") or ""
        ok = not referer or referer.startswith(own + "/")
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Open the tool again from Canvas.",
        )


def _state_cookie_present(request: Request, state: str) -> bool:
    name = state_cookie_name(state)
    return bool(name) and request.cookies.get(name or "") == "1"


async def _finish_launch(
    request: Request, redis: Redis, claims: LaunchClaims, campus: Campus,
) -> Response:
    """Route a validated launch by what Canvas asked for."""

    from_admin_key = campus.key_kind(claims.audience) == ADMIN_KEY
    if claims.environment not in SANDBOXES:
        try:
            await note_deployment(redis, campus, claims.audience, claims.deployment_id)
        except Exception:  # a record for the operator's page; the launch goes on
            logger.exception("Could not record deployment %s of campus %s", claims.deployment_id, campus.slug)
    if claims.is_deep_linking and not from_admin_key:
        return await deep_linking.start(request, redis, claims)
    admin = from_admin_key or _is_admin_launch(claims)
    if claims.environment in SANDBOXES:
        # Beta and test share course ids with production, and this tool keys
        # its course and platform records by course id: a sandbox launch
        # through the normal path would point the production course at the
        # sandbox. Deep linking writes nothing, so it runs there; the review
        # screens do not.
        logger.info(
            "LTI %s launch for course %s shown the sandbox notice",
            claims.environment, claims.course_id,
        )
        return _sandbox_notice(claims.environment, admin=admin)
    if admin:
        return await _finish_admin_launch(redis, claims)
    if not campus.active:
        return _paused_notice(campus)
    return await _finish_resource_link_launch(request, redis, claims, campus)


def _is_admin_launch(claims: LaunchClaims) -> bool:
    """A launch whose target is the admin page: the admin key's link in the
    Admin menu, or a course key configured with one. Canvas sends an account
    navigation launch no course."""
    return urlparse(claims.target_link_uri or "").path.rstrip("/") == ADMIN_PATH


def _not_an_admin_notice() -> HTMLResponse:
    from ..canvas.admin import NOT_AN_ADMIN

    body = f'<main><h1>Iris administration</h1><p class="lede">{esc(NOT_AN_ADMIN)}</p></main>'
    return page("Iris administration", body, nonce=new_nonce(), status_code=403)


def _students_notice() -> HTMLResponse:
    body = (
        "<main>"
        "<h1>Equalify Iris is for your instructors</h1>"
        '<p class="lede">They use it to make accessible versions of course documents. '
        "When they publish one, you&rsquo;ll see it next to the original document: in "
        "Files, in Modules and wherever the document is linked in the course.</p>"
        "</main>"
    )
    return page("Equalify Iris", body, nonce=new_nonce())


def _paused_notice(campus: Campus) -> HTMLResponse:
    body = (
        "<main>"
        "<h1>Equalify Iris is paused</h1>"
        f'<p class="lede">Equalify Iris is paused for {esc(campus.label)}. Documents already '
        "converted stay where they are. Ask your Canvas administrator when it will be back.</p>"
        "</main>"
    )
    return page("Equalify Iris", body, nonce=new_nonce())


def _sandbox_notice(environment: str, *, admin: bool = False) -> HTMLResponse:
    where = (
        "Open the admin page from Admin in production Canvas."
        if admin
        else "Open this course in production Canvas to review documents. In "
        f"{esc(environment)}, the editor&rsquo;s Equalify Iris button works for testing."
    )
    body = (
        "<main>"
        "<h1>Equalify Iris opens in production Canvas</h1>"
        f'<p class="lede">You opened it from Canvas {esc(environment)}, a copy of production. '
        "Its records and settings are shared with production, so it doesn&rsquo;t open "
        "here.</p>"
        f"<p>{where}</p>"
        "</main>"
    )
    return page("Equalify Iris", body, nonce=new_nonce())


async def _finish_admin_launch(redis: Redis, claims: LaunchClaims) -> Response:
    """The admin page, for Canvas administrators.

    The launch comes from the root account's Admin menu and carries no
    course, so nothing course-related happens: no course records, no Canvas
    authorization, no disclaimer. The session it starts has no course and
    opens the admin page only.
    """
    from ..canvas.admin import may_administer

    if not await may_administer(
        redis, root_admin=claims.is_root_admin, canvas_user_id=claims.canvas_user_id, login_id=claims.login_id,
    ):
        logger.info("Admin launch by user=%s refused: not an administrator of the tool", claims.user_id)
        return _not_an_admin_notice()
    session_id = new_session_id()
    await put_session(
        redis,
        session_id,
        SessionPayload(
            user_id=claims.user_id,
            user_name=claims.user_name,
            user_email=claims.user_email,
            course_id="",
            roles=claims.roles,
            canvas_user_id=claims.canvas_user_id,
            root_admin=claims.is_root_admin,
            login_id=claims.login_id,
            campus=claims.campus,
        ),
    )
    resp = RedirectResponse(url=ADMIN_PATH, status_code=302)
    _set_session_cookie(resp, session_id, name=ADMIN_SESSION_COOKIE, path=ADMIN_PATH)
    return resp


def _set_session_cookie(
    resp: Response, session_id: str, *, name: str = SESSION_COOKIE, path: str = "/",
) -> None:
    resp.set_cookie(
        name,
        session_id,
        max_age=8 * 3600,
        path=path,
        httponly=True,
        secure=True,
        samesite="none",
    )


async def _finish_resource_link_launch(
    request: Request, redis: Redis, claims: LaunchClaims, campus: Campus,
) -> Response:
    """The review UI launch: registry upsert, session, Canvas authorization and the disclaimer."""

    # The tool is for course staff. Students reach it through the course
    # navigation link (visible to every member, which is also how the theme
    # knows to load the Files overlay for them), but they never connect it to
    # Canvas or read the faculty disclaimer: they get a short note and no
    # session, and nothing is written for them.
    if not is_staff(claims.roles):
        logger.info("LTI launch in course %s by a student role: shown the students' note",
                    claims.course_id)
        return _students_notice()

    # Record this Canvas install (issuer, client id, deployment) and where
    # its API lives. The label comes from the launch's tool_platform claim
    # when there is one.
    install = None
    try:
        tool_platform = claims.raw.get(
            "https://purl.imsglobal.org/spec/lti/claim/tool_platform", {}
        )
        label_parts: list[str] = []
        for key in ("name", "product_family_code"):
            v = tool_platform.get(key) if isinstance(tool_platform, dict) else None
            if v:
                label_parts.append(str(v))
        label = " - ".join(label_parts) if label_parts else None

        # The canvas_api_domain custom field carries the school's own Canvas
        # host, which the shared LTI issuer can't tell us.
        custom = claims.raw.get(
            "https://purl.imsglobal.org/spec/lti/claim/custom", {}
        ) or {}
        api_domain_override = (
            custom.get("canvas_api_domain") if isinstance(custom, dict) else None
        )

        install = build_install_from_launch(
            issuer=claims.issuer,
            client_id=claims.audience,
            deployment_id=claims.deployment_id,
            label=label,
        )
        # The campus's own Canvas wins when it is known: CANVAS_API_URL for
        # the home campus, the Canvas it registered from for another. Every
        # Canvas Cloud school shares the issuer canvas.instructure.com, and
        # the custom field can carry that shared host instead of the
        # school's. The campus's address is trusted as is, so a custom
        # domain works too.
        parsed_env_host = ""
        if campus.canvas_url:
            parsed_env = urlparse(campus.canvas_url)
            if parsed_env.scheme == "https":
                parsed_env_host = (parsed_env.netloc or "").strip().lower()
        if parsed_env_host:
            install.canvas_api_base = f"https://{parsed_env_host}/api/v1"
            install.canvas_domain = parsed_env_host
        elif api_domain_override:
            host = str(api_domain_override).strip()
            # From a launch, accept only Canvas hosts, so a platform can't
            # point the connector's API calls somewhere else.
            if host.endswith((".instructure.com", ".canvaslms.com")):
                install.canvas_api_base = f"https://{host}/api/v1"
                install.canvas_domain = host
        install = await put_platform(redis, install)
        # Tie this course to its platform so the watcher knows whose
        # credentials to scan it with.
        if claims.course_id:
            await mark_course_seen(redis, install.platform_id, claims.course_id)
    except Exception:  # never break launches over a registry write
        logger.exception(
            "PlatformInstall upsert failed for issuer=%r deployment_id=%r; "
            "launch continues without registry record",
            claims.issuer, claims.deployment_id,
        )

    session_id = new_session_id()
    await put_session(
        redis,
        session_id,
        SessionPayload(
            user_id=claims.user_id,
            user_name=claims.user_name,
            user_email=claims.user_email,
            course_id=claims.course_id,
            roles=claims.roles,
            canvas_user_id=claims.canvas_user_id,
            root_admin=claims.is_root_admin,
            login_id=claims.login_id,
            campus=claims.campus,
        ),
    )

    # Go where target_link_uri says, unless it is /lti/launch itself (a tool
    # config that sets it to the launch URL would loop); then go to the
    # course's review page.
    raw_target = (claims.target_link_uri or "").strip()
    if raw_target and raw_target.rstrip("/").endswith("/lti/launch"):
        raw_target = ""
    next_url = raw_target or f"/canvas/review?course_id={claims.course_id}"

    # Canvas authorization. Canvas Cloud's REST API takes only user OAuth
    # tokens, not LTI service tokens, so an instructor's first launch goes
    # through Canvas's authorization screen. Later launches find the stored
    # token and skip it; tokens refresh as they are used.
    existing_user_token = None
    if install is not None:
        try:
            from ..canvas.user_oauth import get_user_token

            existing_user_token = await get_user_token(
                redis, install.platform_id, claims.user_id,
            )
        except Exception:
            existing_user_token = None
    if existing_user_token is not None and claims.course_id and is_teacher(claims.roles):
        # A course with no owner (its first one left, say) gets this
        # instructor, so the watcher has a token to scan it with.
        try:
            if await claim_course_owner_if_unset(
                redis, course_id=claims.course_id, user_id=claims.user_id,
            ):
                logger.info("Course %s owner claimed at launch by user=%s", claims.course_id, claims.user_id)
        except Exception:
            logger.exception("could not record course %s's owner", claims.course_id)
    if install is not None and existing_user_token is None:
        from urllib.parse import quote
        # After authorizing, the instructor goes back to the course in
        # Canvas and opens the tool again. That launch finds the stored
        # token and goes straight to the review page.
        canvas_return = (
            f"https://{install.canvas_domain}/courses/{claims.course_id}"
            if install.canvas_domain and claims.course_id
            else next_url
        )
        next_url = (
            f"/canvas/oauth/authorize?return_url={quote(canvas_return, safe='')}"
        )

    # Faculty consent / disclaimer gate. It comes before everything else,
    # the Canvas authorization above included, so nobody connects this tool
    # to their Canvas account before reading what it does; once accepted,
    # the disclaimer continues to whatever was next.
    from ..canvas.disclaimer import disclaimer_url, has_accepted

    if not await has_accepted(redis, claims.user_id):
        next_url = disclaimer_url(next_url)

    resp = RedirectResponse(url=next_url, status_code=302)
    _set_session_cookie(resp, session_id)
    return resp


@router.get("/jwks")
async def jwks() -> JSONResponse:
    """The tool's public keys, which Canvas uses to check its deep linking responses."""

    _require_enabled()
    return JSONResponse(jwks_document())


@router.get("/config.json")
async def tool_config(request: Request) -> JSONResponse:
    """The LTI key's configuration, for Canvas's "Enter URL" or "Paste JSON".

    The format is Instructure's:
    https://developerdocs.instructure.com/services/canvas/external-tools/lti/file.lti_dev_key_config
    Addresses come from LTI_PUBLIC_URL when it is set, so they are right
    behind a proxy that doesn't pass the scheme.
    """

    _require_enabled()
    base = (settings.lti_public_url or "").strip().rstrip("/") or str(request.base_url).rstrip("/")
    return JSONResponse(
        {
            "title": "Equalify Iris for Canvas",
            "description": (
                "Automatically converts PDFs uploaded to Canvas into "
                "accessible, reflowable Canvas Pages."
            ),
            "oidc_initiation_url": f"{base}/lti/login",
            "target_link_uri": f"{base}/canvas/review",
            # Canvas's LTI key generator pre-populates Redirect URIs from
            # ``target_link_uri`` only. The OIDC handshake redirects to
            # ``/lti/launch`` though, so without this explicit list Canvas
            # rejects the post-login redirect with "Invalid redirect_uri".
            "redirect_uris": [
                f"{base}/lti/launch",
                f"{base}/canvas/review",
            ],
            # The tool uses no LTI Advantage services, so the LTI key asks
            # for no scopes. Canvas REST API scopes can't go here; they
            # belong on the separate API key that instructors authorize at
            # /canvas/oauth/authorize.
            "scopes": [],
            "extensions": [
                {
                    "domain": urlparse(base).hostname or "",
                    "tool_id": "equalify-iris-canvas",
                    "platform": "canvas.instructure.com",
                    # Canvas defaults to "anonymous", which leaves name and
                    # email out of the launch and stops $Canvas.user.id
                    # below from expanding. The audit log and the privacy
                    # decisions need a named reviewer, and "public" is the
                    # lowest level that sends name and email.
                    "privacy_level": "public",
                    "settings": {
                        "text": "Equalify Iris",
                        # The tool-level icon (Instructure: "settings" for
                        # tool-level icons, "placement" for placement-specific
                        # ones): the Equalify logo, for the app in Canvas's
                        # lists of apps.
                        "icon_url": f"{base}/lti/icon.png?v={brand.ICON_VERSION}",
                        "placements": [
                            {
                                "placement": "course_navigation",
                                "message_type": "LtiResourceLinkRequest",
                                "text": "Equalify Iris",
                                "target_link_uri": f"{base}/canvas/review",
                                "default": "enabled",
                                "visibility": "members",
                                # Open in a new tab rather than Canvas's
                                # iframe. The launch sets a state cookie on
                                # the tool's domain, which is third-party
                                # inside the iframe, and browsers that block
                                # those stop the launch (Chrome shows only
                                # "refused to connect"). In a tab of its own
                                # the cookie is first-party. Launches that do
                                # run in an iframe, like the editor button,
                                # fall back to platform storage.
                                "windowTarget": "_blank",
                            },
                            {
                                # Deep linking from the Rich Content Editor:
                                # faculty insert links to the tagged PDFs of
                                # approved documents. Keys per Instructure's
                                # Deep Linking and editor_button pages.
                                "placement": "editor_button",
                                "message_type": "LtiDeepLinkingRequest",
                                "text": deep_linking.TOOL_NAME,
                                "target_link_uri": f"{base}/lti/deep-link",
                                "icon_url": f"{base}/lti/icon.png?v={brand.ICON_VERSION}",
                                "selection_width": 720,
                                "selection_height": 560,
                                "visibility": "admins",
                            },
                        ],
                    },
                }
            ],
            "public_jwk_url": f"{base}/lti/jwks",
            "custom_fields": COURSE_CUSTOM_FIELDS,
        }
    )


@router.get("/admin-config.json")
async def admin_tool_config(request: Request) -> JSONResponse:
    """The admin key's configuration: one link, Equalify Iris in the root
    account's Admin menu, which opens the admin page.

    A key of its own, because Canvas shows a key's account navigation link
    only where its app is available, and the course key is often available
    in a few courses only. This key has no course placements, so it can be
    available in the whole account. ``root_account_only`` keeps the link out
    of sub-accounts (Instructure's Navigation Tools page).
    """

    _require_enabled()
    base = (settings.lti_public_url or "").strip().rstrip("/") or str(request.base_url).rstrip("/")
    return JSONResponse(
        {
            "title": "Equalify Iris admin",
            "description": "Usage across courses and the settings of Equalify Iris, for Canvas administrators.",
            "oidc_initiation_url": f"{base}/lti/login",
            "target_link_uri": f"{base}{ADMIN_PATH}",
            "redirect_uris": [f"{base}/lti/launch"],
            "scopes": [],
            "extensions": [
                {
                    "domain": urlparse(base).hostname or "",
                    "tool_id": "equalify-iris-canvas-admin",
                    "platform": "canvas.instructure.com",
                    # Name and email for the admin page's change log.
                    "privacy_level": "public",
                    "settings": {
                        "text": "Equalify Iris",
                        "icon_url": f"{base}/lti/icon.png?v={brand.ICON_VERSION}",
                        "placements": [
                            {
                                "placement": "account_navigation",
                                "message_type": "LtiResourceLinkRequest",
                                "text": "Equalify Iris",
                                "target_link_uri": f"{base}{ADMIN_PATH}",
                                "root_account_only": True,
                                # A new tab, for the same cookie reason as
                                # the course key's link.
                                "windowTarget": "_blank",
                            }
                        ],
                    },
                }
            ],
            "public_jwk_url": f"{base}/lti/jwks",
            "custom_fields": ADMIN_CUSTOM_FIELDS,
        }
    )


@router.get("/deep-link")
async def deep_link_info() -> HTMLResponse:
    """The editor_button placement's target_link_uri. Launches arrive at
    /lti/launch; this only explains itself to someone who opens it."""

    _require_enabled()
    return deep_linking.info_page()


@router.post("/deep-link/respond")
async def deep_link_respond(
    request: Request,
    redis: Redis = Depends(get_redis_client),
) -> HTMLResponse:
    """The deep linking picker's submit (see ``deep_linking.respond``)."""

    _require_enabled()
    return await deep_linking.respond(request, redis)


@router.get("/icon.png")
async def tool_icon() -> Response:
    """The Equalify logo: the app's icon in Canvas and the editor_button icon
    (Instructure: an https URL, shown at 16x16 in the toolbar and larger in
    the list of apps). Its URL carries the icon's version, so a week's
    caching never hides a new one."""

    return Response(
        content=brand.ICON_PNG,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=604800"},
    )
