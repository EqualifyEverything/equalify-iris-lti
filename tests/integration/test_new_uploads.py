"""Converting new uploads without the course-wide switch.

In a course the watcher works in, each PDF uploaded to Files after its first
scan is converted, wherever it was put. PDFs that were there before are left
alone (the course-wide switch still converts them, and the drop folder still
works). ``CANVAS_CONVERT_NEW_UPLOADS=false`` turns this off. The Canvas side
asks for the newest files first and stops paging at the first older one.
"""

from __future__ import annotations

import time

import httpx
import pytest
import respx
from connector.canvas import iris_client
from connector.canvas.client import CanvasClient, _created_at
from connector.canvas.state import (
    already_processed,
    get_uploads_since,
    set_course_enabled,
    start_uploads_since,
)
from connector.config import settings
from connector.workers.canvas_watcher import _scan_course

from tests.integration.iris_fakes import COURSE, IRIS, FakeCanvas, _mock_limits, _pdf

pytestmark = pytest.mark.usefixtures("iris_settings")

T0 = 1_765_500_000.0


def _iris_accepts(router: respx.MockRouter) -> respx.Route:
    _mock_limits(router)
    return router.post(f"{IRIS}/v1/sessions").mock(
        return_value=httpx.Response(201, json={"session_id": "ses_n", "status": "queued", "image_count": 2}),
    )


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_new_upload_is_converted_and_an_older_pdf_is_not(redis):
    await start_uploads_since(redis, COURSE, now=T0)
    fake = FakeCanvas(course_files={
        "old": ("Last term.pdf", _pdf(2), T0 - 3600),
        "new": ("Week 1.pdf", _pdf(2) + b"%new", T0 + 60),
    })
    with respx.mock(assert_all_called=False) as router:
        upload = _iris_accepts(router)
        await _scan_course(redis, fake, iris_client.IrisClient(), COURSE)

    assert upload.call_count == 1
    assert await already_processed(redis, COURSE, "new")
    assert not await already_processed(redis, COURSE, "old")
    assert "download:old" not in fake.calls


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_the_first_scan_starts_the_clock(redis):
    fake = FakeCanvas(course_files={"before": ("Syllabus.pdf", _pdf(1), time.time() - 3600)})
    with respx.mock(assert_all_called=False) as router:
        upload = _iris_accepts(router)
        await _scan_course(redis, fake, iris_client.IrisClient(), COURSE)

    started = await get_uploads_since(redis, COURSE)
    assert started is not None and abs(started - time.time()) < 60
    assert upload.call_count == 0
    # Kept: a later scan does not move it.
    assert await start_uploads_since(redis, COURSE, now=started + 999) == started


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_turned_off_new_uploads_wait_for_the_drop_folder(redis, monkeypatch):
    monkeypatch.setattr(settings, "canvas_convert_new_uploads", False)
    await start_uploads_since(redis, COURSE, now=T0)
    fake = FakeCanvas(course_files={"new": ("Week 1.pdf", _pdf(2), T0 + 60)})
    with respx.mock(assert_all_called=False) as router:
        upload = _iris_accepts(router)
        await _scan_course(redis, fake, iris_client.IrisClient(), COURSE)

    assert upload.call_count == 0
    assert "new-uploads" not in fake.calls


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_the_course_wide_switch_still_takes_everything(redis, monkeypatch):
    from connector.workers import canvas_watcher

    old = {"id": "old", "display_name": "Old reading.pdf", "content-type": "application/pdf"}

    async def whole_course(canvas, course_id):  # stands in for the full sweep
        return {"old": old}, set()

    async def no_refs(canvas, refs):
        return {}

    monkeypatch.setattr(canvas_watcher, "_discover_file_ids", whole_course)
    monkeypatch.setattr(canvas_watcher, "_resolve_refs", no_refs)
    await set_course_enabled(redis, COURSE, enabled=True, actor="pat@example.edu")
    fake = FakeCanvas(course_files={"old": ("Old reading.pdf", _pdf(2), T0 - 3600)})
    with respx.mock(assert_all_called=False) as router:
        upload = _iris_accepts(router)
        await _scan_course(redis, fake, iris_client.IrisClient(), COURSE)

    assert upload.call_count == 1
    assert "new-uploads" not in fake.calls


BASE = "https://canvas.test"


def _file(fid: str, created: str) -> dict:
    return {"id": fid, "display_name": f"{fid}.pdf", "content-type": "application/pdf", "created_at": created}


def test_created_at_reads_canvas_timestamps():
    assert _created_at({"created_at": "2026-12-12T02:00:00Z"}) == 1_797_040_800.0
    assert _created_at({"created_at": "2026-12-11T18:00:00-08:00"}) == 1_797_040_800.0
    assert _created_at({}) == 0.0 and _created_at({"created_at": "soon"}) == 0.0


@pytest.mark.asyncio
async def test_listing_new_uploads_stops_at_the_first_older_file():
    since = 1_797_040_800.0  # 2026-12-12T02:00:00Z
    url = f"{BASE}/api/v1/courses/{COURSE}/files"
    with respx.mock(assert_all_called=False) as router:
        pages = router.get(url).mock(side_effect=[
            httpx.Response(
                200,
                json=[_file("a", "2026-12-12T03:00:00Z"), _file("b", "2026-12-12T02:30:00Z")],
                headers={"Link": f'<{url}?page=2>; rel="next"'},
            ),
            httpx.Response(
                200,
                json=[_file("c", "2026-12-12T02:00:00Z"), _file("d", "2026-12-11T09:00:00Z")],
                headers={"Link": f'<{url}?page=3>; rel="next"'},
            ),
            httpx.Response(200, json=[_file("e", "2026-11-01T09:00:00Z")]),
        ])
        rows = await CanvasClient(base_url=BASE, api_token="t").list_course_pdfs_since(COURSE, since)

    assert [r["id"] for r in rows] == ["a", "b", "c"]
    assert pages.call_count == 2
    first = pages.calls[0].request.url.params
    assert first["sort"] == "created_at" and first["order"] == "desc"
    assert first["content_types[]"] == "application/pdf"
