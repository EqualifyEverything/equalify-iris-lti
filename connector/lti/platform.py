"""Canvas installs that have launched the tool.

A ``PlatformInstall`` holds what the connector needs to talk to one Canvas:
its identity (issuer, client id, deployment id), its token and JWKS
endpoints and its API base URL. There is one record per identity, written at
the first launch and updated at each one after. The id is a short hash of
the identity, safe to use in a Redis key.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

# Every Canvas, hosted or self-hosted, serves these paths on its main host,
# so they follow from the issuer. Instructure's SSO issuers are the
# exception: they are not API hosts, and ``_SSO_HOST_OVERRIDE`` maps them.
_CANVAS_TOKEN_PATH = "/login/oauth2/token"
_CANVAS_AUTH_LOGIN_PATH = "/api/lti/authorize_redirect"
_CANVAS_JWKS_PATH = "/api/lti/security/jwks"
_CANVAS_API_PATH = "/api/v1"

# SSO issuer hosts and the API host behind each, per environment.
_SSO_HOST_OVERRIDE = {
    "sso.canvaslms.com": "canvas.instructure.com",
    "sso.test.canvaslms.com": "canvas.test.instructure.com",
    "sso.beta.canvaslms.com": "canvas.beta.instructure.com",
}


@dataclass
class PlatformEndpoints:
    """Resolved auth + API URLs for one Canvas instance."""

    auth_token_url: str
    auth_login_url: str
    jwks_url: str
    canvas_api_base: str
    canvas_domain: str


@dataclass
class PlatformInstall:
    """One Canvas install that has launched the tool.

    Identity is ``(issuer, client_id, deployment_id)``: two installs of the
    tool in one Canvas, say in two sub-accounts, have different deployment
    ids and so different records. ``platform_id`` is the first 16 hex
    characters of a SHA-256 of the identity.
    """

    issuer: str
    client_id: str
    deployment_id: str

    auth_token_url: str
    auth_login_url: str
    jwks_url: str
    canvas_api_base: str
    canvas_domain: str

    # A readable name for logs, from the launch's tool_platform claim.
    label: str | None = None

    # ISO 8601 strings, so the record goes through JSON as is.
    first_seen_at: str = ""
    last_launch_at: str = ""

    @property
    def platform_id(self) -> str:
        return compute_platform_id(self.issuer, self.client_id, self.deployment_id)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> PlatformInstall:
        # Ignore fields this version doesn't know.
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


def compute_platform_id(issuer: str, client_id: str, deployment_id: str) -> str:
    """Stable hash of the identity triple, 16 hex chars."""
    blob = f"{issuer}|{client_id}|{deployment_id}".encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def derive_endpoints_from_issuer(issuer: str) -> PlatformEndpoints:
    """The Canvas endpoints that follow from an issuer claim.

    Raises ``ValueError`` for a malformed issuer; a launch has already
    checked the issuer by the time this runs.
    """

    parsed = urlparse(issuer.strip())
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Cannot derive Canvas endpoints: malformed issuer {issuer!r}")

    api_host = _SSO_HOST_OVERRIDE.get(parsed.netloc, parsed.netloc)
    base = f"{parsed.scheme}://{api_host}"

    # Tokens come from the issuer's own host: the SSO host when there is
    # one, otherwise the API host.
    token_host = parsed.netloc
    token_base = f"{parsed.scheme}://{token_host}"

    return PlatformEndpoints(
        auth_token_url=f"{token_base}{_CANVAS_TOKEN_PATH}",
        auth_login_url=f"{token_base}{_CANVAS_AUTH_LOGIN_PATH}",
        jwks_url=f"{token_base}{_CANVAS_JWKS_PATH}",
        canvas_api_base=f"{base}{_CANVAS_API_PATH}",
        canvas_domain=api_host,
    )


def now_iso() -> str:
    """Timestamp string for the audit fields. UTC, no microseconds."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def build_install_from_launch(
    *,
    issuer: str,
    client_id: str,
    deployment_id: str,
    label: str | None = None,
) -> PlatformInstall:
    """A ``PlatformInstall`` from launch claims, seen first and last now.
    ``put_platform`` keeps the stored ``first_seen_at``."""

    endpoints = derive_endpoints_from_issuer(issuer)
    ts = now_iso()
    return PlatformInstall(
        issuer=issuer,
        client_id=client_id,
        deployment_id=deployment_id,
        auth_token_url=endpoints.auth_token_url,
        auth_login_url=endpoints.auth_login_url,
        jwks_url=endpoints.jwks_url,
        canvas_api_base=endpoints.canvas_api_base,
        canvas_domain=endpoints.canvas_domain,
        label=label,
        first_seen_at=ts,
        last_launch_at=ts,
    )
