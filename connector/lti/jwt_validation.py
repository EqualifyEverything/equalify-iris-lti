"""Validate Canvas-issued LTI 1.3 launch JWTs against the platform JWKS of
the campus whose key they were issued for."""

from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from jwcrypto import jwk, jwt

from ..canvas.tenant import HOME
from .config import get_lti_settings
from .environments import environment_for_issuer

if TYPE_CHECKING:
    from ..campus.model import Campus

logger = logging.getLogger(__name__)

MESSAGE_TYPE_CLAIM = "https://purl.imsglobal.org/spec/lti/claim/message_type"
DEEP_LINKING_SETTINGS_CLAIM = "https://purl.imsglobal.org/spec/lti-dl/claim/deep_linking_settings"
RESOURCE_LINK_REQUEST = "LtiResourceLinkRequest"
DEEP_LINKING_REQUEST = "LtiDeepLinkingRequest"
SUPPORTED_MESSAGE_TYPES = (RESOURCE_LINK_REQUEST, DEEP_LINKING_REQUEST)


class LtiValidationError(Exception):
    """Raised when an incoming LTI JWT fails validation."""


@dataclass
class LaunchClaims:
    """The launch claims the connector uses."""

    issuer: str
    audience: str
    user_id: str
    user_name: str | None
    user_email: str | None
    roles: list[str]
    course_id: str
    course_title: str | None
    deployment_id: str
    target_link_uri: str
    raw: dict[str, Any]
    message_type: str = RESOURCE_LINK_REQUEST
    # Which accepted Canvas environment sent it: "production", "beta" or
    # "test" (see ``environments.py``).
    environment: str = "production"
    # The campus whose key it was issued for.
    campus: str = HOME

    @property
    def is_deep_linking(self) -> bool:
        return self.message_type == DEEP_LINKING_REQUEST

    @property
    def canvas_user_id(self) -> str | None:
        """The launching user's Canvas id, from the tool's ``user_id:
        $Canvas.user.id`` custom field ("the Canvas user_id of the launching
        user", in Instructure's variable substitution docs). None when Canvas
        did not expand it, which leaves the literal ``$Canvas.user.id``."""
        custom = self.raw.get("https://purl.imsglobal.org/spec/lti/claim/custom") or {}
        value = str(custom.get("user_id") or "").strip() if isinstance(custom, dict) else ""
        return value if value and not value.startswith("$") else None

    @property
    def login_id(self) -> str | None:
        """The username the user signs in to Canvas with: the tool's
        ``login_id: $Canvas.user.loginId`` custom field (a NetID at many
        schools). None when Canvas did not expand it."""
        custom = self.raw.get("https://purl.imsglobal.org/spec/lti/claim/custom") or {}
        value = str(custom.get("login_id") or "").strip() if isinstance(custom, dict) else ""
        return value if value and not value.startswith("$") else None

    @property
    def is_root_admin(self) -> bool:
        """A root account administrator in Canvas: the tool's ``root_admin:
        $Canvas.user.isRootAccountAdmin`` custom field, "true" for root
        account admins and "false" for everyone else."""
        custom = self.raw.get("https://purl.imsglobal.org/spec/lti/claim/custom") or {}
        return isinstance(custom, dict) and str(custom.get("root_admin") or "").strip().lower() == "true"


_JWKS_CACHE: dict[str, tuple[float, jwk.JWKSet]] = {}
_JWKS_TTL_SECONDS = 600


async def _fetch_platform_jwks(jwks_url: str) -> jwk.JWKSet:
    cached = _JWKS_CACHE.get(jwks_url)
    now = time.time()
    if cached and cached[0] > now:
        return cached[1]

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(jwks_url)
        resp.raise_for_status()
        keyset = jwk.JWKSet.from_json(resp.text)

    _JWKS_CACHE[jwks_url] = (now + _JWKS_TTL_SECONDS, keyset)
    return keyset


async def validate_launch_jwt(id_token: str, campus: Campus) -> LaunchClaims:
    """Verify signature, issuer, audience, and required LTI claims, for a
    token issued for one of ``campus``'s keys (see ``unverified_audience``).

    Returns a ``LaunchClaims`` dataclass on success. Raises
    ``LtiValidationError`` on any failure with a message safe to log
    (no token material).
    """

    cfg = get_lti_settings()
    if not cfg.enabled:
        raise LtiValidationError("LTI integration is disabled")

    # The issuer picks which Canvas environment's keys to check the
    # signature against. It is read before verification only for that;
    # ``_check_required`` checks the verified claim again below.
    env = environment_for_issuer(str(_unverified_payload(id_token).get("iss") or ""), campus)
    if env is None:
        raise LtiValidationError("Unexpected issuer")

    try:
        keyset = await _fetch_platform_jwks(env.jwks_url)
    except httpx.HTTPError as exc:
        raise LtiValidationError(f"Could not fetch platform JWKS: {exc}") from exc

    try:
        token = jwt.JWT(jwt=id_token, key=keyset)
        claims = token.claims if isinstance(token.claims, dict) else _parse_json(token.claims)
    except Exception as exc:  # jwcrypto raises a tree of types; collapse for the caller
        raise LtiValidationError(f"JWT signature/decoding failed: {exc}") from exc

    # One of the campus's keys: its course key, or its admin key.
    audience = _audience_of(claims.get("aud"))
    if campus.key_kind(audience) is None:
        raise LtiValidationError("Unexpected audience")
    _check_required(claims, env.issuer, audience, campus)

    return claims_from_raw(claims, environment=env.name, campus=campus.slug)


def claims_from_raw(
    claims: dict[str, Any], *, environment: str = "production", campus: str = HOME,
) -> LaunchClaims:
    """``LaunchClaims`` from a payload ``validate_launch_jwt`` already checked."""

    return LaunchClaims(
        issuer=claims["iss"],
        audience=_audience_of(claims["aud"]),
        user_id=claims["sub"],
        user_name=claims.get("name"),
        user_email=claims.get("email"),
        roles=claims.get("https://purl.imsglobal.org/spec/lti/claim/roles", []),
        # The numeric Canvas course id from the custom claim, which the
        # watcher and the overlay (window.ENV.COURSE_ID) key on. Canvas sends
        # it only when the tool config lists ``course_id: $Canvas.course.id``
        # under custom_fields (routes.py).
        # Fall back to context.id (the opaque LTI hash) so launches keep
        # working even on platforms that don't expand the substitution.
        course_id=str(
            claims.get("https://purl.imsglobal.org/spec/lti/claim/custom", {}).get("course_id")
            or claims.get("https://purl.imsglobal.org/spec/lti/claim/context", {}).get("id", "")
        ),
        course_title=claims.get(
            "https://purl.imsglobal.org/spec/lti/claim/context", {}
        ).get("title"),
        deployment_id=claims["https://purl.imsglobal.org/spec/lti/claim/deployment_id"],
        target_link_uri=claims.get(
            "https://purl.imsglobal.org/spec/lti/claim/target_link_uri", ""
        ),
        raw=claims,
        message_type=str(claims.get(MESSAGE_TYPE_CLAIM) or RESOURCE_LINK_REQUEST),
        environment=environment,
        campus=campus,
    )


def _parse_json(claims_str: str) -> dict[str, Any]:
    return json.loads(claims_str)


def _unverified_payload(id_token: str) -> dict[str, Any]:
    """A JWT's claims, read without checking anything."""
    try:
        segment = id_token.split(".")[1]
        segment += "=" * (-len(segment) % 4)
        payload = json.loads(base64.urlsafe_b64decode(segment))
    except Exception as exc:  # any malformed token is the same failure
        raise LtiValidationError("JWT signature/decoding failed: unreadable token") from exc
    return payload if isinstance(payload, dict) else {}


def unverified_audience(id_token: str) -> str:
    """The client id a launch token says it was issued for. Read before
    verification only to find the campus whose keys verify it."""
    return _audience_of(_unverified_payload(id_token).get("aud"))


def _audience_of(aud: Any) -> str:
    if isinstance(aud, list):
        return aud[0] if aud else ""
    return str(aud)


def _check_required(
    claims: dict[str, Any],
    expected_issuer: str,
    client_id: str,
    campus: Campus,
) -> None:
    if claims.get("iss") != expected_issuer:
        raise LtiValidationError("Unexpected issuer")

    deployment_claim = claims.get(
        "https://purl.imsglobal.org/spec/lti/claim/deployment_id"
    )
    if not campus.deployment_allowed(client_id, str(deployment_claim or "")):
        logger.warning(
            "LTI deployment_id not accepted: got=%r for key %s of campus %s",
            deployment_claim, client_id, campus.slug,
        )
        raise LtiValidationError("Unexpected deployment_id")

    message_type = claims.get(MESSAGE_TYPE_CLAIM)
    if message_type not in SUPPORTED_MESSAGE_TYPES:
        raise LtiValidationError(f"Unsupported LTI message type: {message_type}")
    if message_type == DEEP_LINKING_REQUEST:
        dl_settings = claims.get(DEEP_LINKING_SETTINGS_CLAIM)
        return_url = dl_settings.get("deep_link_return_url") if isinstance(dl_settings, dict) else None
        if not isinstance(return_url, str) or not return_url.startswith("https://"):
            raise LtiValidationError("Deep linking request has no usable deep_link_return_url")

    now = int(time.time())
    if "exp" in claims and now >= int(claims["exp"]):
        raise LtiValidationError("Token expired")
    if "iat" in claims and int(claims["iat"]) > now + 300:
        raise LtiValidationError("Token issued in the future")
