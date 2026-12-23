"""The instructor page lists every PDF in the course, and converts the ones
an instructor picks."""

from __future__ import annotations

import time

import httpx
import pytest
import respx
from connector.canvas.state import (
    CanvasJob,
    already_processed,
    get_job_for_hash,
    mark_processed,
    put_file_alias,
    put_job,
    request_conversion,
    requested_files,
)
from connector.config import settings
from connector.conversion.iris.service import IrisService

from tests.integration.iris_fakes import COURSE, IRIS, FakeCanvas, _mock_limits, _pdf

pytestmark = pytest.mark.integration

NOW = time.time()


@pytest.fixture
def course(monkeypatch):
    """A course with four PDFs in its Files, the instructor's Canvas token
    answering with them."""
    fake = FakeCanvas(course_files={
        "101": ("Published.pdf", _pdf(1), NOW - 900),
        "102": ("Week 2.pdf", _pdf(2), NOW - 800),
        "103": ("Published (copy).pdf", _pdf(1), NOW - 700),
        "104": ("Week 4.pdf", _pdf(2), NOW - 600),
        "105": ("Did not convert.pdf", _pdf(1), NOW - 500),
    })

    async def client_for(redis, *, course_id, user_id, platform_id=None):
        return fake

    import connector.workers.bridge_worker as bridge

    monkeypatch.setattr(bridge, "canvas_client_for", client_for)
    return fake


async def _plant(redis, file_id: str, status: str) -> None:
    await put_job(redis, CanvasJob(
        reflow_job_id=f"job-{file_id}", canvas_file_id=file_id, canvas_file_name=f"{file_id}.pdf",
        canvas_course_id=COURSE, canvas_user_id="instructor-1", status=status, created_at=NOW,
    ))


def _rows(client, instructor_session) -> dict[str, dict]:
    client.cookies.set("iris_lti_session", instructor_session["session_id"])
    resp = client.get(f"/canvas/review/api/files?course_id={COURSE}")
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_the_page_lists_every_pdf_and_what_can_be_picked(client, instructor_session, redis_client, course):
    await _plant(redis_client, "101", "published")
    await _plant(redis_client, "105", "failed")
    await put_file_alias(redis_client, COURSE, "103", "job-101")  # a copy of 101
    await request_conversion(redis_client, COURSE, ["104"])

    data = _rows(client, instructor_session)
    by_id = {r["canvas_file_id"]: r for r in data["files"]}
    assert set(by_id) == {"101", "102", "104", "105"}
    assert by_id["102"]["status"] == "not_converted" and by_id["102"]["can_convert"] is True
    assert by_id["104"]["status"] == "queued" and by_id["104"]["can_convert"] is False
    assert by_id["101"]["bucket"] == "done" and not by_id["101"].get("can_convert")
    assert data["counts"]["not_converted"] == 1 and data["canvas_error"] is None


@pytest.mark.asyncio
async def test_without_canvas_the_page_still_shows_what_iris_knows(client, instructor_session, redis_client,
                                                                     monkeypatch):
    async def no_canvas(redis, *, course_id, user_id, platform_id=None):
        raise ValueError("no token")

    import connector.workers.bridge_worker as bridge

    monkeypatch.setattr(bridge, "canvas_client_for", no_canvas)
    await _plant(redis_client, "101", "published")
    data = _rows(client, instructor_session)
    assert [r["canvas_file_id"] for r in data["files"]] == ["101"]
    assert "Connect Iris to your Canvas account" in data["canvas_error"]


@pytest.mark.asyncio
async def test_converting_picked_pdfs(client, instructor_session, csrf_header, trusted_origin_headers,
                                      redis_client, course):
    await _plant(redis_client, "101", "published")
    await _plant(redis_client, "105", "failed")
    await mark_processed(redis_client, COURSE, "102")  # skipped once, for the spend cap say
    client.cookies.set("iris_lti_session", instructor_session["session_id"])
    url = f"/canvas/review/api/convert?course_id={COURSE}"
    body = {"file_ids": ["102", "101", "105", "999"]}

    assert client.post(url, json=body, headers=trusted_origin_headers).status_code == 403
    foreign = {**csrf_header, "Origin": "https://evil.example"}
    assert client.post(url, json=body, headers=foreign).status_code == 403

    resp = client.post(url, json=body, headers={**csrf_header, **trusted_origin_headers})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["queued"] == ["102", "105"]
    assert {s["file_id"] for s in data["skipped"]} == {"101", "999"}
    assert "Sending 2 PDFs" in data["message"]
    assert await requested_files(redis_client, COURSE) == {"102"}
    assert not await already_processed(redis_client, COURSE, "102")


def test_picking_needs_file_ids(client, instructor_session, csrf_header, trusted_origin_headers, course):
    client.cookies.set("iris_lti_session", instructor_session["session_id"])
    resp = client.post(f"/canvas/review/api/convert?course_id={COURSE}", json={"file_ids": ["x"]},
                       headers={**csrf_header, **trusted_origin_headers})
    assert resp.status_code == 400


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_the_watcher_converts_picked_pdfs_and_forgets_them(redis, monkeypatch, iris_settings):
    from connector.workers.canvas_watcher import _scan_course

    monkeypatch.setattr(settings, "canvas_convert_new_uploads", False)  # course switch off too
    pdf = _pdf(2)
    fake = FakeCanvas(course_files={"102": ("Week 2.pdf", pdf, NOW - 86400)})
    await request_conversion(redis, COURSE, ["102", "gone"])
    with respx.mock(assert_all_called=False) as router:
        _mock_limits(router)
        router.post(f"{IRIS}/v1/sessions").mock(
            return_value=httpx.Response(201, json={"session_id": "ses_p", "status": "running", "image_count": 2}))
        await _scan_course(redis, fake, IrisService(), COURSE)

    import hashlib

    assert await get_job_for_hash(redis, COURSE, hashlib.sha256(pdf).hexdigest())
    assert await already_processed(redis, COURSE, "102")
    assert await requested_files(redis, COURSE) == set()
