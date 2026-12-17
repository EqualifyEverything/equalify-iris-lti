"""A campus joins: the operator's invite, Canvas's Dynamic Registration, and
the operator's view of every campus. Canvas is mocked with respx; every
address the tool reaches must be one it was told to expect."""

from __future__ import annotations

import base64
import json
import re

import pytest
import respx
from connector.api.canvas_panorama import _csrf_token_for
from connector.campus.model import Campus
from connector.campus.store import get_campus, put_campus
from connector.config import settings
from connector.lti.session import SESSION_COOKIE, SessionPayload, new_session_id, put_session
from httpx import Response

from tests.integration.iris_fakes import _run
from tests.integration.lti.fakes import PROD_ISS, TOOL, hidden_value, login

NEW_CANVAS = "https://newschool.instructure.com"
CONFIG_URL = "https://canvas.instructure.com/api/lti/security/openid-configuration"
REGISTER_URL = "https://newschool.instructure.com/api/lti/registrations"
NEW_KEY = "30000000000001"
ADMIN = "http://purl.imsglobal.org/vocab/lis/v2/institution/person#Administrator"
CONFIG = {
    "issuer": PROD_ISS,
    "authorization_endpoint": "https://sso.canvaslms.com/api/lti/authorize_redirect",
    "registration_endpoint": REGISTER_URL,
    "jwks_uri": "https://sso.canvaslms.com/api/lti/security/jwks",
    "token_endpoint": "https://sso.canvaslms.com/login/oauth2/token",
    "https://purl.imsglobal.org/spec/lti-platform-configuration": {
        "product_family_code": "canvas",
        "https://canvas.instructure.com/lti/account_name": "New School",
    },
}


def _registration_token(domain: str = "newschool.instructure.com") -> str:
    """Shaped like Canvas's: a JWT whose claims name the root account's domain."""
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    return f"{part({'alg': 'HS512'})}.{part({'root_account_domain': domain, 'uuid': 'u-1'})}.c2ln"


@pytest.fixture(autouse=True)
def multi_campus(monkeypatch):
    monkeypatch.setattr(settings, "multi_campus", True)
    monkeypatch.setattr(settings, "tool_admins", "777")
    monkeypatch.setattr(settings, "campus_name", "Home State")


def _operator(client, redis, *, canvas_user_id: str = "777", campus: str = "home") -> dict[str, str]:
    sid = new_session_id()
    _run(put_session(redis, sid, SessionPayload(
        user_id=f"lti-{canvas_user_id}", user_name="Olive Operator", user_email=None, course_id="",
        roles=[ADMIN], canvas_user_id=canvas_user_id, root_admin=True, campus=campus,
    )))
    client.cookies.set(SESSION_COOKIE, sid)
    return {"X-CSRF-Token": _csrf_token_for(sid), "Origin": TOOL}


def _invite(client, redis, **overrides) -> dict:
    headers = _operator(client, redis)
    body = {"name": "New School", "canvas_url": NEW_CANVAS, **overrides}
    resp = client.post("/canvas/admin/api/campuses/invites", json=body, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["invites"][0]


def _submit(client, token: str, page, **fields):
    return client.post(f"/lti/register/{token}", data={"attempt": hidden_value(page.text, "attempt"), **fields})


def _registration_page(client, token: str, *, config_url: str = CONFIG_URL, registration_token: str | None = None,
                       suffix: str = ""):
    return client.get(f"/lti/register/{token}{suffix}", params={
        "openid_configuration": config_url, "registration_token": registration_token or _registration_token(),
    })


def test_the_invite_link_shows_the_steps(https_client, redis_client):
    invite = _invite(https_client, redis_client)
    assert invite["slug"] == "new-school" and invite["url"] == f"{TOOL}/lti/register/{invite['token']}"
    page = https_client.get(f"/lti/register/{invite['token']}")
    assert page.status_code == 200
    assert f"{TOOL}/lti/register/{invite['token']}" in page.text
    assert f"{TOOL}/canvas/oauth/callback" in page.text
    assert "Home State invites New School" in page.text
    assert "url:GET|/api/v1/courses/:course_id/files" in page.text


def test_a_campus_registers_from_its_own_canvas(https_client, redis_client):
    invite = _invite(https_client, redis_client)
    with respx.mock(assert_all_called=False) as canvas:
        config = canvas.get(CONFIG_URL).mock(return_value=Response(200, json=CONFIG))
        form = _registration_page(https_client, invite["token"])
        assert form.status_code == 200, form.text
        assert config.calls.last.request.headers["authorization"] == f"Bearer {_registration_token()}"
        assert "Add Equalify Iris to New School" in form.text
        ancestors = form.headers["content-security-policy"]
        assert f"frame-ancestors {NEW_CANVAS}" in ancestors and "school.instructure.com" not in ancestors.replace(
            "newschool.instructure.com", "")

        registered = canvas.post(REGISTER_URL).mock(return_value=Response(200, json={
            "client_id": NEW_KEY, "deployment_id": "71:aabbcc",
        }))
        done = https_client.post(f"/lti/register/{invite['token']}", data={
            "attempt": hidden_value(form.text, "attempt"),
            "api_client_id": "30000000000077", "api_client_secret": "api-key-s3cret",
        })
    assert done.status_code == 200, done.text
    assert "org.imsglobal.lti.close" in done.text

    sent = json.loads(registered.calls.last.request.content)
    assert registered.calls.last.request.headers["authorization"] == f"Bearer {_registration_token()}"
    assert sent["initiate_login_uri"] == f"{TOOL}/lti/login"
    assert sent["redirect_uris"] == [f"{TOOL}/lti/launch"]
    assert sent["jwks_uri"] == f"{TOOL}/lti/jwks"
    assert sent["scope"] == ""
    tool = sent["https://purl.imsglobal.org/spec/lti-tool-configuration"]
    assert tool["https://canvas.instructure.com/lti/privacy_level"] == "public"
    assert tool["custom_parameters"]["course_id"] == "$Canvas.course.id"
    assert [m["placements"] for m in tool["messages"]] == [["course_navigation"], ["editor_button"]]

    campus = _run(get_campus(redis_client, "new-school", fresh=True))
    assert campus.lti_keys == {NEW_KEY: "course"}
    assert campus.deployments == {NEW_KEY: ["71:aabbcc"]}
    assert campus.canvas_url == NEW_CANVAS and campus.issuer == PROD_ISS
    assert campus.api_client_id == "30000000000077" and campus.api_secret() == "api-key-s3cret"
    stored = _run(redis_client.get("eq-pdf:svc:campus:new-school")).decode()
    assert "api-key-s3cret" not in stored
    # Its key launches now.
    https_client.cookies.clear()
    assert login(https_client, client_id=NEW_KEY)[1]


def test_the_admin_tool_registers_into_the_same_campus(https_client, redis_client):
    invite = _invite(https_client, redis_client)
    _run(put_campus(redis_client, Campus(slug="new-school", name="New School", canvas_url=NEW_CANVAS,
                                         lti_keys={NEW_KEY: "course"})))
    with respx.mock(assert_all_called=False) as canvas:
        canvas.get(CONFIG_URL).mock(return_value=Response(200, json=CONFIG))
        form = _registration_page(https_client, invite["token"], suffix="/admin")
        assert "Add Iris administration" in form.text and "api_client_id" not in form.text
        registered = canvas.post(REGISTER_URL).mock(return_value=Response(201, json={"client_id": "30000000000002"}))
        done = _submit(https_client, invite["token"], form)
    assert done.status_code == 200
    tool = json.loads(registered.calls.last.request.content)["https://purl.imsglobal.org/spec/lti-tool-configuration"]
    assert [m["placements"] for m in tool["messages"]] == [["account_navigation"]]
    assert _run(get_campus(redis_client, "new-school", fresh=True)).lti_keys == {
        NEW_KEY: "course", "30000000000002": "admin",
    }


def test_an_invite_works_only_from_the_canvas_it_names(https_client, redis_client):
    invite = _invite(https_client, redis_client)
    with respx.mock(assert_all_called=False):
        elsewhere = _registration_page(https_client, invite["token"],
                                       registration_token=_registration_token("elsewhere.instructure.com"))
    assert elsewhere.status_code == 400
    assert "This invite is for newschool.instructure.com" in elsewhere.text
    with respx.mock(assert_all_called=False):
        unnamed = _registration_page(https_client, invite["token"], registration_token=_registration_token(""))
    assert unnamed.status_code == 400
    assert "does not say which Canvas" in unnamed.text
    assert not _run(redis_client.keys("eq-pdf:svc:campus:new-school"))


def test_configuration_from_anywhere_else_is_never_fetched(https_client, redis_client):
    """No mock answers these: a request would fail the test."""
    invite = _invite(https_client, redis_client)
    with respx.mock(assert_all_called=False):
        for url in ("https://evil.example/openid", "http://canvas.instructure.com/openid",
                    "https://169.254.169.254/latest", "https://canvas.instructure.com:8443/x"):
            assert _registration_page(https_client, invite["token"], config_url=url).status_code == 400


def test_endpoints_elsewhere_in_the_configuration_are_refused(https_client, redis_client):
    invite = _invite(https_client, redis_client)
    with respx.mock(assert_all_called=False) as canvas:
        canvas.get(CONFIG_URL).mock(return_value=Response(200, json={
            **CONFIG, "registration_endpoint": "https://evil.example/register",
        }))
        page = _registration_page(https_client, invite["token"])
    assert page.status_code == 400 and "registration_endpoint" in page.text


def test_a_mistyped_api_key_asks_again_before_anything_is_registered(https_client, redis_client):
    invite = _invite(https_client, redis_client)
    with respx.mock(assert_all_called=False) as canvas:
        canvas.get(CONFIG_URL).mock(return_value=Response(200, json=CONFIG))
        form = _registration_page(https_client, invite["token"])
        registered = canvas.post(REGISTER_URL).mock(return_value=Response(200, json={"client_id": NEW_KEY}))
        again = https_client.post(f"/lti/register/{invite['token']}", data={
            "attempt": hidden_value(form.text, "attempt"), "api_client_id": "not a number",
            "api_client_secret": "x",
        })
        assert again.status_code == 200 and "client ID is the number" in again.text
        assert not registered.called
        # The new form works.
        done = _submit(https_client, invite["token"], again)
    assert done.status_code == 200 and registered.called


def test_canvas_refusing_the_registration_says_why(https_client, redis_client):
    invite = _invite(https_client, redis_client)
    with respx.mock(assert_all_called=False) as canvas:
        canvas.get(CONFIG_URL).mock(return_value=Response(200, json=CONFIG))
        form = _registration_page(https_client, invite["token"])
        canvas.post(REGISTER_URL).mock(return_value=Response(422, json={"errors": "bad"}))
        done = _submit(https_client, invite["token"], form)
    assert done.status_code == 502 and "did not accept" in done.text
    assert _run(get_campus(redis_client, "new-school", fresh=True)) is None


def test_expired_and_revoked_invites_go_nowhere(https_client, redis_client):
    invite = _invite(https_client, redis_client)
    headers = _operator(https_client, redis_client)
    assert https_client.delete(f"/canvas/admin/api/campuses/invites?token={invite['token']}",
                               headers=headers).status_code == 200
    assert https_client.get(f"/lti/register/{invite['token']}").status_code == 404
    assert https_client.get("/lti/register/no-such-invite").status_code == 404


def test_registration_is_closed_without_multi_campus(https_client, redis_client, monkeypatch):
    invite = _invite(https_client, redis_client)
    monkeypatch.setattr(settings, "multi_campus", False)
    assert https_client.get(f"/lti/register/{invite['token']}").status_code == 404
    assert https_client.get("/canvas/admin/api/campuses").status_code == 404


def test_invites_need_a_canvas_and_a_short_name_of_their_own(https_client, redis_client):
    headers = _operator(https_client, redis_client)
    url = "/canvas/admin/api/campuses/invites"
    for body in ({"name": "X", "canvas_url": "http://x.instructure.com"},
                 {"name": "", "canvas_url": NEW_CANVAS},
                 {"name": "Home again", "canvas_url": "https://school.instructure.com"},
                 {"name": "X", "canvas_url": NEW_CANVAS, "slug": "home"}):
        assert https_client.post(url, json=body, headers=headers).status_code == 422, body


def test_only_operators_on_the_home_campus_see_every_campus(https_client, redis_client):
    _operator(https_client, redis_client, canvas_user_id="555")  # a root admin, not an operator
    assert https_client.get("/canvas/admin/api/campuses").status_code == 403
    _run(put_campus(redis_client, Campus(slug="other", name="Other", canvas_url="https://other.instructure.com",
                                         lti_keys={"20000000000001": "course"})))
    _operator(https_client, redis_client, canvas_user_id="777", campus="other")  # same id, other Canvas
    assert https_client.get("/canvas/admin/api/campuses").status_code == 403
    _operator(https_client, redis_client)
    listed = https_client.get("/canvas/admin/api/campuses")
    assert listed.status_code == 200
    assert [c["slug"] for c in listed.json()["campuses"]] == ["home", "other"]
    page = https_client.get("/canvas/admin")
    assert '"1" === "1"' in page.text  # the Campuses section is shown


def test_the_operator_pauses_caps_and_gives_a_campus_its_own_iris(https_client, redis_client):
    _run(put_campus(redis_client, Campus(slug="other", name="Other", canvas_url="https://other.instructure.com",
                                         lti_keys={"20000000000001": "course"})))
    headers = _operator(https_client, redis_client)
    url = "/canvas/admin/api/campuses/other"
    saved = https_client.post(url, json={
        "status": "paused", "cap_usd": 250, "iris_url": "https://iris.other.edu/",
        "iris_token": "iris-t0ken", "extra_origins": "https://canvas.other.edu",
    }, headers=headers)
    assert saved.status_code == 200, saved.text
    campus = _run(get_campus(redis_client, "other", fresh=True))
    assert campus.status == "paused" and campus.monthly_cap_usd == 250
    assert campus.iris() == ("https://iris.other.edu", "iris-t0ken")
    assert campus.extra_origins == ["https://canvas.other.edu"]
    assert "iris-t0ken" not in _run(redis_client.get("eq-pdf:svc:campus:other")).decode()
    log = [json.loads(e) for e in _run(redis_client.lrange("eq-pdf:c:other:admin:settings:log", 0, -1))]
    assert {e["text"] for e in log} >= {"paused Equalify Iris for this campus", "set the campus's monthly cap to $250"}
    # A new address with no token keeps none; blank goes back to the shared Iris.
    https_client.post(url, json={"iris_url": ""}, headers=headers)
    assert _run(get_campus(redis_client, "other", fresh=True)).iris() is None

    for bad in ({"status": "gone"}, {"cap_usd": -1}, {"iris_url": "http://iris.other.edu"},
                {"extra_origins": "https://school.instructure.com"}):
        assert https_client.post(url, json=bad, headers=headers).status_code == 422, bad
    assert https_client.post("/canvas/admin/api/campuses/home", json={"iris_url": "https://x.edu"},
                             headers=headers).status_code == 422
    assert https_client.post(url, json={"status": "active"}, headers={"Origin": TOOL}).status_code == 403


def test_a_campus_sets_its_own_api_key_and_the_home_campus_keeps_its_env(https_client, redis_client):
    _run(put_campus(redis_client, Campus(slug="other", name="Other", canvas_url="https://other.instructure.com",
                                         lti_keys={"20000000000001": "course"})))
    headers = _operator(https_client, redis_client, canvas_user_id="555", campus="other")
    saved = https_client.post("/canvas/admin/api/api-key", json={
        "client_id": "20000000000077", "client_secret": "n3w-secret"}, headers=headers)
    assert saved.status_code == 200, saved.text
    assert saved.json()["campus"] == {"name": "Other", "home": False, "paused": False,
                                      "api_client_id": "20000000000077", "api_key_set": True}
    assert _run(get_campus(redis_client, "other", fresh=True)).api_secret() == "n3w-secret"
    home = _operator(https_client, redis_client)
    assert https_client.post("/canvas/admin/api/api-key", json={
        "client_id": "1", "client_secret": "x"}, headers=home).status_code == 409


def test_a_campus_cap_stops_conversions_past_it(redis_client):
    from connector.campus.scope import using
    from connector.canvas.spend_cap import get_campus_spend_cents, reserve_submission

    campus = Campus(slug="other", name="Other", monthly_cap_usd=1)

    async def spend():
        async with using(redis_client, campus):
            assert (await reserve_submission(redis_client, "c1", estimate_cents=80))[0]
            allowed, info = await reserve_submission(redis_client, "c2", estimate_cents=30)
            assert not allowed and info["cap_cents"] == 100
            assert await get_campus_spend_cents(redis_client) == 80

    _run(spend())


def test_a_campus_admin_page_names_its_campus(https_client, redis_client):
    _run(put_campus(redis_client, Campus(slug="other", name="Other State", canvas_url="https://other.instructure.com",
                                         lti_keys={"20000000000001": "course"})))
    _operator(https_client, redis_client, canvas_user_id="555", campus="other")
    page = https_client.get("/canvas/admin")
    assert page.status_code == 200
    assert re.search(r'class="campus-name">Other State<', page.text)
    assert '"" === "1"' in page.text  # no Campuses section for a campus administrator


def test_a_campus_counter_that_starts_mid_month_counts_what_came_before(redis_client):
    """The campus counter came with an update; its courses' spending that month
    still counts."""
    from connector.campus.model import home_campus
    from connector.campus.scope import using
    from connector.canvas.spend_cap import _SPEND_KEY, _current_month, get_campus_spend_cents

    async def check():
        async with using(redis_client, home_campus()):
            month = _current_month()
            await redis_client.set(_SPEND_KEY.format(course_id="c1", month=month), 22)
            await redis_client.set(_SPEND_KEY.format(course_id="c2", month=month), 100)
            assert await get_campus_spend_cents(redis_client) == 122

    _run(check())
