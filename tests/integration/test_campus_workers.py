"""The workers and the operator tools, campus by campus: each pass works for
one campus with its own Iris, paused campuses wait, and an erasure touches
one campus's data only."""

from __future__ import annotations

import asyncio
import json

import pytest
import pytest_asyncio
from connector.campus.model import Campus
from connector.campus.scope import current, using
from connector.campus.store import put_campus
from connector.config import settings
from connector.conversion import get_conversion_service
from connector.conversion.iris.service import IrisService
from connector.lti.session import SessionPayload, put_session
from connector.workers import bridge_worker, canvas_watcher

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def campuses(redis_client, monkeypatch):
    monkeypatch.setattr(settings, "multi_campus", True)
    other = Campus(slug="other", name="Other State", canvas_url="https://other.instructure.com",
                   lti_keys={"20000000000001": "course"})
    other.set_iris("https://iris.other.edu", "other-iris-token")
    await put_campus(redis_client, other)
    await put_campus(redis_client, Campus(slug="resting", name="Resting State", status="paused",
                                          canvas_url="https://resting.instructure.com"))
    return other


async def _one_pass(module, start: str, patched: str, redis, monkeypatch) -> list[tuple[str, str]]:
    """Run a worker until it has gone over every active campus once, noting
    which campus and which Iris each pass had."""
    seen: list[tuple[str, str]] = []
    stop = asyncio.Event()

    async def record(redis, arg):
        iris = arg if isinstance(arg, IrisService) else get_conversion_service()
        seen.append((current().slug, iris.base_url))
        if len(seen) == 2:
            stop.set()

    monkeypatch.setattr(module, patched, record)
    await asyncio.wait_for(getattr(module, start)(redis, shutdown_event=stop, poll_interval_seconds=60), timeout=3)
    return seen


# The shared Iris every test starts from (tests/conftest.py).
SHARED = "http://localhost:8080"


@pytest.mark.asyncio
async def test_the_watcher_goes_over_every_active_campus(redis_client, campuses, monkeypatch):
    seen = await _one_pass(canvas_watcher, "start_canvas_watcher", "_campus_pass", redis_client, monkeypatch)
    assert seen == [("home", SHARED), ("other", "https://iris.other.edu")]


@pytest.mark.asyncio
async def test_the_bridge_polls_each_campus_with_its_own_iris(redis_client, campuses, monkeypatch):
    seen = await _one_pass(bridge_worker, "start_bridge", "_tick", redis_client, monkeypatch)
    assert seen == [("home", SHARED), ("other", "https://iris.other.edu")]


@pytest.mark.asyncio
async def test_an_erasure_touches_one_campus(redis_client, campuses):
    from connector.campus.model import home_campus
    from connector.canvas.tenant import ck
    from connector.tools.erase_user import _erase

    for campus in (home_campus(), campuses):
        async with using(redis_client, campus):
            await redis_client.set(ck("lti:user-token:p1:{u}").format(u="user-1"), "{}")
        await put_session(redis_client, f"s-{campus.slug}", SessionPayload(
            user_id="user-1", user_name=None, user_email=None, course_id="c1", roles=[], campus=campus.slug,
        ))
    async with using(redis_client, campuses):
        counts = await _erase(redis_client, "user-1", commit=True)
    assert counts["user_tokens_deleted"] == 1 and counts["sessions_deleted"] == 1
    assert await redis_client.exists("eq-pdf:lti:user-token:p1:user-1")
    assert not await redis_client.exists("eq-pdf:c:other:lti:user-token:p1:user-1")
    assert await redis_client.exists("eq-pdf:canvas:session:s-home")
    assert json.loads(await redis_client.get("eq-pdf:canvas:session:s-home"))["campus"] == "home"
