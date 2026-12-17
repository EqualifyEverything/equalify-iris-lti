"""Which Canvas courses this connector works in: Canvas decides.

A Canvas admin makes the app available in a course under Admin > Apps > (this
app) > Availability and Exceptions. Canvas then shows that course the app's
course navigation tab and launches the app only there. Before the watcher
works in a course, it asks Canvas for the course's tabs
(``GET /api/v1/courses/:course_id/tabs``, with the token it uses for the
course) and skips the course when the app's tab is not among them. Canvas
lists a tab a teacher has hidden too, marked hidden, so hiding the link does
not turn the app off. Each answer is kept for ``CANVAS_ANSWER_TTL`` seconds,
so a course turned off in Canvas stops being scanned within ten minutes.
``CANVAS_CHECK_AVAILABILITY=false`` turns this check off.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..canvas.tenant import ck
from ..config import settings

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from ..canvas.client import CanvasClient
    from .platform import PlatformInstall

logger = logging.getLogger(__name__)

CANVAS_ANSWER_TTL = 600
_ANSWER_KEY = "lti:course:{course_id}:canvas_available"


def canvas_tool_id(deployment_id: str | None) -> str | None:
    """Canvas's id for this install of the app: the part of a Canvas
    deployment_id before the colon ("4321:0a1b..." gives "4321"). The app's
    course navigation tab is named after it: ``context_external_tool_<id>``."""
    head = str(deployment_id or "").split(":", 1)[0].strip()
    return head if head.isdigit() else None


async def available_in_canvas(
    redis: Redis, canvas: CanvasClient, course_id: str, platform: PlatformInstall
) -> bool:
    """Whether Canvas makes the app available in the course.

    An answer Canvas could not give (an error, or no tool id) counts as no, so
    the watcher never works in a course it could not check. Such answers are
    not kept: the next pass asks again.
    """
    if not settings.canvas_check_availability:
        return True
    tool_id = canvas_tool_id(platform.deployment_id)
    if tool_id is None:
        logger.warning(
            "availability: no Canvas tool id in deployment_id %r; not working in course %s",
            platform.deployment_id, course_id,
        )
        return False
    key = ck(_ANSWER_KEY, platform=platform).format(course_id=course_id)
    kept = await redis.get(key)
    if kept is not None:
        return kept in (b"1", "1")
    try:
        tabs = await canvas.list_course_tabs(course_id)
    except Exception as exc:
        logger.warning(
            "availability: could not read course %s's tabs from Canvas (%s); skipping it this pass",
            course_id, exc,
        )
        return False
    available = any(str(tab.get("id")) == f"context_external_tool_{tool_id}" for tab in tabs)
    await redis.set(key, "1" if available else "0", ex=CANVAS_ANSWER_TTL)
    if not available:
        logger.info("availability: the app is not available in Canvas course %s; not working in it", course_id)
    return available
