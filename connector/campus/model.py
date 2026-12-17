"""What the connector knows about a campus."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, fields
from typing import Any
from urllib.parse import urlparse

from ..canvas.tenant import HOME
from ..config import settings

ACTIVE = "active"
PAUSED = "paused"

# The two kinds of LTI key a campus can have: the course tool (course
# navigation and the editor button) and the admin tool (the Admin menu link).
COURSE_KEY = "course"
ADMIN_KEY = "admin"

# Slugs name a campus in keys, logs and job ids ("<slug>.<uuid>"), so they
# are short, lower case and have no dots.
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,38}[a-z0-9]")
_RESERVED = frozenset({HOME, "svc", "default", "invites"})


def valid_slug(slug: str) -> bool:
    return bool(_SLUG.fullmatch(slug or "")) and slug not in _RESERVED and "--" not in slug


def slug_from_name(name: str) -> str:
    """``Example State University`` becomes ``example-state-university``."""
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return "-".join(words)[:40].strip("-")


def https_origin(url: str) -> str:
    """``https://host`` for an https URL with a plain host name, else ""."""
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or parsed.port not in (None, 443):
        return ""
    if parsed.username or parsed.password or host.replace(".", "").isdigit() or ":" in host:
        return ""
    return f"https://{host}"


@dataclass
class Campus:
    """One campus. Secrets (the API key's and the Iris token) are stored
    encrypted; ``api_secret()`` and ``iris()`` decrypt them."""

    slug: str
    name: str = ""
    status: str = ACTIVE
    # Canvas as an LTI platform.
    issuer: str = ""
    auth_login_url: str = ""
    jwks_url: str = ""
    # The campus's LTI keys: client id to COURSE_KEY or ADMIN_KEY.
    lti_keys: dict[str, str] = field(default_factory=dict)
    # Deployment ids seen for each key. The home campus's come from .env and
    # are the only ones accepted; another campus's are recorded as they come.
    deployments: dict[str, list[str]] = field(default_factory=dict)
    # Where its Canvas is, such as https://school.instructure.com.
    canvas_url: str = ""
    # More origins people reach its Canvas at, such as its own domain.
    extra_origins: list[str] = field(default_factory=list)
    # The Canvas API key instructors authorize the tool with.
    api_client_id: str = ""
    api_client_secret: str = ""
    # An Iris of its own; blank for the shared one.
    iris_url: str = ""
    iris_token: str = ""
    # What the operator lets it spend a month, in whole dollars; 0 for no cap.
    monthly_cap_usd: int = 0
    created_at: float = 0.0
    note: str = ""

    @property
    def is_home(self) -> bool:
        return self.slug == HOME

    @property
    def active(self) -> bool:
        return self.status != PAUSED

    @property
    def label(self) -> str:
        return self.name or urlparse(self.canvas_url).hostname or self.slug

    def key_kind(self, client_id: str | None) -> str | None:
        return self.lti_keys.get(str(client_id or "")) if client_id else None

    def course_client_id(self) -> str:
        return next((cid for cid, kind in self.lti_keys.items() if kind == COURSE_KEY), "")

    def deployment_allowed(self, client_id: str, deployment_id: str | None) -> bool:
        """Whether a launch through ``client_id`` may carry ``deployment_id``.

        Only the deployments in ``.env`` for the home campus. For another
        campus, any: a Canvas key can be deployed only in the account that
        owns it, so every deployment of a campus's key is that campus's own.
        """
        if not deployment_id:
            return False
        if self.is_home:
            return deployment_id in self.deployments.get(client_id, [])
        return True

    def api_secret(self) -> str:
        if self.is_home:
            secret = settings.canvas_oauth_client_secret
            value = secret.get_secret_value() if hasattr(secret, "get_secret_value") else str(secret or "")
            return value.strip()
        from ..canvas.encryption import decrypt_secret

        return decrypt_secret(self.api_client_secret)

    def set_api_key(self, client_id: str, secret: str) -> None:
        from ..canvas.encryption import encrypt_secret

        self.api_client_id = client_id
        self.api_client_secret = encrypt_secret(secret)

    def iris(self) -> tuple[str, str] | None:
        """The campus's own Iris, as (base URL, token), or None for the shared one."""
        if self.is_home or not self.iris_url:
            return None
        from ..canvas.encryption import decrypt_secret

        return self.iris_url, decrypt_secret(self.iris_token)

    def set_iris(self, url: str, token: str) -> None:
        from ..canvas.encryption import encrypt_secret

        self.iris_url = url
        self.iris_token = encrypt_secret(token) if url and token else ""

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Campus:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


def home_campus(stored: Campus | None = None) -> Campus:
    """The home campus: what ``.env`` says, with the few things the operator
    can set on the page (its status, cap, extra origins and note) from
    ``stored``."""
    course = str(settings.lti_client_id or "").strip()
    admin = str(settings.lti_admin_client_id or "").strip()
    keys: dict[str, str] = {}
    deployments: dict[str, list[str]] = {}
    if course:
        keys[course] = COURSE_KEY
        deployment = str(settings.lti_deployment_id or "").strip()
        deployments[course] = [deployment] if deployment else []
    if admin and admin != course:
        keys[admin] = ADMIN_KEY
        deployment = str(settings.lti_admin_deployment_id or "").strip()
        deployments[admin] = [deployment] if deployment else []
    return Campus(
        slug=HOME,
        name=str(settings.campus_name or "").strip() or (stored.name if stored else ""),
        status=stored.status if stored else ACTIVE,
        issuer=str(settings.lti_issuer or ""),
        auth_login_url=str(settings.lti_auth_login_url or ""),
        jwks_url=str(settings.lti_jwks_url or ""),
        lti_keys=keys,
        deployments=deployments,
        canvas_url=str(settings.canvas_api_url or "").strip().rstrip("/"),
        extra_origins=list(stored.extra_origins) if stored else [],
        api_client_id=str(settings.canvas_oauth_client_id or "").strip(),
        monthly_cap_usd=stored.monthly_cap_usd if stored else 0,
        created_at=stored.created_at if stored else 0.0,
        note=stored.note if stored else "",
    )
