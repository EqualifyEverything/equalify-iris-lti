"""The admin page's launch: Equalify Iris in the root account's Admin menu.

The link belongs to a key of its own, the admin key (``/lti/admin-config.json``),
because Canvas shows a key's account navigation link only where its app is
available, and the course key is often available in a few courses only. The
launch carries no course. A root account administrator, or someone listed in
TOOL_ADMINS or added on the admin page, gets a session with no course and
lands on the admin page, without the disclaimer, the Canvas authorization or
any course record. That session has a cookie of its own, sent only to the
admin page, so the course session (in the course pages and the Files overlay)
stays as it was. Anyone else gets a short note and no session.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from connector.config import settings
from connector.lti.session import ADMIN_SESSION_COOKIE, SESSION_COOKIE

from tests.integration.iris_fakes import _run
from tests.integration.lti.fakes import id_token, launch, login

ADMIN = "http://purl.imsglobal.org/vocab/lis/v2/institution/person#Administrator"
USER = "http://purl.imsglobal.org/vocab/lis/v2/system/person#User"
TEACHES_SOMEWHERE = "http://purl.imsglobal.org/vocab/lis/v2/institution/person#Instructor"
ADMIN_KEY = "10000000000099"
ADMIN_DEPLOYMENT = "4243:fedcba9876543210"


@pytest.fixture(autouse=True)
def admin_key(monkeypatch):
    monkeypatch.setattr(settings, "lti_admin_client_id", ADMIN_KEY)
    monkeypatch.setattr(settings, "lti_admin_deployment_id", ADMIN_DEPLOYMENT)
    monkeypatch.setattr(settings, "tool_admins", "")


def _admin_launch(client, roles, *, root_admin=True, deployment_id=ADMIN_DEPLOYMENT, iss=None):
    extra = {"iss": iss} if iss else {}
    _, state, nonce = login(client, *([iss] if iss else []), client_id=ADMIN_KEY)
    return launch(client, state, id_token(
        nonce=nonce, roles=roles, target="/canvas/admin", in_course=False, root_admin=root_admin,
        client_id=ADMIN_KEY, deployment_id=deployment_id, **extra,
    ))


def _session_set(resp) -> bool:
    cookies = resp.headers.get_list("set-cookie")
    assert not [c for c in cookies if c.startswith(f"{SESSION_COOKIE}=")], "the course session was replaced"
    admin = [c for c in cookies if c.startswith(f"{ADMIN_SESSION_COOKIE}=")]
    assert all("path=/canvas/admin;" in c.lower() for c in admin), admin
    return bool(admin)


def test_login_sends_canvas_the_admin_keys_client_id(https_client):
    resp, state, _ = login(https_client, client_id=ADMIN_KEY)
    assert state
    url = resp.headers.get("location") or ""
    if url:
        assert parse_qs(urlparse(url).query)["client_id"] == [ADMIN_KEY]
    assert login(https_client, client_id="10000000000777")[0].status_code == 400


def test_an_administrator_lands_on_the_admin_page(https_client):
    resp = _admin_launch(https_client, [USER, ADMIN])
    assert resp.status_code == 302 and resp.headers["location"] == "/canvas/admin"
    assert _session_set(resp)
    page = https_client.get("/canvas/admin")
    assert page.status_code == 200 and "Iris administration" in page.text


def test_the_course_session_stays_as_it_was(https_client):
    """Admin > Equalify Iris after the tool in a course: the Files overlay and
    the course pages still have the course session."""
    _, state, nonce = login(https_client)
    assert launch(https_client, state, id_token(nonce=nonce)).status_code == 302
    course_session = https_client.cookies.get(SESSION_COOKIE)
    assert course_session
    assert https_client.get("/canvas/panorama/oauth_status").json()["has_session"] is True

    assert _session_set(_admin_launch(https_client, [ADMIN]))
    assert https_client.cookies.get(SESSION_COOKIE) == course_session
    assert https_client.get("/canvas/panorama/oauth_status").json()["has_session"] is True
    assert https_client.get("/canvas/admin").status_code == 200


def test_a_session_with_no_course_is_no_course_session(https_client, redis_client):
    """A session with no course in the course cookie (an admin session from
    before it had a cookie of its own): the overlay says to open the tool from
    the course, and connecting says the same instead of failing."""
    from connector.lti.session import SessionPayload, new_session_id, put_session

    sid = new_session_id()
    _run(put_session(redis_client, sid, SessionPayload(
        user_id="user-1", user_name="Pat", user_email=None, course_id="", roles=[ADMIN],
        canvas_user_id="77", root_admin=True,
    )))
    https_client.cookies.set(SESSION_COOKIE, sid)
    assert https_client.get("/canvas/panorama/oauth_status").json() == {
        "has_session": False, "is_instructor": False, "authorized": False,
    }
    resp = https_client.get("/canvas/oauth/authorize?popup=1&return_url=x", follow_redirects=False)
    assert resp.status_code == 409 and "Open Equalify Iris from your course" in resp.text
    assert https_client.get("/canvas/admin").status_code == 200  # still opens the admin page


def test_nothing_course_related_happens(https_client, redis_client):
    before = set(_run(redis_client.keys("*")))
    resp = _admin_launch(https_client, [ADMIN])
    # Straight to the admin page: no disclaimer, no Canvas authorization.
    assert resp.headers["location"] == "/canvas/admin"
    written = {k.decode() for k in set(_run(redis_client.keys("*"))) - before}
    assert not [k for k in written if "course" in k or "platform" in k], written


def test_the_admin_key_has_its_own_deployment(https_client):
    from tests.integration.lti.fakes import DEPLOYMENT_ID

    resp = _admin_launch(https_client, [ADMIN], deployment_id=DEPLOYMENT_ID)
    assert resp.status_code == 401 and not _session_set(resp)


def test_a_sub_account_administrator_needs_adding(https_client, redis_client, monkeypatch):
    from connector.canvas import admin

    turned_away = _admin_launch(https_client, [ADMIN], root_admin=False)
    assert turned_away.status_code == 403 and "ask one of them to add you" in turned_away.text
    assert not _session_set(turned_away)
    _run(admin.add_person(redis_client, "canvas_user_id", "77", "Pat Faculty", by="test"))  # the fake's Canvas user
    assert _admin_launch(https_client, [ADMIN], root_admin=False).status_code == 302


def test_people_added_by_login_id_get_in(https_client, redis_client):
    from connector.canvas import admin

    assert _admin_launch(https_client, [USER], root_admin=False).status_code == 403
    _run(admin.add_person(redis_client, "login_id", "PFAC77", "", by="test"))  # matched without regard to case
    resp = _admin_launch(https_client, [USER], root_admin=False)
    assert resp.status_code == 302 and _session_set(resp)
    assert https_client.get("/canvas/admin").status_code == 200


def test_tool_admins_lets_people_in(https_client, monkeypatch):
    monkeypatch.setattr(settings, "tool_admins", "12345, 77")
    assert _admin_launch(https_client, [USER], root_admin=False).status_code == 302


def test_anyone_else_gets_a_note_and_no_session(https_client):
    resp = _admin_launch(https_client, [USER, TEACHES_SOMEWHERE], root_admin=False)
    assert resp.status_code == 403 and "administrators of Equalify Iris" in resp.text
    assert not _session_set(resp)


def test_a_sandbox_launch_points_to_production(https_client):
    from tests.integration.lti.fakes import BETA_ISS

    resp = _admin_launch(https_client, [ADMIN], iss=BETA_ISS)
    assert resp.status_code == 200 and "Open the admin page from Admin in production Canvas" in resp.text
    assert not _session_set(resp)


def test_a_course_key_launch_aimed_at_the_admin_page_is_treated_the_same(https_client):
    """A course key configured with an Admin menu link of its own."""
    _, state, nonce = login(https_client)
    resp = launch(https_client, state, id_token(
        nonce=nonce, roles=[ADMIN], target="/canvas/admin", in_course=False, root_admin=True,
    ))
    assert resp.status_code == 302 and resp.headers["location"] == "/canvas/admin"


def test_without_an_admin_key_its_launches_are_refused(https_client, monkeypatch):
    monkeypatch.setattr(settings, "lti_admin_client_id", "")
    assert login(https_client, client_id=ADMIN_KEY)[0].status_code == 400


def test_the_admin_key_configuration(https_client):
    config = https_client.get("/lti/admin-config.json").json()
    (menu,) = config["extensions"][0]["settings"]["placements"]
    assert menu["placement"] == "account_navigation"
    assert menu["message_type"] == "LtiResourceLinkRequest"
    assert menu["target_link_uri"].endswith("/canvas/admin")
    assert menu["root_account_only"] is True and menu["windowTarget"] == "_blank"
    assert config["scopes"] == [] and config["redirect_uris"][0].endswith("/lti/launch")
    assert config["extensions"][0]["privacy_level"] == "public"
    assert config["custom_fields"] == {
        "user_id": "$Canvas.user.id",
        "root_admin": "$Canvas.user.isRootAccountAdmin",
        "login_id": "$Canvas.user.loginId",
    }
    # The course key has no Admin menu link, and sends the same two fields.
    course = https_client.get("/lti/config.json").json()
    assert course["custom_fields"]["root_admin"] == "$Canvas.user.isRootAccountAdmin"
    assert course["custom_fields"]["login_id"] == "$Canvas.user.loginId"
    assert "account_navigation" not in {
        p["placement"] for p in course["extensions"][0]["settings"]["placements"]
    }
