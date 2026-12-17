"""The Canvas authorization belongs to the person who started it.

The launch keeps the launching user's Canvas id (the ``user_id:
$Canvas.user.id`` custom field). The authorization's callback compares it
with the account Canvas says approved it (``user.id`` in the token
response, per Instructure's OAuth2 endpoints) and refuses anyone else:
nothing is stored, nobody becomes the course's owner, and the token Canvas
issued is revoked. The check needs no cookie, so it holds in browsers that
keep a cookie set in Canvas's iframe away from this tool's own pages.
"""

from __future__ import annotations

import time

import httpx
import pytest
import respx
from connector.api import canvas_oauth
from connector.canvas.identity import same_canvas_user
from connector.canvas.user_oauth import OAuthState, UserToken, get_user_token, put_oauth_state
from connector.config import settings
from connector.lti.platform import build_install_from_launch
from connector.lti.platform_store import get_course_owner, put_platform
from connector.lti.routes import SESSION_COOKIE
from connector.lti.session import SessionPayload, get_session, new_session_id, put_session
from pydantic import SecretStr

from tests.integration.disclaimer_helpers import accept_disclaimer
from tests.integration.iris_fakes import _run
from tests.integration.lti.fakes import CLIENT_ID, DEPLOYMENT_ID, INSTRUCTOR, PROD_ISS, id_token, launch, login

COURSE_HOME = "https://school.instructure.com/courses/c1"


def test_the_same_canvas_user_in_either_id_form():
    same = same_canvas_user
    assert same("56789", "56789")
    assert same("123450000000056789", "56789") and same("56789", "123450000000056789")
    assert not same("56789", "56790")
    assert not same("123450000000056789", "123460000000056789")  # another shard
    assert not same(None, "56789") and not same("56789", "") and not same("", "")


def test_the_launch_keeps_the_launching_users_canvas_id(https_client, redis_client):
    _, state, nonce = login(https_client)
    resp = launch(https_client, state, id_token(nonce=nonce))
    sid = resp.cookies.get(SESSION_COOKIE)
    assert sid
    assert _run(get_session(redis_client, sid)).canvas_user_id == "77"


@pytest.fixture
def started(https_client, redis_client, monkeypatch):
    """An authorization started by Canvas user 77 (LTI user ``user-1``), who
    has accepted the disclaimer, waiting for Canvas's answer."""
    monkeypatch.setattr(settings, "canvas_oauth_client_secret", SecretStr("secret"))
    install = build_install_from_launch(
        issuer=PROD_ISS, client_id=CLIENT_ID, deployment_id=DEPLOYMENT_ID, label=None,
    )
    install.canvas_api_base = "https://school.instructure.com/api/v1"
    install.canvas_domain = "school.instructure.com"
    install = _run(put_platform(redis_client, install))
    sid = new_session_id()
    _run(put_session(redis_client, sid, SessionPayload(
        user_id="user-1", user_name="Pat", user_email=None, course_id="c1", roles=INSTRUCTOR,
        canvas_user_id="77",
    )))
    _run(accept_disclaimer(redis_client, "user-1"))
    _run(put_oauth_state(redis_client, "state-1", OAuthState(
        platform_id=install.platform_id, session_id=sid, return_url=COURSE_HOME, popup=False,
    )))
    return install


def _canvas_answers(monkeypatch, approved_by: str) -> None:
    async def exchange(platform, **kwargs):
        return UserToken(access_token="at", refresh_token="rt", expires_at=time.time() + 3600,
                         canvas_user_id=approved_by, canvas_user_name="Someone")

    monkeypatch.setattr(canvas_oauth, "exchange_code", exchange)


def test_the_person_who_started_it_connects(https_client, redis_client, started, monkeypatch):
    _canvas_answers(monkeypatch, "77")
    resp = https_client.get("/canvas/oauth/callback?code=c&state=state-1", follow_redirects=False)
    assert resp.status_code == 302 and resp.headers["location"] == COURSE_HOME
    assert _run(get_user_token(redis_client, started.platform_id, "user-1")) is not None
    assert _run(get_course_owner(redis_client, "c1")) == "user-1"


def test_canvas_may_name_the_same_person_by_global_id(https_client, redis_client, started, monkeypatch):
    _canvas_answers(monkeypatch, "123450000000000077")
    resp = https_client.get("/canvas/oauth/callback?code=c&state=state-1", follow_redirects=False)
    assert resp.status_code == 302


def test_an_approval_by_someone_else_is_refused_and_revoked(https_client, redis_client, started, monkeypatch):
    _canvas_answers(monkeypatch, "4242")
    with respx.mock(assert_all_called=True) as router:
        revoked = router.delete("https://school.instructure.com/login/oauth2/token").mock(
            return_value=httpx.Response(200, json={}))
        resp = https_client.get("/canvas/oauth/callback?code=c&state=state-1", follow_redirects=False)
    assert resp.status_code == 403 and "was not connected" in resp.text
    assert revoked.calls[0].request.headers["Authorization"] == "Bearer at"
    assert _run(get_user_token(redis_client, started.platform_id, "user-1")) is None
    assert _run(get_course_owner(redis_client, "c1")) is None
    # The state was used up: the same answer can't be replayed.
    again = https_client.get("/canvas/oauth/callback?code=c&state=state-1", follow_redirects=False)
    assert again.status_code == 400


def test_an_answer_that_names_nobody_is_refused(https_client, redis_client, started, monkeypatch):
    _canvas_answers(monkeypatch, "")
    with respx.mock(assert_all_called=False) as router:
        router.delete("https://school.instructure.com/login/oauth2/token").mock(
            return_value=httpx.Response(200, json={}))
        resp = https_client.get("/canvas/oauth/callback?code=c&state=state-1", follow_redirects=False)
    assert resp.status_code == 403
    assert _run(get_user_token(redis_client, started.platform_id, "user-1")) is None


def test_a_session_without_a_canvas_id_starts_again_from_canvas(https_client, redis_client):
    sid = new_session_id()
    _run(put_session(redis_client, sid, SessionPayload(
        user_id="user-1", user_name="Pat", user_email=None, course_id="c1", roles=INSTRUCTOR,
    )))
    _run(accept_disclaimer(redis_client, "user-1"))
    https_client.cookies.set(SESSION_COOKIE, sid)
    resp = https_client.get("/canvas/oauth/authorize?return_url=x", follow_redirects=False)
    assert resp.status_code == 409 and "Open Equalify Iris from your course" in resp.text
