"""Shared integration-test fixtures.

* ``redis_client``: a fresh ``fakeredis.asyncio.FakeRedis`` per test.
* ``app``: the real FastAPI app with the redis dependency overridden
  to use the in-memory fake.
* ``client``: a ``starlette.testclient.TestClient`` bound to the app.
* ``instructor_session``: writes a real ``SessionPayload`` into Redis
  and returns the cookie value + user id so tests can drive
  authenticated requests without touching the LTI flow.
* ``csrf_header``: produces the X-CSRF-Token header value bound to
  the session id.
* ``iris_settings``, ``redis``, ``canvas``: the Iris tests' mocked Iris
  settings, a Redis for driving the workers directly, and the in-memory
  Canvas (see ``iris_fakes.py``).

Outbound HTTP is mocked per test with respx.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import fakeredis.aioredis
import pytest
import pytest_asyncio
from connector.conversion.iris import client as iris_client
from connector.dependencies import get_redis_client
from connector.lti.session import SessionPayload, new_session_id, put_session
from starlette.testclient import TestClient

from tests.integration import iris_fakes


@pytest_asyncio.fixture
async def redis_client() -> AsyncIterator[fakeredis.aioredis.FakeRedis]:
    """A fresh in-memory Redis for each test."""
    client = fakeredis.aioredis.FakeRedis(decode_responses=False)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
def app(redis_client):
    """Real FastAPI app with the redis dependency overridden.

    Imported here rather than at the top, so an import error fails the
    tests that use the app instead of the whole collection.
    """
    from connector.main import app as real_app

    async def _override_redis():
        yield redis_client

    real_app.dependency_overrides[get_redis_client] = _override_redis
    yield real_app
    real_app.dependency_overrides.pop(get_redis_client, None)


@pytest.fixture
def client(app) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


@pytest_asyncio.fixture
async def instructor_session(redis_client) -> dict[str, str]:
    """Plant an instructor LTI session in Redis and hand back the
    cookie + user id. Course id is fixed to ``"c1"`` unless callers
    need otherwise (rare). The instructor has accepted the current Iris
    disclaimer, as everyone who uses the tool has; a test of what happens
    before that removes it first.

    Returns a dict with ``session_id``, ``user_id``, ``course_id``,
    ``user_name`` and ``user_email``.
    """
    sid = new_session_id()
    sess = SessionPayload(
        user_id="instructor-1",
        user_name="Pat Faculty",
        user_email="pat@example.edu",
        course_id="c1",
        roles=[
            "http://purl.imsglobal.org/vocab/lis/v2/membership#Instructor",
        ],
    )
    await put_session(redis_client, sid, sess)
    from tests.integration.disclaimer_helpers import accept_disclaimer

    await accept_disclaimer(redis_client, sess.user_id, course_id=sess.course_id)
    return {
        "session_id": sid,
        "user_id": sess.user_id,
        "course_id": sess.course_id,
        "user_name": sess.user_name or "",
        "user_email": sess.user_email or "",
    }


@pytest.fixture
def csrf_header(instructor_session) -> dict[str, str]:
    """``X-CSRF-Token`` value bound to the planted instructor session."""
    from connector.api.canvas_panorama import _csrf_token_for

    return {"X-CSRF-Token": _csrf_token_for(instructor_session["session_id"])}


@pytest.fixture
def trusted_origin_headers() -> dict[str, str]:
    """An Origin (and Referer) the connector trusts. Every state-changing
    request needs one, or it is refused before anything else happens."""
    from connector.origins import trusted_origins

    origin = trusted_origins()[0]
    return {"Origin": origin, "Referer": origin + "/"}


@pytest.fixture
def iris_settings(monkeypatch):
    """Point the connector at the mocked Iris.

    Not autouse: the Iris test modules opt in with
    ``pytestmark = pytest.mark.usefixtures("iris_settings")``.
    """
    from connector.config import settings

    monkeypatch.setattr(settings, "iris_api_base_url", iris_fakes.IRIS)
    monkeypatch.setattr(settings, "iris_api_token", None)
    monkeypatch.setattr(iris_client, "_RETRY_BASE_DELAY", 0.0)
    monkeypatch.setattr(iris_client, "_limits_cache", {})


@pytest_asyncio.fixture
async def redis():
    """A fresh in-memory Redis for the worker-level Iris tests."""
    client = fakeredis.aioredis.FakeRedis(decode_responses=False)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
def canvas(monkeypatch):
    """The in-memory Canvas, also handed to the bridge for every job."""
    fake = iris_fakes.FakeCanvas()

    async def _client_for_job(redis, job):
        return fake

    import connector.workers.bridge_worker as bridge

    monkeypatch.setattr(bridge, "_canvas_client_for_job", _client_for_job)
    return fake
