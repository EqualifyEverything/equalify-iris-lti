"""Canvas watcher: finds the PDFs in a course and starts their conversion.

Where it looks (every CANVAS_POLL_SECONDS, 60 by default):

1. Files and every folder, including the hidden ones editor uploads go to
2. Module items that are files
3. Page bodies, for links to files
4. Discussion and announcement topics: the topic text and the instructor's
   attachments. Replies are not scanned, because their attachments are
   student work.
5. Assignment and quiz descriptions
6. The syllabus

Each new PDF is checked for personal information (``privacy_check``), then
sent to Equalify Iris (``iris_jobs``). The processed set in Redis keeps a
file from being sent twice.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from typing import Any

from redis.asyncio import Redis

from ..campus.scope import current, setting, using
from ..campus.store import list_campuses
from ..canvas.client import CanvasClient
from ..canvas.consent_gate import course_owner_consents
from ..canvas.errors import CanvasApiError
from ..canvas.iris_documents import DocumentPrepError
from ..canvas.iris_jobs import (
    RETRY_HINT,
    acquire_upload_lock,
    estimate_cost_cents,
    failed_job,
    max_pages_per_session,
    new_job,
    pending_parts,
    prepare_document,
    release_upload_lock,
    upload_backoff_active,
    upload_pending_parts,
    upload_throttled,
)
from ..canvas.privacy_check import check_pdf, unreadable_result
from ..canvas.spend_cap import reserve_submission
from ..canvas.state import (
    already_processed,
    forget_requests,
    get_job,
    get_job_for_hash,
    has_recent_iris_activity,
    is_course_enabled,
    mark_processed,
    put_file_alias,
    put_job,
    put_job_for_hash,
    remember_drop_folder_name,
    requested_files,
    start_uploads_since,
)
from ..canvas.tenant import ck
from ..canvas.user_oauth import get_user_token
from ..config import settings
from ..conversion import ConversionService, get_conversion_service
from ..lti.platform import PlatformInstall
from ..lti.platform_store import (
    get_course_owner,
    get_courses_for_platform,
    list_platforms,
)

logger = logging.getLogger(__name__)

# How long before we re-attempt creating a course's drop folder. Long
# enough that a course whose token lacks manage_files isn't retried every
# tick; short enough that a folder someone deleted comes back same-day.
_DROP_FOLDER_RETRY_SECONDS = 6 * 60 * 60


# File ids in HTML, in the link forms Canvas's editor and APIs write:
# /courses/X/files/Y, /files/Y/preview, /files/Y/download, and
# data-api-endpoint=".../files/Y".
_FILE_ID_PATTERNS = [
    re.compile(r"/files/(\d+)(?:[/?#\"\\']|$)"),
    re.compile(r"data-api-endpoint=\"[^\"]*/files/(\d+)\""),
]


def _extract_file_ids_from_html(html: str | None) -> set[str]:
    if not html:
        return set()
    ids: set[str] = set()
    for pattern in _FILE_ID_PATTERNS:
        for match in pattern.finditer(html):
            ids.add(match.group(1))
    return ids


# Iris converts PDFs only.
_CONVERTIBLE_MIMES = {"pdf", "application/pdf"}


def _is_convertible(file_meta: dict[str, Any]) -> bool:
    mime = (file_meta.get("content-type") or file_meta.get("mime_class") or "").lower()
    name = (file_meta.get("display_name") or file_meta.get("filename") or "").lower()
    return mime in _CONVERTIBLE_MIMES or name.endswith(".pdf")


def _watched_courses() -> list[str]:
    raw = settings.canvas_watched_courses or ""
    return [c.strip() for c in str(raw).split(",") if c.strip()]


async def _enumerate_scan_targets(
    redis: Redis,
) -> list[tuple[str, PlatformInstall | None]]:
    """The current campus's courses to scan this pass, as ``(course_id, platform)``.

    Every course the tool has been launched from, under its Canvas install,
    read with the course owner's token. On the home campus,
    ``CANVAS_WATCHED_COURSES`` adds courses read with ``CANVAS_API_TOKEN``
    instead (platform ``None``), unless a launch already registered them.
    """
    targets: list[tuple[str, PlatformInstall | None]] = []
    seen: set[tuple[str, str]] = set()
    for p in await list_platforms(redis):
        for course_id in await get_courses_for_platform(redis, p.platform_id):
            if (p.platform_id, course_id) not in seen:
                seen.add((p.platform_id, course_id))
                targets.append((course_id, p))
    if current().is_home:
        registered = {cid for cid, _ in targets}
        targets.extend((cid, None) for cid in _watched_courses() if cid not in registered)
    return targets


async def _discover_new_uploads(
    canvas: CanvasClient, course_id: str, since: float,
) -> dict[str, dict[str, Any]]:
    """PDFs uploaded to the course's Files at or after ``since``."""
    try:
        rows = await canvas.list_course_pdfs_since(course_id, since)
    except CanvasApiError as exc:
        logger.warning("new uploads listing failed for course %s: %s", course_id, exc)
        return {}
    return {str(f["id"]): f for f in rows if f.get("id") and _is_convertible(f)}


async def _allowed_by_canvas(
    redis: Redis,
    canvas: CanvasClient,
    course_id: str,
    platform: PlatformInstall | None,
) -> bool:
    """Canvas decides where the tool works: skip a course where Canvas does
    not make the app available (see ``connector.lti.availability``). A course named only in
    CANVAS_WATCHED_COURSES has no platform record; an operator chose it, so
    it is not checked."""
    if platform is None:
        return True
    from ..lti.availability import available_in_canvas

    return await available_in_canvas(redis, canvas, course_id, platform)


async def _make_canvas_client(
    redis: Redis,
    platform: PlatformInstall | None,
    course_id: str | None = None,
) -> CanvasClient | None:
    """The Canvas client to scan a course with, or None when there is none.

    A course launched from a Canvas install is read with its owner's token
    (the instructor who connected it), so what the watcher finds and what
    the bridge writes is done as that instructor. Canvas Cloud's REST API
    takes only user tokens, so a course whose owner has no stored token
    waits until an instructor authorizes Canvas there. A course named only
    in ``CANVAS_WATCHED_COURSES`` (no install) uses ``CANVAS_API_TOKEN``.
    """
    if platform is None:
        return CanvasClient()
    if course_id:
        owner_id = await get_course_owner(redis, course_id)
        if owner_id:
            try:
                ut = await get_user_token(redis, platform.platform_id, owner_id)
            except Exception:
                ut = None
            if ut is not None:
                logger.debug(
                    "Watcher scan: course=%s using owner user_token (user_id=%s)",
                    course_id, owner_id,
                )
                return CanvasClient.from_user_token(redis, platform, owner_id)
    logger.warning(
        "Watcher scan: course=%s has no stored owner/user_token; skipped until "
        "an instructor opens the tool there and authorizes Canvas",
        course_id,
    )
    return None


async def start_canvas_watcher(
    redis: Redis,
    *,
    shutdown_event: asyncio.Event,
    poll_interval_seconds: int | None = None,
) -> None:
    interval = poll_interval_seconds or int(settings.canvas_poll_seconds)
    tick = 0

    while not shutdown_event.is_set():
        try:
            campuses = [c for c in await list_campuses(redis, fresh=True) if c.active]
        except Exception:
            logger.exception("Watcher could not read the campuses; skipping tick")
            campuses = []
        for campus in campuses:
            try:
                async with using(redis, campus):
                    await _campus_pass(redis, tick)
            except Exception:
                logger.exception("Watcher pass failed for campus %s", campus.slug)
        tick += 1

        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
        except TimeoutError:
            continue


async def _campus_pass(redis: Redis, tick: int) -> None:
    """One pass over the current campus: scan its courses with its Iris, and
    every few passes its upkeep."""
    # One for all the campus's courses: the connector is a single caller from
    # the conversion service's point of view.
    service = get_conversion_service()

    # Maintenance scans every job, so it runs every few ticks: the stale-job
    # sweep often, the retention purge every few hours.
    stale_every = max(1, int(settings.canvas_stale_sweep_every_ticks))
    retention_every = max(1, int(settings.canvas_retention_sweep_every_ticks))

    try:
        targets = await _enumerate_scan_targets(redis)
    except Exception:
        logger.exception("Failed to enumerate scan targets; skipping this pass")
        targets = []

    for course_id, platform in targets:
        try:
            canvas = await _make_canvas_client(redis, platform, course_id)
        except Exception:
            logger.exception(
                "Cannot build Canvas client for course=%s platform=%s",
                course_id, getattr(platform, "platform_id", None),
            )
            continue
        if canvas is None:
            continue
        if not await _allowed_by_canvas(redis, canvas, course_id, platform):
            continue
        try:
            await _scan_course(
                redis, canvas, service, course_id,
                platform_id=getattr(platform, "platform_id", None),
            )
        except CanvasApiError as exc:
            logger.warning("Canvas scan failed for %s: %s", course_id, exc)
        except Exception:
            logger.exception("Unexpected error scanning course %s", course_id)

    if (tick + 1) % stale_every == 0:
        try:
            swept = await sweep_stale_jobs(redis)
            if swept:
                logger.info("Stale-job sweeper flipped %d job(s) to failed", swept)
        except Exception:
            logger.exception("Stale-job sweep failed")

    if (tick + 1) % retention_every == 0:
        try:
            summary = await _run_retention_sweep(redis)
            if summary["jobs_removed"] or summary["audit_events_removed"]:
                logger.info(
                    "Retention sweep removed %d job(s) and %d audit event(s)",
                    summary["jobs_removed"], summary["audit_events_removed"],
                )
        except Exception:
            logger.exception("Retention sweep failed")


async def _run_retention_sweep(redis: Redis) -> dict[str, int]:
    """Purge old records by the retention settings (in days)."""
    from ..canvas.state import purge_old_canvas_records

    job_days = int(settings.canvas_job_retention_days)
    audit_days = int(settings.canvas_audit_retention_days)
    return await purge_old_canvas_records(
        redis,
        job_retention_seconds=job_days * 86400,
        audit_retention_seconds=audit_days * 86400,
    )


async def sweep_stale_jobs(redis: Redis) -> int:
    """Fail ``processing`` jobs Iris has shown no sign of working on.

    A document Iris lost, or an Iris that went away, would otherwise sit in
    ``processing`` with a spinning dial. A job counts as stale only after an
    hour without Iris activity: a long PDF is several sessions Iris runs a couple at a time,
    so age alone would fail documents waiting their turn. The bridge marks
    activity whenever it sees a part queued or running, and a job waiting to
    upload is left alone while Iris throttles uploads. A failed job stays
    under watch (``iris_stalled_at``) and resumes if Iris answers.

    Returns how many jobs were failed.
    """
    from ..canvas.state import get_job, put_job

    max_age_seconds = int(settings.canvas_stale_job_max_age_seconds)
    cutoff = time.time() - max_age_seconds
    # Waiting because Iris throttled us is not stuck; waiting because Iris
    # is unreachable is, after long enough.
    throttled = await upload_throttled(redis)

    flipped = 0
    cursor = 0
    while True:
        cursor, keys = await redis.scan(
            cursor=cursor, match=ck("canvas:job:*").format(), count=200
        )
        for raw_key in keys:
            key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
            job_id = key.rsplit(":", 1)[-1]
            job = await get_job(redis, job_id)
            if job is None or job.status != "processing" or job.completed_at:
                continue
            # A document the privacy check held started when it was approved.
            approved_at = float((job.privacy_decision or {}).get("at") or 0)
            if max(job.created_at or 0, approved_at) > cutoff:
                continue
            if await has_recent_iris_activity(redis, job_id):
                continue
            if throttled and pending_parts(job):
                continue
            job.status = "failed"
            job.iris_stalled_at = time.time()
            job.error = (
                f"Iris showed no progress on this document for more than "
                f"{max_age_seconds // 60} minutes (it may be down or unreachable). "
                f"{RETRY_HINT}"
            )
            # Only if nothing moved it on since it was read.
            if not await put_job(
                redis, job, only_if={"status": "processing", "completed_at": None},
            ):
                continue
            logger.warning(
                "Stale Iris job %s (file=%s course=%s) flipped to failed",
                job_id, job.canvas_file_name, job.canvas_course_id,
            )
            flipped += 1
        if cursor == 0:
            break
    return flipped


async def _discover_file_ids(canvas: CanvasClient, course_id: str) -> tuple[dict[str, dict], set[str]]:
    """Discover every file id referenced in any course surface.

    Returns (metadata_by_id, html_referenced_ids). The first contains
    files we already have full metadata for (from listings); the second
    is a set of ids found in HTML that we still need to resolve.
    """

    full: dict[str, dict[str, Any]] = {}
    refs: set[str] = set()

    try:
        for f in await canvas.list_course_pdfs(course_id):
            fid = str(f.get("id") or "")
            if fid:
                full[fid] = f
    except CanvasApiError as exc:
        logger.warning("files listing failed: %s", exc)

    # Every folder, hidden ones included (the editor's uploads go there).
    try:
        for folder in await canvas.list_course_folders(course_id):
            try:
                for f in await canvas.list_folder_files(str(folder.get("id"))):
                    fid = str(f.get("id") or "")
                    if fid and fid not in full and _is_convertible(f):
                        full[fid] = f
            except CanvasApiError:
                continue
    except CanvasApiError as exc:
        logger.warning("folder walk failed: %s", exc)

    try:
        for module in await canvas.list_modules(course_id):
            try:
                for item in await canvas.list_module_items(course_id, str(module.get("id"))):
                    if (item.get("type") or "").lower() != "file":
                        continue
                    fid = str(item.get("content_id") or "")
                    if fid and fid not in full:
                        refs.add(fid)
            except CanvasApiError:
                continue
    except CanvasApiError as exc:
        logger.warning("module walk failed: %s", exc)

    try:
        pages = await canvas.list_pages(course_id)
        for p in pages:
            url = p.get("url")
            if not url:
                continue
            try:
                page = await canvas.get_page(course_id, url)
            except CanvasApiError:
                continue
            refs |= _extract_file_ids_from_html(page.get("body"))
    except CanvasApiError as exc:
        logger.warning("pages scan failed: %s", exc)

    # Discussion topics, not replies: replies are mostly student posts, and
    # their attachments are student work the instructor's acceptance of the
    # disclaimer doesn't cover.
    try:
        topics = await canvas.list_discussion_topics(course_id, include_announcements=True)
        for t in topics:
            refs |= _extract_file_ids_from_html(t.get("message"))
            for att in t.get("attachments") or []:
                aid = str(att.get("id") or "")
                if aid:
                    refs.add(aid)
    except CanvasApiError as exc:
        logger.warning("discussions scan failed: %s", exc)

    try:
        for a in await canvas.list_assignments(course_id):
            refs |= _extract_file_ids_from_html(a.get("description"))
    except CanvasApiError as exc:
        logger.warning("assignments scan failed: %s", exc)

    try:
        for q in await canvas.list_quizzes(course_id):
            refs |= _extract_file_ids_from_html(q.get("description"))
    except CanvasApiError as exc:
        logger.warning("quizzes scan failed: %s", exc)

    try:
        syl = await canvas.get_course_syllabus(course_id)
        refs |= _extract_file_ids_from_html(syl.get("syllabus_body"))
    except CanvasApiError as exc:
        logger.warning("syllabus scan failed: %s", exc)

    refs -= set(full.keys())
    return full, refs


async def _discover_drop_folder_files(
    canvas: CanvasClient,
    course_id: str,
    folder_name: str,
    redis: Redis | None = None,
) -> dict[str, dict[str, Any]]:
    """The PDFs in the course's drop folder.

    Faculty copy a PDF into the drop folder to have that one converted, with
    or without course-wide conversion turned on. The folder name matches
    case-insensitively, since faculty retype it, and the name found is kept
    for the review page. A course without the folder gets one, at most once
    per retry window.
    """
    configured = folder_name.strip()
    if not configured:
        return {}
    wanted = {configured.lower()}
    out: dict[str, dict[str, Any]] = {}
    try:
        folders = await canvas.list_course_folders(course_id)
    except CanvasApiError as exc:
        logger.warning("drop-folder lookup failed for course %s: %s", course_id, exc)
        return {}

    found = False
    for folder in folders:
        leaf = str(folder.get("name") or "").strip()
        if leaf.lower() not in wanted:
            continue
        found = True
        if redis is not None:
            await remember_drop_folder_name(redis, course_id, leaf)
        try:
            for f in await canvas.list_folder_files(str(folder.get("id"))):
                fid = str(f.get("id") or "")
                if fid and _is_convertible(f):
                    out[fid] = f
        except CanvasApiError as exc:
            logger.warning(
                "drop-folder listing failed for course %s folder %s: %s",
                course_id, folder.get("id"), exc,
            )

    if not found and redis is not None:
        # Create it so faculty find it. The guard key keeps a course whose
        # token cannot create folders from trying every tick, and brings
        # back a deleted folder after it expires.
        guard = ck("canvas:course:{course_id}:dropfolder-init").format(
            course_id=course_id
        )
        if await redis.set(guard, "1", ex=_DROP_FOLDER_RETRY_SECONDS, nx=True):
            created = await canvas.create_course_folder(course_id, configured)
            if created:
                await remember_drop_folder_name(redis, course_id, configured)
                logger.info(
                    "created drop folder %r in course %s",
                    configured, course_id,
                )
    return out


async def _find_sibling_file_ids(
    canvas: CanvasClient,
    course_id: str,
    content: bytes,
    *,
    exclude_file_id: str,
) -> list[str]:
    """Find other Canvas files in this course with byte-identical content.

    Instructors copy a PDF into the drop folder rather than moving it, so the
    converted file gets a new Canvas id while the copy students open (the one
    linked from a module or page) keeps the old one. Without this, the
    accessible version would attach only to the folder copy, which students
    never see.

    Cost control: Canvas returns ``size`` in file listings, so we only
    download and hash files whose size matches exactly. Byte-identical PDFs
    always have identical sizes, so this is a lossless filter and in practice
    leaves one or two candidates.
    """
    target = hashlib.sha256(content).hexdigest()
    size = len(content)
    siblings: list[str] = []
    try:
        candidates = await canvas.list_course_pdfs(course_id)
    except CanvasApiError as exc:
        logger.warning("sibling lookup failed for course %s: %s", course_id, exc)
        return []

    for f in candidates:
        fid = str(f.get("id") or "")
        if not fid or fid == exclude_file_id:
            continue
        if int(f.get("size") or -1) != size:
            continue
        try:
            other = await canvas.download_file(fid)
        except Exception:  # one unreadable file shouldn't stop the rest
            logger.debug("sibling hash: could not read file %s", fid)
            continue
        if hashlib.sha256(other).hexdigest() == target:
            siblings.append(fid)
    return siblings


async def _resolve_refs(canvas: CanvasClient, refs: set[str]) -> dict[str, dict[str, Any]]:
    """Resolve a set of file ids to PDF metadata. Non-PDFs are dropped."""
    out: dict[str, dict[str, Any]] = {}
    for fid in refs:
        try:
            meta = await canvas.get_file_metadata(fid)
        except CanvasApiError:
            continue
        if _is_convertible(meta):
            out[fid] = meta
    return out


async def _scan_course(
    redis: Redis,
    canvas: CanvasClient,
    service: ConversionService,
    course_id: str,
    *,
    platform_id: str | None = None,
) -> None:
    # Background conversions act for the course owner (whose Canvas token
    # the watcher reads with), so they wait until the owner has accepted
    # the current disclaimer. Until then nothing is marked processed, so
    # the course picks up where it left off once they accept.
    if not await _owner_consent_current(redis, course_id, platform_id=platform_id):
        return

    # The drop folder is always watched. It is the per-document opt-in, and
    # the way to try the tool on one file before turning it on for a course.
    drop_folder = str(settings.canvas_drop_folder_name or "")
    dropped = await _discover_drop_folder_files(
        canvas, course_id, drop_folder, redis,
    )

    # Course-wide scanning waits until someone turns it on for the course.
    require_optin = bool(setting("canvas_require_course_optin"))
    course_enabled = (not require_optin) or await is_course_enabled(redis, course_id)

    if course_enabled:
        full, refs = await _discover_file_ids(canvas, course_id)
        resolved = await _resolve_refs(canvas, refs)
        all_pdfs = {**full, **resolved, **dropped}
    elif bool(setting("canvas_convert_new_uploads")):
        # Every PDF uploaded since the watcher first worked in this course,
        # wherever in Files it went. What was there before is left alone.
        since = await start_uploads_since(redis, course_id)
        fresh = await _discover_new_uploads(canvas, course_id, since)
        all_pdfs = {**fresh, **dropped}
    else:
        all_pdfs = dict(dropped)
        if dropped:
            logger.info(
                "course %s is not opted in; converting %d drop-folder file(s) only",
                course_id, len(dropped),
            )

    # PDFs an instructor picked on the course page, wherever they are.
    requested = await requested_files(redis, course_id)
    if requested:
        picked = await _resolve_refs(canvas, requested - set(all_pdfs))
        await forget_requests(redis, course_id, requested - set(all_pdfs) - set(picked))
        all_pdfs = {**all_pdfs, **picked}

    if not all_pdfs:
        logger.debug(
            "nothing to convert in course %s (opted_in=%s, drop_folder=%r)",
            course_id, course_enabled, drop_folder,
        )
        return

    new_count = 0
    for file_id, f in all_pdfs.items():
        if await already_processed(redis, course_id, file_id):
            continue
        # Iris asked us to slow down, or is unreachable. Leave the rest of
        # the course's files for a later tick rather than make jobs Iris
        # will not take yet.
        if await upload_backoff_active(redis):
            logger.info(
                "Iris uploads are paused; leaving remaining files in course %s for a later tick",
                course_id,
            )
            break

        filename = f.get("display_name") or f.get("filename") or f"file-{file_id}.pdf"
        # Canvas names the uploader only to admin tokens. Without it the
        # course owner (whose token runs the scan) is recorded, so the bridge
        # has a user token to write the page with.
        uploader = str(f.get("user_id") or f.get("uploaded_by") or "")
        if not uploader:
            try:
                owner = await get_course_owner(redis, course_id)
                if owner:
                    uploader = str(owner)
                    logger.debug(
                        "Watcher: file %s/%s has no uploader id; using "
                        "course owner %s as canvas_user_id for routing",
                        course_id, file_id, uploader,
                    )
            except Exception:
                logger.exception(
                    "Watcher: get_course_owner failed for %s; submitting "
                    "job with empty canvas_user_id (the bridge uses the "
                    "course owner's token)",
                    course_id,
                )

        try:
            content = await canvas.download_file(file_id)
        except Exception:
            logger.exception("Failed to download file %s/%s", course_id, file_id)
            continue

        # The same bytes already have a job in this course (a copy in the
        # drop folder, say): point this file at it instead of paying again.
        content_sha = hashlib.sha256(content).hexdigest()
        prior_job = await get_job_for_hash(redis, course_id, content_sha)
        prior = await get_job(redis, prior_job) if prior_job else None
        # Only a live job is worth pointing at. One that failed without
        # producing anything is converted again, which is also how uploading
        # a file again retries it. One the sweeper marked stalled is still
        # live: it resumes when Iris answers.
        dead = (
            prior is not None
            and prior.status == "failed"
            and not prior.completed_at
            and not prior.iris_stalled_at
        )
        if prior is not None and not dead:
            logger.info(
                "Watcher: file %s/%s has the same content as job %s; aliasing it",
                course_id, file_id, prior_job,
            )
            await put_file_alias(redis, course_id, file_id, prior.reflow_job_id)
            await mark_processed(redis, course_id, file_id)
            continue

        # A file that cannot be converted (password-protected, not a PDF,
        # longer than IRIS_MAX_DOCUMENT_PAGES) gets a failed job that says
        # why, so faculty see the reason on the file.
        try:
            prepared = await asyncio.to_thread(prepare_document, content)
        except DocumentPrepError as exc:
            logger.info("Not converting %s/%s (%s): %s", course_id, file_id, filename, exc)
            await put_job(redis, failed_job(
                course_id=course_id, file_id=file_id, filename=filename,
                uploader=uploader, platform_id=platform_id, error=str(exc),
                sha256=content_sha,
            ))
            await mark_processed(redis, course_id, file_id)
            continue

        privacy = None
        if setting("privacy_check"):
            try:
                privacy = await asyncio.to_thread(check_pdf, prepared.pdf_bytes)
            except Exception:
                # Fail closed: a document the check could not read waits for
                # an instructor like one it found something in.
                logger.exception("Privacy check failed on %s/%s; holding it", course_id, file_id)
                privacy = unreadable_result(prepared.page_count)
        held = privacy is not None and privacy.hold

        # The spend cap charges the estimate now and refunds it if the course
        # is over its cap. A held document is charged when it is approved.
        estimate = estimate_cost_cents(prepared.page_count)
        if not held:
            allowed, spend_info = await reserve_submission(
                redis, course_id, estimate_cents=estimate,
            )
            if not allowed:
                logger.warning(
                    "Skipping submission: course %s would exceed monthly spend cap "
                    "(spend=%d cents, cap=%d cents, this document ~%d cents)",
                    course_id, spend_info["spend_after_cents"], spend_info["cap_cents"],
                    estimate,
                )
                # Marked processed so it is not retried every tick. Raising the
                # cap and clearing the course's processed set retries it.
                await mark_processed(redis, course_id, file_id)
                continue

        max_pages = await max_pages_per_session(service)
        job = new_job(
            course_id=course_id, file_id=file_id, filename=filename,
            uploader=uploader, platform_id=platform_id,
            prepared=prepared, max_pages=max_pages,
            reserved_cents=None if held else estimate,
            held=held,
            privacy_check=privacy.to_dict() if privacy is not None else None,
        )
        # The job exists before any upload, and the file is marked processed
        # with it: from here the bridge owns the document and finishes or
        # retries the uploads.
        await put_job(redis, job)
        await mark_processed(redis, course_id, file_id)
        await put_job_for_hash(redis, course_id, content_sha, job.reflow_job_id)

        if held and privacy is not None:
            logger.info(
                "Holding %s/%s (%s) for a privacy decision: %s",
                course_id, file_id, filename, privacy.summary(),
            )
        else:
            logger.info(
                "Submitting new document to Iris: course=%s file=%s name=%s pages=%d parts=%d",
                course_id, file_id, filename, prepared.page_count, len(job.iris_parts or []),
            )
            if await acquire_upload_lock(redis, job.reflow_job_id):
                try:
                    await upload_pending_parts(redis, service, job, prepared.pdf_bytes)
                except Exception:  # the bridge retries pending parts
                    logger.exception("Iris upload failed for %s/%s", course_id, file_id)
                finally:
                    await release_upload_lock(redis, job.reflow_job_id)

        # Point every byte-identical copy in the course at this job, so the
        # accessible version shows on the copy students open too. A failure
        # here only costs that, so it must not stop the scan.
        try:
            siblings = await _find_sibling_file_ids(
                canvas, course_id, content, exclude_file_id=file_id,
            )
            for sib in siblings:
                await put_file_alias(redis, course_id, sib, job.reflow_job_id)
                await mark_processed(redis, course_id, sib)
            if siblings:
                logger.info(
                    "Watcher: aliased %d identical cop%s of %s to job %s "
                    "(course %s)",
                    len(siblings), "y" if len(siblings) == 1 else "ies",
                    filename, job.reflow_job_id, course_id,
                )
        except Exception:
            logger.exception(
                "Watcher: sibling aliasing failed for %s/%s", course_id, file_id,
            )

        new_count += 1

    if requested:
        handled = {fid for fid in requested if await already_processed(redis, course_id, fid)}
        await forget_requests(redis, course_id, handled)

    if new_count:
        logger.info("Course %s scan: %d new document(s) submitted (%d total discovered)",
                    course_id, new_count, len(all_pdfs))
    else:
        logger.debug("Course %s scan: 0 new (%d already known)", course_id, len(all_pdfs))


_consent_wait_noted: set[str] = set()


async def _owner_consent_current(
    redis: Redis, course_id: str, *, platform_id: str | None = None,
) -> bool:
    """True when background conversion may run for this course (see
    :mod:`connector.canvas.consent_gate`). Logs once per course while it
    waits."""
    try:
        allowed, owner = await course_owner_consents(redis, course_id, platform_id=platform_id)
    except Exception:  # fail closed: no evidence of agreement
        logger.exception("Watcher: could not check consent for course %s", course_id)
        return False
    if allowed:
        _consent_wait_noted.discard(course_id)
        return True
    if course_id not in _consent_wait_noted:
        _consent_wait_noted.add(course_id)
        if owner:
            logger.info(
                "Watcher: not converting course %s until its owner (%s) accepts the "
                "current disclaimer at their next launch",
                course_id, owner,
            )
        else:
            logger.info(
                "Watcher: not converting course %s: nobody has accepted the disclaimer "
                "and connected the course to Canvas yet",
                course_id,
            )
    return False
