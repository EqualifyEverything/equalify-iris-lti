"""Bridge worker: turns finished conversions into draft Canvas pages.

For every job that is not settled yet it uploads any part Iris could not
take earlier, polls each part's session, and when all are ready stores the
stitched document (``canvas.iris_jobs``). Then it copies the figures out of
the source PDF into a course folder and creates or updates an unpublished
Canvas page.

The watcher starts conversions and this worker finishes them, each with its
own retries.
"""

from __future__ import annotations

import asyncio
import logging
import re

from redis.asyncio import Redis

from ..campus.scope import current, using
from ..campus.store import list_campuses
from ..canvas.client import CanvasClient
from ..canvas.content import ContentUnavailableError, load_rendered
from ..canvas.errors import CanvasApiError
from ..canvas.iris_documents import DocumentPrepError
from ..canvas.iris_jobs import (
    acquire_upload_lock,
    complete_job,
    pending_parts,
    poll_parts,
    prepare_document,
    release_upload_lock,
    upload_backoff_active,
    upload_locked,
    upload_pending_parts,
)
from ..canvas.iris_output import figures_from_manifest
from ..canvas.publishing import (
    canvas_page_body,
    claim_availability_check,
    follow_pdf_availability,
    html_file_due,
    original_pdf_path,
    write_html_file,
)
from ..canvas.rendering import RenderedPage
from ..canvas.state import (
    IRIS_FIGURES_ATTEMPTS_KEY,
    IRIS_FIGURES_RETRY_KEY,
    CanvasJob,
    clear_processed,
    get_file_page,
    get_job,
    purge_job,
    put_file_page,
    put_job,
)
from ..canvas.tenant import ck
from ..config import settings
from ..conversion import ConversionError, ConversionService, get_conversion_service
from ..lti.platform_store import (
    get_course_owner,
    get_platform,
    get_platform_for_course,
)

logger = logging.getLogger(__name__)

# Course folder the figures of converted documents are uploaded to. Faculty
# can hide or lock it in Files.
_FIGURE_FOLDER = "Iris Generated Images"
# After an attempt that left figures behind, wait this long, and stop after
# this many attempts (see _resolve_iris_figures).
_FIGURE_RETRY_SECONDS = 15 * 60
_FIGURE_MAX_ATTEMPTS = 4


def _slugify(title: str) -> str:
    """Canvas's page slug for a title, near enough to find the page again
    when the connector has no record of it."""
    s = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return s or "page"


class NoCanvasTokenError(CanvasApiError):
    """No stored Canvas token for the person or the course's owner."""

    def __init__(self, course_id: str) -> None:
        super().__init__(
            401,
            f"no stored Canvas token for course {course_id}: an instructor needs to open "
            "Equalify Iris there and authorize Canvas",
        )


async def canvas_client_for(
    redis: Redis, *, course_id: str, user_id: str | None, platform_id: str | None = None,
) -> CanvasClient:
    """A Canvas client for work in a course, best token first.

    1. ``user_id``'s own OAuth token, when one is stored. Canvas Cloud's REST
       API takes only user tokens, and pages are then written as that person.
    2. The course owner's token (the instructor who connected the course).
    3. ``CANVAS_API_TOKEN``, for a course with no Canvas install on record.

    Raises ``NoCanvasTokenError`` when the course has an install but neither
    person has a stored token.
    """
    from ..canvas.user_oauth import get_user_token

    async def stored(user: str | None) -> bool:
        if not user:
            return False
        try:
            return await get_user_token(redis, platform.platform_id, user) is not None
        except Exception:  # an unreadable token counts as none
            return False

    platform_id = platform_id or (await get_platform_for_course(redis, course_id) if course_id else None)
    platform = await get_platform(redis, platform_id) if platform_id else None
    if platform is None and not current().is_home:
        # CANVAS_API_TOKEN is the home campus's alone.
        raise NoCanvasTokenError(course_id)
    if platform is None:
        if platform_id:
            logger.warning("Course %s names unknown Canvas install %r; using CANVAS_API_TOKEN", course_id, platform_id)
        return CanvasClient()
    if await stored(user_id):
        return CanvasClient.from_user_token(redis, platform, str(user_id))
    owner_id = await get_course_owner(redis, course_id)
    if owner_id != user_id and await stored(owner_id):
        return CanvasClient.from_user_token(redis, platform, str(owner_id))
    raise NoCanvasTokenError(course_id)


async def _canvas_client_for_job(redis, job: CanvasJob) -> CanvasClient:
    """The Canvas client for a job: as its uploader, else the course owner."""
    return await canvas_client_for(
        redis, course_id=job.canvas_course_id, user_id=job.canvas_user_id, platform_id=job.platform_id,
    )


async def start_bridge(
    redis: Redis,
    *,
    shutdown_event: asyncio.Event,
    poll_interval_seconds: int | None = None,
) -> None:
    """Drive unfinished jobs to completion until shutdown, one active campus
    after another, each with its own Iris."""
    interval = poll_interval_seconds or int(settings.iris_poll_seconds)

    while not shutdown_event.is_set():
        try:
            campuses = [c for c in await list_campuses(redis) if c.active]
        except Exception:
            logger.exception("Bridge could not read the campuses")
            campuses = []
        for campus in campuses:
            try:
                async with using(redis, campus):
                    await _tick(redis, get_conversion_service())
            except Exception:
                logger.exception("Bridge tick failed for campus %s", campus.slug)

        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
        except TimeoutError:
            continue


# Job states the bridge works on. A failed job stays here so a part the
# stale-job sweeper gave up on can resume when Iris answers again, and
# page_failed so the page write is retried every tick. Faculty decisions
# (published, rejected, the privacy decision) are never touched.
_BRIDGE_POLLABLE: set[str] = {"processing", "awaiting_review", "failed", "page_failed"}

# Most time one job may take in a tick (polling, figures, the page write).
# A hung request would otherwise hold up every job after it.
_DRIVE_JOB_TIMEOUT_S = 180


async def _tick(redis: Redis, service: ConversionService) -> None:
    """One pass over every unsettled job."""
    cursor = 0
    while True:
        cursor, keys = await redis.scan(cursor=cursor, match=ck("canvas:job:*").format(), count=100)
        for raw_key in keys:
            key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
            job_id = key.rsplit(":", 1)[-1]
            job = await get_job(redis, job_id)
            if job is not None and html_file_due(job):
                await _write_html_file(redis, job)
                continue
            if job is not None and job.status == "published" and job.html_file_id:
                if await claim_availability_check(redis, job):
                    await _follow_pdf_availability(redis, job)
                continue
            if job is None or job.status not in _BRIDGE_POLLABLE:
                continue
            try:
                job_canvas = await _canvas_client_for_job(redis, job)
            except NoCanvasTokenError as exc:
                logger.warning("Bridge: job %s waits: %s", job.reflow_job_id, exc)
                continue
            except Exception:
                logger.exception(
                    "Could not build Canvas client for job %s; will retry next tick",
                    job.reflow_job_id,
                )
                continue
            # Uploads run outside the per-job time cap. Each one waits while
            # Iris rasterizes the part, and cancelling an upload Iris already
            # accepted would leave a session we would then pay for again.
            if pending_parts(job) and (
                job.status == "processing" or (job.status == "failed" and job.iris_stalled_at)
            ):
                try:
                    await _upload_pending(redis, service, job_canvas, job)
                except Exception:
                    logger.exception("Bridge: upload retry failed for %s", job.reflow_job_id)
                    continue
                job = await get_job(redis, job_id)
                if job is None or job.status not in _BRIDGE_POLLABLE or pending_parts(job):
                    continue
            try:
                await asyncio.wait_for(
                    _drive_iris_job(redis, service, job_canvas, job), timeout=_DRIVE_JOB_TIMEOUT_S,
                )
            except TimeoutError:
                logger.warning(
                    "Bridge: job %s exceeded %ss; moving on (will retry next tick)",
                    job.reflow_job_id, _DRIVE_JOB_TIMEOUT_S,
                )
            except Exception:
                logger.exception(
                    "Bridge: job %s failed to drive; moving on", job.reflow_job_id,
                )
        if cursor == 0:
            break


async def _write_html_file(redis: Redis, job: CanvasJob) -> None:
    """Save a published job's HTML file in Files (``publishing``)."""
    try:
        canvas = await _canvas_client_for_job(redis, job)
        await asyncio.wait_for(write_html_file(redis, canvas, job), timeout=_DRIVE_JOB_TIMEOUT_S)
    except Exception:  # tried again on the next tick
        logger.exception("Bridge: could not save the HTML file for job %s", job.reflow_job_id)


async def _follow_pdf_availability(redis: Redis, job: CanvasJob) -> None:
    """Keep a published HTML copy as available as its PDF (``publishing``)."""
    try:
        canvas = await _canvas_client_for_job(redis, job)
        await asyncio.wait_for(follow_pdf_availability(canvas, job), timeout=60)
    except CanvasApiError as exc:
        # A PDF or copy someone deleted, say; checked again later.
        logger.info("Bridge: could not check the HTML copy of job %s (%s)", job.reflow_job_id, exc)
    except Exception:  # checked again later
        logger.exception("Bridge: could not check the HTML copy of job %s", job.reflow_job_id)


async def _write_canvas_page(
    redis: Redis,
    canvas: CanvasClient,
    job: CanvasJob,
    rendered: RenderedPage,
) -> None:
    """Create or update the job's Canvas page (unpublished until faculty
    publish it) and move the job to awaiting_review."""
    page_body, page_mode = canvas_page_body(job, rendered)
    if page_mode == "link":
        logger.warning(
            "Bridge: %s is %d characters, more than a Canvas page takes; its page "
            "links to the connector's copy (job %s)",
            rendered.title, len(rendered.html), job.reflow_job_id,
        )

    # One page per file: update the page made for this file last time, and
    # create one only when there is none. Without a record, Canvas's slug for
    # the title finds a page made earlier.
    page_ref = await get_file_page(redis, job.canvas_course_id, job.canvas_file_id)
    if not page_ref:
        page_ref = _slugify(rendered.title)
    try:
        try:
            page = await canvas.update_page(
                job.canvas_course_id, page_ref, rendered.title, page_body,
            )
        except CanvasApiError as exc:
            if exc.status_code == 404:
                page = await canvas.create_page(
                    job.canvas_course_id,
                    rendered.title,
                    page_body,
                    published=False,
                )
            else:
                raise
        job.canvas_page_id = str(page.get("page_id", ""))
        # The full page URL for links; Canvas's ``url`` field is only the slug.
        job.canvas_page_url = str(page.get("html_url") or page.get("url") or "")
        # Remember the slug so the next conversion updates this page.
        await put_file_page(
            redis,
            job.canvas_course_id,
            job.canvas_file_id,
            str(page.get("url") or job.canvas_page_url),
        )
    except CanvasApiError as exc:
        if exc.status_code in (401, 403):
            # Converted, but Canvas refused the page write (a token without the
            # Pages scope, a locked page, a course restriction). page_failed
            # shows faculty what Canvas said, and the write is retried every
            # tick.
            logger.warning(
                "Canvas page write failed for job %s (page=%s, status=%d): %s. "
                "Canvas said: %s. Marked page_failed; retrying every tick.",
                job.reflow_job_id, page_ref, exc.status_code, exc.message,
                exc.body or "(no response body)",
            )
            job.canvas_page_id = ""
            job.canvas_page_url = ""
            job.status = "page_failed"
            job.error = f"Canvas page write {exc.status_code}: {exc.message}"
            await put_job(redis, job)
            return
        raise

    job.status = "awaiting_review"
    job.error = None
    await put_job(redis, job)


async def _upload_pending(
    redis: Redis, service: ConversionService, canvas: CanvasClient, job: CanvasJob,
) -> None:
    """Upload the parts of ``job`` Iris could not take when it was created.

    Re-downloads the file from Canvas (the connector never stores source
    documents) and checks it is still the document the job was planned
    for: the parts already in Iris were cut from those bytes, and stitching
    them to parts of a different file would be nonsense.
    """
    if await upload_backoff_active(redis):
        return
    # Like the watcher: a course's documents go to Iris only while its owner
    # has accepted the current disclaimer (a new version pauses the parts
    # still to send; they go once the owner accepts).
    from ..canvas.consent_gate import course_owner_consents
    from ..lti.platform_store import get_platform_for_course

    allowed, _owner = await course_owner_consents(
        redis, job.canvas_course_id,
        platform_id=await get_platform_for_course(redis, job.canvas_course_id),
    )
    if not allowed:
        return
    if not await acquire_upload_lock(redis, job.reflow_job_id):
        return  # the watcher (or an earlier tick) is uploading right now
    try:
        fresh = await get_job(redis, job.reflow_job_id)
        if fresh is None or not pending_parts(fresh):
            return
        stalled = fresh.status == "failed" and bool(fresh.iris_stalled_at)
        if fresh.status != "processing" and not stalled:
            return
        job = fresh
        try:
            content = await canvas.download_file(job.canvas_file_id)
        except CanvasApiError as exc:
            if exc.status_code == 404 and await _file_is_gone(canvas, job.canvas_file_id):
                # Deleted in Canvas: nothing left to convert or to show.
                logger.info(
                    "Bridge: canvas file %s is gone; purging job %s (%s)",
                    job.canvas_file_id, job.reflow_job_id, job.canvas_file_name,
                )
                await purge_job(redis, job)
                return
            raise
        import hashlib

        if job.source_sha256 and hashlib.sha256(content).hexdigest() != job.source_sha256:
            # A new version replaced the file mid-conversion. The parts
            # already in Iris were cut from the old bytes and cannot be
            # stitched to new ones, so start over: forget this job and let
            # the watcher convert the file as it is now.
            logger.info(
                "Bridge: file %s changed during conversion; restarting job %s",
                job.canvas_file_id, job.reflow_job_id,
            )
            await clear_processed(redis, job.canvas_course_id, job.canvas_file_id)
            await purge_job(redis, job)
            return
        try:
            prepared = await asyncio.to_thread(prepare_document, content)
        except DocumentPrepError as exc:
            job.status = "failed"
            job.error = str(exc)
            job.iris_stalled_at = None
            await put_job(redis, job)
            return

        def uploaded() -> int:
            return sum(1 for p in job.iris_parts or [] if p.get("session_id"))

        before = uploaded()
        await upload_pending_parts(redis, service, job, prepared.pdf_bytes)
        if stalled and job.status == "failed" and job.iris_stalled_at and uploaded() > before:
            # Iris is back and took a part: the sweeper's verdict was wrong.
            job.status = "processing"
            job.error = None
            job.iris_stalled_at = None
            await put_job(redis, job)
    finally:
        await release_upload_lock(redis, job.reflow_job_id)


async def _file_is_gone(canvas: CanvasClient, file_id: str) -> bool:
    """Only Canvas saying the file does not exist counts (a download can
    also "404" on a file with no download URL, which still exists)."""
    try:
        await canvas.get_file_metadata(file_id)
    except CanvasApiError as exc:
        return exc.status_code == 404
    return False


async def _drive_iris_job(
    redis: Redis,
    service: ConversionService,
    canvas: CanvasClient,
    job: CanvasJob,
) -> None:
    """Move an Iris job one step: poll, complete, then build its page.

    Transitions, by where the job is:
      * parts still in Iris (queued/running)   -> nothing to write yet
      * a part failed, or Iris lost it          -> canvas=failed, with Iris's reason
      * every part ready, document not stored   -> fetch + stitch + store
      * document stored, no Canvas Page yet     -> build the page -> awaiting_review
      * awaiting_review with a page             -> nothing (faculty decide next)

    ``published`` and ``rejected`` are never touched (``_BRIDGE_POLLABLE``).
    """
    # A faculty member who deletes the PDF expects it gone. Only an explicit
    # 404 purges: a network blip or an expired token must never delete
    # anyone's record.
    if job.canvas_file_id:
        try:
            await canvas.get_file_metadata(job.canvas_file_id)
        except CanvasApiError as exc:
            if exc.status_code == 404:
                logger.info(
                    "Bridge: canvas file %s is gone; purging job %s (%s)",
                    job.canvas_file_id, job.reflow_job_id, job.canvas_file_name,
                )
                await purge_job(redis, job)
                return

    if job.status == "awaiting_review" and (job.canvas_page_id or job.canvas_page_url):
        return

    if not job.completed_at:
        # A failure Iris reported is final until someone asks again ("Try
        # again"); only a job the sweeper gave up on while Iris was silent is
        # worth checking on every tick.
        if job.status == "failed" and not job.iris_stalled_at:
            return
        if job.status not in ("processing", "failed"):
            return
        if not job.iris_parts or pending_parts(job) or await upload_locked(redis, job.reflow_job_id):
            return
        try:
            state = await poll_parts(redis, service, job)
        except ConversionError as exc:
            logger.warning("Bridge: could not poll Iris for %s: %s", job.reflow_job_id, exc)
            return
        if state.failed:
            # Lost parts reset alongside stay pending; "Try again" sends them
            # with the failed ones instead of paying for them now.
            if job.status != "failed" or job.error != state.error or job.iris_stalled_at:
                job.status = "failed"
                job.error = state.error
                job.iris_stalled_at = None
                await put_job(redis, job)
                logger.warning("Bridge: Iris job %s failed: %s", job.reflow_job_id, state.error)
            return
        if state.resent:
            return  # lost parts go back to Iris on the next tick
        if job.iris_stalled_at and (state.in_flight or state.finished):
            logger.info("Bridge: Iris is working on %s again; resuming", job.reflow_job_id)
            job.status = "processing"
            job.error = None
            job.iris_stalled_at = None
            await put_job(redis, job)
        if not state.finished:
            return
        if not await complete_job(redis, service, job):
            return

    if job.status not in ("processing", "failed", "page_failed", "awaiting_review"):
        return
    await _resolve_iris_figures(redis, canvas, job)
    try:
        rendered = await load_rendered(redis, job, original_pdf_url=original_pdf_path(job))
    except ContentUnavailableError as exc:
        logger.warning("Bridge: no content for %s yet: %s", job.reflow_job_id, exc.message)
        return
    await _write_canvas_page(redis, canvas, job, rendered)


async def _resolve_iris_figures(redis: Redis, canvas: CanvasClient, job: CanvasJob) -> None:
    """Copy each figure Iris described out of the source PDF into Canvas.

    Iris reads page images and returns no image files, so each ``<img>`` it
    writes is a placeholder naming its page. The pixels come from the PDF
    itself (``pdf_figures.extract_iris_figures``) and are uploaded to the
    course's figure folder. A figure that cannot be matched for certain is
    shown as its description; one whose upload failed is tried again later.
    """
    figures = figures_from_manifest(job.iris_figures)
    urls: dict[str, str] = dict(job.figure_canvas_urls or {})
    unmatched = set(job.iris_figures_unmatched or [])
    todo = [f for f in figures if f.page and f.ref not in urls and f.ref not in unmatched]
    if not todo:
        return
    # An attempt that uploads nothing waits before the next one, and after a
    # few the rest are shown as their descriptions, since every attempt
    # downloads the source again. Any upload that succeeds resets the count,
    # so a document with many figures that keeps hitting the time cap still
    # finishes.
    retry_key = IRIS_FIGURES_RETRY_KEY.format(job_id=job.reflow_job_id)
    if await redis.exists(retry_key):
        return
    attempts_key = IRIS_FIGURES_ATTEMPTS_KEY.format(job_id=job.reflow_job_id)
    attempts = int(await redis.incr(attempts_key))
    await redis.expire(attempts_key, 7 * 86400)
    if attempts > _FIGURE_MAX_ATTEMPTS:
        job.iris_figures_unmatched = sorted(unmatched | {f.ref for f in todo})
        await put_job(redis, job)
        logger.warning(
            "Bridge: giving up on %d figure(s) for job %s after %d attempts; "
            "they show as their descriptions",
            len(todo), job.reflow_job_id, attempts - 1,
        )
        return
    try:
        pdf_bytes = await canvas.download_file(job.canvas_file_id)
    except Exception:  # the page builds without figures
        logger.exception(
            "Bridge: could not fetch the source for figure extraction (job %s)", job.reflow_job_id,
        )
        await redis.set(retry_key, "1", ex=_FIGURE_RETRY_SECONDS)
        return

    from ..canvas.pdf_figures import extract_iris_figures

    wanted_pages = {f.page for f in todo}
    by_page: dict[int, list[tuple[str, bool]]] = {}
    for f in figures:
        if f.page in wanted_pages:
            by_page.setdefault(int(f.page), []).append((f.ref, f.decorative))
    try:
        extracted = await asyncio.to_thread(extract_iris_figures, pdf_bytes, by_page)
    except Exception:  # an unreadable PDF must not block the page forever
        logger.exception("Bridge: figure matching failed for job %s", job.reflow_job_id)
        extracted = {}

    uploaded = 0
    failed = 0
    for f in todo:
        fig = extracted.get(f.ref)
        if fig is None:
            unmatched.add(f.ref)
            continue
        ext = {"image/jpeg": "jpg", "image/gif": "gif"}.get(fig.content_type, "png")
        # Prefixed with the Canvas file id: refs like "p1-1" repeat in every
        # document, and the folder is shared.
        name = f"{job.canvas_file_id}-{f.ref.removeprefix('figures/').rsplit('.', 1)[0]}.{ext}"
        try:
            result = await canvas.upload_course_file(
                job.canvas_course_id, name, fig.image_bytes,
                content_type=fig.content_type, folder_path=_FIGURE_FOLDER,
            )
        except Exception:  # one bad figure shouldn't sink the page
            logger.exception("Bridge: figure upload failed for %s (%s)", job.reflow_job_id, f.ref)
            failed += 1
            continue
        canvas_url = str(result.get("url") or "")
        if not canvas_url:
            failed += 1
        if canvas_url:
            urls[f.ref] = canvas_url
            uploaded += 1
            if uploaded == 1:
                await redis.delete(attempts_key)
            # Saved as it goes, so a tick that hits the time cap resumes here.
            job.figure_canvas_urls = urls
            await put_job(redis, job)
    job.figure_canvas_urls = urls
    job.iris_figures_unmatched = sorted(unmatched)
    await put_job(redis, job)
    if failed and not uploaded:
        await redis.set(retry_key, "1", ex=_FIGURE_RETRY_SECONDS)
    logger.info(
        "Bridge: job %s figures: %d uploaded, %d shown as descriptions, %d already done, "
        "%d to retry",
        job.reflow_job_id, uploaded, len(unmatched), len(urls) - uploaded, failed,
    )
