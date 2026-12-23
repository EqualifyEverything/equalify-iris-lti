"""Publishing: the Canvas page, the single-file HTML in Files, and taking
both down again."""

from __future__ import annotations

import time

import pytest
from connector.canvas.publishing import (
    Actor,
    claim_availability_check,
    follow_pdf_availability,
    html_file_due,
    publish,
    refresh_published,
    withdraw,
    write_html_file,
)
from connector.canvas.state import get_job, list_approval_events, put_edited_html, put_iris_body, put_job
from connector.conversion.iris.service import IrisService

from tests.integration.iris_fakes import _job, _pdf, _png

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("iris_settings")]

PAGE = "https://canvas.test/courses/c1/pages/week-3-reading"
FIGURE_URL = "https://canvas.test/files/9/download"
ACTOR = Actor(user_id="u1", name="Pat Faculty", ip="192.0.2.1", course_id="c1")


async def _ready(redis, canvas, *, status: str = "awaiting_review"):
    """A converted document with a draft Canvas page and one figure in Files."""
    canvas.files["f1"] = ("Week 3 reading.pdf", _pdf(2))
    canvas.stored["9"] = {"name": "f1-p1-1.png", "content": _png(40, 30, (10, 120, 200)),
                          "folder_id": None, "folder_path": "Iris Generated Images", "locked": False}
    canvas.pages["week-3-reading"] = {"page_id": 77, "url": "week-3-reading", "html_url": PAGE,
                                      "title": "Week 3 reading", "body": "<p>draft</p>", "published": False}
    job = _job(
        status=status, completed_at=time.time(), canvas_page_url=PAGE, canvas_page_id="77",
        iris_figures=[{"ref": "figures/p1-1.png", "page": 1, "index_on_page": 1, "alt": "Enrollment by year",
                       "placeholder": "page-1-chart.png", "decorative": False}],
        figure_canvas_urls={"figures/p1-1.png": FIGURE_URL},
    )
    await put_job(redis, job)
    await put_iris_body(redis, job.reflow_job_id,
                        '<h1>Week 3</h1><p>Intro</p><figure><img src="figures/p1-1.png" alt="Enrollment by year">'
                        "<figcaption>Figure 1</figcaption></figure>")
    return await get_job(redis, job.reflow_job_id)


async def _tick(redis):
    from connector.workers.bridge_worker import _tick as bridge_tick

    await bridge_tick(redis, IrisService())


@pytest.mark.asyncio
async def test_publishing_publishes_the_page_and_the_bridge_saves_one_html_file(redis, canvas):
    job = await _ready(redis, canvas)

    assert await publish(redis, job, actor=ACTOR, comment="Looks right") == []
    assert canvas.pages["week-3-reading"]["published"] is True
    job = await get_job(redis, "job-iris-1")
    assert job.status == "published" and html_file_due(job)
    events = await list_approval_events(redis)
    assert [(e["action"], e["actor_user_id"], e["comment"]) for e in events] == [("approve", "u1", "Looks right")]

    await _tick(redis)
    job = await get_job(redis, "job-iris-1")
    assert not html_file_due(job) and job.html_file_id
    saved = canvas.stored[job.html_file_id]
    assert saved["name"] == "Week 3 reading (accessible).html"
    assert saved["folder_id"] == canvas.folder_id  # next to the original PDF
    assert saved["locked"] is False
    html = saved["content"].decode("utf-8")
    assert html.startswith("<!doctype html>") and '<html lang="en">' in html
    assert "<title>Week 3</title>" in html  # the document's own heading
    assert 'src="data:image/png;base64,' in html and FIGURE_URL not in html
    assert 'alt="Enrollment by year"' in html
    assert 'href="/courses/c1/files/f1"' in html  # the original PDF

    await _tick(redis)  # nothing more to do
    assert len(canvas.uploads) == 1


@pytest.mark.asyncio
async def test_edits_reach_the_page_and_the_file(redis, canvas):
    job = await _ready(redis, canvas)
    await put_edited_html(redis, job.reflow_job_id, "<h1>Week 3</h1><p>Corrected by the instructor.</p>")

    await publish(redis, job, actor=ACTOR)
    page = canvas.pages["week-3-reading"]
    assert page["published"] is True and "Corrected by the instructor." in page["body"]
    assert "Original PDF" in page["body"]
    await _tick(redis)
    job = await get_job(redis, "job-iris-1")
    first = job.html_file_id
    assert "Corrected by the instructor." in canvas.stored[first]["content"].decode()

    # An edit while published updates both again.
    await put_edited_html(redis, job.reflow_job_id, "<h1>Week 3</h1><p>Corrected twice.</p>")
    assert await refresh_published(redis, job) == []
    assert "Corrected twice." in canvas.pages["week-3-reading"]["body"]
    assert html_file_due(await get_job(redis, "job-iris-1"))
    await _tick(redis)
    job = await get_job(redis, "job-iris-1")
    assert "Corrected twice." in canvas.stored[job.html_file_id]["content"].decode()


@pytest.mark.asyncio
async def test_unpublishing_takes_the_page_and_the_file_down(redis, canvas):
    job = await _ready(redis, canvas)
    await publish(redis, job, actor=ACTOR)
    await _tick(redis)
    job = await get_job(redis, "job-iris-1")

    assert await withdraw(redis, job, status="awaiting_review", action="unpublish", actor=ACTOR) == []
    job = await get_job(redis, "job-iris-1")
    assert job.status == "awaiting_review" and not html_file_due(job)
    assert canvas.pages["week-3-reading"]["published"] is False
    assert canvas.stored[job.html_file_id]["locked"] is True
    actions = [e["action"] for e in await list_approval_events(redis)]
    assert actions == ["approve", "unpublish"]


@pytest.mark.asyncio
async def test_rejecting_a_draft_leaves_canvas_alone(redis, canvas):
    job = await _ready(redis, canvas)
    await withdraw(redis, job, status="rejected", action="reject", actor=ACTOR)
    assert (await get_job(redis, "job-iris-1")).status == "rejected"
    assert not any(c.startswith(("unpublish:", "lock:")) for c in canvas.calls)
    assert "week-3-reading" in canvas.pages  # kept, as a draft


@pytest.mark.asyncio
async def test_a_file_finished_after_unpublishing_is_unpublished_too(redis, canvas):
    job = await _ready(redis, canvas)
    await publish(redis, job, actor=ACTOR)
    stale = await get_job(redis, "job-iris-1")
    await withdraw(redis, await get_job(redis, "job-iris-1"), status="awaiting_review",
                   action="unpublish", actor=ACTOR)

    await write_html_file(redis, canvas, stale)  # was already under way
    job = await get_job(redis, "job-iris-1")
    assert canvas.stored[job.html_file_id]["locked"] is True


SCHEDULED = {"locked": False, "hidden": True, "unlock_at": "2027-01-20T08:00:00Z",
             "lock_at": "2027-05-30T06:59:59Z", "visibility_level": "course"}


@pytest.mark.asyncio
async def test_the_html_copy_takes_on_its_pdfs_availability(redis, canvas):
    """A copy is available exactly when, and to whom, its PDF is: here a PDF
    shown only with a link, from one date until another."""
    job = await _ready(redis, canvas)
    canvas.availability["f1"] = SCHEDULED
    await publish(redis, job, actor=ACTOR)
    await _tick(redis)
    saved = canvas.stored[(await get_job(redis, "job-iris-1")).html_file_id]
    assert {k: saved[k] for k in SCHEDULED} == SCHEDULED


@pytest.mark.asyncio
async def test_the_copy_of_an_unpublished_pdf_stays_unpublished(redis, canvas):
    job = await _ready(redis, canvas)
    canvas.availability["f1"] = {"locked": True}
    await publish(redis, job, actor=ACTOR)
    await _tick(redis)
    assert canvas.stored[(await get_job(redis, "job-iris-1")).html_file_id]["locked"] is True


@pytest.mark.asyncio
async def test_a_copy_whose_pdf_cannot_be_read_waits_unpublished(redis, canvas):
    job = await _ready(redis, canvas)
    await publish(redis, job, actor=ACTOR)
    del canvas.files["f1"]  # Canvas answers 404 for the PDF
    await _tick(redis)
    saved = canvas.stored[(await get_job(redis, "job-iris-1")).html_file_id]
    assert saved["locked"] is True and saved["folder_id"] is None


@pytest.mark.asyncio
async def test_the_copy_follows_later_changes_to_the_pdf(redis, canvas):
    job = await _ready(redis, canvas)
    await publish(redis, job, actor=ACTOR)
    await _tick(redis)
    job = await get_job(redis, "job-iris-1")
    assert canvas.stored[job.html_file_id]["locked"] is False

    canvas.availability["f1"] = {"locked": True}  # the instructor unpublishes the PDF
    assert await follow_pdf_availability(canvas, job) is True
    assert canvas.stored[job.html_file_id]["locked"] is True
    assert await follow_pdf_availability(canvas, job) is False  # nothing more to change

    canvas.availability["f1"] = SCHEDULED  # ...and later schedules it
    assert await follow_pdf_availability(canvas, job) is True
    assert {k: canvas.stored[job.html_file_id][k] for k in SCHEDULED} == SCHEDULED


@pytest.mark.asyncio
async def test_the_bridge_checks_each_copy_every_ten_minutes_at_most(redis, canvas):
    job = await _ready(redis, canvas)
    await publish(redis, job, actor=ACTOR)
    await _tick(redis)  # writes the copy
    canvas.availability["f1"] = {"locked": True}
    await _tick(redis)  # checks it, and follows the PDF
    job = await get_job(redis, "job-iris-1")
    assert canvas.stored[job.html_file_id]["locked"] is True
    canvas.availability["f1"] = {"locked": False}
    await _tick(redis)  # too soon to check again
    assert canvas.stored[job.html_file_id]["locked"] is True
    assert await claim_availability_check(redis, job) is False
    # The check leaves nothing among the job records that would trip whatever lists them.
    from connector.canvas.admin import usage
    from connector.canvas.state import list_course_jobs

    assert [j.reflow_job_id for j in await list_course_jobs(redis, "c1")] == ["job-iris-1"]
    assert (await usage(redis))["documents"] == 1


@pytest.mark.asyncio
async def test_a_page_canvas_will_not_publish_comes_back_as_a_warning(redis, canvas):
    job = await _ready(redis, canvas)

    async def refuse(course_id, page_ref):
        from connector.canvas.errors import CanvasApiError

        raise CanvasApiError(403, "publish page failed", "locked")

    canvas.publish_page = refuse
    warnings = await publish(redis, job, actor=ACTOR)
    assert len(warnings) == 1 and "did not publish the page" in warnings[0]
    assert (await get_job(redis, "job-iris-1")).status == "published"


@pytest.mark.asyncio
async def test_the_files_overlay_learns_where_the_html_file_is(client, redis_client):
    """Everyone sees a published document's "Accessible HTML" link, pointing
    at its HTML file in Files."""
    await put_job(redis_client, _job(status="published", completed_at=time.time(), html_file_id="555",
                                     canvas_course_id="c1"))
    await put_iris_body(redis_client, "job-iris-1", "<h1>Week 3</h1><p>Intro</p>")
    await put_job(redis_client, _job(reflow_job_id="job-draft", canvas_file_id="f2", canvas_file_name="Draft.pdf",
                                     status="awaiting_review", html_file_id="556", canvas_course_id="c1"))

    shown = client.get("/canvas/panorama/scored_files?course_id=c1").json()["by_filename"]
    assert shown["Week 3 reading.pdf"]["html_file_url"] == "/courses/c1/files/555"
    assert "Draft.pdf" not in shown  # students see published documents only
