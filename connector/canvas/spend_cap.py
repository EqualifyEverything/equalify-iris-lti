"""Monthly spending caps: per Canvas course, and per campus.

Iris bills by the page through its AI provider, so one long upload can cost
real money. Each document is charged an estimate (its pages times
``IRIS_ESTIMATED_COST_PER_PAGE_CENTS``) when it is sent, against its course's
counter and its campus's for the current month (UTC). A document that would
take either over its cap is not sent. When Iris reports what a conversion
cost, both counters are corrected to that (``reconcile_actual_cost``).

The course caps are the campus's own settings (its admin page can change
them):

* ``CANVAS_MONTHLY_SPEND_CAP_USD_DEFAULT``: the cap for every course, in
  whole dollars. 0 means no cap; spending is still counted.
* ``CANVAS_MONTHLY_SPEND_CAP_OVERRIDES``: caps for particular courses, as
  JSON, for example ``{"12345": 250}``.

The campus cap is the operator's (``Campus.monthly_cap_usd``), for campuses
that convert with the shared Iris.

The counters are kept about three months, so last month's can be read.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from redis.asyncio import Redis

from ..campus.scope import current, setting
from .tenant import ck

logger = logging.getLogger(__name__)

# Cents spent by {course_id} in {month} (YYYY-MM, UTC), and by the campus.
_SPEND_KEY = ck("canvas:spend:{course_id}:{month}")
_CAMPUS_SPEND_KEY = ck("canvas:spend-total:{month}")
_SPEND_TTL_SECONDS = 100 * 86400


def _current_month() -> str:
    return time.strftime("%Y-%m", time.gmtime())


def _cap_for_course(course_id: str) -> int:
    """The course's monthly cap in cents; 0 for none."""
    overrides_raw = setting("canvas_monthly_spend_cap_overrides") or ""
    if overrides_raw:
        try:
            overrides = json.loads(overrides_raw)
            if course_id in overrides:
                return int(overrides[course_id]) * 100
        except (json.JSONDecodeError, ValueError, TypeError):
            logger.warning("CANVAS_MONTHLY_SPEND_CAP_OVERRIDES is not valid JSON; ignoring it")
    return int(setting("canvas_monthly_spend_cap_usd_default") or 0) * 100


def _cents(raw: Any) -> int:
    if raw is None:
        return 0
    try:
        return int(raw.decode() if isinstance(raw, bytes) else raw)
    except (ValueError, AttributeError):
        return 0


async def get_monthly_spend_cents(redis: Redis, course_id: str) -> int:
    """Cents charged to the course this month."""
    return _cents(await redis.get(_SPEND_KEY.format(course_id=course_id, month=_current_month())))


async def _campus_key(redis: Redis, month: str) -> str:
    """The campus's counter for ``month``. Where there is none yet, it starts
    from what its courses spent that month, so a campus counter that begins
    mid-month (after an update) still counts what came before."""
    key = _CAMPUS_SPEND_KEY.format(month=month)
    if not await redis.exists(key):
        total = 0
        async for course_key in redis.scan_iter(match=_SPEND_KEY.format(course_id="*", month=month), count=200):
            total += _cents(await redis.get(course_key))
        await redis.set(key, total, nx=True, ex=_SPEND_TTL_SECONDS)
    return key


async def get_campus_spend_cents(redis: Redis) -> int:
    """Cents charged to the current campus this month."""
    return _cents(await redis.get(await _campus_key(redis, _current_month())))


async def _charge(redis: Redis, key: str, cents: int) -> int:
    total = int(await redis.incrby(key, cents))
    await redis.expire(key, _SPEND_TTL_SECONDS)
    return total


async def reserve_submission(
    redis: Redis, course_id: str, *, estimate_cents: int,
) -> tuple[bool, dict[str, int]]:
    """Charge ``estimate_cents`` to the course and its campus unless that takes
    either over its cap.

    Returns ``(allowed, info)``; ``info`` has the course's spend after the
    decision, the cap that applied and the estimate, for the log. Each charge
    and its check are one INCRBY, so two documents sent at once cannot both
    slip under a cap; a refused charge is taken back.
    """
    month = _current_month()
    estimate = max(0, int(estimate_cents))
    course_key = _SPEND_KEY.format(course_id=course_id, month=month)
    campus_key = await _campus_key(redis, month)
    course_total = await _charge(redis, course_key, estimate)
    campus_total = await _charge(redis, campus_key, estimate)
    cap = _cap_for_course(course_id)
    campus_cap = int(current().monthly_cap_usd or 0) * 100
    info = {"spend_after_cents": course_total, "cap_cents": cap, "estimate_cents": estimate}
    over_course = cap > 0 and course_total > cap
    over_campus = campus_cap > 0 and campus_total > campus_cap
    if over_course or over_campus:
        await redis.decrby(course_key, estimate)
        await redis.decrby(campus_key, estimate)
        info["spend_after_cents"] = course_total - estimate
        if over_course:
            logger.warning("Spend cap reached for course %s: %d > %d cents this month",
                           course_id, course_total, cap)
        else:
            info.update(spend_after_cents=campus_total - estimate, cap_cents=campus_cap)
            logger.warning("Spend cap reached for campus %s: %d > %d cents this month",
                           current().slug, campus_total, campus_cap)
        return False, info
    return True, info


async def reconcile_actual_cost(
    redis: Redis, course_id: str, actual_cents: int, *, estimate_cents: int,
) -> None:
    """Replace a charged estimate with what the conversion actually cost."""
    delta = int(actual_cents) - int(estimate_cents)
    if delta == 0:
        return
    month = _current_month()
    campus_key = await _campus_key(redis, month)
    await _charge(redis, _SPEND_KEY.format(course_id=course_id, month=month), delta)
    await _charge(redis, campus_key, delta)
