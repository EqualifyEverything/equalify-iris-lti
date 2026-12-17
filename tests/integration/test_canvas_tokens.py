"""Which Canvas token work in a course uses.

Canvas Cloud's REST API takes only user tokens, so work in a course is done
with the acting instructor's token or the course owner's, and a course where
neither has one waits rather than trying something Canvas will refuse.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from connector.canvas import user_oauth
from connector.lti.platform import build_install_from_launch
from connector.lti.platform_store import claim_course_owner_if_unset, mark_course_seen, put_platform
from connector.workers.bridge_worker import NoCanvasTokenError, canvas_client_for
from connector.workers.canvas_watcher import _make_canvas_client

pytestmark = pytest.mark.integration

ISS = "https://canvas.instructure.com"


async def _course(redis, course_id: str = "40001"):
    install = build_install_from_launch(issuer=ISS, client_id="10000000000042", deployment_id="4321:abc")
    install.canvas_api_base = "https://school.instructure.com/api/v1"
    install = await put_platform(redis, install)
    await mark_course_seen(redis, install.platform_id, course_id)
    return install


def _tokens_for(monkeypatch, *users: str) -> None:
    async def stored(redis, platform_id, user_id):
        return SimpleNamespace(is_expired=lambda: False) if user_id in users else None

    monkeypatch.setattr(user_oauth, "get_user_token", stored)


@pytest.mark.asyncio
async def test_the_acting_instructor_or_the_owner_does_the_work(redis_client, monkeypatch):
    await _course(redis_client)
    await claim_course_owner_if_unset(redis_client, course_id="40001", user_id="owner")
    _tokens_for(monkeypatch, "pat", "owner")
    assert (await canvas_client_for(redis_client, course_id="40001", user_id="pat"))._user_id == "pat"
    assert (await canvas_client_for(redis_client, course_id="40001", user_id="sam"))._user_id == "owner"


@pytest.mark.asyncio
async def test_without_a_token_the_work_waits(redis_client, monkeypatch):
    install = await _course(redis_client)
    await claim_course_owner_if_unset(redis_client, course_id="40001", user_id="owner")
    _tokens_for(monkeypatch)
    with pytest.raises(NoCanvasTokenError) as refused:
        await canvas_client_for(redis_client, course_id="40001", user_id="sam")
    assert refused.value.status_code == 401 and "authorize Canvas" in str(refused.value)
    # The watcher skips the course until an instructor authorizes Canvas there.
    from connector.workers import canvas_watcher

    monkeypatch.setattr(canvas_watcher, "get_user_token", user_oauth.get_user_token)
    assert await _make_canvas_client(redis_client, install, "40001") is None
