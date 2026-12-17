"""The instructor's pages: the course's PDFs and where each stands, the
side-by-side review of one document, and the course's conversion switch.

Mounted at ``/canvas/review``. The LTI launch sends course staff here with a
session cookie; everything here is for staff who have accepted the current
disclaimer, and every change also needs the session's CSRF token and a
request from Canvas or the connector's own pages.
"""

from __future__ import annotations

import html as _html
import json as _json
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Cookie, Depends, File, Header, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from redis.asyncio import Redis

from ..campus.scope import current, setting
from ..canvas.disclaimer import DISCLAIMER_FIRST, disclaimer_url, has_accepted
from ..canvas.publishing import Actor, publish, withdraw
from ..canvas.state import (
    clear_processed,
    get_consent,
    get_course_optin,
    get_drop_folder_name,
    get_file_alias,
    get_job,
    get_uploads_since,
    is_course_enabled,
    list_course_jobs,
    needs_consent,
    request_conversion,
    requested_files,
    set_course_enabled,
)
from ..canvas.tenant import ck
from ..config import settings
from ..dependencies import get_redis_client
from ..lti.routes import SESSION_COOKIE
from ..lti.session import SessionPayload, open_session
from ..origins import require_trusted_origin
from ..utils.rate_limit import enforce_rate_limit

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/canvas/review", tags=["canvas-review"])

_TEMPLATE_DIR = Path(__file__).parent.parent / "web" / "canvas_review"


async def _require_session(
    redis: Redis,
    cookie: str | None,
) -> SessionPayload:
    if not cookie:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="No LTI session")
    session = await open_session(redis, cookie)
    if session is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired")
    return session


_STAFF_ONLY = (
    "Equalify Iris is for course staff. Published accessible versions appear next to the "
    "original documents in the course."
)

_NO_COURSE = "Open Equalify Iris from a course in Canvas to work with its documents."

_STAFF_ONLY_PAGE = (
    "<!doctype html><html lang='en'><head><meta charset='utf-8'><title>Equalify Iris</title></head>"
    "<body style='font-family:system-ui;padding:2rem;max-width:40rem;'>"
    "<h1>Equalify Iris is for your instructors</h1>"
    "<p>When they publish an accessible version of a document, you&rsquo;ll see it next to "
    "the original document: in Files, in Modules and wherever the document is linked in the "
    "course.</p></body></html>"
)


async def _require_reviewer(redis: Redis, cookie: str | None) -> SessionPayload:
    """A session that may use these screens and their data: course staff who
    have accepted the current Iris disclaimer. Students get the published
    versions in Files instead."""
    session = await _require_session(redis, cookie)
    if not session.course_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_NO_COURSE)
    if not _is_instructor(session):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_STAFF_ONLY)
    if not await has_accepted(redis, session.user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=DISCLAIMER_FIRST)
    return session


async def _reviewer_page(request: Request, redis: Redis, cookie: str | None) -> SessionPayload | Response:
    """``_require_reviewer`` for the HTML screens: a session with no course
    (from Admin > Equalify Iris) goes to the admin page, a student gets a
    short note, and staff who have not accepted the disclaimer are sent to it
    and come back here once they have."""
    session = await _require_session(redis, cookie)
    if not session.course_id:
        return RedirectResponse("/canvas/admin", status_code=status.HTTP_303_SEE_OTHER)
    if not _is_instructor(session):
        return HTMLResponse(_STAFF_ONLY_PAGE, status_code=status.HTTP_403_FORBIDDEN)
    if not await has_accepted(redis, session.user_id):
        here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(disclaimer_url(here), status_code=status.HTTP_303_SEE_OTHER)
    return session


def _framed(response: Response) -> Response:
    """Only Canvas may frame the review screens (they publish and switch
    things on with a click, which another site must not be able to trick
    a signed-in instructor into)."""
    from ..origins import frame_ancestors

    response.headers["Content-Security-Policy"] = f"frame-ancestors {' '.join(frame_ancestors())}"
    return response


def _course_for(session: SessionPayload, course_id: str | None) -> str:
    """The course a request is about, which is always the session's own.

    A launch proves membership (and role) in one course only, so a
    ``course_id`` naming any other is refused rather than served.
    """
    if course_id and str(course_id) != str(session.course_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This page belongs to a different course. Open the tool from that course in Canvas.",
        )
    return session.course_id


def _html_text(value: Any) -> str:
    return _html.escape(str(value or ""), quote=True)


def _js_text(value: Any) -> str:
    """Contents for a double-quoted JavaScript string inside a <script>."""
    text = _json.dumps(str(value or ""))[1:-1]
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _fill(template: str, *, html: dict[str, Any] | None = None, js: dict[str, Any] | None = None) -> str:
    """Fill ``{{ name }}`` placeholders, escaped for where each one sits:
    ``html`` for text and attribute values, ``js`` for string literals."""
    for key, value in (html or {}).items():
        template = template.replace("{{ " + key + " }}", _html_text(value))
    for key, value in (js or {}).items():
        template = template.replace("{{ " + key + " }}", _js_text(value))
    return template


@router.get("", response_class=HTMLResponse)
async def review_index(
    request: Request,
    course_id: str | None = None,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> Response:
    """The course page: every PDF in the course and where it stands."""

    got = await _reviewer_page(request, redis, iris_lti_session)
    if not isinstance(got, SessionPayload):
        return got
    session = got
    target_course = _course_for(session, course_id)
    from ..canvas.admin import may_administer
    from .canvas_panorama import _csrf_token_for

    admin_link = await may_administer(
        redis, root_admin=session.root_admin, canvas_user_id=session.canvas_user_id, login_id=session.login_id,
    )
    body = _fill(
        _load_template("index.html"),
        html={
            "user_name": session.user_name or "Instructor",
            "csrf_token": _csrf_token_for(iris_lti_session or ""),
        },
        js={"course_id": target_course, "is_admin": "1" if admin_link else ""},
    )
    return _framed(HTMLResponse(body))


# What the list screen shows: whether a document needs you, is converting,
# is done, or went wrong. The raw status stays in the payload.
_BUCKET: dict[str, str] = {
    "awaiting_approval": "needs_you",
    "awaiting_review": "needs_you",
    "processing": "converting",
    "published": "done",
    "page_failed": "attention",
    "failed": "attention",
    "rejected": "attention",
    "denied": "attention",
}

# Lower wins when one Canvas file has several jobs (it was sent again), so
# a dead job never hides a live one.
_RANK: dict[str, int] = {
    "published": 0,
    "awaiting_review": 1,
    "awaiting_approval": 1,
    "processing": 2,
    "page_failed": 5,
    "denied": 7,
    "rejected": 8,
    "failed": 9,
}

# What the reader should meet first: their own outstanding decisions, then
# anything that went wrong, then work in flight, then finished documents.
_DISPLAY_ORDER: dict[str, int] = {
    "needs_you": 0,
    "attention": 1,
    "converting": 2,
    "not_converted": 3,
    "done": 4,
}

# Reasons in plain words. The raw ``error`` is written for operators.
_REASON: dict[str, str] = {
    "page_failed": (
        "Converted successfully, but the Canvas page could not be written. "
        "The page may be locked or in a locked module."
    ),
    "rejected": "You declined this document. It was not published.",
    "denied": "You chose not to send this document to Iris after the privacy check.",
}


@router.get("/api/files")
async def api_files(
    course_id: str | None = None,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> JSONResponse:
    """Every document in the course and where it stands: one row per Canvas
    file (the best job wins, ``_RANK``), and the PDFs not converted yet."""

    session = await _require_reviewer(redis, iris_lti_session)
    target_course = _course_for(session, course_id)

    best: dict[str, Any] = {}
    for job in await list_course_jobs(redis, target_course):
        fid = str(job.canvas_file_id or "")
        if not fid:
            continue
        current = best.get(fid)
        rank = (_RANK.get(str(job.status), 7), -float(job.created_at or 0))
        if current is None or rank < current[0]:
            best[fid] = (rank, job)

    can_retry = _is_instructor(session)
    rows = []
    for fid, (_, job) in best.items():
        raw_status = str(job.status)
        bucket = _BUCKET.get(raw_status, "converting")
        reason = _REASON.get(raw_status)
        if bucket == "attention" and reason is None:
            reason = (
                job.error
                or "Conversion did not finish. Re-upload the file to try again."
            )
        rows.append(
            {
                "canvas_file_id": fid,
                "reflow_job_id": job.reflow_job_id,
                "filename": job.canvas_file_name,
                "status": raw_status,
                "bucket": bucket,
                "reason": reason,
                "created_at": job.created_at,
                "canvas_page_url": job.canvas_page_url,
                # Only rows in ``needs_you`` carry an action URL; the
                # front end uses its absence to render plain text instead
                # of a button, so nothing looks clickable that isn't.
                "action_url": (
                    f"/canvas/review/{job.reflow_job_id}/pii"
                    if raw_status == "awaiting_approval"
                    else f"/canvas/review/{job.reflow_job_id}"
                    if raw_status == "awaiting_review"
                    else None
                ),
                # A document that did not convert can be sent again by an
                # instructor ("Try again"; see the retry route below), and
                # its file replaced with a new version (see replace).
                "can_retry": can_retry and raw_status == "failed",
                "can_replace": can_retry and raw_status in REPLACEABLE,
            }
        )

    # The course's other PDFs, which instructors can pick to convert. A
    # copy of a converted file is represented by that file's row.
    pdfs = await _course_pdfs(redis, session)
    requested = await requested_files(redis, target_course)
    for pdf in pdfs or []:
        fid = pdf["id"]
        if fid in best or await get_file_alias(redis, target_course, fid):
            continue
        queued = fid in requested
        rows.append({
            "canvas_file_id": fid,
            "reflow_job_id": None,
            "filename": pdf["name"],
            "status": "queued" if queued else "not_converted",
            "bucket": "converting" if queued else "not_converted",
            "reason": None,
            "created_at": pdf["updated_at"],
            "canvas_page_url": None,
            "action_url": None,
            "can_retry": False,
            "can_convert": can_retry and not queued,
        })

    # Display order is not the dedupe ranking. ``_RANK`` decides which job
    # best represents a file; this decides what the reader sees first, and
    # that is whatever is waiting on them, then whatever is broken.
    rows.sort(key=lambda r: (_DISPLAY_ORDER.get(r["bucket"], 9), r["filename"].lower()))
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["bucket"]] = counts.get(r["bucket"], 0) + 1
    return JSONResponse({
        "course_id": target_course,
        "files": rows,
        "counts": counts,
        "canvas_error": None if pdfs is not None else _NO_CANVAS_LIST,
    })


_PDF_LIST_KEY = ck("canvas:course:{course_id}:pdf-list")
_PDF_LIST_SECONDS = 60
_NO_CANVAS_LIST = (
    "Iris could not list this course's PDFs in Canvas, so only the documents it "
    "already knows about are shown. Connect Iris to your Canvas account to see "
    "every PDF and pick ones to convert."
)


def _epoch(stamp: Any) -> float:
    from datetime import UTC, datetime

    try:
        parsed = datetime.fromisoformat(str(stamp or "").replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()


async def _course_pdfs(redis: Redis, session: SessionPayload, *, fresh: bool = False) -> list[dict[str, Any]] | None:
    """The PDFs in the session's course, as ``{"id", "name", "updated_at"}``,
    read from Canvas with the instructor's token and kept for a minute.
    None when Canvas could not be asked."""
    key = _PDF_LIST_KEY.format(course_id=session.course_id)
    if not fresh:
        kept = await redis.get(key)
        if kept:
            return _json.loads(kept)
    from ..workers.bridge_worker import canvas_client_for

    try:
        canvas = await canvas_client_for(redis, course_id=session.course_id, user_id=session.user_id)
        files = await canvas.list_course_pdfs(session.course_id)
    except Exception as exc:  # the page still shows what Iris knows
        logger.warning("Could not list the PDFs in course %s: %s", session.course_id, exc)
        return None
    rows = [
        {
            "id": str(f["id"]),
            "name": str(f.get("display_name") or f.get("filename") or f"File {f['id']}"),
            "updated_at": _epoch(f.get("updated_at") or f.get("created_at")),
        }
        for f in files
        if f.get("id") and (
            str(f.get("content-type") or "").lower() == "application/pdf"
            or str(f.get("display_name") or f.get("filename") or "").lower().endswith(".pdf")
        )
    ]
    await redis.set(key, _json.dumps(rows), ex=_PDF_LIST_SECONDS)
    return rows


@router.post("/api/convert")
async def api_convert(
    payload: dict[str, Any],
    request: Request,
    course_id: str | None = None,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    """Convert the PDFs an instructor picked: ``{"file_ids": [...]}``.

    Only PDFs in this course's Files are taken. One that did not convert
    before is sent again; one with no conversion yet goes to the watcher,
    which converts it on its next pass (privacy check and spend cap as for
    any other document). Anything already converted or on its way is left
    alone.
    """
    from ..canvas.iris_jobs import requeue_job
    from .canvas_panorama import _lookup_job_for_file

    session = await _require_reviewer(redis, iris_lti_session)
    target_course = _course_for(session, course_id)
    _require_instructor_action(session, iris_lti_session, csrf_token, request)
    _require_active()
    if needs_consent(await get_consent(redis, session.user_id)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Review and accept the updated disclaimer before converting documents.",
        )
    await enforce_rate_limit(redis, bucket="review_convert", actor=session.user_id, limit=20, window_seconds=60)

    wanted = list(dict.fromkeys(str(x).strip() for x in (payload.get("file_ids") or [])))
    if not wanted or len(wanted) > 200 or not all(x.isdigit() for x in wanted):
        raise HTTPException(status_code=400, detail="Send between 1 and 200 Canvas file ids.")
    pdfs = await _course_pdfs(redis, session)
    if pdfs is not None and not set(wanted) <= {p["id"] for p in pdfs}:
        pdfs = await _course_pdfs(redis, session, fresh=True)  # uploaded in the last minute
    if pdfs is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_NO_CANVAS_LIST)
    in_course = {p["id"] for p in pdfs}

    queued: list[str] = []
    skipped: list[dict[str, str]] = []
    new: list[str] = []
    for fid in wanted:
        if fid not in in_course:
            skipped.append({"file_id": fid, "reason": "Not a PDF in this course."})
            continue
        job_id = await _lookup_job_for_file(redis, target_course, fid)
        job = await get_job(redis, job_id) if job_id else None
        if job is None:
            await clear_processed(redis, target_course, fid)
            new.append(fid)
            queued.append(fid)
        elif job.status == "failed":
            result = await requeue_job(redis, job)
            if result.outcome == "over_budget":
                skipped.append({"file_id": fid, "reason": result.message})
            else:
                queued.append(fid)
        else:
            skipped.append({"file_id": fid, "reason": "Already converted or on its way."})
    await request_conversion(redis, target_course, new)
    logger.info(
        "Course %s: %d PDF(s) picked for conversion by %s (%d skipped)",
        target_course, len(queued), session.user_id, len(skipped),
    )
    count = len(queued)
    message = (
        f"Sending {count} PDF{'' if count == 1 else 's'} to Iris. "
        "They show as Converting within a couple of minutes."
        if count else "Nothing was sent."
    )
    return JSONResponse({"ok": True, "queued": queued, "skipped": skipped, "message": message})


@router.get("/{job_id}", response_class=HTMLResponse)
async def review_one(
    job_id: str,
    request: Request,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> Response:
    """Side-by-side review screen for a single document."""

    got = await _reviewer_page(request, redis, iris_lti_session)
    if not isinstance(got, SessionPayload):
        return got
    session = got
    job = await get_job(redis, job_id)
    if job is None or job.canvas_course_id != session.course_id:
        raise HTTPException(status_code=404, detail="Unknown job")
    from .canvas_panorama import _csrf_token_for

    body = _fill(
        _load_template("one.html"),
        # A Canvas file name is whatever its uploader typed: escape it.
        html={
            "filename": job.canvas_file_name,
            "csrf_token": _csrf_token_for(iris_lti_session or ""),
        },
        js={
            "job_id": job.reflow_job_id,
            "canvas_page_url": job.canvas_page_url or "",
            "canvas_course_id": job.canvas_course_id,
        },
    )
    return _framed(HTMLResponse(body))


@router.get("/{job_id}/notes")
async def review_notes(
    job_id: str,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> JSONResponse:
    """What the conversion said about its own output, for the review screen.

    Iris reports pages it could not extract, pages that failed its accuracy
    check, and issues its reviewer left open. Those are exactly the places
    a reviewer should look before approving, so they are shown above the
    side-by-side view.
    """
    from ..canvas.iris_notes import notes_for_job

    session = await _require_reviewer(redis, iris_lti_session)
    job = await get_job(redis, job_id)
    if job is None or job.canvas_course_id != session.course_id:
        raise HTTPException(status_code=404, detail="Unknown job")
    return JSONResponse({
        "job_id": job_id,
        "notes": notes_for_job(job),
    })


@router.get("/{job_id}/pdf")
async def review_pdf_proxy(
    job_id: str,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> Response:
    """The original PDF, from the connector's origin: Canvas won't let
    another origin frame its file viewer."""
    session = await _require_reviewer(redis, iris_lti_session)
    job = await get_job(redis, job_id)
    if job is None or job.canvas_course_id != session.course_id:
        raise HTTPException(status_code=404, detail="Unknown job")

    from ..workers.bridge_worker import _canvas_client_for_job

    try:
        client = await _canvas_client_for_job(redis, job)
        pdf_bytes = await client.download_file(job.canvas_file_id)
    except Exception as exc:
        logger.warning(
            "PDF proxy failed for job %s (file %s): %s",
            job_id, job.canvas_file_id, exc,
        )
        raise HTTPException(
            status_code=502, detail="Could not fetch source PDF from Canvas"
        ) from exc

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            # ``inline`` keeps the browser's PDF viewer in-iframe; without
            # it, some browsers default to download for proxied PDFs.
            "Content-Disposition": f'inline; filename="{job.canvas_file_name}"',
        },
    )


@router.get("/{job_id}/canvas-page", response_class=HTMLResponse)
async def review_canvas_page_proxy(
    job_id: str,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> HTMLResponse:
    """Same-origin render of the live Canvas Page body.

    Shows the page as Canvas has it, edits made in Canvas included, in a
    plain HTML shell without Canvas's navigation. Canvas won't let another
    origin frame its pages, so the review screen frames this instead; the
    images in the body still load from Canvas.
    """
    session = await _require_reviewer(redis, iris_lti_session)
    job = await get_job(redis, job_id)
    if job is None or job.canvas_course_id != session.course_id:
        raise HTTPException(status_code=404, detail="Unknown job")
    if not job.canvas_page_url:
        return HTMLResponse(
            "<p style='font-family:system-ui;padding:1rem;color:#555;'>"
            "This Canvas Page hasn't been published yet. The accessible "
            "preview on the right is what will be created when you approve."
            "</p>"
        )

    from ..workers.bridge_worker import _canvas_client_for_job

    try:
        client = await _canvas_client_for_job(redis, job)
        page = await client.get_page(job.canvas_course_id, job.canvas_page_url)
    except Exception as exc:
        logger.warning(
            "Canvas Page proxy failed for job %s (page %s): %s",
            job_id, job.canvas_page_url, exc,
        )
        raise HTTPException(
            status_code=502, detail="Could not fetch Canvas Page"
        ) from exc

    # Served on the connector's origin, next to the reviewer's session: the
    # title is text, and the body goes through the same allowlist as every
    # other document the connector renders, whatever Canvas let through.
    from ..canvas.sanitize import sanitize_html

    body = sanitize_html(page.get("body") or "") or "<p>(Canvas Page has no body.)</p>"
    title = _html_text(page.get("title") or job.canvas_file_name)
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  body {{ font-family: system-ui, sans-serif; margin: 1rem 1.5rem; line-height: 1.5; color: #222; }}
  img {{ max-width: 100%; height: auto; }}
  table {{ border-collapse: collapse; margin: 0.5rem 0; }}
  th, td {{ border: 1px solid #999; padding: 0.25rem 0.5rem; }}
  h1, h2, h3 {{ line-height: 1.25; }}
</style>
</head>
<body>
{body}
</body>
</html>"""
    )


@router.get("/{job_id}/pii", response_class=HTMLResponse)
async def review_pii(
    job_id: str,
    request: Request,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> Response:
    """The privacy decision for a held document, linked from the course
    page. Its form posts to ``/canvas/panorama/pii-decision/{job_id}``."""
    got = await _reviewer_page(request, redis, iris_lti_session)
    if not isinstance(got, SessionPayload):
        return got
    session = got
    job = await get_job(redis, job_id)
    if job is None or job.canvas_course_id != session.course_id:
        raise HTTPException(status_code=404, detail="Unknown job")

    if job.status != "awaiting_approval":
        return HTMLResponse(
            "<main style='font-family:system-ui;padding:2rem;max-width:48rem;'>"
            "<h1>This document is not waiting for a privacy decision.</h1>"
            "<p><a href='/canvas/review?course_id="
            f"{job.canvas_course_id}'>Back to Equalify Iris</a></p>"
            "</main>"
        )

    findings = list((job.privacy_check or {}).get("findings") or [])
    from ._pii_approval_page import render_pii_approval_page
    from .canvas_panorama import _csrf_token_for

    page = render_pii_approval_page(
        job_id=job_id,
        file_name=job.canvas_file_name,
        course_id=job.canvas_course_id,
        findings=findings,
        decision_url=f"/canvas/panorama/pii-decision/{job_id}",
        csrf_token=_csrf_token_for(iris_lti_session or ""),
    )
    return _framed(HTMLResponse(page))


@router.post("/{job_id}/approve")
async def approve(
    job_id: str,
    request: Request,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    session = await _require_reviewer(redis, iris_lti_session)
    job = await get_job(redis, job_id)
    if job is None or job.canvas_course_id != session.course_id:
        raise HTTPException(status_code=404, detail="Unknown job")
    _require_instructor_action(session, iris_lti_session, csrf_token, request)
    await enforce_rate_limit(redis, bucket="review_approve", actor=session.user_id, limit=30, window_seconds=60)

    if job.status in ("failed", "processing", "awaiting_approval", "denied"):
        raise HTTPException(status_code=409, detail="There is no converted document to publish yet.")
    warnings = await publish(redis, job, actor=_actor(session, request))
    return JSONResponse({
        "ok": True,
        "page_url": job.canvas_page_url or "",
        "warning": " ".join(warnings) or None,
    })


@router.post("/{job_id}/reject")
async def reject(
    job_id: str,
    request: Request,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    session = await _require_reviewer(redis, iris_lti_session)
    job = await get_job(redis, job_id)
    if job is None or job.canvas_course_id != session.course_id:
        raise HTTPException(status_code=404, detail="Unknown job")
    _require_instructor_action(session, iris_lti_session, csrf_token, request)
    await enforce_rate_limit(redis, bucket="review_reject", actor=session.user_id, limit=30, window_seconds=60)

    warnings = await withdraw(redis, job, status="rejected", action="reject", actor=_actor(session, request))
    return JSONResponse({"ok": True, "warning": " ".join(warnings) or None})


def _actor(session: SessionPayload, request: Request) -> Actor:
    from .canvas_panorama import _client_ip

    return Actor(user_id=session.user_id, name=session.user_name, ip=_client_ip(request), course_id=session.course_id)


def _require_instructor_action(
    session: SessionPayload, session_id: str | None, csrf_token: str | None, request: Request,
) -> None:
    """What every state-changing review action needs: an instructor-role
    session, its CSRF token, and a request from this site or Canvas."""
    from .canvas_panorama import _require_csrf

    if not _is_instructor(session):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only an instructor in this course can do this.",
        )
    _require_csrf(session_id, csrf_token)
    require_trusted_origin(request)


def _require_active() -> None:
    """New conversions wait while the campus is paused."""
    campus = current()
    if not campus.active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Equalify Iris is paused for {campus.label}, so no documents are converted for now.",
        )


@router.post("/{job_id}/retry")
async def retry(
    job_id: str,
    request: Request,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    """"Try again" for a document that did not convert.

    An Iris conversion that failed part-way re-sends only the parts that
    failed or that Iris lost; one that never started (the file could not be
    prepared) starts over on the watcher's next tick. Instructors only, with
    the session's CSRF token, and only for someone who has accepted the
    current disclaimer, since this sends the document to Iris.
    """
    from ..canvas.iris_jobs import requeue_job

    session = await _require_reviewer(redis, iris_lti_session)
    job = await get_job(redis, job_id)
    if job is None or job.canvas_course_id != session.course_id:
        raise HTTPException(status_code=404, detail="Unknown job")
    _require_instructor_action(session, iris_lti_session, csrf_token, request)
    _require_active()
    if needs_consent(await get_consent(redis, session.user_id)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Review and accept the updated disclaimer before converting documents.",
        )
    await enforce_rate_limit(
        redis, bucket="review_retry", actor=session.user_id, limit=30, window_seconds=60,
    )
    if job.status != "failed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only a document that did not convert can be tried again.",
        )
    result = await requeue_job(redis, job)
    logger.info(
        "Retry from the review screen: course=%s job=%s outcome=%s by user=%s",
        session.course_id, job_id, result.outcome, session.user_id,
    )
    if result.outcome == "over_budget":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=result.message)
    return JSONResponse({"ok": True, "outcome": result.outcome, "message": result.message})


# Statuses whose source file is what went wrong, so a new version can take
# its place: a PDF Iris could not take, and one kept from Iris after the
# privacy check (a redacted copy, say).
REPLACEABLE = ("failed", "denied")
_REPLACE_MAX_BYTES = 100 * 1024 * 1024


@router.post("/{job_id}/replace")
async def replace(
    job_id: str,
    request: Request,
    file: UploadFile = File(...),
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    """Put a new version of a document that did not convert in its place.

    The PDF is checked first (a PDF, no password, within the page limit), so
    a file with the same problem is turned away at once. It then replaces the
    original in Canvas Files, same name and folder, and the watcher converts
    it on its next pass, privacy check and spending cap included. The old
    record goes; the audit log keeps who replaced what.
    """
    import asyncio

    from ..canvas.errors import CanvasApiError
    from ..canvas.iris_documents import DocumentPrepError
    from ..canvas.iris_jobs import prepare_document
    from ..canvas.state import append_approval_event, purge_job
    from ..workers.bridge_worker import canvas_client_for
    from .canvas_panorama import _client_ip

    session = await _require_reviewer(redis, iris_lti_session)
    job = await get_job(redis, job_id)
    if job is None or job.canvas_course_id != session.course_id:
        raise HTTPException(status_code=404, detail="Unknown job")
    _require_instructor_action(session, iris_lti_session, csrf_token, request)
    _require_active()
    if needs_consent(await get_consent(redis, session.user_id)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Review and accept the updated disclaimer before converting documents.",
        )
    await enforce_rate_limit(redis, bucket="review_replace", actor=session.user_id, limit=10, window_seconds=60)
    if job.status not in REPLACEABLE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only a document that did not convert, or that was kept from Iris, can be replaced here.",
        )

    content = await file.read(_REPLACE_MAX_BYTES + 1)
    if len(content) > _REPLACE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="That file is over 100 MB. Upload it to Files instead.")
    if not content.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="Choose a PDF file.")
    try:
        await asyncio.to_thread(prepare_document, content)
    except DocumentPrepError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        canvas = await canvas_client_for(redis, course_id=job.canvas_course_id, user_id=session.user_id)
        original = await canvas.get_file_metadata(job.canvas_file_id)
    except CanvasApiError as exc:
        if exc.status_code == 404:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The original file is no longer in Files. Upload the new version to Files instead.",
            ) from exc
        raise HTTPException(status_code=502, detail="Canvas did not answer. Please try again.") from exc
    name = str(original.get("display_name") or job.canvas_file_name)
    try:
        uploaded = await canvas.upload_course_file(
            job.canvas_course_id, name, content, content_type="application/pdf",
            folder_id=str(original.get("folder_id") or "") or None, on_duplicate="overwrite",
        )
    except CanvasApiError as exc:
        raise HTTPException(status_code=502, detail=f"Canvas did not take the file: {exc.message}") from exc
    new_id = str(uploaded.get("id") or "")
    if not new_id:
        raise HTTPException(status_code=502, detail="Canvas did not say where it saved the file.")

    await purge_job(redis, job)
    await clear_processed(redis, job.canvas_course_id, new_id)
    await request_conversion(redis, job.canvas_course_id, [new_id])
    await redis.delete(_PDF_LIST_KEY.format(course_id=job.canvas_course_id))
    await append_approval_event(
        redis, job_id=job.reflow_job_id, action="replace", actor_user_id=session.user_id,
        actor_name=session.user_name, comment=f"Canvas file {job.canvas_file_id} replaced by {new_id}",
        actor_ip=_client_ip(request), course_id=job.canvas_course_id,
    )
    logger.info(
        "Course %s: %s replaced file %s (job %s) with file %s",
        job.canvas_course_id, session.user_id, job.canvas_file_id, job.reflow_job_id, new_id,
    )
    return JSONResponse({
        "ok": True,
        "file_id": new_id,
        "message": f"Replaced {name}. Iris converts the new version within a couple of minutes.",
    })


def _is_instructor(session: SessionPayload) -> bool:
    """True when the session's launch carried a staff role in this course
    (``connector.lti.roles.is_staff``). Roles are matched whole, so a student
    who teaches elsewhere is not staff here."""
    from ..lti.roles import is_staff

    return is_staff(session.roles)


@router.get("/api/optin")
async def api_optin_status(
    course_id: str | None = None,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> JSONResponse:
    """Whether full-course scanning is on, and who turned it on."""
    session = await _require_reviewer(redis, iris_lti_session)
    target_course = _course_for(session, course_id)
    enabled = await is_course_enabled(redis, target_course)
    record = await get_course_optin(redis, target_course)
    drop_folder = await get_drop_folder_name(redis, target_course) or str(
        settings.canvas_drop_folder_name or ""
    )
    return JSONResponse(
        {
            "course_id": target_course,
            "enabled": enabled,
            "required": bool(setting("canvas_require_course_optin")),
            "drop_folder": drop_folder,
            "enabled_by": (record or {}).get("actor") or "",
            "enabled_at": (record or {}).get("at") or 0,
            "can_change": _is_instructor(session),
            # New uploads are converted without the switch; it adds the PDFs
            # that were in the course before (canvas_convert_new_uploads).
            "new_uploads": bool(setting("canvas_convert_new_uploads")),
            "new_uploads_since": (await get_uploads_since(redis, target_course)) or 0,
        }
    )


@router.post("/api/optin")
async def api_optin_set(
    payload: dict[str, Any],
    request: Request,
    course_id: str | None = None,
    redis: Redis = Depends(get_redis_client),
    iris_lti_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> JSONResponse:
    """Turn full-course scanning on or off for this course.

    Instructors only: a student must not be able to turn on processing for
    a whole course. Who turned it on is recorded.
    """
    session = await _require_reviewer(redis, iris_lti_session)
    if not _is_instructor(session):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only course instructors can change this setting.",
        )
    target_course = _course_for(session, course_id)
    if not target_course:
        raise HTTPException(status_code=400, detail="No course in session")
    _require_instructor_action(session, iris_lti_session, csrf_token, request)

    await enforce_rate_limit(
        redis, bucket="course_optin", actor=session.user_id, limit=20, window_seconds=60,
    )

    enabled = bool(payload.get("enabled"))
    actor = session.user_email or session.user_id or ""
    await set_course_enabled(redis, target_course, enabled=enabled, actor=actor)
    logger.info(
        "course %s scanning %s by %s",
        target_course, "ENABLED" if enabled else "DISABLED", actor,
    )
    return JSONResponse({"ok": True, "course_id": target_course, "enabled": enabled})


def _load_template(name: str) -> str:
    path = _TEMPLATE_DIR / name
    if not path.exists():
        return f"<h1>Template missing: {name}</h1>"
    return path.read_text(encoding="utf-8")
