"""Where every caller gets its conversion service, so choosing one happens in
one place."""

from __future__ import annotations

from .base import ConversionService


def get_conversion_service() -> ConversionService:
    """The current campus's conversion service: its own Iris, or the shared
    one. Iris is the only service so far."""
    from .iris.service import IrisService

    return IrisService()
