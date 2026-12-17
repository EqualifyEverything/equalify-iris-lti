"""Replacing the file of a document that did not convert."""

from __future__ import annotations

import time

import fitz
import pytest
from connector.canvas.state import (
    CanvasJob,
    get_job,
    list_approval_events,
    put_job,
    requested_files,
)

from tests.integration.iris_fakes import COURSE, FakeCanvas, _pdf

pytestmark = pytest.mark.integration


@pytest.fixture
def canvas(monkeypatch):
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "locked")
    locked = doc.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")
    fake = FakeCanvas({"205": ("Scanned handout.pdf", locked)})

    async def client_for(redis, *, course_id, user_id, platform_id=None):
        return fake

    import connector.workers.bridge_worker as bridge

    monkeypatch.setattr(bridge, "canvas_client_for", client_for)
    return fake


async def _plant(redis, status: str = "failed") -> None:
    await put_job(redis, CanvasJob(
        reflow_job_id="job-205", canvas_file_id="205", canvas_file_name="Scanned handout.pdf",
        canvas_course_id=COURSE, canvas_user_id="instructor-1", status=status, created_at=time.time(),
        error="This PDF is password-protected.",
    ))


def _replace(client, instructor_session, headers, content: bytes, name: str = "handout.pdf"):
    client.cookies.set("iris_lti_session", instructor_session["session_id"])
    return client.post(
        "/canvas/review/job-205/replace",
        headers=headers,
        files={"file": (name, content, "application/pdf")},
    )


@pytest.mark.asyncio
async def test_a_new_version_takes_the_old_ones_place_and_converts(
    client, instructor_session, csrf_header, trusted_origin_headers, redis_client, canvas,
):
    await _plant(redis_client)
    client.cookies.set("iris_lti_session", instructor_session["session_id"])
    rows = client.get(f"/canvas/review/api/files?course_id={COURSE}").json()["files"]
    assert next(r for r in rows if r["canvas_file_id"] == "205")["can_replace"] is True

    resp = _replace(client, instructor_session, {**csrf_header, **trusted_origin_headers}, _pdf(2))
    assert resp.status_code == 200, resp.text
    new_id = resp.json()["file_id"]
    assert "Replaced Scanned handout.pdf" in resp.json()["message"]

    saved = canvas.stored[new_id]
    assert saved["name"] == "Scanned handout.pdf" and saved["folder_id"] == canvas.folder_id
    assert saved["content"].startswith(b"%PDF")
    assert await get_job(redis_client, "job-205") is None
    assert await requested_files(redis_client, COURSE) == {new_id}
    events = await list_approval_events(redis_client)
    assert [(e["action"], e["comment"]) for e in events] == [("replace", f"Canvas file 205 replaced by {new_id}")]


@pytest.mark.asyncio
async def test_a_file_with_the_same_problem_is_turned_away(
    client, instructor_session, csrf_header, trusted_origin_headers, redis_client, canvas,
):
    await _plant(redis_client)
    headers = {**csrf_header, **trusted_origin_headers}
    doc = fitz.open()
    doc.new_page()
    still_locked = doc.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")

    assert _replace(client, instructor_session, headers, b"hello", "notes.txt").status_code == 400
    refused = _replace(client, instructor_session, headers, still_locked)
    assert refused.status_code == 422 and "password" in refused.json()["detail"].lower()
    assert canvas.uploads == [] and (await get_job(redis_client, "job-205")) is not None

    assert _replace(client, instructor_session, trusted_origin_headers, _pdf(1)).status_code == 403  # no CSRF


@pytest.mark.asyncio
async def test_only_documents_that_went_wrong_can_be_replaced_here(
    client, instructor_session, csrf_header, trusted_origin_headers, redis_client, canvas,
):
    await _plant(redis_client, status="published")
    resp = _replace(client, instructor_session, {**csrf_header, **trusted_origin_headers}, _pdf(1))
    assert resp.status_code == 409 and canvas.uploads == []
