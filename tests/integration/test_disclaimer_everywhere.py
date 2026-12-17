"""The Iris disclaimer, everywhere the tool can be used.

Course staff who have not accepted the current version can't use any of it:
the Equalify Iris page sends them to the disclaimer and back, and its data,
review screens, original PDFs, publishing, rejecting and course switch all
refuse; so do the Files overlay's actions and draft previews. The disclaimer
itself opens only from a launch, continues only to this site's own pages and
can't be accepted by another site's form. Students get none of the tool. The
overlay's public endpoints show published documents only.
Background conversion, new uploads and the rest of a half-sent document
included, waits for the course owner, and a course reached through Canvas
with no owner waits too.
"""

from __future__ import annotations

import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from connector.api.canvas_panorama import _csrf_token_for
from connector.canvas import iris_client
from connector.canvas.consent_gate import course_owner_consents
from connector.canvas.state import (
    CanvasJob,
    already_processed,
    get_consent,
    get_job,
    put_iris_body,
    put_job,
    start_uploads_since,
)
from connector.lti.platform_store import claim_course_owner_if_unset, mark_course_seen
from connector.lti.roles import is_staff, is_teacher
from connector.lti.routes import SESSION_COOKIE
from connector.lti.session import SessionPayload, new_session_id, put_session
from connector.workers.canvas_watcher import _scan_course

from tests.integration.disclaimer_helpers import accept_disclaimer
from tests.integration.iris_fakes import COURSE, IRIS, FakeCanvas, _job, _mock_limits, _pdf

INSTRUCTOR = "http://purl.imsglobal.org/vocab/lis/v2/membership#Instructor"
LEARNER = "http://purl.imsglobal.org/vocab/lis/v2/membership#Learner"
ADMIN = "http://purl.imsglobal.org/vocab/lis/v2/institution/person#Administrator"
TEACHES_ELSEWHERE = "http://purl.imsglobal.org/vocab/lis/v2/institution/person#Instructor"
MEMBERSHIP = "http://purl.imsglobal.org/vocab/lis/v2/membership"


async def _session(redis, roles: list[str], user_id: str = "u1") -> str:
    sid = new_session_id()
    await put_session(redis, sid, SessionPayload(
        user_id=user_id, user_name="Pat", user_email="pat@example.edu", course_id="c1", roles=roles,
    ))
    return sid


async def _plant(redis, status: str = "awaiting_review") -> None:
    await put_job(redis, CanvasJob(
        reflow_job_id="job-1", canvas_file_id="f1", canvas_file_name="Week 1.pdf",
        canvas_course_id="c1", canvas_user_id="u1", status=status, created_at=time.time(),
    ))


def test_without_a_launch_the_disclaimer_says_where_to_open_it(client):
    client.cookies.clear()
    resp = client.get("/canvas/consent")
    assert resp.status_code == 401
    assert "Open Equalify Iris from your course" in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("given, kept", [
    ("https://evil.example/x", "/canvas/review"),
    ("//evil.example/x", "/canvas/review"),
    ("/\t/evil.example", "/canvas/review"),
    ("/canvas/oauth/authorize?popup=1&return_url=x", "/canvas/oauth/authorize?popup=1&amp;return_url=x"),
])
async def test_the_disclaimer_continues_only_to_this_sites_own_pages(client, redis_client, given, kept):
    sid = await _session(redis_client, [INSTRUCTOR])
    client.cookies.set(SESSION_COOKIE, sid)
    page = client.get("/canvas/consent", params={"next": given}).text
    assert f'name="next_url" value="{kept}"' in page
    assert f'name="csrf_token" value="{_csrf_token_for(sid)}"' in page


@pytest.mark.asyncio
async def test_another_sites_form_cannot_accept_the_disclaimer(client, redis_client):
    sid = await _session(redis_client, [INSTRUCTOR])
    client.cookies.set(SESSION_COOKIE, sid)
    boxes = {"agree_processing": "yes", "agree_pii": "yes", "agree_responsibility": "yes"}
    forged = client.post("/canvas/consent", data={**boxes, "next_url": "/canvas/review"}, follow_redirects=False)
    assert forged.status_code == 403
    assert await get_consent(redis_client, "u1") is None

    ok = client.post("/canvas/consent", follow_redirects=False, data={
        **boxes, "next_url": "https://evil.example/", "csrf_token": _csrf_token_for(sid),
    })
    assert ok.status_code == 303 and ok.headers["location"] == "/canvas/review"
    assert await get_consent(redis_client, "u1") is not None


@pytest.mark.asyncio
async def test_the_page_sends_staff_to_the_disclaimer_and_back(client, redis_client):
    client.cookies.set(SESSION_COOKIE, await _session(redis_client, [INSTRUCTOR]))
    resp = client.get("/canvas/review?course_id=c1", follow_redirects=False)
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert loc.startswith("/canvas/consent?")
    assert parse_qs(urlparse(loc).query)["next"][0] == "/canvas/review?course_id=c1"

    await accept_disclaimer(redis_client, "u1")
    page = client.get("/canvas/review?course_id=c1", follow_redirects=False)
    assert page.status_code == 200
    # Only Canvas may frame it: another site can't trick a click on Publish.
    assert "frame-ancestors" in page.headers.get("content-security-policy", "")


@pytest.mark.asyncio
async def test_nothing_on_the_page_works_before_the_disclaimer(client, redis_client):
    await _plant(redis_client)
    sid = await _session(redis_client, [INSTRUCTOR])
    client.cookies.set(SESSION_COOKIE, sid)
    token = {"X-CSRF-Token": _csrf_token_for(sid)}
    for method, url in [
        ("get", "/canvas/review/api/files"),
        ("get", "/canvas/review/api/optin"),
        ("get", "/canvas/review/job-1/notes"),
        ("get", "/canvas/review/job-1/pdf"),
        ("get", "/canvas/review/job-1/canvas-page"),
        ("post", "/canvas/review/job-1/approve"),
        ("post", "/canvas/review/job-1/reject"),
    ]:
        resp = getattr(client, method)(url, headers=token)
        assert resp.status_code == 403, url
        assert "disclaimer" in resp.json()["detail"], url
    switch = client.post("/canvas/review/api/optin", json={"enabled": True}, headers=token)
    assert switch.status_code == 403
    assert client.get("/canvas/review/job-1", follow_redirects=False).status_code == 303
    assert (await get_job(redis_client, "job-1")).status == "awaiting_review"


@pytest.mark.asyncio
async def test_students_get_none_of_the_page_even_with_an_acceptance(client, redis_client):
    await _plant(redis_client)
    client.cookies.set(SESSION_COOKIE, await _session(redis_client, [LEARNER]))
    await accept_disclaimer(redis_client, "u1")
    page = client.get("/canvas/review?course_id=c1", follow_redirects=False)
    assert page.status_code == 403 and "for your instructors" in page.text
    for url in ("/canvas/review/api/files", "/canvas/review/job-1/pdf", "/canvas/review/job-1/notes"):
        assert client.get(url).status_code == 403, url


@pytest.mark.asyncio
async def test_publishing_from_files_waits_for_the_disclaimer(client, redis_client, trusted_origin_headers):
    await _plant(redis_client)
    sid = await _session(redis_client, [INSTRUCTOR])
    client.cookies.set(SESSION_COOKIE, sid)
    headers = {"X-CSRF-Token": _csrf_token_for(sid), **trusted_origin_headers}
    for action in ("approve", "reject", "unpublish"):
        resp = client.post(f"/canvas/panorama/{action}/job-1", headers=headers, json={})
        assert resp.status_code == 403, action
        assert "disclaimer" in resp.json()["detail"], action
    assert client.get("/canvas/panorama/edit/job-1").status_code == 403
    assert (await get_job(redis_client, "job-1")).status == "awaiting_review"


@pytest.mark.asyncio
async def test_drafts_open_for_staff_only_after_the_disclaimer(client, redis_client):
    await put_job(redis_client, CanvasJob(
        reflow_job_id="job-d", canvas_file_id="f9", canvas_file_name="Draft.pdf",
        canvas_course_id="c1", canvas_user_id="u1", status="awaiting_review",
        created_at=time.time(), completed_at=time.time(), iris_parts=[],
    ))
    await put_iris_body(redis_client, "job-d", "<h1>Unpublished</h1>")
    client.cookies.set(SESSION_COOKIE, await _session(redis_client, [INSTRUCTOR]))
    assert client.get("/canvas/panorama/alt/job-d/html").status_code == 403
    await accept_disclaimer(redis_client, "u1")
    shown = client.get("/canvas/panorama/alt/job-d/html")
    assert shown.status_code == 200 and "Unpublished" in shown.text


@pytest.mark.asyncio
async def test_without_a_staff_session_the_overlay_sees_only_published_documents(client, redis_client):
    now = time.time()
    await put_job(redis_client, CanvasJob(
        reflow_job_id="job-p", canvas_file_id="fp", canvas_file_name="Syllabus.pdf", canvas_course_id="c1",
        canvas_user_id="u1", status="published", created_at=now, error="an operator's note",
    ))
    await put_job(redis_client, CanvasJob(
        reflow_job_id="job-h", canvas_file_id="fh", canvas_file_name="Exam 2 key.pdf", canvas_course_id="c1",
        canvas_user_id="u1", status="awaiting_review", created_at=now,
    ))

    def names() -> set[str]:
        return set(client.get("/canvas/panorama/scored_files?course_id=c1").json()["by_filename"])

    client.cookies.clear()
    assert names() == {"Syllabus.pdf"}
    shown = client.get("/canvas/panorama/scored_files?course_id=c1").json()["by_filename"]["Syllabus.pdf"]
    assert "error" not in shown and "notes" not in shown
    scores = client.get("/canvas/panorama/score?course_id=c1&file_ids=fp,fh").json()["scores"]
    assert scores["fh"] == {"status": "unscanned"} and scores["fp"]["job_status"] == "published"
    by_job = client.get("/canvas/panorama/score_by_job?job_ids=job-p,job-h").json()["scores"]
    assert by_job["job-h"] == {"status": "unavailable"} and by_job["job-p"]["job_status"] == "published"

    client.cookies.set(SESSION_COOKIE, await _session(redis_client, [LEARNER]))
    assert names() == {"Syllabus.pdf"}
    client.cookies.set(SESSION_COOKIE, await _session(redis_client, [INSTRUCTOR]))
    assert names() == {"Syllabus.pdf"}  # staff, but the disclaimer comes first
    await accept_disclaimer(redis_client, "u1")
    assert names() == {"Syllabus.pdf", "Exam 2 key.pdf"}
    # A session in this course says nothing about another one.
    assert set(client.get("/canvas/panorama/scored_files?course_id=c2").json()["by_filename"]) == set()


def test_who_counts_as_staff():
    assert is_staff([f"{MEMBERSHIP}#Instructor", f"{MEMBERSHIP}#Learner"])  # teaches here, also enrolled
    assert is_staff([f"{MEMBERSHIP}/Instructor#TeachingAssistant"]) and is_staff([f"{MEMBERSHIP}#ContentDeveloper"])
    assert is_staff([ADMIN])  # an administrator with no role of their own here
    assert not is_staff([LEARNER, ADMIN])  # an administrator elsewhere, a student here
    assert not is_staff([LEARNER, TEACHES_ELSEWHERE])
    assert not is_staff([f"{MEMBERSHIP}#Mentor"])
    assert is_teacher([INSTRUCTOR]) and not is_teacher([f"{MEMBERSHIP}#ContentDeveloper"])
    assert not is_teacher([TEACHES_ELSEWHERE])


@pytest.mark.asyncio
async def test_a_course_reached_through_canvas_with_no_owner_waits(redis):
    assert await course_owner_consents(redis, COURSE, platform_id="p1") == (False, None)
    # A course an operator listed by hand, read with their own token.
    assert await course_owner_consents(redis, COURSE) == (True, None)

    fake = FakeCanvas(course_files={"new": ("Week 1.pdf", _pdf(2), time.time() + 60)})
    await _scan_course(redis, fake, iris_client.IrisClient(), COURSE, platform_id="p1")
    assert fake.calls == []


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.usefixtures("iris_settings")
async def test_new_uploads_wait_for_the_owners_acceptance(redis):
    t0 = time.time() - 600
    await start_uploads_since(redis, COURSE, now=t0)
    await claim_course_owner_if_unset(redis, course_id=COURSE, user_id="owner-1")
    await accept_disclaimer(redis, "owner-1", course_id=COURSE, version="1.0")
    fake = FakeCanvas(course_files={"new": ("Week 1.pdf", _pdf(2), t0 + 60)})
    with respx.mock(assert_all_called=False) as router:
        _mock_limits(router)
        upload = router.post(f"{IRIS}/v1/sessions").mock(return_value=httpx.Response(
            201, json={"session_id": "ses_n", "status": "queued", "image_count": 2}))
        await _scan_course(redis, fake, iris_client.IrisClient(), COURSE, platform_id="p1")
        assert fake.calls == [] and upload.call_count == 0
        assert not await already_processed(redis, COURSE, "new")

        await accept_disclaimer(redis, "owner-1", course_id=COURSE)
        await _scan_course(redis, fake, iris_client.IrisClient(), COURSE, platform_id="p1")
    assert upload.call_count == 1
    assert await already_processed(redis, COURSE, "new")


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.usefixtures("iris_settings")
async def test_the_rest_of_a_document_goes_to_iris_only_while_the_owner_has_accepted(redis, canvas):
    from connector.workers.bridge_worker import _upload_pending

    canvas.files["f1"] = ("Week 3 reading.pdf", _pdf(30))
    job = _job(iris_parts=[
        {"index": 0, "first_page": 1, "last_page": 15, "session_id": "ses_a", "status": "queued", "error": None},
        {"index": 1, "first_page": 16, "last_page": 30, "session_id": None, "status": "queued", "error": None},
    ])
    await put_job(redis, job)
    await claim_course_owner_if_unset(redis, course_id=COURSE, user_id="owner-1")
    await accept_disclaimer(redis, "owner-1", course_id=COURSE, version="1.0")
    with respx.mock(assert_all_called=False) as router:
        _mock_limits(router)
        upload = router.post(f"{IRIS}/v1/sessions").mock(return_value=httpx.Response(
            201, json={"session_id": "ses_b", "status": "queued", "image_count": 15}))
        await _upload_pending(redis, iris_client.IrisClient(), canvas, job)
        assert upload.call_count == 0
        await accept_disclaimer(redis, "owner-1", course_id=COURSE)
        await _upload_pending(redis, iris_client.IrisClient(), canvas, job)
    assert upload.call_count == 1


@pytest.mark.asyncio
async def test_the_retry_tool_leaves_a_canvas_course_with_no_owner_waiting(redis):
    from connector.tools.retry_failed_jobs import run

    await put_job(redis, _job(status="failed", error="Iris could not convert"))
    await mark_course_seen(redis, "p1", COURSE)
    summary = await run(redis, course_id=None, since=None, dry_run=True)
    assert summary.get("waiting_for_consent") == 1 and "would_retry" not in summary
