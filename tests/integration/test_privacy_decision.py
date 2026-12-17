"""The privacy check's hold and the instructor's decision, end to end:
the watcher holds a document with personal information and sends nothing,
approving sends it through the bridge, denying sends nothing, and the
decision pages and endpoint keep their gates."""

from __future__ import annotations

import time

import fitz
import httpx
import pytest
import respx
from connector.canvas import iris_client
from connector.canvas.state import (
    CanvasJob,
    get_job,
    get_job_for_hash,
    list_approval_events,
    put_job,
)

from tests.integration.iris_fakes import COURSE, IRIS, FakeCanvas, _mock_limits, _pdf, _run

pytestmark = pytest.mark.usefixtures("iris_settings")

FINDINGS = {
    "pages": 2, "ocr_pages": 0, "unchecked_pages": [],
    "findings": [{"kind": "ssn", "label": "Social Security number", "count": 3, "pages": [2]}],
}


def _roster_pdf() -> bytes:
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "Grade roster")
    doc.new_page().insert_text((72, 72), "Ana 123-45-6789")
    return doc.tobytes()


def _held_job(**kw) -> CanvasJob:
    base = dict(
        reflow_job_id="job-held", canvas_file_id="f1", canvas_file_name="Roster.pdf",
        canvas_course_id=COURSE, canvas_user_id="u1", status="awaiting_approval",
        created_at=time.time(), source_page_count=2,
        iris_parts=[{"index": 0, "first_page": 1, "last_page": 2, "session_id": None,
                     "status": "pending", "error": None}],
        privacy_check=FINDINGS,
    )
    base.update(kw)
    return CanvasJob(**base)


def _decide(client, sess, csrf, origin, decision: str, reason: str = "Reviewed: sample data, not students."):
    client.cookies.set("iris_lti_session", sess["session_id"])
    return client.post(
        "/canvas/panorama/pii-decision/job-held",
        headers={**csrf, **origin},
        json={"decision": decision, "justification": reason},
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_document_with_personal_information_is_held_and_nothing_is_sent(redis):
    import hashlib

    from connector.canvas.spend_cap import get_monthly_spend_cents
    from connector.workers.canvas_watcher import _scan_course

    pdf = _roster_pdf()
    fake = FakeCanvas({"f1": ("Roster.pdf", pdf)})
    with respx.mock(assert_all_called=False) as router:
        _mock_limits(router)
        upload = router.post(f"{IRIS}/v1/sessions")
        await _scan_course(redis, fake, iris_client.IrisClient(), COURSE)
    assert upload.call_count == 0
    job = await get_job(redis, await get_job_for_hash(redis, COURSE, hashlib.sha256(pdf).hexdigest()))
    assert job.status == "awaiting_approval"
    assert job.privacy_check["findings"][0]["kind"] == "ssn"
    assert job.reserved_cost_cents is None
    assert await get_monthly_spend_cents(redis, COURSE) == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_clean_document_goes_to_iris(redis):
    from connector.workers.canvas_watcher import _scan_course

    fake = FakeCanvas({"f2": ("Reading.pdf", _pdf(2))})
    with respx.mock(assert_all_called=False) as router:
        _mock_limits(router)
        upload = router.post(f"{IRIS}/v1/sessions").mock(return_value=httpx.Response(
            201, json={"session_id": "ses_a", "status": "running", "image_count": 2}))
        await _scan_course(redis, fake, iris_client.IrisClient(), COURSE)
    assert upload.call_count == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_check_can_be_turned_off(redis, monkeypatch):
    from connector.config import settings
    from connector.workers.canvas_watcher import _scan_course

    monkeypatch.setattr(settings, "privacy_check", False)
    fake = FakeCanvas({"f1": ("Roster.pdf", _roster_pdf())})
    with respx.mock(assert_all_called=False) as router:
        _mock_limits(router)
        upload = router.post(f"{IRIS}/v1/sessions").mock(return_value=httpx.Response(
            201, json={"session_id": "ses_a", "status": "running", "image_count": 2}))
        await _scan_course(redis, fake, iris_client.IrisClient(), COURSE)
    assert upload.call_count == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_bridge_leaves_a_held_document_alone_and_sends_it_once_approved(redis, canvas):
    from connector.canvas.iris_jobs import decide_privacy
    from connector.workers.bridge_worker import _tick

    canvas.files["f1"] = ("Roster.pdf", _roster_pdf())
    await put_job(redis, _held_job())
    with respx.mock(assert_all_called=False) as router:
        _mock_limits(router)
        upload = router.post(f"{IRIS}/v1/sessions").mock(return_value=httpx.Response(
            201, json={"session_id": "ses_a", "status": "running", "image_count": 2}))
        router.get(f"{IRIS}/v1/sessions/ses_a").mock(return_value=httpx.Response(
            200, json={"session_id": "ses_a", "status": "running"}))
        await _tick(redis, iris_client.IrisClient())
        assert upload.call_count == 0
        assert await decide_privacy(redis, await get_job(redis, "job-held"),
                                    approved=True, user_id="instructor-1") == "approved"
        await _tick(redis, iris_client.IrisClient())
    assert upload.call_count == 1
    job = await get_job(redis, "job-held")
    assert job.status == "processing" and job.iris_parts[0]["session_id"] == "ses_a"
    assert job.privacy_decision["decision"] == "approved"
    assert job.reserved_cost_cents == 2 * 11


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_sweeper_counts_from_the_approval(redis):
    from connector.workers.canvas_watcher import sweep_stale_jobs

    approved = _held_job(status="processing", created_at=time.time() - 7 * 86400,
                         privacy_decision={"decision": "approved", "user_id": "i", "at": time.time()})
    await put_job(redis, approved)
    assert await sweep_stale_jobs(redis) == 0
    assert (await get_job(redis, "job-held")).status == "processing"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_try_again_on_a_denied_document_asks_for_the_decision_again(redis):
    from connector.canvas.iris_jobs import requeue_job

    await put_job(redis, _held_job(status="denied",
                                   privacy_decision={"decision": "denied", "user_id": "i", "at": 1.0}))
    result = await requeue_job(redis, await get_job(redis, "job-held"))
    job = await get_job(redis, "job-held")
    assert result.outcome == "held"
    assert job.status == "awaiting_approval" and job.privacy_decision is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_try_again_never_sends_a_held_document(redis):
    from connector.canvas.iris_jobs import requeue_job

    await put_job(redis, _held_job())
    result = await requeue_job(redis, await get_job(redis, "job-held"))
    assert result.outcome == "held"
    assert (await get_job(redis, "job-held")).status == "awaiting_approval"


@pytest.mark.integration
def test_approving_sends_the_document_and_logs_the_reason(
    client, instructor_session, csrf_header, trusted_origin_headers, redis_client,
):
    _run(put_job(redis_client, _held_job()))
    resp = _decide(client, instructor_session, csrf_header, trusted_origin_headers, "approved")
    assert resp.status_code == 200, resp.text
    assert resp.json()["next_status"] == "processing"
    job = _run(get_job(redis_client, "job-held"))
    assert job.status == "processing" and job.privacy_decision["user_id"] == "instructor-1"
    events = _run(list_approval_events(redis_client))
    assert [e["action"] for e in events] == ["pii_approve"]
    assert events[0]["comment"] == "Reviewed: sample data, not students."


@pytest.mark.integration
def test_denying_sends_nothing(
    client, instructor_session, csrf_header, trusted_origin_headers, redis_client,
):
    _run(put_job(redis_client, _held_job()))
    resp = _decide(client, instructor_session, csrf_header, trusted_origin_headers, "denied")
    assert resp.status_code == 200
    job = _run(get_job(redis_client, "job-held"))
    assert job.status == "denied" and job.reserved_cost_cents is None


@pytest.mark.integration
def test_a_document_that_is_not_held_cannot_be_decided(
    client, instructor_session, csrf_header, trusted_origin_headers, redis_client,
):
    _run(put_job(redis_client, _held_job(status="processing")))
    resp = _decide(client, instructor_session, csrf_header, trusted_origin_headers, "approved")
    assert resp.status_code == 409


@pytest.mark.integration
def test_a_decision_needs_a_reason_and_the_csrf_token(
    client, instructor_session, csrf_header, trusted_origin_headers, redis_client,
):
    _run(put_job(redis_client, _held_job()))
    short = _decide(client, instructor_session, csrf_header, trusted_origin_headers, "approved", "ok")
    no_token = _decide(client, instructor_session, {}, trusted_origin_headers, "approved")
    assert short.status_code == 400 and no_token.status_code == 403
    assert _run(get_job(redis_client, "job-held")).status == "awaiting_approval"


@pytest.mark.integration
def test_over_budget_approval_changes_nothing(
    client, instructor_session, csrf_header, trusted_origin_headers, redis_client, monkeypatch,
):
    from connector.config import settings

    monkeypatch.setattr(settings, "canvas_monthly_spend_cap_overrides", f'{{"{COURSE}": 1}}')
    _run(put_job(redis_client, _held_job(source_page_count=200)))
    resp = _decide(client, instructor_session, csrf_header, trusted_origin_headers, "approved")
    assert resp.status_code == 409 and "budget" in resp.json()["detail"]
    assert _run(get_job(redis_client, "job-held")).status == "awaiting_approval"


@pytest.mark.integration
def test_staff_get_the_decision_page_and_students_get_nothing(client, instructor_session, redis_client):
    _run(put_job(redis_client, _held_job()))
    client.cookies.set("iris_lti_session", instructor_session["session_id"])
    page = client.get("/canvas/panorama/alt/job-held/html?preview=1")
    epub = client.get("/canvas/panorama/alt/job-held/epub?preview=1")
    review = client.get("/canvas/review/job-held/pii")
    client.cookies.clear()
    anonymous = client.get("/canvas/panorama/alt/job-held/html")
    assert page.status_code == 200 and "Social Security number" in page.text
    assert "Approve and send to Iris" in page.text
    assert epub.status_code == 409 and epub.json()["status"] == "awaiting_approval"
    assert review.status_code == 200 and "Social Security number" in review.text
    assert anonymous.status_code == 403


@pytest.mark.integration
def test_what_the_check_found_is_for_staff_only(client, instructor_session, redis_client):
    _run(put_job(redis_client, _held_job()))
    client.cookies.set("iris_lti_session", instructor_session["session_id"])
    staff = client.get("/canvas/panorama/score_by_job?job_ids=job-held")
    client.cookies.clear()
    anonymous = client.get("/canvas/panorama/score_by_job?job_ids=job-held")
    assert staff.json()["scores"]["job-held"]["privacy"]["findings"][0]["kind"] == "ssn"
    assert "privacy" not in anonymous.json()["scores"]["job-held"]
