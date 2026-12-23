"""Publishing a converted document, and taking it down again.

Publishing puts the accessible version where students look for it, in the
course itself:

* the Canvas page the bridge wrote as a draft is published, with the
  instructor's edits when they made any, and
* a single HTML file with its figures inside it is saved in Files, in the
  original PDF's folder, named after it: ``Week 3 (accessible).html``. Its
  folder gives it the folder's visibility, and it takes on the PDF's own
  settings too (unpublished, hidden, available from or until a date), so
  students see it exactly when they can see the PDF. The bridge checks the
  PDF again every ten minutes and follows any change.

The file is written by the bridge on its next pass (``write_html_file``),
since copying the figures into it takes a Canvas download per figure.
Unpublishing or rejecting puts the page back to a draft and unpublishes the
file, so students see neither until it is published again.

Each Canvas call is separate, so one that fails (a locked page, a full file
quota) does not stop the others. What failed comes back as a warning for the
person who clicked, and the job's own status always changes.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from bs4 import BeautifulSoup
from redis.asyncio import Redis

from ..config import settings
from .alt_formats import html_full_document
from .content import ContentUnavailableError, load_rendered, title_for
from .rendering import RenderedPage, original_link, page_body
from .state import CanvasJob, append_approval_event, get_edited_html, get_job, put_job
from .tenant import ck

logger = logging.getLogger(__name__)

PAGE_NOT_PUBLISHED = (
    "Canvas did not publish the page. Open it in Canvas and publish it there, "
    "or connect Iris to your Canvas account again and publish once more."
)
PAGE_NOT_UNPUBLISHED = "Canvas did not unpublish the page. Unpublish it in Canvas."
FILE_NOT_UNPUBLISHED = (
    "Canvas did not unpublish the accessible HTML file. Unpublish it in Files."
)

# A Canvas file URL, absolute or not: /files/123/... or /courses/1/files/123.
_CANVAS_FILE_ID_RE = re.compile(r"/files/(\d+)(?:[/?#]|$)")


@dataclass(frozen=True)
class Actor:
    """Who did something, for the audit log."""

    user_id: str
    name: str | None = None
    ip: str | None = None
    course_id: str | None = None


async def resolved_document(redis: Redis, job: CanvasJob) -> RenderedPage:
    """The version students get: the instructor's edit when there is one,
    otherwise Iris's document. Raises ``ContentUnavailableError`` before
    Iris has finished."""
    edited = await get_edited_html(redis, job.reflow_job_id)
    if edited:
        return RenderedPage(title=title_for(job), html=edited, lang=job.content_lang or "en")
    return await load_rendered(redis, job)


def original_pdf_path(job: CanvasJob) -> str | None:
    """A path-only link to the original file, which works on any Canvas host."""
    if not job.canvas_course_id or not job.canvas_file_id:
        return None
    return f"/courses/{job.canvas_course_id}/files/{job.canvas_file_id}"


def canvas_page_body(job: CanvasJob, rendered: RenderedPage) -> tuple[str, str]:
    """The Canvas page body for a document, and ``"inline"`` or ``"link"``.

    See ``rendering.page_body``: a document too long for a Canvas page gets
    a page that links to the connector's copy.
    """
    public_base = (settings.lti_public_url or "").rstrip("/")
    return page_body(
        original_link(rendered.html, original_pdf_path(job)),
        title=rendered.title,
        accessible_url=f"{public_base}/canvas/panorama/alt/{job.reflow_job_id}/html",
        original_pdf_url=original_pdf_path(job),
        inline_cap=int(settings.canvas_page_inline_max_chars),
    )


def html_file_name(job: CanvasJob) -> str:
    return f"{title_for(job)} (accessible).html"


def html_file_due(job: CanvasJob) -> bool:
    """Whether the bridge should write this job's HTML file."""
    wanted = job.html_file_wanted_at
    return job.status == "published" and wanted is not None and (job.html_file_made_at or 0) < wanted


def html_file_path(job: CanvasJob) -> str | None:
    """Where the accessible HTML file opens in Canvas, path only."""
    if not job.html_file_id or not job.canvas_course_id:
        return None
    return f"/courses/{job.canvas_course_id}/files/{job.html_file_id}"


def availability_of(meta: dict[str, Any]) -> dict[str, Any]:
    """When and to whom a file is available, from Canvas's file metadata, in
    the form Canvas's "Update file" API takes."""
    out: dict[str, Any] = {
        "locked": bool(meta.get("locked")),
        "hidden": bool(meta.get("hidden")),
        "unlock_at": meta.get("unlock_at") or None,
        "lock_at": meta.get("lock_at") or None,
    }
    if meta.get("visibility_level"):
        out["visibility_level"] = meta["visibility_level"]
    return out


AVAILABILITY_CHECK_SECONDS = 600
# Not under canvas:job:, where every key is a job record.
_AVAILABILITY_CHECKED_KEY = ck("canvas:html-availability-checked:{job_id}")


async def claim_availability_check(redis: Redis, job: CanvasJob) -> bool:
    """Whether the HTML copy's availability is due a check, claiming it: at
    most one check per document every ``AVAILABILITY_CHECK_SECONDS``."""
    key = _AVAILABILITY_CHECKED_KEY.format(job_id=job.reflow_job_id)
    return bool(await redis.set(key, "1", ex=AVAILABILITY_CHECK_SECONDS, nx=True))


async def follow_pdf_availability(canvas: Any, job: CanvasJob) -> bool:
    """Give a published job's HTML copy its PDF's availability again, since
    an instructor may unpublish, hide or schedule the PDF later. True when
    the copy changed."""
    if job.status != "published" or not job.html_file_id:
        return False
    wanted = availability_of(await canvas.get_file_metadata(job.canvas_file_id))
    copy = availability_of(await canvas.get_file_metadata(job.html_file_id))
    if all(copy.get(name) == value for name, value in wanted.items()):
        return False
    await canvas.set_file_availability(job.html_file_id, wanted)
    logger.info("The HTML copy of job %s follows its PDF's availability now: %s", job.reflow_job_id, wanted)
    return True


async def _canvas_for(redis: Redis, job: CanvasJob) -> Any:
    from ..workers.bridge_worker import _canvas_client_for_job

    return await _canvas_client_for_job(redis, job)


def _page_ref(job: CanvasJob) -> str:
    return job.canvas_page_url or job.canvas_page_id or ""


async def _audit(redis: Redis, job: CanvasJob, action: str, actor: Actor, comment: str | None) -> None:
    await append_approval_event(
        redis,
        job_id=job.reflow_job_id,
        action=action,
        actor_user_id=actor.user_id,
        actor_name=actor.name,
        comment=comment,
        actor_ip=actor.ip,
        course_id=actor.course_id or job.canvas_course_id,
    )


async def publish(redis: Redis, job: CanvasJob, *, actor: Actor, comment: str | None = None) -> list[str]:
    """Publish ``job``: its Canvas page now, its HTML file on the bridge's
    next pass. Returns warnings for the person who published."""
    job.status = "published"
    job.html_file_wanted_at = time.time()
    await put_job(redis, job)
    warnings: list[str] = []
    if _page_ref(job):
        try:
            canvas = await _canvas_for(redis, job)
            if await get_edited_html(redis, job.reflow_job_id):
                rendered = await resolved_document(redis, job)
                body, _ = canvas_page_body(job, rendered)
                await canvas.update_page(job.canvas_course_id, _page_ref(job), rendered.title, body, published=True)
            else:
                await canvas.publish_page(job.canvas_course_id, _page_ref(job))
        except Exception:  # the formats are published either way
            logger.exception("Could not publish the Canvas page for job %s", job.reflow_job_id)
            warnings.append(PAGE_NOT_PUBLISHED)
    _close_iris_sessions_later(redis, job)
    await _warm_tagged_pdf(redis, job)
    await _audit(redis, job, "approve", actor, comment)
    logger.info("Job %s published by %s", job.reflow_job_id, actor.user_id)
    return warnings


async def refresh_published(redis: Redis, job: CanvasJob) -> list[str]:
    """After an edit to a published document: bring its Canvas page and HTML
    file up to date."""
    if job.status != "published":
        return []
    job.html_file_wanted_at = time.time()
    await put_job(redis, job)
    if not _page_ref(job):
        return []
    try:
        canvas = await _canvas_for(redis, job)
        rendered = await resolved_document(redis, job)
        body, _ = canvas_page_body(job, rendered)
        await canvas.update_page(job.canvas_course_id, _page_ref(job), rendered.title, body)
    except Exception:  # the edit is saved either way
        logger.exception("Could not update the Canvas page for job %s", job.reflow_job_id)
        return ["Your edit is saved, but Canvas did not update the page. Publish again to retry."]
    return []


async def withdraw(
    redis: Redis, job: CanvasJob, *, status: str, actor: Actor, action: str, comment: str | None = None,
) -> list[str]:
    """Take ``job`` away from students: ``status`` becomes its new status
    (``awaiting_review`` to unpublish, ``rejected`` to reject), its page goes
    back to a draft and its HTML file is unpublished."""
    was_published = job.status == "published"
    job.status = status
    await put_job(redis, job)
    warnings: list[str] = []
    if was_published or job.html_file_id:
        try:
            canvas = await _canvas_for(redis, job)
        except Exception:
            logger.exception("No Canvas client to withdraw job %s", job.reflow_job_id)
            canvas = None
        if canvas is not None and was_published and _page_ref(job):
            try:
                await canvas.unpublish_page(job.canvas_course_id, _page_ref(job))
            except Exception:
                logger.exception("Could not unpublish the Canvas page for job %s", job.reflow_job_id)
                warnings.append(PAGE_NOT_UNPUBLISHED)
        if canvas is not None and job.html_file_id:
            try:
                await canvas.set_file_locked(job.html_file_id, True)
            except Exception:
                logger.exception("Could not unpublish the HTML file for job %s", job.reflow_job_id)
                warnings.append(FILE_NOT_UNPUBLISHED)
    await _audit(redis, job, action, actor, comment)
    logger.info("Job %s: %s by %s", job.reflow_job_id, action, actor.user_id)
    return warnings


def _image_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


async def inline_figures(html: str, canvas: Any, job: CanvasJob) -> str:
    """Replace each figure's Canvas link with the image itself, as a data URI,
    so the file reads the same wherever it is opened. Only the figures the
    bridge uploaded are fetched; a figure that cannot be fetched keeps its
    link."""
    wanted: dict[str, str] = {}
    for url in (job.figure_canvas_urls or {}).values():
        match = _CANVAS_FILE_ID_RE.search(str(url))
        if match:
            wanted[str(url)] = match.group(1)
    if not wanted:
        return html
    soup = BeautifulSoup(html, "html.parser")
    fetched: dict[str, str] = {}
    for img in soup.find_all("img"):
        src = str(img.get("src") or "")
        file_id = wanted.get(src)
        if not file_id:
            continue
        if file_id not in fetched:
            try:
                data = await canvas.download_file(file_id)
            except Exception:  # one missing figure keeps its link
                logger.warning("Could not fetch figure file %s for job %s", file_id, job.reflow_job_id)
                fetched[file_id] = ""
                continue
            kind = _image_type(data)
            fetched[file_id] = f"data:{kind};base64,{base64.b64encode(data).decode('ascii')}" if kind else ""
        if fetched[file_id]:
            img["src"] = fetched[file_id]
    return str(soup)


async def accessible_html_file(redis: Redis, canvas: Any, job: CanvasJob) -> bytes:
    """The single-file HTML version of the published document."""
    rendered = await resolved_document(redis, job)
    body = await inline_figures(original_link(rendered.html, original_pdf_path(job)), canvas, job)
    return html_full_document(RenderedPage(title=rendered.title, html=body, lang=rendered.lang)).encode("utf-8")


async def write_html_file(redis: Redis, canvas: Any, job: CanvasJob) -> None:
    """Save (or replace) the job's HTML file in the original PDF's folder,
    available when and to whom the PDF is.

    Called by the bridge for a published job whose file is out of date
    (``html_file_due``). A failure leaves it due, so the next pass tries
    again.
    """
    wanted = job.html_file_wanted_at
    try:
        content = await accessible_html_file(redis, canvas, job)
    except ContentUnavailableError:
        return
    pdf: dict[str, Any] = {}
    try:
        pdf = await canvas.get_file_metadata(job.canvas_file_id)
    except Exception:  # the file still goes in the course's Files, unpublished
        logger.warning(
            "Could not read file %s; its HTML copy goes to the default folder, unpublished for now",
            job.canvas_file_id,
        )
    folder_id = pdf.get("folder_id")
    result = await canvas.upload_course_file(
        job.canvas_course_id,
        html_file_name(job),
        content,
        content_type="text/html",
        folder_id=str(folder_id) if folder_id else None,
        on_duplicate="overwrite",
    )
    file_id = str(result.get("id") or "")
    # The job may have been unpublished while the file was being written.
    current = await get_job(redis, job.reflow_job_id)
    if current is None:
        return
    current.html_file_id = file_id or current.html_file_id
    current.html_file_made_at = wanted
    await put_job(redis, current)
    if file_id:
        # Unpublished while the PDF's settings are unknown (the next check
        # reads them) or the document is not published.
        availability = availability_of(pdf)
        if not pdf or current.status != "published":
            availability["locked"] = True
        await canvas.set_file_availability(file_id, availability)
    logger.info("Saved %s for job %s (file %s)", html_file_name(job), job.reflow_job_id, file_id)


_background_tasks: set[asyncio.Task[Any]] = set()


def _close_iris_sessions_later(redis: Redis, job: CanvasJob) -> None:
    """With IRIS_CLOSE_SESSIONS_ON_APPROVE, tell Iris a person accepted its
    output, in the background. An edited document is left open: what the
    person accepted was their own correction."""
    if not job.iris_parts or not bool(settings.iris_close_sessions_on_approve):
        return

    async def close() -> None:
        if await get_edited_html(redis, job.reflow_job_id):
            return
        from ..conversion import get_conversion_service
        from .iris_jobs import close_sessions

        await close_sessions(get_conversion_service(), job)

    task = asyncio.create_task(close())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _warm_tagged_pdf(redis: Redis, job: CanvasJob) -> None:
    """Have Iris tag the document now, so the first student who asks for the
    tagged PDF gets it at once. An edited document gets the connector's own
    PDF instead, made when asked for."""
    if await get_edited_html(redis, job.reflow_job_id):
        return
    from .iris_tagged_pdf import warm_tagged_pdf

    warm_tagged_pdf(job)
