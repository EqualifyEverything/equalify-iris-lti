"""Per-instructor Canvas OAuth2 tokens.

Canvas Cloud's REST API (``/api/v1``) takes only user tokens; an LTI
service token works only at the LTI Advantage services. So each instructor
authorizes the tool once, and the connector keeps their access and refresh
tokens to act on their behalf. The HTTP routes for the redirects live in
``connector.api.canvas_oauth``.

Flow:

  1. ``authorization_url`` builds the Canvas authorization page URL.
  2. Canvas sends the instructor back to ``redirect_uri?code=...&state=...``.
  3. ``exchange_code`` swaps the code for an access and refresh token.
  4. ``put_user_token`` stores both, encrypted, under
     ``lti:user-token:{platform_id}:{user_id}``, with the campus's data,
     for 90 days.
  5. ``refresh_user_token`` gets a new access token when the old one runs
     out or Canvas answers 401.

Stored record (JSON; the two tokens encrypted)::

    {
      "access_token": "...",
      "refresh_token": "...",
      "expires_at": <unix seconds>,
      "canvas_user_id": "...",
      "canvas_user_name": "...",
      "obtained_at": "<iso>",
    }
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import httpx

from ..canvas.tenant import ck, tk
from ..lti.platform import PlatformInstall

logger = logging.getLogger(__name__)

# Per-user tokens. The key includes the platform id because two schools can
# have the same Canvas user id.
USER_TOKEN_KEY = ck("lti:user-token:{platform_id}:{user_id}")

# Short-lived OAuth ``state`` values, each tied to the LTI session that
# started the authorization, so the callback can pick up where it left off.
OAUTH_STATE_KEY = tk("lti:oauth-state:{state}")

# Every Canvas API call the connector makes with an instructor's token. A
# developer key with "Enforce Scopes" on must have each of these enabled, or
# Canvas refuses the authorization. The same list goes with every token
# refresh: a refresh without it gets only the key's defaults, and the
# connector loses page and file writes at the first refresh.
USER_SCOPES = [
    "url:GET|/api/v1/courses/:id",
    "url:GET|/api/v1/courses/:course_id/tabs",
    "url:GET|/api/v1/courses/:course_id/files",
    "url:POST|/api/v1/courses/:course_id/files",
    "url:GET|/api/v1/courses/:course_id/folders",
    "url:POST|/api/v1/courses/:course_id/folders",
    "url:GET|/api/v1/folders/:id/files",
    "url:GET|/api/v1/files/:id",
    "url:PUT|/api/v1/files/:id",
    "url:GET|/api/v1/courses/:course_id/modules",
    "url:GET|/api/v1/courses/:course_id/modules/:module_id/items",
    "url:GET|/api/v1/courses/:course_id/pages",
    "url:POST|/api/v1/courses/:course_id/pages",
    "url:GET|/api/v1/courses/:course_id/pages/:url_or_id",
    "url:PUT|/api/v1/courses/:course_id/pages/:url_or_id",
    "url:GET|/api/v1/courses/:course_id/discussion_topics",
    "url:GET|/api/v1/courses/:course_id/assignments",
    "url:GET|/api/v1/courses/:course_id/quizzes",
]

_EXPIRY_BUFFER_SECONDS = 60
_STATE_TTL_SECONDS = 600  # ten minutes to finish authorizing
_HTTP_TIMEOUT_SECONDS = 10.0


class UserOAuthError(Exception):
    """A step of the Canvas authorization failed."""


@dataclass
class UserToken:
    access_token: str
    refresh_token: str | None
    expires_at: float
    canvas_user_id: str
    canvas_user_name: str | None = None
    obtained_at: str = ""

    @classmethod
    def from_canvas_response(
        cls, payload: dict[str, Any], *, canvas_user_id: str | None = None
    ) -> UserToken:
        access = payload.get("access_token")
        if not access:
            raise UserOAuthError("token response missing access_token")
        # A refresh response has no refresh token (Canvas keeps the old
        # one); the caller carries the existing one over.
        refresh = payload.get("refresh_token")
        expires_in = float(payload.get("expires_in", 3600))
        # Only the first response (the code exchange) names the user, so a
        # refresh passes the id in.
        user_obj = payload.get("user") or {}
        uid = canvas_user_id or str(user_obj.get("id") or "")
        return cls(
            access_token=str(access),
            refresh_token=str(refresh) if refresh else None,
            expires_at=time.time() + expires_in - _EXPIRY_BUFFER_SECONDS,
            canvas_user_id=uid,
            canvas_user_name=user_obj.get("name") or None,
            obtained_at=datetime.now(UTC).replace(microsecond=0).isoformat(),
        )

    def is_expired(self) -> bool:
        return time.time() >= self.expires_at

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class OAuthState:
    """CSRF state stored between authorize-redirect and callback."""

    platform_id: str
    session_id: str
    return_url: str
    # True when the authorization runs in a popup: the callback then
    # answers with a page that tells the opener and closes itself.
    popup: bool = False


def authorization_url(
    platform: PlatformInstall,
    *,
    redirect_uri: str,
    state: str,
    scopes: list[str] | None = None,
) -> str:
    """Build the Canvas ``/login/oauth2/auth`` URL to send the user to.

    The page is on the school's own Canvas host, where the user is signed
    in, and so is the token endpoint (see ``_post_token_endpoint``). The
    shared hosts (canvas.instructure.com, sso.canvaslms.com) serve LTI,
    not API keys. Scopes are space-separated, as RFC 6749 has it.
    """
    base = (platform.canvas_api_base or "").rstrip("/")
    if base.endswith("/api/v1"):
        base = base[: -len("/api/v1")]
    # The campus's API key (CANVAS_OAUTH_CLIENT_ID on the home campus).
    # Canvas refuses an LTI key's client id here.
    params: dict[str, str] = {
        "client_id": _api_key_id(),
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": state,
    }
    if scopes:
        params["scope"] = " ".join(scopes)
    return f"{base}/login/oauth2/auth?{urlencode(params)}"


def _api_key_id() -> str:
    from ..campus.scope import current

    return current().api_client_id


def _api_key_secret(given: str | None) -> str:
    """The API key's secret: ``given``, or the campus's."""
    if given:
        return given
    from ..campus.scope import current

    value = current().api_secret()
    if not value:
        raise UserOAuthError("The campus's Canvas API key has no secret, so Canvas can't issue tokens")
    return value


async def exchange_code(
    platform: PlatformInstall,
    *,
    code: str,
    redirect_uri: str,
    client_secret: str | None = None,
) -> UserToken:
    """Swap an authorization code for an access and refresh token, as the
    campus's API key."""
    data: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": _api_key_id(),
        "client_secret": _api_key_secret(client_secret),
    }
    return await _post_token_endpoint(platform, data)


async def refresh_user_token(
    platform: PlatformInstall,
    *,
    refresh_token: str,
    canvas_user_id: str,
    client_secret: str | None = None,
) -> UserToken:
    """Use a stored refresh_token to mint a fresh access_token.

    Canvas keeps the same refresh token, so the caller's is carried over
    when the response has none.

    The request repeats ``scope``. When the key enforces scopes, Canvas
    doesn't carry the authorized scopes over to a refresh and grants the
    key's defaults instead. Without ``scope`` everything works for the first
    hour, then page writes start failing with 403.
    """
    data: dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": _api_key_id(),
        "client_secret": _api_key_secret(client_secret),
        "scope": " ".join(USER_SCOPES),
    }

    try:
        fresh = await _post_token_endpoint(
            platform, data, canvas_user_id=canvas_user_id
        )
    except UserOAuthError as exc:
        # A key that grants fewer scopes than requested answers
        # ``invalid_scope``. Retry once without ``scope`` so the instructor
        # keeps a working, if weaker, token, and log why.
        if "invalid_scope" not in str(exc):
            raise
        logger.warning(
            "Refresh with explicit scope rejected for user=%s platform=%s "
            "(%s); retrying without scope. The developer key grants fewer "
            "scopes than the tool requests, so this token will be weaker "
            "than the one issued at consent.",
            canvas_user_id, platform.platform_id, exc,
        )
        data.pop("scope", None)
        fresh = await _post_token_endpoint(
            platform, data, canvas_user_id=canvas_user_id
        )

    if not fresh.refresh_token:
        fresh.refresh_token = refresh_token
    return fresh


async def _post_token_endpoint(
    platform: PlatformInstall,
    data: dict[str, str],
    *,
    canvas_user_id: str | None = None,
) -> UserToken:
    # User tokens come from the school's own host
    # (school.instructure.com/login/oauth2/token), the host that issued the
    # code, not from the LTI token URL in platform.auth_token_url. A code
    # can't be redeemed anywhere else. The LTI token URL is used only when
    # the API base is unknown.
    user_token_url = platform.auth_token_url
    if platform.canvas_api_base:
        base = platform.canvas_api_base.rstrip("/")
        if base.endswith("/api/v1"):
            base = base[: -len("/api/v1")]
        if base:
            user_token_url = f"{base}/login/oauth2/token"
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SECONDS) as client:
            resp = await client.post(
                user_token_url,
                data=data,
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        raise UserOAuthError(f"token endpoint network error: {exc}") from exc

    if resp.status_code >= 400:
        body_preview = resp.text[:300]
        try:
            j = resp.json()
            body_preview = (
                f"error={j.get('error')!r} "
                f"description={j.get('error_description')!r}"
            )
        except ValueError:
            pass
        raise UserOAuthError(
            f"token endpoint HTTP {resp.status_code}: {body_preview}"
        )

    try:
        payload = resp.json()
    except ValueError as exc:
        raise UserOAuthError(f"token endpoint non-JSON response: {exc}") from exc

    token = UserToken.from_canvas_response(payload, canvas_user_id=canvas_user_id)
    # One audit event for both the code exchange and a refresh.
    from . import audit
    audit.emit(
        "user_token_grant",
        platform=platform.platform_id,
        user=token.canvas_user_id or canvas_user_id,
        ttl_s=int(token.expires_at - time.time()),
        had_refresh=bool(token.refresh_token),
    )
    return token


async def put_user_token(
    redis, platform_id: str, user_id: str, token: UserToken
) -> None:
    """Store a user's tokens.

    The access and refresh tokens are encrypted with
    ``encryption.encrypt_secret``, so a copy of Redis can't be used to act as
    the user. The rest (user id, name, expiry) stays readable. The record
    lives 90 days, well past the access token, so an expired token can
    still be refreshed.
    """
    from .encryption import encrypt_secret
    payload = token.to_json()
    if payload.get("access_token"):
        payload["access_token"] = encrypt_secret(payload["access_token"])
    if payload.get("refresh_token"):
        payload["refresh_token"] = encrypt_secret(payload["refresh_token"])
    payload["_encrypted"] = True
    key = USER_TOKEN_KEY.format(platform_id=platform_id, user_id=user_id)
    body = json.dumps(payload)
    await redis.set(key, body, ex=90 * 24 * 3600)


async def get_user_token(
    redis, platform_id: str, user_id: str
) -> UserToken | None:
    """Return the stored token for (platform, user), or None.

    The caller checks ``token.is_expired()`` and refreshes. A record
    without the ``_encrypted`` marker is read as plain text.
    """
    key = USER_TOKEN_KEY.format(platform_id=platform_id, user_id=user_id)
    raw = await redis.get(key)
    if raw is None:
        return None
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        data = json.loads(raw)
        if data.pop("_encrypted", False):
            from .encryption import decrypt_secret
            if data.get("access_token"):
                data["access_token"] = decrypt_secret(data["access_token"])
            if data.get("refresh_token"):
                data["refresh_token"] = decrypt_secret(data["refresh_token"])
        return UserToken(**data)
    except (ValueError, TypeError):
        return None
    except RuntimeError as exc:
        logger.error("get_user_token: decrypt failed: %s", exc)
        return None


async def drop_user_token(redis, platform_id: str, user_id: str) -> None:
    """Delete a stored token. Called when refresh fails permanently."""
    key = USER_TOKEN_KEY.format(platform_id=platform_id, user_id=user_id)
    await redis.delete(key)


def new_oauth_state_token() -> str:
    return secrets.token_urlsafe(32)


async def put_oauth_state(redis, state: str, payload: OAuthState) -> None:
    await redis.set(
        OAUTH_STATE_KEY.format(state=state),
        json.dumps(asdict(payload)),
        ex=_STATE_TTL_SECONDS,
    )


async def take_oauth_state(redis, state: str) -> OAuthState | None:
    """Read and delete a state in one step, so it can be used only once."""
    raw = await redis.getdel(OAUTH_STATE_KEY.format(state=state))
    if raw is None:
        return None
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        return OAuthState(**json.loads(raw))
    except (ValueError, TypeError):
        return None
