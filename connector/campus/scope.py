"""Which campus the code is working for.

A request works for one campus, and so does each pass the workers make over
a campus. ``enter`` (or ``using``, for a block) says which; ``current`` reads
it. Every key of a campus's data is built from it (``canvas.tenant.ck``), so
code that runs without a campus raises ``NoCampusError`` rather than read or
write the wrong campus's data.

The scope also holds the campus's settings from its admin page, which
``setting`` reads in place of the deployment-wide value.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any

from redis.asyncio import Redis

from ..config import settings
from .model import Campus, home_campus


class NoCampusError(RuntimeError):
    """Work that needs a campus ran without one."""


@dataclass(frozen=True)
class _Scope:
    campus: Campus
    overrides: dict[str, Any] = field(default_factory=dict)


_scope: ContextVar[_Scope | None] = ContextVar("connector_campus", default=None)
# The Origin header of the request being handled, if it had one.
_origin: ContextVar[str] = ContextVar("connector_request_origin", default="")


def _get() -> _Scope:
    found = _scope.get()
    if found is None:
        raise NoCampusError("this work needs a campus, and none was chosen")
    return found


def current() -> Campus:
    """The campus being worked for. The home campus is read from the settings
    again each time, so a change to them shows at once."""
    campus = _get().campus
    return home_campus(campus) if campus.is_home else campus


def current_or_none() -> Campus | None:
    return current() if _scope.get() is not None else None


def current_slug() -> str:
    return _get().campus.slug


def setting(name: str) -> Any:
    """A setting as the current campus has it: its admin page's value, or the
    deployment's."""
    overrides = _get().overrides
    return overrides[name] if name in overrides else getattr(settings, name)


async def _overrides(redis: Redis, campus: Campus) -> dict[str, Any]:
    from ..canvas.admin import campus_overrides

    return await campus_overrides(redis, campus)


async def enter(redis: Redis, campus: Campus) -> Campus:
    """Work for ``campus`` from here to the end of the request."""
    _scope.set(_Scope(campus, await _overrides(redis, campus)))
    return campus


@asynccontextmanager
async def using(redis: Redis, campus: Campus) -> AsyncIterator[Campus]:
    """Work for ``campus`` inside the block, then go back to what came before."""
    token = _scope.set(_Scope(campus, await _overrides(redis, campus)))
    try:
        yield campus
    finally:
        _scope.reset(token)


def replace_overrides(overrides: dict[str, Any]) -> None:
    """After the admin page saved settings: use them for the rest of the request."""
    _scope.set(_Scope(_get().campus, dict(overrides)))


def start_request(origin: str) -> tuple[Token[_Scope | None], Token[str]]:
    """No campus yet, at the start of a request."""
    return _scope.set(None), _origin.set(origin)


def end_request(tokens: tuple[Token[_Scope | None], Token[str]]) -> None:
    _scope.reset(tokens[0])
    _origin.reset(tokens[1])


def request_origin() -> str:
    return _origin.get()
