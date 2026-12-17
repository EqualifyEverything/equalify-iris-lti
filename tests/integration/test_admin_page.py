"""The admin page of the home campus: who may open it (root account
administrators in Canvas, and the people listed in TOOL_ADMINS or added on
the page), the usage it reports, and settings that change without a restart
and apply to that campus alone."""

from __future__ import annotations

import time

import pytest
from connector.api.canvas_panorama import _csrf_token_for
from connector.campus.model import home_campus
from connector.campus.scope import setting, using
from connector.canvas import admin
from connector.canvas.state import CanvasJob, append_approval_event, put_job
from connector.config import settings
from connector.lti.session import (
    ADMIN_SESSION_COOKIE,
    SESSION_COOKIE,
    SessionPayload,
    new_session_id,
    put_session,
)

pytestmark = pytest.mark.integration

ORIGIN = {"Origin": "https://canvas.instructure.com"}
INSTRUCTOR = "http://purl.imsglobal.org/vocab/lis/v2/membership#Instructor"
ADMIN = "http://purl.imsglobal.org/vocab/lis/v2/institution/person#Administrator"


@pytest.fixture(autouse=True)
def _tool_admins(monkeypatch):
    monkeypatch.setattr(settings, "tool_admins", "777")


async def _session(
    redis, canvas_user_id: str, roles: list[str] | None = None, course_id: str = "", *,
    root_admin: bool = True, login_id: str | None = None,
) -> str:
    """A session as Admin > Equalify Iris starts one for a root account
    administrator: no course."""
    sid = new_session_id()
    await put_session(redis, sid, SessionPayload(
        user_id=f"lti-{canvas_user_id}", user_name="Robin Admin", user_email=None,
        course_id=course_id, roles=[ADMIN] if roles is None else roles, canvas_user_id=canvas_user_id,
        root_admin=root_admin, login_id=login_id,
    ))
    return sid


def _shut_out(client) -> bool:
    return all(client.get(url).status_code == 403
               for url in ("/canvas/admin", "/canvas/admin/api/usage", "/canvas/admin/api/settings"))


def _change_headers(sid: str) -> dict[str, str]:
    return {"X-CSRF-Token": _csrf_token_for(sid), **ORIGIN}


@pytest.mark.asyncio
async def test_root_account_administrators_get_in(client, redis_client, monkeypatch):
    monkeypatch.setattr(settings, "tool_admins", "")
    client.cookies.set(SESSION_COOKIE, await _session(redis_client, "555"))
    page = client.get("/canvas/admin")
    assert page.status_code == 200 and "Iris administration" in page.text
    assert "frame-ancestors" in page.headers["content-security-policy"]
    # From a course, too.
    client.cookies.set(SESSION_COOKIE, await _session(redis_client, "556", [INSTRUCTOR, ADMIN], "c1"))
    assert client.get("/canvas/admin/api/usage").status_code == 200


@pytest.mark.asyncio
async def test_the_admin_launch_has_a_cookie_of_its_own(client, redis_client, monkeypatch):
    """Admin > Equalify Iris keeps its session in its own cookie. Next to a
    course session that may not open the page, that session is the one used,
    and a change needs its CSRF token."""
    monkeypatch.setattr(settings, "tool_admins", "")
    admin_sid = await _session(redis_client, "555")
    course_sid = await _session(redis_client, "556", [INSTRUCTOR], "c1", root_admin=False)
    client.cookies.set(ADMIN_SESSION_COOKIE, admin_sid)
    client.cookies.set(SESSION_COOKIE, course_sid)
    page = client.get("/canvas/admin")
    assert page.status_code == 200 and _csrf_token_for(admin_sid) in page.text
    body = {"kind": "login_id", "value": "pfac77", "name": "Pat Faculty"}
    assert client.post("/canvas/admin/api/people", json=body, headers=_change_headers(course_sid)).status_code == 403
    assert client.post("/canvas/admin/api/people", json=body, headers=_change_headers(admin_sid)).status_code == 200
    # The course session alone doesn't open it.
    client.cookies.delete(ADMIN_SESSION_COOKIE)
    assert _shut_out(client)


@pytest.mark.asyncio
async def test_nobody_else_does(client, redis_client, monkeypatch):
    monkeypatch.setattr(settings, "tool_admins", "")
    client.cookies.set(SESSION_COOKIE, await _session(redis_client, "555", [INSTRUCTOR], "c1", root_admin=False))
    assert _shut_out(client)
    assert "ask one of them to add you by your login ID" in client.get("/canvas/admin").text
    # An administrator of a sub-account only: not on its own.
    client.cookies.set(SESSION_COOKIE, await _session(redis_client, "557", [ADMIN], root_admin=False))
    assert _shut_out(client)
    client.cookies.delete(SESSION_COOKIE)
    assert client.get("/canvas/admin/api/usage").status_code == 401


@pytest.mark.asyncio
async def test_people_in_tool_admins_get_in_without_being_canvas_administrators(client, redis_client):
    client.cookies.set(SESSION_COOKIE, await _session(redis_client, "777", [INSTRUCTOR], "c1", root_admin=False))
    assert client.get("/canvas/admin").status_code == 200
    # The global form of the same Canvas id counts too.
    client.cookies.set(SESSION_COOKIE, await _session(redis_client, "123450000000000777", [INSTRUCTOR], "c1",
                                                      root_admin=False))
    assert client.get("/canvas/admin/api/usage").status_code == 200


@pytest.mark.asyncio
async def test_adding_and_removing_people(client, redis_client):
    root = await _session(redis_client, "555")
    client.cookies.set(SESSION_COOKIE, root)
    url = "/canvas/admin/api/people"
    by_id = {"kind": "canvas_user_id", "value": " 888 ", "name": "  Pat   Lee "}

    assert client.post(url, json=by_id, headers=ORIGIN).status_code == 403  # no CSRF token
    refused = client.post(url, json={**by_id, "value": "pat@example.edu"}, headers=_change_headers(root))
    assert refused.status_code == 422 and "/users/12345" in refused.json()["detail"]
    refused = client.post(url, json={"kind": "login_id", "value": "pat lee"}, headers=_change_headers(root))
    assert refused.status_code == 422 and "signs in to Canvas" in refused.json()["detail"]
    assert client.post(url, json={"kind": "email", "value": "x"}, headers=_change_headers(root)).status_code == 422

    added = client.post(url, json=by_id, headers=_change_headers(root))
    assert added.status_code == 200, added.text
    rows = {p["key"]: p for p in added.json()["people"]}
    assert rows["canvas_user_id:777"]["source"] == "environment"
    assert rows["canvas_user_id:888"]["name"] == "Pat Lee" and rows["canvas_user_id:888"]["added_by"] == "Robin Admin"
    assert added.json()["changes"][0]["text"] == (
        "added Pat Lee (Canvas user ID 888) to the people who can open this page"
    )

    # Pat is no Canvas administrator, and now gets in.
    pat = await _session(redis_client, "888", [INSTRUCTOR], "c1", root_admin=False)
    client.cookies.set(SESSION_COOKIE, pat)
    assert client.get("/canvas/admin").status_code == 200
    # ...and can manage the list too, but not take off someone set in the environment.
    assert client.delete(url, params={"key": "canvas_user_id:777"}, headers=_change_headers(pat)).status_code == 404

    client.cookies.set(SESSION_COOKIE, root)
    gone = client.delete(url, params={"key": "canvas_user_id:888"}, headers=_change_headers(root))
    assert gone.status_code == 200 and "canvas_user_id:888" not in {p["key"] for p in gone.json()["people"]}
    assert gone.json()["changes"][0]["text"].startswith("removed Pat Lee")
    client.cookies.set(SESSION_COOKIE, pat)
    assert _shut_out(client)


@pytest.mark.asyncio
async def test_people_added_by_login_id(client, redis_client):
    """A login ID is the username a person signs in to Canvas with: a NetID, say."""
    root = await _session(redis_client, "555")
    client.cookies.set(SESSION_COOKIE, root)
    added = client.post("/canvas/admin/api/people", json={"kind": "login_id", "value": " JDoe12 ", "name": "Jo Doe"},
                        headers=_change_headers(root))
    assert added.status_code == 200, added.text
    row = next(p for p in added.json()["people"] if p["kind"] == "login_id")
    assert row["value"] == "JDoe12" and row["key"] == "login_id:jdoe12"
    assert added.json()["changes"][0]["text"] == "added Jo Doe (login ID JDoe12) to the people who can open this page"

    jo = await _session(redis_client, "4321", [INSTRUCTOR], "c1", root_admin=False, login_id="jdoe12")
    client.cookies.set(SESSION_COOKIE, jo)
    assert client.get("/canvas/admin").status_code == 200
    someone = await _session(redis_client, "4322", [INSTRUCTOR], "c1", root_admin=False, login_id="jdoe1")
    client.cookies.set(SESSION_COOKIE, someone)
    assert _shut_out(client)


@pytest.mark.asyncio
async def test_an_admin_session_has_no_course_screens(client, redis_client):
    client.cookies.set(SESSION_COOKIE, await _session(redis_client, "777"))
    landing = client.get("/canvas/review", follow_redirects=False)
    assert landing.status_code == 303 and landing.headers["location"] == "/canvas/admin"
    assert client.get("/canvas/review/api/files").status_code == 403


@pytest.mark.asyncio
async def test_usage_counts_every_course(client, redis_client):
    now = time.time()
    for n, (course, status, pages) in enumerate([
        ("c1", "published", 10), ("c1", "awaiting_review", 4), ("c2", "published", 30), ("c2", "failed", 0),
    ]):
        await put_job(redis_client, CanvasJob(
            reflow_job_id=f"j{n}", canvas_file_id=f"f{n}", canvas_file_name=f"{n}.pdf", canvas_course_id=course,
            canvas_user_id="u", status=status, created_at=now, completed_at=now if pages else None,
            source_page_count=pages or 3,
        ))
    await redis_client.set(f"eq-pdf:canvas:spend:c2:{time.strftime('%Y-%m', time.gmtime())}", 330)
    await append_approval_event(redis_client, job_id="j0", action="approve", actor_user_id="u", actor_name=None)
    await append_approval_event(redis_client, job_id="j3", action="pii_deny", actor_user_id="u", actor_name=None)

    client.cookies.set(SESSION_COOKIE, await _session(redis_client, "777"))
    usage = client.get("/canvas/admin/api/usage").json()
    assert usage["documents"] == 4
    assert usage["by_status"] == {"published": 2, "awaiting_review": 1, "failed": 1}
    assert usage["pages_converted"] == 44 and usage["pages_converted_this_month"] == 44
    assert usage["spend_this_month_cents"] == 330
    assert usage["decisions_this_month"] == {"approve": 1, "pii_deny": 1}
    by_course = {c["course_id"]: c for c in usage["courses"]}
    assert by_course["c2"] == {"course_id": "c2", "documents": 2, "published": 1, "pages": 30,
                               "spend_month_cents": 330}


@pytest.mark.asyncio
async def test_saving_settings_takes_effect_at_once(client, redis_client):
    sid = await _session(redis_client, "777")
    client.cookies.set(SESSION_COOKIE, sid)
    headers = {"X-CSRF-Token": _csrf_token_for(sid), **ORIGIN}
    url = "/canvas/admin/api/settings"

    assert client.post(url, json={"settings": {"privacy_check_list_size": 40}}, headers=ORIGIN).status_code == 403
    refused = client.post(url, json={"settings": {"privacy_check_list_size": 1}}, headers=headers)
    assert refused.status_code == 422 and "contacts" not in refused.text
    assert "email addresses or phone numbers" in refused.json()["detail"]
    assert client.post(url, json={"settings": {"lti_issuer": "x"}}, headers=headers).status_code == 422

    saved = client.post(url, json={"settings": {
        "privacy_check_list_size": 40, "privacy_check": False,
        "canvas_monthly_spend_cap_overrides": ' {"12": 250} ',
    }}, headers=headers)
    assert saved.status_code == 200, saved.text
    stored = await admin.campus_overrides(redis_client, home_campus())
    assert stored["privacy_check_list_size"] == 40 and stored["privacy_check"] is False
    assert stored["canvas_monthly_spend_cap_overrides"] == '{"12":250}'
    # The campus's own: the deployment's values, which other campuses get, stay.
    assert settings.privacy_check_list_size == 15 and settings.privacy_check is True
    rows = {r["name"]: r for r in saved.json()["settings"]}
    assert rows["privacy_check_list_size"]["changed"] is True
    assert rows["privacy_check_list_size"]["environment"] == 15
    log = saved.json()["changes"]
    assert {c["name"] for c in log} == {
        "privacy_check_list_size", "privacy_check", "canvas_monthly_spend_cap_overrides",
    }
    assert all(c["by"] == "Robin Admin" for c in log)

    # Saving the environment's value resets the setting.
    back = client.post(url, json={"settings": {"privacy_check_list_size": 15}}, headers=headers)
    assert {r["name"]: r for r in back.json()["settings"]}["privacy_check_list_size"]["changed"] is False
    assert "privacy_check_list_size" not in await admin.campus_overrides(redis_client, home_campus())


@pytest.mark.asyncio
async def test_the_next_pass_over_the_campus_follows_what_was_saved(redis_client):
    await admin.save(redis_client, {"canvas_monthly_spend_cap_usd_default": 75}, by="test")
    assert setting("canvas_monthly_spend_cap_usd_default") == 75
    async with using(redis_client, home_campus()):
        assert setting("canvas_monthly_spend_cap_usd_default") == 75

    await redis_client.delete("eq-pdf:admin:settings")  # reset elsewhere
    async with using(redis_client, home_campus()):
        assert setting("canvas_monthly_spend_cap_usd_default") == admin.environment_value(
            "canvas_monthly_spend_cap_usd_default")


@pytest.mark.asyncio
async def test_a_saved_setting_that_is_gone_is_left_alone(redis_client, caplog):
    await redis_client.hset("eq-pdf:admin:settings", "retired_setting", '"12"')
    assert "retired_setting" not in await admin.campus_overrides(redis_client, home_campus())
    assert "ignoring" not in caplog.text
    assert "retired_setting" not in {r["name"] for r in (await admin.describe(redis_client))["settings"]}


@pytest.mark.asyncio
async def test_the_instructor_page_links_the_tools_administrators_to_the_admin_page(client, redis_client):
    """For people added on the admin page, who have no Admin menu in Canvas."""
    from tests.integration.disclaimer_helpers import accept_disclaimer

    sid = await _session(redis_client, "777", [INSTRUCTOR], "c1", root_admin=False)
    await accept_disclaimer(redis_client, "lti-777", course_id="c1")
    client.cookies.set(SESSION_COOKIE, sid)
    assert '"1" !== "1"' in client.get("/canvas/review?course_id=c1").text
    other = await _session(redis_client, "555", [INSTRUCTOR], "c1", root_admin=False)
    await accept_disclaimer(redis_client, "lti-555", course_id="c1")
    client.cookies.set(SESSION_COOKIE, other)
    assert '"" !== "1"' in client.get("/canvas/review?course_id=c1").text
