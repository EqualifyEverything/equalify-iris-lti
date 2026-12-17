"""Which web origins may frame the tool's pages and call it with a session.

Each campus's lists start from its Canvas: the home campus's from
``CANVAS_API_URL``, another campus's from the Canvas it registered from. A
Canvas at ``<school>.instructure.com`` gives its production, beta and test
hosts. A Canvas on its own domain gives that domain only. Add the other names
people reach Canvas by: for the home campus to ``CANVAS_ALLOWED_ORIGINS`` and
``CONSENT_EXTRA_FRAME_ANCESTORS``, for another campus on the operator's page.

``frame_ancestors()`` is the Content-Security-Policy ``frame-ancestors`` list
for every page the tool shows inside Canvas: the current campus's.

``trusted_origins()`` decides who may make state-changing requests (publish,
convert, approve): the current campus's Canvas and the connector's own origin
(``LTI_PUBLIC_URL``). For the home campus, ``CANVAS_ALLOWED_ORIGINS`` replaces
the Canvas part when set. ``is_trusted_origin`` is the CORS check, for the
script that runs in every campus's Canvas Files: any campus's origins pass
it, and a session only answers to its own campus's (``lti.session.open_session``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlparse

from fastapi import HTTPException, Request

from .config import settings

if TYPE_CHECKING:
    from .campus.model import Campus

_INSTRUCTURE = ".instructure.com"


def origin_of(url: str | None) -> str:
    """``scheme://host[:port]`` of a URL, or "" when it has neither."""
    parsed = urlparse((url or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def _listed(raw: str | None) -> list[str]:
    return [item.strip().rstrip("/") for item in (raw or "").split(",") if item.strip()]


def _unique(origins: list[str]) -> list[str]:
    return list(dict.fromkeys(o.lower() for o in origins if o))


def _instructure_school(url: str | None) -> str:
    """``school`` for ``https://school.instructure.com``, else ""."""
    host = (urlparse((url or "").strip()).hostname or "").lower()
    if host.endswith(_INSTRUCTURE):
        school = host[: -len(_INSTRUCTURE)]
        if school and "." not in school:
            return school
    return ""


def canvas_origins_of(url: str | None) -> list[str]:
    """A Canvas's origins: production, beta and test for a school's
    ``instructure.com`` host, or its own origin."""
    school = _instructure_school(url)
    if school:
        return [
            f"https://{school}{_INSTRUCTURE}",
            f"https://{school}.beta{_INSTRUCTURE}",
            f"https://{school}.test{_INSTRUCTURE}",
        ]
    own = origin_of(url)
    return [own] if own else []


def own_origin() -> str:
    return origin_of(settings.lti_public_url or "").lower()


def campus_frame_ancestors(campus: Campus) -> list[str]:
    found = canvas_origins_of(campus.canvas_url)
    if campus.is_home:
        found.extend(_listed(settings.consent_extra_frame_ancestors))
    found.extend(campus.extra_origins)
    return _unique(found)


def campus_trusted_origins(campus: Campus) -> list[str]:
    """Origins that may call the connector with one of ``campus``'s sessions."""
    found: list[str] = []
    if campus.is_home:
        explicit = _listed(settings.canvas_allowed_origins)
        # Frame ancestors may be CSP patterns (https://*.example.edu); only
        # exact origins can be compared with a request's Origin header.
        extra = _listed(settings.consent_extra_frame_ancestors)
        found = explicit or canvas_origins_of(campus.canvas_url) + [o for o in extra if "*" not in o]
    else:
        found = canvas_origins_of(campus.canvas_url)
    found.extend(o for o in campus.extra_origins if "*" not in o)
    found.append(own_origin())
    return _unique(found)


def _campuses() -> list[Campus]:
    from .campus.store import known_campuses

    return known_campuses()


def _current() -> Campus | None:
    from .campus.scope import current_or_none

    return current_or_none()


def frame_ancestors() -> list[str]:
    """Origins that may show the tool's pages in a frame: the current campus's
    Canvas, or every campus's when the page belongs to none."""
    campus = _current()
    if campus is not None:
        found = campus_frame_ancestors(campus)
    else:
        found = _unique([o for c in _campuses() for o in campus_frame_ancestors(c)])
    return found or ["'none'"]


def trusted_origins() -> list[str]:
    """Origins that may call the connector with a user's session: the current
    campus's, or every campus's when the request belongs to none yet."""
    campus = _current()
    if campus is not None:
        return campus_trusted_origins(campus)
    return _unique([o for c in _campuses() for o in campus_trusted_origins(c)])


def origin_allowed(origin: str, campus: Campus) -> bool:
    return origin.rstrip("/").lower() in campus_trusted_origins(campus)


def campus_for_origin(origin: str | None) -> Campus | None:
    """The campus whose Canvas ``origin`` is. When two campuses trust it, the
    one registered from that very Canvas comes before one that reaches it as
    its beta or test host, so a campus registered from the home campus's
    Canvas beta owns it. The connector's own origin is no campus's."""
    value = (origin or "").rstrip("/").lower()
    if not value or value == own_origin():
        return None
    trusting = [c for c in _campuses() if value in campus_trusted_origins(c)]
    registered = next((c for c in trusting if origin_of(c.canvas_url).lower() == value), None)
    return registered or next(iter(trusting), None)


def is_trusted_origin(origin: str | None) -> bool:
    if not origin:
        return False
    value = origin.rstrip("/").lower()
    return value == own_origin() or campus_for_origin(value) is not None


def request_origin(request: Request) -> str:
    """Where a request came from: its Origin header, or failing that the
    origin of its Referer. A sandboxed frame sends ``Origin: null``, which
    is no origin at all."""
    origin = (request.headers.get("origin") or "").strip()
    if origin and origin != "null":
        return origin.rstrip("/")
    return origin_of(request.headers.get("referer"))


def require_trusted_origin(request: Request) -> None:
    """Refuse a state-changing request that did not come from the campus's
    Canvas or the connector's own pages.

    With nothing to go on (no ``CANVAS_API_URL``, ``CANVAS_ALLOWED_ORIGINS``
    or ``LTI_PUBLIC_URL``) every origin is refused, except in a development
    setup (``ENVIRONMENT=dev``), where any origin passes.
    """
    origin = request_origin(request)
    trusted = trusted_origins()
    if origin and origin.lower() in trusted:
        return
    if not trusted and str(settings.environment).lower() == "dev":
        return
    raise HTTPException(status_code=403, detail=f"Origin not allowed (got {origin or 'none'!r})")
