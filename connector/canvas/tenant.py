"""Prefixes for Redis keys.

Every key starts with ``eq-pdf:``. Setting ``CANVAS_TENANT`` moves a
deployment's keys under ``eq-pdf:t:<tenant>:``, so two deployments can share
one Redis. Under that prefix there are two kinds of key:

* ``tk(suffix)``: the deployment's own, shared by every campus (sessions,
  launch state, the campuses themselves).
* ``ck(suffix)``: one campus's data. The home campus's keys sit right under
  the prefix, where they always have; every other campus's under
  ``c:<slug>:``. Which campus is the one the code is working for
  (``connector.campus.scope``), read when the key is formatted. With
  ``platform=...`` the key goes under ``p:<platform_id>:`` within the campus.

The full shape::

    eq-pdf[:t:<tenant>][:c:<slug>][:p:<platform_id>]:<suffix>
"""

from __future__ import annotations

import re
from typing import Any

from ..config import settings

# Tenant ids show up in logs and key names, so keep them short and plain.
_TENANT_RE = re.compile(r"^[a-z0-9_-]{1,40}$")

HOME = "home"


def _resolve_prefix() -> str:
    raw = (settings.canvas_tenant or "").strip().lower()
    if not raw or raw == "default":
        return "eq-pdf"
    if not _TENANT_RE.match(raw):
        raise ValueError(
            f"Invalid canvas_tenant {raw!r}: must match [a-z0-9_-]{{1,40}}"
        )
    return f"eq-pdf:t:{raw}"


# Read once at import; changing the tenant needs a restart.
_PREFIX = _resolve_prefix()


def campus_prefix(slug: str) -> str:
    """Where a campus's data lives: the home campus at the root, every other
    campus under ``c:<slug>``."""
    return _PREFIX if slug in ("", HOME) else f"{_PREFIX}:c:{slug}"


def _platform_id_of(platform: Any) -> str:
    """The platform id from a ``PlatformInstall`` or a string. Anything
    else raises, rather than making a malformed key."""
    if platform is None:
        return ""
    pid = getattr(platform, "platform_id", None)
    if pid is not None:
        return str(pid)
    if isinstance(platform, str) and platform:
        return platform
    raise TypeError(
        f"ck(platform=...) expected PlatformInstall or str, got {type(platform).__name__}"
    )


def tk(suffix: str) -> str:
    """A key template for the deployment as a whole, ready for ``.format()``."""
    return f"{_PREFIX}:{suffix}"


class CampusKey:
    """A key template for one campus's data. ``format()`` puts it under the
    campus the code is working for, and raises ``NoCampusError`` when there
    is none. Not a string, so a key used without ``format()`` fails in Redis
    instead of naming the wrong campus's data."""

    __slots__ = ("suffix",)

    def __init__(self, suffix: str) -> None:
        self.suffix = suffix

    def format(self, **fields: Any) -> str:
        from ..campus.scope import current_slug

        return f"{campus_prefix(current_slug())}:{self.suffix.format(**fields)}"

    def __repr__(self) -> str:
        return f"CampusKey({self.suffix!r})"


def ck(suffix: str, *, platform: Any | None = None) -> CampusKey:
    """A key template for the current campus's data. With ``platform`` (a
    ``PlatformInstall`` or its id) the key goes under that platform."""
    pid = _platform_id_of(platform)
    return CampusKey(f"p:{pid}:{suffix}" if pid else suffix)
