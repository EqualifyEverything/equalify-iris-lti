"""The Iris disclaimer comes first, wherever the tool can be used.

Course staff accept the current disclaimer before anything else: before they
connect the tool to their Canvas account, before the Equalify Iris page and its
review screens open, before they publish, reject, edit or convert a document,
before they turn on a course's conversion, and before the editor button inserts
links. Background conversion waits for the course owner's acceptance (see
``consent_gate``). Students never see the disclaimer.

The disclaimer itself lives at ``/canvas/consent``; these helpers send people
there and check what it recorded.
"""

from __future__ import annotations

from urllib.parse import quote, urlsplit

from redis.asyncio import Redis

from ..config import settings
from .state import get_consent, needs_consent

DISCLAIMER_PATH = "/canvas/consent"

# What a request gets when its user has not accepted the current version.
DISCLAIMER_FIRST = (
    "Accept the Iris disclaimer first. Open Equalify Iris in your course "
    "navigation in Canvas to read and accept it."
)


async def has_accepted(redis: Redis, user_id: str | None) -> bool:
    """True when ``user_id`` has accepted the current disclaimer version."""
    if not user_id:
        return False
    return not needs_consent(await get_consent(redis, user_id))


def disclaimer_url(next_url: str) -> str:
    """The disclaimer, continuing to ``next_url`` once accepted."""
    return f"{DISCLAIMER_PATH}?next={quote(safe_next(next_url), safe='')}"


def _own_origin() -> str:
    public = str(settings.lti_public_url or "").strip()
    parts = urlsplit(public)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


def safe_next(next_url: str | None, default: str = "/canvas/review") -> str:
    """Where the disclaimer may continue to: a path on this site, nothing else.

    A full URL on this tool's own origin (Canvas's ``target_link_uri`` is
    one) becomes its path. Any other full URL, a scheme-relative one
    (``//host``), a backslash or any whitespace or control character
    (browsers drop some of them, which can turn ``/\\t/host`` into
    ``//host``) falls back to ``default``.
    """
    value = (next_url or "").strip()
    own = _own_origin()
    if own and value.startswith(own + "/"):
        value = value[len(own):]
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return default
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in value):
        return default
    return value
