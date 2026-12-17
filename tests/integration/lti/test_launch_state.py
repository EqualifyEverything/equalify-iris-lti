"""The LTI 1.3 handshake through the real app: Canvas environments, and the
OIDC ``state`` tied to the browser that started the login.

  * Production, beta and test issuers are accepted, each sent to its own
    ``sso`` host and checked against its own JWKS. Anything else is refused.
  * The login sets a cookie named after its state; the launch must carry it.
  * Where Canvas offers platform storage (``lti_storage_target``) and the
    cookie is blocked, the launch is confirmed through storage instead.
  * A beta or test course-navigation launch writes no records: it gets a
    notice, because those records are shared with production by course id.
"""

from __future__ import annotations

import fnmatch
import json
import re

from tests.integration.iris_fakes import _run
from tests.integration.lti.fakes import (
    BETA_ISS,
    PROD_ISS,
    TEST_ISS,
    hidden_value,
    id_token,
    launch,
    login,
)


def _keys(redis_client, pattern: str) -> list[str]:
    async def go():
        return [k.decode() for k in await redis_client.keys("*")]
    return [k for k in _run(go()) if fnmatch.fnmatch(k, pattern)]


def test_login_sends_production_to_its_sso_host_and_sets_a_state_cookie(https_client):
    resp, state, nonce = login(https_client)
    assert resp.status_code == 302
    assert resp.headers["location"].startswith("https://sso.canvaslms.com/api/lti/authorize_redirect?")
    cookie = resp.headers["set-cookie"]
    assert f"iris_lti_state_{state}=1" in cookie
    for attribute in ("Path=/lti", "Secure", "HttpOnly", "SameSite=none"):
        assert attribute.lower() in cookie.lower()
    assert state != nonce


def test_beta_and_test_logins_go_to_their_own_sso_hosts(https_client):
    for iss, host in ((BETA_ISS, "sso.beta.canvaslms.com"), (TEST_ISS, "sso.test.canvaslms.com")):
        resp, _, _ = login(https_client, iss)
        assert resp.status_code == 302
        assert resp.headers["location"].startswith(f"https://{host}/api/lti/authorize_redirect?")


def test_unknown_issuers_are_refused(https_client, monkeypatch):
    from connector.config import settings

    resp, _, _ = login(https_client, "https://evil.example.com")
    assert resp.status_code == 400
    monkeypatch.setattr(settings, "lti_accept_canvas_beta_test", False)
    resp, _, _ = login(https_client, BETA_ISS)
    assert resp.status_code == 400


def test_launch_with_the_state_cookie_reaches_the_review_ui(https_client, lti_env):
    _, state, nonce = login(https_client)
    resp = launch(https_client, state, id_token(nonce=nonce))
    assert resp.status_code == 302
    assert resp.headers["location"].startswith("/canvas/")
    cookies = resp.headers.get_list("set-cookie")
    assert any(c.startswith("iris_lti_session=") for c in cookies)
    # The state cookie is spent.
    spent = [c for c in cookies if c.startswith(f"iris_lti_state_{state}=")]
    assert spent and ("max-age=0" in spent[0].lower() or "expires=" in spent[0].lower())
    assert lti_env.fetched == ["https://sso.canvaslms.com/api/lti/security/jwks"]


def test_launch_without_the_state_cookie_is_refused(https_client):
    _, state, nonce = login(https_client)
    https_client.cookies.clear()
    resp = launch(https_client, state, id_token(nonce=nonce))
    assert resp.status_code == 400


def test_launch_with_another_logins_state_is_refused(https_client):
    _, state, nonce = login(https_client)
    _, other_state, _ = login(https_client)
    resp = launch(https_client, other_state, id_token(nonce=nonce))
    assert resp.status_code == 400
    assert "State mismatch" in resp.text
    assert state != other_state


def test_blocked_cookie_falls_back_to_canvas_platform_storage(https_client):
    resp, state, nonce = login(https_client, storage_target="post_message_forwarding")
    # Login stores the state in Canvas before going on, and still sets the cookie.
    assert resp.status_code == 200
    assert "lti.put_data" in resp.text
    assert "post_message_forwarding" in resp.text
    assert '"origin": "https://sso.canvaslms.com"' in resp.text
    csp = resp.headers["content-security-policy"]
    nonce_attr = re.search(r"script-src 'nonce-([^']+)'", csp).group(1)
    assert f'<script nonce="{nonce_attr}">' in resp.text
    # Only this institution's Canvas (production, beta, test) may frame it.
    assert ("frame-ancestors https://school.instructure.com https://school.beta.instructure.com "
            "https://school.test.instructure.com") in csp
    assert f"iris_lti_state_{state}=1" in resp.headers["set-cookie"]

    https_client.cookies.clear()  # what Safari does inside Canvas's iframe
    check = launch(https_client, state, id_token(nonce=nonce))
    assert check.status_code == 200
    assert "lti.get_data" in check.text
    assert 'action="/lti/launch/verified"' in check.text
    stored = json.loads(re.search(r'id="lti-check">(.*?)</script>', check.text, re.S).group(1))
    assert stored == {"key": f"state_{state}", "value": state}

    token = hidden_value(check.text, "token")
    done = https_client.post("/lti/launch/verified", data={"token": token}, follow_redirects=False)
    assert done.status_code == 302
    assert done.headers["location"].startswith("/canvas/")
    again = https_client.post("/lti/launch/verified", data={"token": token}, follow_redirects=False)
    assert again.status_code == 400


def test_top_level_launch_with_storage_offered_still_uses_the_cookie(https_client):
    _, state, nonce = login(https_client, storage_target="post_message_forwarding")
    resp = launch(https_client, state, id_token(nonce=nonce))
    assert resp.status_code == 302


def test_state_check_can_be_switched_off(https_client, monkeypatch):
    from connector.config import settings

    monkeypatch.setattr(settings, "lti_state_check", False)
    resp, state, nonce = login(https_client, storage_target="post_message_forwarding")
    assert resp.status_code == 302  # no storage page either
    assert "iris_lti_state_" not in resp.headers.get("set-cookie", "")
    https_client.cookies.clear()
    assert launch(https_client, state, id_token(nonce=nonce)).status_code == 302


def test_beta_course_navigation_gets_a_notice_and_writes_nothing(https_client, redis_client, lti_env):
    _, state, nonce = login(https_client, BETA_ISS)
    resp = launch(https_client, state, id_token(nonce=nonce, iss=BETA_ISS))
    assert resp.status_code == 200
    assert "opens in production Canvas" in resp.text
    assert "Canvas beta" in resp.text
    assert lti_env.fetched == ["https://sso.beta.canvaslms.com/api/lti/security/jwks"]
    assert not _keys(redis_client, "*lti:platform*")
    assert not _keys(redis_client, "*lti:course*")
    assert not _keys(redis_client, "*canvas:session*")
    assert "iris_lti_session=" not in " ".join(resp.headers.get_list("set-cookie"))


def test_a_beta_token_cannot_finish_a_production_login(https_client):
    _, state, nonce = login(https_client, PROD_ISS)
    resp = launch(https_client, state, id_token(nonce=nonce, iss=BETA_ISS))
    assert resp.status_code == 400
    assert "Issuer mismatch" in resp.text


def test_unsupported_message_types_are_refused(https_client):
    _, state, nonce = login(https_client)
    resp = launch(https_client, state, id_token(nonce=nonce, message_type="LtiSubmissionReviewRequest"))
    assert resp.status_code == 401
