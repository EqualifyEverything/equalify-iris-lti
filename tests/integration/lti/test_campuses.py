"""Two campuses on one deployment: the home campus (``.env``) and another that
joined by Dynamic Registration. Each launch works for the campus whose key it
names, its data stays under that campus's prefix, and nothing one campus's
Canvas sends reaches another campus's data."""

from __future__ import annotations

import json

import pytest
from connector.campus.model import Campus
from connector.campus.store import get_campus, put_campus
from connector.config import settings
from connector.lti.session import SESSION_COOKIE, SessionPayload, get_session, new_session_id, put_session

from tests.integration.disclaimer_helpers import accept_disclaimer
from tests.integration.iris_fakes import _run
from tests.integration.lti.fakes import BETA_ISS, PROD_ISS, id_token, launch, login

OTHER_KEY = "20000000000001"
OTHER_DEPLOYMENT = "9001:0123456789abcdef"
OTHER_CANVAS = "https://other.instructure.com"


@pytest.fixture
def other(redis_client, monkeypatch):
    monkeypatch.setattr(settings, "multi_campus", True)
    campus = Campus(
        slug="other", name="Other State", issuer=PROD_ISS,
        auth_login_url="https://sso.canvaslms.com/api/lti/authorize_redirect",
        jwks_url="https://sso.canvaslms.com/api/lti/security/jwks",
        lti_keys={OTHER_KEY: "course"}, canvas_url=OTHER_CANVAS,
    )
    campus.set_api_key("20000000000077", "other-api-secret")
    _run(put_campus(redis_client, campus))
    return campus


def _launch(client, *, client_id=OTHER_KEY, deployment_id=OTHER_DEPLOYMENT, **claims):
    _, state, nonce = login(client, client_id=client_id)
    assert state, "login refused"
    return launch(client, state, id_token(nonce=nonce, client_id=client_id, deployment_id=deployment_id, **claims))


def _stored_session(client, redis):
    return _run(get_session(redis, client.cookies.get(SESSION_COOKIE)))


def test_a_launch_works_for_the_campus_whose_key_it_names(https_client, redis_client, other):
    resp = _launch(https_client)
    assert resp.status_code == 302, resp.text
    session = _stored_session(https_client, redis_client)
    assert session.campus == "other"
    # Its records went under its own prefix, and its Canvas is the one it registered from.
    keys = {k.decode() for k in _run(redis_client.keys("eq-pdf:c:other:lti:*"))}
    assert any(k.startswith("eq-pdf:c:other:lti:platform:") for k in keys), keys
    assert not _run(redis_client.keys("eq-pdf:lti:platform*"))
    platform = json.loads(next(
        _run(redis_client.get(k)) for k in keys if k.count(":") == 5 and ":platform:" in k
    ))
    assert platform["canvas_api_base"] == f"{OTHER_CANVAS}/api/v1"
    # The deployment it came from is noted for the operator.
    assert _run(get_campus(redis_client, "other", fresh=True)).deployments[OTHER_KEY] == [OTHER_DEPLOYMENT]


def test_the_home_campus_still_launches_as_before(https_client, redis_client, other):
    assert _launch(https_client, client_id="10000000000042", deployment_id="4242:abcdef0123456789").status_code == 302
    assert _stored_session(https_client, redis_client).campus == "home"
    assert _run(redis_client.keys("eq-pdf:lti:platform:*"))


def test_keys_nobody_registered_get_nowhere(https_client, other):
    assert login(https_client, client_id="99999999999999")[0].status_code == 400


def test_other_campuses_count_only_while_multi_campus_is_on(https_client, other, monkeypatch):
    monkeypatch.setattr(settings, "multi_campus", False)
    assert login(https_client, client_id=OTHER_KEY)[0].status_code == 400


def test_a_token_for_one_campus_cannot_finish_another_campus_login(https_client, other):
    """The state names the key it was started for."""
    _, state, nonce = login(https_client)  # the home campus's course key
    resp = launch(https_client, state, id_token(nonce=nonce, client_id=OTHER_KEY, deployment_id=OTHER_DEPLOYMENT))
    assert resp.status_code == 400


def test_a_paused_campus_says_so(https_client, redis_client, other):
    other.status = "paused"
    _run(put_campus(redis_client, other))
    resp = _launch(https_client)
    assert resp.status_code == 200 and "paused" in resp.text
    assert SESSION_COOKIE not in https_client.cookies


def _session_for(redis, campus: str, course: str = "c1") -> str:
    sid = new_session_id()
    _run(put_session(redis, sid, SessionPayload(
        user_id="user-1", user_name="Pat", user_email=None, course_id=course,
        roles=["http://purl.imsglobal.org/vocab/lis/v2/membership#Instructor"],
        canvas_user_id="77", campus=campus,
    )))
    return sid


def test_a_session_answers_only_to_its_own_campus_canvas(https_client, redis_client, other):
    """A page on the home campus's Canvas can't read or act through a session
    from another campus."""
    from connector.campus.scope import using

    sid = _session_for(redis_client, "other")

    async def consent():
        from connector.canvas.state import consent_version

        async with using(redis_client, other):
            # A campus on the shared Iris has a disclaimer of its own, which says so.
            assert consent_version().endswith("-shared")
            await accept_disclaimer(redis_client, "user-1", course_id="c1", version=consent_version())

    _run(consent())
    https_client.cookies.set(SESSION_COOKIE, sid)
    own = https_client.get("/canvas/review/api/optin?course_id=c1", headers={"Origin": OTHER_CANVAS})
    assert own.status_code == 200, own.text
    foreign = https_client.get("/canvas/review/api/optin?course_id=c1",
                               headers={"Origin": "https://school.instructure.com"})
    assert foreign.status_code == 403


def test_the_same_course_id_on_two_campuses_is_two_courses(https_client, redis_client, other):
    """Course ids repeat across Canvas instances: turning a course on at one
    campus does nothing at the other."""
    from connector.campus.model import home_campus
    from connector.campus.scope import using
    from connector.canvas.state import is_course_enabled, set_course_enabled

    async def check():
        async with using(redis_client, other):
            await set_course_enabled(redis_client, "c1", enabled=True, actor="pat")
            assert await is_course_enabled(redis_client, "c1")
        async with using(redis_client, home_campus()):
            assert not await is_course_enabled(redis_client, "c1")

    _run(check())


def test_published_documents_open_from_their_own_campus_only(https_client, redis_client, other):
    """A document's links carry its campus in its job id."""
    import time

    from connector.campus.scope import using
    from connector.canvas.state import CanvasJob, new_job_id, put_job

    async def plant() -> str:
        async with using(redis_client, other):
            job_id = new_job_id()
            await put_job(redis_client, CanvasJob(
                reflow_job_id=job_id, canvas_file_id="5", canvas_file_name="syllabus.pdf",
                canvas_course_id="c1", canvas_user_id="user-1", status="awaiting_review",
                created_at=time.time(),
            ))
            return job_id

    job_id = _run(plant())
    assert job_id.startswith("other.")
    assert _run(redis_client.exists(f"eq-pdf:c:other:canvas:job:{job_id}"))
    # Drafts stay drafts: no session, no document.
    assert https_client.get(f"/canvas/panorama/alt/{job_id}/html").status_code == 403
    # The same id under the home campus is nobody's.
    assert https_client.get(f"/canvas/panorama/alt/{job_id.split('.', 1)[1]}/html").status_code == 404
    # The overlay's course-wide read goes by the Canvas it came from.
    from_other = https_client.get("/canvas/panorama/scored_files?course_id=c1", headers={"Origin": OTHER_CANVAS})
    assert from_other.status_code == 200 and from_other.json()["by_filename"] == {}
    unknown = https_client.get("/canvas/panorama/scored_files?course_id=c1",
                               headers={"Origin": "https://elsewhere.instructure.com"})
    assert unknown.status_code == 403


def test_a_campus_registered_from_canvas_beta_owns_it(https_client, redis_client, monkeypatch):
    """The home campus's Canvas beta is the home campus's until a campus
    registers from it to try the flow there: from then on the overlay in that
    Canvas reads that campus's documents. Test, which nobody registered from,
    stays the home campus's."""
    import time

    from connector.campus.scope import using
    from connector.campus.store import list_campuses
    from connector.canvas.state import CanvasJob, consent_version, new_job_id, put_job
    from connector.origins import campus_for_origin

    monkeypatch.setattr(settings, "multi_campus", True)
    # The home campus's Canvas, with its beta and test hosts.
    monkeypatch.setattr(settings, "canvas_allowed_origins", "")
    beta_canvas = "https://school.beta.instructure.com"
    beta = Campus(
        slug="school-beta", name="School (beta)", issuer=BETA_ISS,
        auth_login_url="https://sso.beta.canvaslms.com/api/lti/authorize_redirect",
        jwks_url="https://sso.beta.canvaslms.com/api/lti/security/jwks",
        lti_keys={OTHER_KEY: "course"}, canvas_url=beta_canvas,
    )
    _run(put_campus(redis_client, beta))
    _run(list_campuses(redis_client, fresh=True))
    assert campus_for_origin(beta_canvas).slug == "school-beta"
    assert campus_for_origin("https://school.test.instructure.com").slug == "home"
    assert campus_for_origin("https://school.instructure.com").slug == "home"

    async def plant() -> None:
        async with using(redis_client, beta):
            await put_job(redis_client, CanvasJob(
                reflow_job_id=new_job_id(), canvas_file_id="5", canvas_file_name="beta.pdf",
                canvas_course_id="c1", canvas_user_id="user-1", status="awaiting_review",
                created_at=time.time(),
            ))
            await accept_disclaimer(redis_client, "user-1", course_id="c1", version=consent_version())

    _run(plant())
    https_client.cookies.set(SESSION_COOKIE, _session_for(redis_client, "school-beta"))
    seen = https_client.get("/canvas/panorama/scored_files?course_id=c1", headers={"Origin": beta_canvas})
    assert seen.status_code == 200, seen.text
    assert list(seen.json()["by_filename"]) == ["beta.pdf"]


def test_cors_lets_every_campus_canvas_in(https_client, redis_client, other):
    from connector.campus.store import list_campuses

    _run(list_campuses(redis_client, fresh=True))
    pre = https_client.options("/canvas/panorama/score", headers={
        "Origin": OTHER_CANVAS, "Access-Control-Request-Method": "GET",
    })
    assert pre.headers.get("access-control-allow-origin") == OTHER_CANVAS
    stranger = https_client.options("/canvas/panorama/score", headers={
        "Origin": "https://elsewhere.instructure.com", "Access-Control-Request-Method": "GET",
    })
    assert "access-control-allow-origin" not in stranger.headers


def test_the_disclaimer_says_who_runs_the_shared_iris(https_client, redis_client, other, monkeypatch):
    monkeypatch.setattr(settings, "campus_name", "Home State")
    https_client.cookies.set(SESSION_COOKIE, _session_for(redis_client, "other"))
    page = https_client.get("/canvas/consent")
    assert page.status_code == 200
    assert "the Equalify Iris service that Home State runs for the campuses that use this tool" in page.text
    assert f"frame-ancestors {OTHER_CANVAS}" in page.headers["content-security-policy"]
