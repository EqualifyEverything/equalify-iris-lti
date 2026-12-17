"""The publish step on the panorama API, as the overlay uses it: publishing
persists ``published``, a missing CSRF token changes nothing, and the rate
limit fires at its threshold."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import respx


def _plant_review_job(redis_client, sess: dict[str, str], job_id: str) -> None:
    """An awaiting_review job in the instructor's course, with its document."""
    from connector.canvas.state import CanvasJob, put_iris_body, put_job

    async def go():
        await put_iris_body(redis_client, job_id, "<h1>Heading</h1><p>A paragraph.</p>")
        await put_job(redis_client, CanvasJob(
            reflow_job_id=job_id,
            canvas_file_id="f-1",
            canvas_file_name="doc.pdf",
            canvas_course_id=sess["course_id"],
            canvas_user_id=sess["user_id"],
            status="awaiting_review",
            created_at=0.0,
        ))
    asyncio.get_event_loop().run_until_complete(go())


def _read_job(redis_client, job_id: str) -> Any:
    from connector.canvas.state import get_job

    async def go():
        return await get_job(redis_client, job_id)
    return asyncio.get_event_loop().run_until_complete(go())


@pytest.mark.integration
@respx.mock(assert_all_called=False)
def test_approve_persists_published_state(
    respx_mock, client, instructor_session, csrf_header, trusted_origin_headers, redis_client,
):
    """Publishing answers 200 and the job is published in Redis. The job
    has no Canvas page, so no page is published."""
    client.cookies.set("iris_lti_session", instructor_session["session_id"])
    job_id = "job-app-1"
    _plant_review_job(redis_client, instructor_session, job_id)

    resp = client.post(
        f"/canvas/panorama/approve/{job_id}",
        headers={**csrf_header, **trusted_origin_headers, "Content-Type": "application/json"},
        json={"comment": None, "waivers": [], "checklist": {}},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "published"

    persisted = _read_job(redis_client, job_id)
    assert persisted is not None
    assert persisted.status == "published"


@pytest.mark.integration
@respx.mock(assert_all_called=False)
def test_approve_without_csrf_does_not_change_state(
    respx_mock, client, instructor_session, trusted_origin_headers, redis_client,
):
    """Without X-CSRF-Token: 403, and the job stays awaiting_review."""
    client.cookies.set("iris_lti_session", instructor_session["session_id"])
    job_id = "job-app-2"
    _plant_review_job(redis_client, instructor_session, job_id)

    resp = client.post(
        f"/canvas/panorama/approve/{job_id}",
        headers={**trusted_origin_headers, "Content-Type": "application/json"},
        json={"comment": None},
    )

    assert resp.status_code == 403
    persisted = _read_job(redis_client, job_id)
    assert persisted.status == "awaiting_review"


@pytest.mark.integration
# 31 requests take longer than the suite's default timeout on a slow runner.
@pytest.mark.timeout(30)
@respx.mock(assert_all_called=False)
def test_approve_rate_limit_kicks_in_at_threshold(
    respx_mock, client, instructor_session, csrf_header, trusted_origin_headers, redis_client,
    monkeypatch,
):
    """30 a minute per user: the 31st answers 429 with Retry-After."""
    # The limiter counts per clock minute; holding its clock still keeps the
    # loop from straddling a minute.
    import types

    from connector.utils import rate_limit

    monkeypatch.setattr(rate_limit, "time", types.SimpleNamespace(time=lambda: 1_800_000_010.0))
    client.cookies.set("iris_lti_session", instructor_session["session_id"])
    job_id = "job-app-rl"
    _plant_review_job(redis_client, instructor_session, job_id)

    last_status: int | None = None
    retry_after: str | None = None
    for _ in range(31):
        resp = client.post(
            f"/canvas/panorama/approve/{job_id}",
            headers={**csrf_header, **trusted_origin_headers, "Content-Type": "application/json"},
            json={"comment": None, "waivers": [], "checklist": {}},
        )
        last_status = resp.status_code
        if resp.status_code == 429:
            retry_after = resp.headers.get("Retry-After")
            break

    assert last_status == 429, f"limiter did not fire (last status {last_status})"
    assert retry_after is not None, "limiter fired but did not set Retry-After"
    assert int(retry_after) >= 1
