"""A campus joins: Canvas's LTI Dynamic Registration, from an operator's invite.

Instructure's "Registering an LTI Tool" page describes the flow, and its
"How do I add an app using Dynamic Registration in Canvas Apps?" guide the
admin's side of it:

1. The operator creates an invite for the campus and its Canvas
   (``campus.invites``) and sends its link, ``/lti/register/<token>``.
   Opened in a browser, the link shows the campus's administrator the steps.
2. In Canvas Apps, the administrator installs a new app by Dynamic
   Registration, with that link as its Dynamic Registration URL. Canvas opens
   it in a frame with ``openid_configuration`` and ``registration_token``.
   Developer Keys takes the same link, but Canvas leaves a registration made
   there pending, out of Canvas Apps, so the steps send administrators to
   Canvas Apps.
3. ``register_page`` reads Canvas's configuration and shows what registering
   adds, with a place for the campus's Canvas API key.
4. ``register`` posts the tool's registration to Canvas, which answers with
   the new key's client id. The campus is created (or given the new key),
   and the page tells Canvas it is done
   (``postMessage({subject: "org.imsglobal.lti.close"})``). The administrator
   reviews the app's settings in Canvas and installs it.

``/lti/register/<token>/admin`` registers the admin tool, whose one link puts
Iris administration in the root account's Admin menu.

Every address this fetches or posts to is on Instructure's hosts or the
invite's own Canvas, over https, and the registration token must name that
Canvas: an invite works only from the Canvas it was made for.
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from redis.asyncio import Redis

from ..campus.invites import Invite, get_invite, mark_used
from ..campus.model import ADMIN_KEY, COURSE_KEY, Campus, https_origin
from ..campus.store import get_campus, put_campus
from ..canvas.tenant import tk
from ..config import settings
from ..dependencies import get_redis_client
from ..origins import canvas_origins_of
from . import brand, deep_linking
from .config import get_lti_settings
from .html import esc, new_nonce, page
from .routes import ADMIN_CUSTOM_FIELDS, ADMIN_PATH, COURSE_CUSTOM_FIELDS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/lti/register", tags=["lti-registration"])

_ATTEMPT_KEY = tk("svc:registration:{attempt}")
# Canvas's registration token lasts an hour.
_ATTEMPT_TTL_SECONDS = 50 * 60
_TIMEOUT_SECONDS = 15.0
_MAX_BODY_BYTES = 1_000_000

# Instructure's issuers and their sign-in hosts (production, beta, test).
_INSTRUCTURE_HOSTS = frozenset({
    "canvas.instructure.com", "canvas.beta.instructure.com", "canvas.test.instructure.com",
    "sso.canvaslms.com", "sso.beta.canvaslms.com", "sso.test.canvaslms.com",
})
_PLATFORM_CONFIGURATION = "https://purl.imsglobal.org/spec/lti-platform-configuration"
_ACCOUNT_NAME = "https://canvas.instructure.com/lti/account_name"

_GUIDES = {
    "api_key": "https://community.instructure.com/en/kb/articles/661519-how-do-i-add-a-developer-api-key-for-an-account",
    "scopes": "https://community.instructure.com/en/kb/articles/661520-how-do-i-enable-scoping-for-a-developer-api-key-in-an-account",
    "registration": "https://community.instructure.com/en/kb/articles/661489-how-do-i-add-an-app-using-dynamic-registration-in-canvas-apps",
    "availability": "https://community.instructure.com/en/kb/articles/664271-how-do-i-manage-app-availability-and-exceptions-in-canvas-apps",
    "theme": "https://community.instructure.com/en/kb/articles/661411-how-do-i-upload-custom-javascript-and-css-files-to-an-account",
}


class RegistrationError(Exception):
    """A step of the registration failed, with a reason for the administrator."""


def _require_open() -> None:
    if not (settings.multi_campus and get_lti_settings().enabled):
        raise HTTPException(status_code=404, detail="Not Found")


def _runner() -> str:
    """Who runs the service, as these pages name it."""
    return str(settings.campus_name or "").strip() or "the campus that runs Equalify Iris"


def _canvas_origins(invite: Invite) -> list[str]:
    return canvas_origins_of(invite.canvas_url) or [invite.canvas_url]


def _allowed(url: str, invite: Invite) -> bool:
    """An https address on Instructure's hosts or the invite's Canvas."""
    origin = https_origin(url)
    return bool(origin) and (
        (urlparse(origin).hostname or "") in _INSTRUCTURE_HOSTS or origin in _canvas_origins(invite)
    )


def _unverified_jwt(token: str) -> dict[str, Any]:
    """A JWT's claims, unchecked. Canvas checks its own registration token
    when the registration is posted; this only reads which Canvas sent it."""
    try:
        segment = token.split(".")[1]
        segment += "=" * (-len(segment) % 4)
        claims = json.loads(base64.urlsafe_b64decode(segment))
    except (IndexError, ValueError):
        raise RegistrationError(
            "Canvas did not send a registration token. Start again from Install a New App in Canvas Apps."
        ) from None
    return claims if isinstance(claims, dict) else {}


async def _read_json(response: httpx.Response, what: str) -> dict[str, Any]:
    body = response.content
    if len(body) > _MAX_BODY_BYTES:
        raise RegistrationError(f"Canvas's {what} was too large to read.")
    try:
        data = json.loads(body)
    except ValueError:
        raise RegistrationError(f"Canvas's {what} was not readable.") from None
    if not isinstance(data, dict):
        raise RegistrationError(f"Canvas's {what} was not readable.")
    return data


async def platform_configuration(invite: Invite, config_url: str, registration_token: str) -> dict[str, str]:
    """Canvas's OpenID configuration for this registration, checked: it comes
    from the invite's Canvas and names endpoints on Instructure's hosts or
    that Canvas."""
    claims = _unverified_jwt(registration_token)
    domain = str(claims.get("root_account_domain") or "").strip().lower()
    if not domain:
        raise RegistrationError("Canvas's registration token does not say which Canvas it comes from.")
    if https_origin(f"https://{domain}") not in _canvas_origins(invite):
        raise RegistrationError(
            f"This invite is for {urlparse(invite.canvas_url).hostname}, and this registration comes from "
            f"{domain}. Ask {_runner()} for an invite for {domain}."
        )
    if not _allowed(config_url, invite):
        raise RegistrationError("Canvas sent a configuration address this tool does not recognize.")
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False) as client:
            response = await client.get(
                config_url, headers={"Authorization": f"Bearer {registration_token}", "Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        raise RegistrationError(f"Could not reach Canvas for its configuration ({type(exc).__name__}).") from exc
    if response.status_code != 200:
        raise RegistrationError(f"Canvas did not send its configuration (HTTP {response.status_code}).")
    config = await _read_json(response, "configuration")
    issuer = str(config.get("issuer") or "")
    # The issuer is where the configuration came from (LTI Dynamic Registration).
    if not _allowed(issuer, invite) or https_origin(issuer) != https_origin(config_url):
        raise RegistrationError("Canvas's configuration names an issuer this tool does not recognize.")
    found = {"issuer": issuer.rstrip("/")}
    for name in ("authorization_endpoint", "jwks_uri", "registration_endpoint"):
        value = str(config.get(name) or "")
        if not _allowed(value, invite):
            raise RegistrationError(f"Canvas's configuration has no usable {name}.")
        found[name] = value
    platform = config.get(_PLATFORM_CONFIGURATION)
    account = platform.get(_ACCOUNT_NAME) if isinstance(platform, dict) else ""
    found["account_name"] = str(account or "")[:200]
    return found


def registration_body(kind: str, base: str) -> dict[str, Any]:
    """The tool's registration, in the format of Instructure's "Registering an
    LTI Tool" page: the same links, custom fields and privacy level as
    ``/lti/config.json`` (course tool) or ``/lti/admin-config.json`` (admin
    tool)."""
    icon = f"{base}/lti/icon.png?v={brand.ICON_VERSION}"
    if kind == ADMIN_KEY:
        name, tool_id, target = "Equalify Iris admin", "equalify-iris-canvas-admin", f"{base}{ADMIN_PATH}"
        description = "Usage across courses and the settings of Equalify Iris, for Canvas administrators."
        custom = ADMIN_CUSTOM_FIELDS
        messages: list[dict[str, Any]] = [{
            "type": "LtiResourceLinkRequest",
            "target_link_uri": target,
            "label": "Equalify Iris",
            "icon_uri": icon,
            "placements": ["account_navigation"],
            "https://canvas.instructure.com/lti/display_type": "new_window",
        }]
    else:
        name, tool_id, target = "Equalify Iris", "equalify-iris-canvas", f"{base}/canvas/review"
        description = "Converts PDFs uploaded to Canvas into accessible, reflowable Canvas Pages."
        custom = COURSE_CUSTOM_FIELDS
        messages = [
            {
                "type": "LtiResourceLinkRequest",
                "target_link_uri": target,
                "label": "Equalify Iris",
                "icon_uri": icon,
                "placements": ["course_navigation"],
                "https://canvas.instructure.com/lti/visibility": "members",
                # A tab of its own, for the state cookie (see /lti/config.json).
                "https://canvas.instructure.com/lti/display_type": "new_window",
                "https://canvas.instructure.com/lti/course_navigation/default_enabled": True,
            },
            {
                "type": "LtiDeepLinkingRequest",
                "target_link_uri": f"{base}/lti/deep-link",
                "label": deep_linking.TOOL_NAME,
                "icon_uri": icon,
                "placements": ["editor_button"],
                "https://canvas.instructure.com/lti/visibility": "admins",
                "iframe": {"width": 720, "height": 560},
            },
        ]
    return {
        "application_type": "web",
        "grant_types": ["client_credentials", "implicit"],
        "response_types": ["id_token"],
        "redirect_uris": [f"{base}/lti/launch"],
        "initiate_login_uri": f"{base}/lti/login",
        "client_name": name,
        "jwks_uri": f"{base}/lti/jwks",
        "logo_uri": icon,
        "token_endpoint_auth_method": "private_key_jwt",
        # The tool uses no LTI Advantage services.
        "scope": "",
        "https://purl.imsglobal.org/spec/lti-tool-configuration": {
            "domain": urlparse(base).hostname or "",
            "description": description,
            "target_link_uri": target,
            "custom_parameters": custom,
            "claims": ["iss", "sub", "name", "given_name", "family_name", "email"],
            "messages": messages,
            # Name and email, for the audit log and the privacy decisions.
            "https://canvas.instructure.com/lti/privacy_level": "public",
            "https://canvas.instructure.com/lti/tool_id": tool_id,
        },
    }


def _page(invite: Invite | None, title: str, body: str, *, status_code: int = 200, script: str = "") -> HTMLResponse:
    nonce = new_nonce()
    ancestors = _canvas_origins(invite) if invite else ["'none'"]
    return page(title, f"<main>{body}</main>", nonce=nonce, script=script, status_code=status_code,
                ancestors=ancestors)


def _problem(invite: Invite | None, title: str, text: str, *, status_code: int = 400) -> HTMLResponse:
    return _page(invite, title, f'<h1>{esc(title)}</h1><p class="lede">{esc(text)}</p>', status_code=status_code)


def _expired() -> HTMLResponse:
    return _problem(
        None, "This invite has expired",
        f"Invites to join Equalify Iris work for a limited time. Ask {_runner()} for a new one.",
        status_code=404,
    )


def _guide_page(request: Request, invite: Invite) -> HTMLResponse:
    """The steps, for the administrator who opens the invite link in a browser."""
    from ..canvas.user_oauth import USER_SCOPES

    base = deep_linking.public_base(request)
    course_url = f"{base}/lti/register/{quote(invite.token)}"
    expires = time.strftime("%B %-d, %Y", time.gmtime(invite.expires_at))
    canvas = urlparse(invite.canvas_url).hostname or invite.canvas_url
    scopes = "\n".join(USER_SCOPES)
    body = f"""
<h1>Add Equalify Iris to {esc(invite.name)}</h1>
<p class="lede">{esc(_runner())} invites {esc(invite.name)} to use Equalify Iris for Canvas, which makes
accessible versions of the PDFs instructors upload to Canvas. These steps are for a Canvas administrator at
{esc(canvas)}. This invite works until {esc(expires)}.</p>
<h2>1. Create the Canvas API key</h2>
<p>Instructors connect Equalify Iris to Canvas with this key, once each. Follow
<a href="{esc(_GUIDES["api_key"])}" target="_blank" rel="noopener">How do I add a developer API key for an
account?</a> with these values:</p>
<ul>
<li>Key Name: <code>Equalify Iris (API)</code></li>
<li>Redirect URIs: <code>{esc(base)}/canvas/oauth/callback</code></li>
<li>Enforce Scopes: on, with the endpoints below (<a href="{esc(_GUIDES["scopes"])}" target="_blank"
rel="noopener">how to choose them</a>)</li>
</ul>
<pre>{esc(scopes)}</pre>
<p>Save the key and turn it on. Keep its client ID, the number in the Details column, and the key
itself, which <strong>Show Key</strong> displays.</p>
<h2>2. Register Equalify Iris</h2>
<p>In Canvas Apps, choose <strong>Install a New App</strong> with Dynamic Registration as the install
method, following <a href="{esc(_GUIDES["registration"])}" target="_blank" rel="noopener">How do I add an
app using Dynamic Registration in Canvas Apps?</a> In the Dynamic Registration URL field, enter:</p>
<pre>{esc(course_url)}</pre>
<p>In the form that opens, enter the API key's client ID and key, and choose
<strong>Register Equalify Iris</strong>. Canvas then shows the app's settings: review them and choose
<strong>Install App</strong>. Use Canvas Apps for this step, not Developer Keys, where Canvas leaves the
registration pending.</p>
<h2>3. Choose where it works</h2>
<p>Canvas installs the app as not available. On its Availability and Exceptions tab, make Equalify Iris
available in the whole account, or in a few courses to start:
<a href="{esc(_GUIDES["availability"])}" target="_blank" rel="noopener">How do I manage app availability
and exceptions in Canvas Apps?</a> It works only where Canvas makes it available.</p>
<h2>4. Optional: Iris administration in the Admin menu</h2>
<p>Root account administrators can always open Iris administration from Equalify Iris in a course, with
the link at the top of its page. To add it to the Admin menu as well, register this URL the same way:</p>
<pre>{esc(course_url)}/admin</pre>
<h2>5. Optional: links beside PDFs in Files</h2>
<p>With custom JavaScript in your Canvas theme, students see an accessible-version link beside each
converted PDF. Canvas takes theme JavaScript once Canvas Support has turned on custom branding, and
Instructure does not support custom JavaScript, which can break when Canvas changes. See
<a href="{esc(_GUIDES["theme"])}" target="_blank" rel="noopener">How do I upload custom JavaScript and CSS
files to an account?</a> and add these lines to the theme's JavaScript file:</p>
<pre>(function () {{
  if (!/^\\/courses\\/\\d+/.test(location.pathname)) return;
  var s = document.createElement("script");
  s.src = "{esc(base)}/panorama.js";
  s.async = true;
  document.head.appendChild(s);
}})();</pre>
"""
    return _page(None, "Add Equalify Iris", body)


def _form_page(invite: Invite, kind: str, attempt: str, config: dict[str, str], *,
               has_api_key: bool, error: str = "") -> HTMLResponse:
    account = config.get("account_name") or invite.name
    alert = f'<div class="alert" role="alert"><p>{esc(error)}</p></div>' if error else ""
    action = f"/lti/register/{quote(invite.token)}"
    if kind == ADMIN_KEY:
        body = f"""
<h1>Add Iris administration to {esc(account)}</h1>
{alert}
<p class="lede">Registering adds <strong>Equalify Iris</strong> to the Admin menu of your root account. It
opens Iris administration: usage across your courses, the settings, and who else can open it. Canvas sends
the user's name, email, Canvas user ID and login ID when they open it.</p>
<form method="post" action="{esc(action)}">
<input type="hidden" name="attempt" value="{esc(attempt)}">
<div class="actions"><button type="submit" class="primary">Register</button></div>
</form>"""
        return _page(invite, "Add Iris administration", body)
    key_help = (
        "Your campus already has one. Leave these blank to keep it."
        if has_api_key else "You can also add it later, on the Iris administration page."
    )
    body = f"""
<h1>Add Equalify Iris to {esc(account)}</h1>
{alert}
<p class="lede">Equalify Iris makes accessible versions of the PDFs instructors upload to Canvas.
{esc(_runner())} runs it for the campuses that use it. Registering adds:</p>
<ul>
<li><strong>Equalify Iris</strong> in course navigation, for course members. It opens in a new tab.</li>
<li>An <strong>Equalify Iris</strong> button in the Rich Content Editor, for instructors, that inserts
links to accessible PDFs.</li>
</ul>
<p>Canvas sends the user's name, email, Canvas user ID and login ID when they open it.</p>
<form method="post" action="{esc(action)}">
<input type="hidden" name="attempt" value="{esc(attempt)}">
<fieldset>
<legend>Your Canvas API key</legend>
<p class="help">Instructors connect Equalify Iris to Canvas with it, once each. {esc(key_help)}</p>
<div class="field"><label for="api-id">Client ID</label>
<input id="api-id" name="api_client_id" inputmode="numeric" autocomplete="off" spellcheck="false"></div>
<div class="field"><label for="api-key">Key</label>
<input id="api-key" name="api_client_secret" type="password" autocomplete="off" spellcheck="false"></div>
</fieldset>
<div class="actions"><button type="submit" class="primary">Register Equalify Iris</button></div>
</form>"""
    return _page(invite, "Add Equalify Iris", body)


def checked_api_key(client_id: str, secret: str) -> tuple[str, str]:
    """The API key fields, both or neither. ValueError, saying why."""
    client_id, secret = client_id.strip(), secret.strip()
    if not client_id and not secret:
        return "", ""
    if not client_id.isdigit() or len(client_id) > 30:
        raise ValueError("The client ID is the number in the API key's Details column in Developer Keys.")
    if not secret or len(secret) > 200 or any(ch.isspace() for ch in secret):
        raise ValueError("Enter the API key's key, which Show Key displays in Developer Keys.")
    return client_id, secret


async def _registration_page(
    request: Request, redis: Redis, token: str, kind: str, config_url: str, registration_token: str,
) -> HTMLResponse:
    invite = await get_invite(redis, token)
    if invite is None:
        return _expired()
    if not config_url:
        return _guide_page(request, invite)
    try:
        config = await platform_configuration(invite, config_url, registration_token)
    except RegistrationError as exc:
        logger.warning("Registration for invite %s (%s) stopped: %s", invite.slug, kind, exc)
        return _problem(invite, "Equalify Iris could not be registered", str(exc))
    attempt = secrets.token_urlsafe(32)
    await redis.set(
        _ATTEMPT_KEY.format(attempt=attempt),
        json.dumps({"invite": invite.token, "kind": kind, "config": config, "registration_token": registration_token}),
        ex=_ATTEMPT_TTL_SECONDS,
    )
    campus = await get_campus(redis, invite.slug, fresh=True)
    return _form_page(invite, kind, attempt, config, has_api_key=bool(campus and campus.api_client_id))


@router.get("/{token}", response_class=HTMLResponse)
async def register_page(
    request: Request,
    token: str,
    openid_configuration: str = "",
    registration_token: str = "",
    redis: Redis = Depends(get_redis_client),
) -> HTMLResponse:
    """The course tool's registration, or the steps when opened in a browser."""
    _require_open()
    return await _registration_page(request, redis, token, COURSE_KEY, openid_configuration, registration_token)


@router.get("/{token}/admin", response_class=HTMLResponse)
async def register_admin_page(
    request: Request,
    token: str,
    openid_configuration: str = "",
    registration_token: str = "",
    redis: Redis = Depends(get_redis_client),
) -> HTMLResponse:
    """The admin tool's registration."""
    _require_open()
    return await _registration_page(request, redis, token, ADMIN_KEY, openid_configuration, registration_token)


async def _take_attempt(redis: Redis, attempt: str) -> dict[str, Any] | None:
    if not attempt or len(attempt) > 64:
        return None
    raw = await redis.getdel(_ATTEMPT_KEY.format(attempt=attempt))
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


@router.post("/{token}", response_class=HTMLResponse)
async def register(
    request: Request,
    token: str,
    attempt: str = Form(""),
    api_client_id: str = Form(""),
    api_client_secret: str = Form(""),
    redis: Redis = Depends(get_redis_client),
) -> HTMLResponse:
    """Post the registration to Canvas and keep the key it creates."""
    _require_open()
    stored = await _take_attempt(redis, attempt)
    invite = await get_invite(redis, token)
    if invite is None or stored is None or stored.get("invite") != token:
        return _problem(
            invite, "This registration has expired",
            "Close this window and start again from Install a New App in Canvas Apps.", status_code=400,
        )
    kind = ADMIN_KEY if stored.get("kind") == ADMIN_KEY else COURSE_KEY
    config: dict[str, str] = stored["config"]
    campus = await get_campus(redis, invite.slug, fresh=True)
    try:
        api_id, api_secret = checked_api_key(api_client_id, api_client_secret) if kind == COURSE_KEY else ("", "")
    except ValueError as exc:
        retry = secrets.token_urlsafe(32)
        await redis.set(_ATTEMPT_KEY.format(attempt=retry), json.dumps(stored), ex=_ATTEMPT_TTL_SECONDS)
        return _form_page(invite, kind, retry, config, has_api_key=bool(campus and campus.api_client_id),
                          error=str(exc))

    base = deep_linking.public_base(request)
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False) as client:
            response = await client.post(
                config["registration_endpoint"],
                json=registration_body(kind, base),
                headers={"Authorization": f"Bearer {stored['registration_token']}", "Accept": "application/json"},
            )
        if response.status_code not in (200, 201):
            raise RegistrationError(
                f"Canvas did not accept the registration (HTTP {response.status_code}): {response.text[:300]}"
            )
        answer = await _read_json(response, "answer")
        client_id = str(answer.get("client_id") or "").strip()
        if not client_id:
            raise RegistrationError("Canvas accepted the registration but sent no client ID.")
    except (httpx.HTTPError, RegistrationError) as exc:
        logger.warning("Registration for campus %s (%s) failed: %s", invite.slug, kind, exc)
        text = str(exc) if isinstance(exc, RegistrationError) else "Could not reach Canvas. Please try again."
        return _problem(invite, "Equalify Iris could not be registered", text, status_code=502)

    if campus is None:
        campus = Campus(slug=invite.slug, name=invite.name, created_at=time.time())
    campus.issuer = config["issuer"]
    campus.auth_login_url = config["authorization_endpoint"]
    campus.jwks_url = config["jwks_uri"]
    campus.canvas_url = invite.canvas_url
    campus.lti_keys[client_id] = kind
    deployment = str(answer.get("deployment_id") or "").strip()
    if deployment and deployment not in campus.deployments.setdefault(client_id, []):
        campus.deployments[client_id].append(deployment)
    if api_id:
        campus.set_api_key(api_id, api_secret)
    await put_campus(redis, campus)
    await mark_used(redis, invite, kind, client_id)
    logger.info("Campus %s registered its %s tool as key %s", campus.slug, kind, client_id)

    body = (
        "<h1>Equalify Iris is registered</h1>"
        '<p class="lede">Canvas shows the app\'s settings next. Review them, then choose '
        "<strong>Install App</strong>.</p>"
    )
    close = 'window.parent.postMessage({subject: "org.imsglobal.lti.close"}, "*");'
    return _page(invite, "Equalify Iris is registered", body, script=close)
