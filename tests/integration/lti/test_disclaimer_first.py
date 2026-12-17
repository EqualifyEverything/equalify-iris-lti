"""The Iris disclaimer comes first in a course navigation launch, and the tool
is for course staff.

  * a student gets a short note: no Canvas authorization, no disclaimer, no
    session, nothing written;
  * staff read the disclaimer before anything else, the Canvas authorization
    included, and it continues to whatever was next;
  * the authorization itself sends anyone who has not accepted to the
    disclaimer and back, and refuses students.
"""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from connector.canvas import user_oauth
from connector.lti.platform_store import get_platform_for_course
from connector.lti.routes import SESSION_COOKIE
from connector.lti.session import SessionPayload, new_session_id, put_session

from tests.integration.disclaimer_helpers import accept_disclaimer
from tests.integration.iris_fakes import _run
from tests.integration.lti.fakes import INSTRUCTOR, LEARNER, TOOL, id_token, launch, login


def _launch(client, roles=None):
    _, state, nonce = login(client)
    return launch(client, state, id_token(nonce=nonce, roles=roles))


def _next_of(location: str) -> str:
    assert location.startswith("/canvas/consent?"), location
    return parse_qs(urlparse(location).query)["next"][0]


@pytest.fixture
def authorized(monkeypatch):
    """The launching user has connected the tool to Canvas before."""

    async def _token(redis, platform_id, user_id):
        return SimpleNamespace(is_expired=lambda: False, refresh_token="r")

    monkeypatch.setattr(user_oauth, "get_user_token", _token)


def test_a_student_gets_a_note_and_nothing_else(https_client, redis_client):
    resp = _launch(https_client, roles=LEARNER)
    assert resp.status_code == 200
    assert "for your instructors" in resp.text
    assert "disclaimer" not in resp.text.lower()
    assert "iris_lti_session=" not in " ".join(resp.headers.get_list("set-cookie"))
    assert _run(get_platform_for_course(redis_client, "c1")) is None


def test_an_administrator_enrolled_as_a_student_is_a_student_here(https_client):
    roles = [
        "http://purl.imsglobal.org/vocab/lis/v2/membership#Learner",
        "http://purl.imsglobal.org/vocab/lis/v2/institution/person#Administrator",
    ]
    resp = _launch(https_client, roles=roles)
    assert resp.status_code == 200 and "for your instructors" in resp.text


def test_a_verified_launch_must_come_from_the_tools_own_page(https_client):
    """Another site's form posting someone else's launch token would sign
    this browser in as them."""
    forged = https_client.post("/lti/launch/verified", data={"token": "t" * 43},
                               headers={"Origin": "https://evil.example"}, follow_redirects=False)
    assert forged.status_code == 403
    own = https_client.post("/lti/launch/verified", data={"token": "t" * 43},
                            headers={"Origin": TOOL}, follow_redirects=False)
    assert own.status_code == 400  # past the origin check; this token never existed


def test_the_authorization_returns_only_to_this_site_or_canvas(https_client):
    from connector.api.canvas_oauth import _safe_return_url

    canvas = SimpleNamespace(canvas_domain="school.instructure.com")
    course = "https://school.instructure.com/courses/c1"
    assert _safe_return_url(course, canvas) == course
    for bad in ("https://evil.example/x", "//evil.example", "https://school.instructure.com.evil.example/"):
        assert _safe_return_url(bad, canvas) == "https://school.instructure.com/"
    assert _safe_return_url(f"{TOOL}/canvas/oauth/authorized", canvas) == "/canvas/oauth/authorized"


def test_the_disclaimer_comes_before_the_canvas_authorization(https_client):
    resp = _launch(https_client)
    assert resp.status_code == 302
    nxt = _next_of(resp.headers["location"])
    assert nxt.startswith("/canvas/oauth/authorize?return_url=")
    assert unquote(parse_qs(urlparse(nxt).query)["return_url"][0]) == "https://school.instructure.com/courses/c1"


def test_after_the_disclaimer_the_launch_goes_to_the_canvas_authorization(https_client, redis_client):
    _run(accept_disclaimer(redis_client, "user-1"))
    resp = _launch(https_client)
    assert resp.status_code == 302
    assert resp.headers["location"].startswith("/canvas/oauth/authorize?return_url=")


def test_an_authorized_user_who_has_not_accepted_reads_the_disclaimer_first(https_client, authorized):
    resp = _launch(https_client)
    assert resp.status_code == 302
    # Canvas's target_link_uri is a full URL on the tool's own origin: it
    # continues there as a path.
    assert _next_of(resp.headers["location"]) == "/canvas/review"


def test_an_older_disclaimer_version_is_not_enough(https_client, redis_client, authorized):
    _run(accept_disclaimer(redis_client, "user-1", version="1.0"))
    resp = _launch(https_client)
    assert _next_of(resp.headers["location"]) == "/canvas/review"


def test_with_both_the_launch_opens_the_review_page(https_client, redis_client, authorized):
    _run(accept_disclaimer(redis_client, "user-1"))
    resp = _launch(https_client, roles=INSTRUCTOR)
    assert resp.status_code == 302
    assert resp.headers["location"] == f"{TOOL}/canvas/review"


def _session(redis, roles):
    sid = new_session_id()
    _run(put_session(redis, sid, SessionPayload(
        user_id="user-1", user_name="Pat", user_email=None, course_id="c1", roles=roles,
        canvas_user_id="77",
    )))
    return sid


def test_authorizing_before_the_disclaimer_reads_it_first_and_comes_back(https_client, redis_client):
    https_client.cookies.set(SESSION_COOKIE, _session(redis_client, INSTRUCTOR))
    resp = https_client.get("/canvas/oauth/authorize?popup=1&return_url=x", follow_redirects=False)
    assert resp.status_code == 302
    assert _next_of(resp.headers["location"]) == "/canvas/oauth/authorize?popup=1&return_url=x"


def test_students_cannot_authorize(https_client, redis_client):
    https_client.cookies.set(SESSION_COOKIE, _session(redis_client, LEARNER))
    _run(accept_disclaimer(redis_client, "user-1"))
    resp = https_client.get("/canvas/oauth/authorize", follow_redirects=False)
    assert resp.status_code == 403


def test_after_the_disclaimer_the_popup_continues_to_canvas_with_a_page_not_a_redirect(
    https_client, redis_client, monkeypatch,
):
    """The disclaimer's form post ends here, and its CSP (form-action 'self')
    would stop a redirect on to Canvas; the page's script starts a new
    navigation instead."""
    import connector.api.canvas_oauth as oauth

    async def _platform(redis, session):
        return SimpleNamespace(platform_id="p1")

    monkeypatch.setattr(oauth, "_platform_for_session", _platform)
    monkeypatch.setattr(oauth, "authorization_url",
                        lambda platform, **kw: "https://school.instructure.com/login/oauth2/auth?x=1")
    https_client.cookies.set(SESSION_COOKIE, _session(redis_client, INSTRUCTOR))
    _run(accept_disclaimer(redis_client, "user-1"))
    resp = https_client.get("/canvas/oauth/authorize?popup=1&return_url=x", follow_redirects=False)
    assert resp.status_code == 200
    assert "https://school.instructure.com/login/oauth2/auth?x=1" in resp.text


def test_an_authorized_instructor_takes_over_a_course_with_no_owner(https_client, redis_client, authorized):
    """An owner is otherwise set only when someone authorizes Canvas, so a
    course whose owner left would never get another one."""
    from connector.lti.platform_store import get_course_owner

    _run(accept_disclaimer(redis_client, "user-1"))
    _launch(https_client)
    assert _run(get_course_owner(redis_client, "c1")) is not None
