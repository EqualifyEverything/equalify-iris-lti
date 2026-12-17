"""Which Canvas environments may launch this tool for a campus.

Instructure-hosted Canvas runs three environments, each with its own issuer
and its own OIDC host (Instructure's "LTI Launch Overview" and "Configuring
Canvas for LTI 1.3" pages):

    production  https://canvas.instructure.com        sso.canvaslms.com
    beta        https://canvas.beta.instructure.com   sso.beta.canvaslms.com
    test        https://canvas.test.instructure.com   sso.test.canvaslms.com

Each campus has one of them (its issuer and its authorize and JWKS URLs).
When that one is Canvas Cloud production, beta and test are accepted as well,
each checked against its own authorize and JWKS URLs. Beta and test are
refreshed copies of production, so the client_id and deployment_id are the
same there.

Beta and test are *sandboxes* to this connector: its records are keyed by
course id, which the copies share with production, so a sandbox launch must
never write them (see ``routes._finish_launch``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlparse, urlunparse

from .config import get_lti_settings

if TYPE_CHECKING:
    from ..campus.model import Campus

PRODUCTION_ISSUER = "https://canvas.instructure.com"
SANDBOXES = ("beta", "test")


@dataclass(frozen=True)
class CanvasEnvironment:
    """One Canvas environment the tool accepts launches from."""

    name: str  # "production", "beta" or "test"
    issuer: str
    auth_login_url: str
    jwks_url: str

    @property
    def oidc_origin(self) -> str:
        """Origin of the OIDC authorize URL: the target origin Canvas's
        platform storage expects postMessages to use."""
        parsed = urlparse(self.auth_login_url)
        return f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else ""


def _sandbox_url(url: str, name: str) -> str | None:
    """The beta/test twin of a production SSO URL, or None when ``url`` is
    not on a host this knows the twin of."""
    parsed = urlparse(url or "")
    host = (parsed.netloc or "").lower()
    if host == "sso.canvaslms.com":
        return urlunparse(parsed._replace(netloc=f"sso.{name}.canvaslms.com"))
    if host == "canvas.instructure.com":
        # Canvas's older auth/JWKS host, still served for now.
        return urlunparse(parsed._replace(netloc=f"canvas.{name}.instructure.com"))
    return None


def environments(campus: Campus) -> list[CanvasEnvironment]:
    """The campus's own environment first, then beta and test when they apply."""
    found = [CanvasEnvironment("production", campus.issuer, campus.auth_login_url, campus.jwks_url)]
    if get_lti_settings().accept_beta_test and (campus.issuer or "").rstrip("/") == PRODUCTION_ISSUER:
        for name in SANDBOXES:
            login = _sandbox_url(campus.auth_login_url, name)
            jwks = _sandbox_url(campus.jwks_url, name)
            if login and jwks:
                found.append(
                    CanvasEnvironment(name, f"https://canvas.{name}.instructure.com", login, jwks)
                )
    return found


def environment_for_issuer(issuer: str | None, campus: Campus) -> CanvasEnvironment | None:
    """The accepted environment whose issuer is exactly ``issuer``."""
    if not issuer:
        return None
    for env in environments(campus):
        if env.issuer and issuer == env.issuer:
            return env
    return None


def environment_named(name: str | None, campus: Campus) -> CanvasEnvironment | None:
    for env in environments(campus):
        if env.name == name:
            return env
    return None
