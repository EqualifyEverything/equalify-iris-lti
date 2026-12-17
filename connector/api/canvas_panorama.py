"""Endpoints for the Files overlay (``panorama.js``): scores, formats,
edits and the instructor's decisions.

Each answers for one campus. The overlay's course-wide reads take it from the
Canvas they were sent from (the request's Origin); a document's own links
from its job id (``state.campus_of_job``); everything an instructor does
from their session."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from dataclasses import asdict
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Body, Cookie, Depends, Header, HTTPException, Query, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from redis.asyncio import Redis

from ..campus.model import Campus
from ..campus.scope import current, enter, request_origin, using
from ..campus.store import get_campus, list_campuses
from ..canvas.accessibility_summary import accessible_version_summary
from ..canvas.alt_formats import (
    html_full_document,
    html_to_plain_text,
    render_epub,
    render_reader_html,
    render_tagged_pdf,
)
from ..canvas.content import (
    ContentUnavailableError,
    load_markdown,
    load_rendered,
    title_for,
)
from ..canvas.iris_notes import notes_for_job
from ..canvas.panorama import Score
from ..canvas.publishing import Actor, html_file_path, publish, refresh_published, resolved_document, withdraw
from ..canvas.rendering import RenderedPage
from ..canvas.sanitize import sanitize_html
from ..canvas.state import (
    CanvasJob,
    append_approval_event,
    campus_of_job,
    clear_edited_html,
    get_edited_html,
    get_file_alias,
    get_job,
    list_course_jobs,
    put_edited_html,
)
from ..canvas.tenant import HOME, ck
from ..canvas.wcag_checks import run_wcag_checks
from ..config import settings
from ..dependencies import get_redis_client
from ..lti.routes import SESSION_COOKIE
from ..lti.session import get_session, open_session
from ..origins import campus_for_origin, origin_allowed, own_origin, require_trusted_origin
from ..utils.rate_limit import enforce_rate_limit

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/canvas/panorama", tags=["canvas-panorama"])

SCORE_CACHE_KEY = ck("canvas:score:{job_id}")
SCORE_CACHE_TTL = 24 * 3600

# Every format served at /alt/{job_id}/{fmt}. The overlay's menu lists html,
# immersive, ocr ("Searchable PDF") and epub; txt and markdown answer by URL.
LIVE_FORMATS = ["html", "txt", "markdown", "epub", "ocr", "immersive"]


# Without a staff session these endpoints answer for published documents
# only (their accessible versions are public anyway), without error text,
# review notes or what the privacy check found. Staff of the course who have
# accepted the disclaimer see everything. The endpoints take any course id,
# so this is what keeps hidden file names, errors and notes private.
_STAFF_ONLY_FIELDS = ("error", "notes", "privacy")


def _public_view(payload: dict[str, Any]) -> dict[str, Any] | None:
    if payload.get("job_status") != "published":
        return None
    return {k: v for k, v in payload.items() if k not in _STAFF_ONLY_FIELDS}


async def _enter_course_campus(redis: Redis, session_id: str | None) -> None:
    """For the overlay's course-wide reads: the campus whose Canvas sent the
    request (its Origin), or, from the connector's own pages, the session's."""
    origin = request_origin()
    campus: Campus | None
    if origin and origin.lower() != own_origin():
        await list_campuses(redis)
        campus = campus_for_origin(origin)
        if campus is None:
            raise HTTPException(status_code=403, detail="This Canvas does not use Equalify Iris.")
    else:
        session = await get_session(redis, session_id) if session_id else None
        campus = await get_campus(redis, session.campus if session else None)
        if campus is None:
            raise HTTPException(status_code=404, detail="Open Equalify Iris from your course.")
    await enter(redis, campus)


async def _job_campus(redis: Redis, job_id: str) -> Campus:
    """The campus a job id names; 404 when there is no such campus."""
    campus = await get_campus(redis, campus_of_job(job_id))
    if campus is None:
        raise HTTPException(status_code=404, detail="Unknown job")
    return campus


@router.get("/score")
async def score(
    course_id: str = Query(...),
    file_ids: str = Query(...),
    redis: Redis = Depends(get_redis_client),
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> JSONResponse:
    ids = [f.strip() for f in file_ids.split(",") if f.strip()]
    if len(ids) > 50:
        raise HTTPException(status_code=400, detail="Too many file_ids; cap is 50")
    await _enter_course_campus(redis, session_id)
    staff = await _instructor_session_for(redis, session_id, str(course_id))
    out: dict[str, dict[str, Any]] = {}
    for fid in ids:
        job_id = await _lookup_job_for_file(redis, course_id, fid)
        if job_id is None:
            out[fid] = {"status": "unscanned"}
            continue
        payload: dict[str, Any] | None = await _build_score_payload(redis, job_id)
        if not staff and payload is not None:
            payload = _public_view(payload)
        out[fid] = payload if payload is not None else {"status": "unscanned"}
    return JSONResponse({"course_id": course_id, "scores": out})


@router.get("/scored_files")
async def scored_files(
    course_id: str = Query(...),
    redis: Redis = Depends(get_redis_client),
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> JSONResponse:
    """Score payloads keyed by file name. When several jobs share a name (a
    PDF uploaded again), the best ranked one wins (``_job_rank``)."""
    await _enter_course_campus(redis, session_id)
    staff = await _instructor_session_for(redis, session_id, str(course_id))
    by_name: dict[str, list[CanvasJob]] = {}
    for job in await list_course_jobs(redis, course_id):
        if job.canvas_file_name:
            by_name.setdefault(job.canvas_file_name, []).append(job)

    out: dict[str, dict[str, Any]] = {}
    for filename, candidates in by_name.items():
        best = min(candidates, key=_job_rank)
        payload: dict[str, Any] | None = await _build_score_payload(redis, best.reflow_job_id)
        if not staff:
            payload = _public_view(payload)
        if payload is None:
            continue
        payload["job_id"] = best.reflow_job_id
        payload["canvas_file_id"] = best.canvas_file_id
        out[filename] = payload
    return JSONResponse({"course_id": course_id, "by_filename": out})


@router.get("/score_by_job")
async def score_by_job(
    job_ids: str = Query(...),
    redis: Redis = Depends(get_redis_client),
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> JSONResponse:
    """Score payloads keyed by job id, for the accessible-version links in
    published Canvas Pages."""
    ids = [j.strip() for j in job_ids.split(",") if j.strip()]
    if len(ids) > 50:
        raise HTTPException(status_code=400, detail="Too many job_ids; cap is 50")
    out: dict[str, dict[str, Any]] = {}
    staff_in: dict[tuple[str, str], bool] = {}
    for jid in ids:
        campus = await get_campus(redis, campus_of_job(jid))
        if campus is None:
            out[jid] = {"status": "unavailable"}
            continue
        async with using(redis, campus):
            payload: dict[str, Any] | None = await _build_score_payload(redis, jid)
            job = await get_job(redis, jid)
            course = str(getattr(job, "canvas_course_id", "") or "")
            if (campus.slug, course) not in staff_in:
                staff_in[campus.slug, course] = bool(course) and await _instructor_session_for(
                    redis, session_id, course,
                )
            if not staff_in[campus.slug, course] and payload is not None:
                payload = _public_view(payload)
        out[jid] = payload if payload is not None else {"status": "unavailable"}
    return JSONResponse({"scores": out})


@router.get("/oauth_status")
async def oauth_status(
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    redis: Redis = Depends(get_redis_client),
) -> JSONResponse:
    """Whether the instructor has authorized Iris in Canvas, which the
    watcher and the bridge need to act for them. Always 200: a missing or
    expired session reads as not authorized."""
    from ..canvas.user_oauth import get_user_token
    from ..lti.platform_store import get_platform_for_course

    out: dict[str, Any] = {
        "has_session": False,
        "is_instructor": False,
        "authorized": False,
    }
    if not session_id:
        return JSONResponse(out)
    sess = await open_session(redis, session_id)
    if sess is None or not sess.course_id:
        return JSONResponse(out)
    out["has_session"] = True
    from ..lti.roles import is_staff

    out["is_instructor"] = is_staff(sess.roles)
    platform_id = await get_platform_for_course(redis, sess.course_id)
    if not platform_id:
        return JSONResponse(out)
    try:
        token = await get_user_token(redis, platform_id, sess.user_id)
    except Exception:
        token = None
    # Authorized if a token exists and is either still valid or renewable
    # via a stored refresh_token (silent refresh on next use).
    if token is not None and (
        not token.is_expired() or bool(token.refresh_token)
    ):
        out["authorized"] = True
    return JSONResponse(out)


@router.get("/edit/{job_id}")
async def get_edit(
    job_id: str,
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    redis: Redis = Depends(get_redis_client),
) -> JSONResponse:
    """The editable HTML: the faculty edit when there is one, otherwise
    Iris's document."""
    job, _sess = await _require_instructor(redis, session_id, job_id)

    edited = await get_edited_html(redis, job_id)
    if edited:
        return JSONResponse({"job_id": job_id, "edited": True, "html": edited,
                             "title": job.canvas_file_name})

    rendered = await _build_canonical_html(redis, job_id)
    return JSONResponse({"job_id": job_id, "edited": False, "html": rendered.html,
                         "title": rendered.title})


@router.put("/edit/{job_id}")
async def put_edit(
    job_id: str,
    request: Request,
    body: dict = Body(...),
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    redis: Redis = Depends(get_redis_client),
) -> JSONResponse:
    """Save an instructor's edited HTML. Needs the CSRF token.

    The HTML is sanitized (``canvas/sanitize.py``) before it is stored, so
    scripts, ``on*`` handlers, ``javascript:`` URLs and unknown tags are
    gone. An edit that sanitizes to nothing gets a 400.
    """
    _job, _sess = await _require_instructor(redis, session_id, job_id)
    _require_csrf(session_id, csrf_token)
    require_trusted_origin(request)
    await enforce_rate_limit(redis, bucket="edit", actor=_sess.user_id, limit=60, window_seconds=60)

    html = (body or {}).get("html")
    if not isinstance(html, str) or not html.strip():
        raise HTTPException(status_code=400, detail="Body must include non-empty 'html'")
    if len(html) > 5_000_000:
        raise HTTPException(status_code=413, detail="Edited HTML too large (5MB cap)")
    try:
        clean = sanitize_html(html)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if not clean.strip():
        raise HTTPException(
            status_code=400,
            detail="Edited HTML was empty after sanitization (only disallowed content was present)",
        )
    await put_edited_html(redis, job_id, clean)
    warnings = await refresh_published(redis, _job)
    return JSONResponse({"job_id": job_id, "edited": True, "warnings": warnings})


@router.delete("/edit/{job_id}")
async def delete_edit(
    job_id: str,
    request: Request,
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    redis: Redis = Depends(get_redis_client),
) -> JSONResponse:
    """Discard the faculty edit, going back to Iris's document."""
    _job, _sess = await _require_instructor(redis, session_id, job_id)
    _require_csrf(session_id, csrf_token)
    require_trusted_origin(request)

    await clear_edited_html(redis, job_id)
    warnings = await refresh_published(redis, _job)
    return JSONResponse({"job_id": job_id, "edited": False, "warnings": warnings})


@router.get("/alt/{job_id}/figures/{figure_ref:path}")
async def alt_figure_proxy(
    job_id: str,
    figure_ref: str,
    redis: Redis = Depends(get_redis_client),
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> Response:
    """A figure of a converted document, as a redirect to its Canvas copy."""
    await enter(redis, await _job_campus(redis, job_id))
    job = await get_job(redis, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job")
    # Same gate as the document itself: a draft's figures are the draft's.
    if job.status != "published" and not await _instructor_session_for(
        redis, session_id, job.canvas_course_id,
    ):
        raise HTTPException(status_code=403, detail="This figure is not available.")
    return await _iris_figure(redis, job, figure_ref)


async def _iris_figure(redis: Redis, job: Any, figure_ref: str) -> Response:
    """Redirect to the copy of a figure the bridge uploaded to Canvas.

    Figures are never cut from the source PDF here: this route answers
    without a login for published documents, and that would let anyone with
    a job id make the connector download the PDF with an instructor's token.
    """
    ref = f"figures/{figure_ref}" if not figure_ref.startswith("figures/") else figure_ref
    canvas_url = (job.figure_canvas_urls or {}).get(ref)
    if not canvas_url:
        raise HTTPException(status_code=404, detail="Figure not available")
    return RedirectResponse(canvas_url, status_code=307)


async def _instructor_session_for(redis: Redis, session_id: str | None, course_id: str) -> bool:
    """True when ``session_id`` is a live LTI session of an instructor (or
    TA, designer, admin) in ``course_id`` of the current campus who has
    accepted the current Iris disclaimer: who may see a course's drafts."""
    from ..canvas.disclaimer import has_accepted

    if not session_id:
        return False
    try:
        session = await get_session(redis, session_id)
    except Exception:
        return False
    from ..lti.roles import is_staff

    origin = request_origin()
    return (
        session is not None
        and (session.campus or HOME) == current().slug
        # A page on another campus's Canvas must not read this campus's drafts.
        and (not origin or origin_allowed(origin, current()))
        and session.course_id == course_id
        and is_staff(session.roles)
        and await has_accepted(redis, session.user_id)
    )


@router.get("/alt/{job_id}/{fmt}")
async def alt_format(
    job_id: str,
    fmt: str,
    request: Request,
    preview: bool = Query(default=False),
    redis: Redis = Depends(get_redis_client),
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> Response:
    """Serve one alternative format of a document.

    Students get published documents only. Staff of the course with a
    session (the overlay's links are top-level navigations, which send the
    cookie) also get drafts. ``?preview=1`` only changes the wording of the
    refusal; it opens nothing.
    """
    await enter(redis, await _job_campus(redis, job_id))
    job = await get_job(redis, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job")

    if job.status != "published" and not await _instructor_session_for(
        redis, session_id, job.canvas_course_id,
    ):
        msg = {
            "processing": "This document is still being converted. Please check back shortly.",
            "awaiting_approval": "This document is waiting for a privacy decision.",
            "denied": "An instructor chose not to have this document converted.",
            "awaiting_review": "This accessible version is pending faculty review.",
            "rejected": "The faculty member chose not to publish this alternative version.",
            "failed": "An accessible version of this document could not be generated.",
        }.get(job.status, "This alternative version is not available.")
        if preview:
            msg += (
                " If you teach this course, open Equalify Iris from the course "
                "navigation in Canvas to sign in, then open this link again."
            )
        raise HTTPException(status_code=403, detail=msg)

    # Held by the privacy check: staff get the decision page instead.
    pii_gate = await _maybe_pii_gate_response(job_id, job, fmt, session_id=session_id)
    if pii_gate is not None:
        return pii_gate

    if fmt == "markdown":
        markdown = await _fetch_markdown(redis, job_id)
        return PlainTextResponse(
            markdown, media_type="text/markdown", headers=_attachment(job, "md"),
        )

    # "Searchable PDF".
    if fmt == "ocr":
        return await _searchable_pdf(redis, job, request)

    # Everything else is made from the HTML, the faculty-edited version
    # when there is one.
    rendered = await _resolve_html(redis, job_id)

    if fmt == "html":
        return HTMLResponse(html_full_document(rendered))
    if fmt == "txt":
        return PlainTextResponse(html_to_plain_text(rendered), headers=_attachment(job, "txt"))
    if fmt == "epub":
        try:
            data = await asyncio.to_thread(render_epub, rendered)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return Response(data, media_type="application/epub+zip", headers=_attachment(job, "epub"))
    if fmt == "immersive":
        # A reading page with the browser's own read-aloud.
        return HTMLResponse(render_reader_html(rendered))

    raise HTTPException(status_code=404, detail=f"Format not available: {fmt}")


async def _searchable_pdf(redis: Redis, job: Any, request: Request) -> Response:
    """The "Searchable PDF" format.

    Iris's tagged copy of the original: the same pages, with a structure
    tree and a text layer (``iris_tagged_pdf``). Iris tags from its own
    HTML, so a document faculty edited, and one Iris cannot tag, get a PDF
    the connector renders from the accessible HTML instead.
    """
    from ..canvas import iris_tagged_pdf

    job_id = job.reflow_job_id
    edited = bool(await get_edited_html(redis, job_id))
    if not edited and iris_tagged_pdf.enabled():
        try:
            made = await iris_tagged_pdf.iris_tagged_pdf(job)
        except iris_tagged_pdf.TaggedPdfUnavailable as exc:
            logger.info("Searchable PDF for %s is the connector's own: %s", job_id, exc.reason)
        except Exception:  # a student still gets a PDF
            logger.exception("Searchable PDF for %s: Iris's tagged PDF failed", job_id)
        else:
            return Response(
                made.pdf, media_type="application/pdf",
                headers={
                    **_attachment(job, "pdf", name=made.filename),
                    "X-Accessible-Pdf": "iris-tagged",
                },
            )
    rendered = await _resolve_html(redis, job_id)
    base_url = f"{request.url.scheme}://{request.url.netloc}/canvas/panorama/alt/{job_id}/"
    try:
        pdf = await asyncio.to_thread(render_tagged_pdf, rendered, base_url=base_url)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return Response(
        pdf, media_type="application/pdf",
        headers={
            **_attachment(job, "pdf", suffix="tagged"),
            "X-Accessible-Pdf": "connector-edited" if edited else "connector-html",
        },
    )


async def _build_score_payload(redis: Redis, job_id: str) -> dict[str, Any]:
    """Compute or read cached score + available formats for a job."""
    cached = await redis.get(SCORE_CACHE_KEY.format(job_id=job_id))
    payload = json.loads(cached) if cached else None
    if payload is None:
        try:
            s = await _compute_score(job_id, redis=redis)
            payload = asdict(s)
            await redis.set(
                SCORE_CACHE_KEY.format(job_id=job_id),
                json.dumps(payload),
                ex=SCORE_CACHE_TTL,
            )
        except Exception:
            logger.exception("Score computation failed for %s", job_id)
            # Enough for the overlay's approval bar, which needs the job's
            # status and not its score.
            fallback_job = await get_job(redis, job_id)
            fb = {
                "status": "processing",
                "job_id": job_id,
                "available_formats": list(LIVE_FORMATS),
                "job_status": fallback_job.status if fallback_job else "processing",
            }
            if fallback_job is not None and fallback_job.error:
                fb["error"] = fallback_job.error
            return fb
    payload["available_formats"] = list(LIVE_FORMATS)
    payload.setdefault("status", "scored")
    payload["job_id"] = job_id
    # The job's own status, for the overlay's approval bar.
    job = await get_job(redis, job_id)
    if job is not None:
        payload["job_status"] = job.status
        payload["file_name"] = job.canvas_file_name
        # Every surface that opens the menu says when faculty edited it.
        payload["edited"] = bool(await get_edited_html(redis, job_id))
        if job.status in ("awaiting_approval", "denied") and job.privacy_check:
            payload["privacy"] = job.privacy_check
        # Why a file is not ready, for staff (dropped from public answers).
        if job.error:
            payload["error"] = job.error
        # The overlay offers the Canvas page first when there is one.
        if job.canvas_page_url:
            payload["canvas_page_url"] = job.canvas_page_url
        if job.canvas_page_id:
            payload["canvas_page_id"] = job.canvas_page_id
        # The HTML file in Files, which the overlay links beside the PDF.
        if job.status == "published" and html_file_path(job):
            payload["html_file_url"] = html_file_path(job)
        # What Iris said about its own output (missing pages, pages that
        # failed its checks, open issues), for faculty before they publish.
        payload["notes"] = notes_for_job(job)
    return payload


# When several jobs belong to one document (it was uploaded again, or
# copied), the overlay shows the most useful: lowest rank first, newest
# among equals. A stale failed job never hides a newer one still converting.
_STATUS_PRIORITY: dict[str, int] = {
    "published": 0,
    "awaiting_review": 1,
    "processing": 2,
    "awaiting_approval": 2,
    "page_failed": 5,
    "denied": 7,
    "rejected": 8,
    "failed": 9,
}


def _job_rank(job: CanvasJob) -> tuple[int, float]:
    return (_STATUS_PRIORITY.get(str(job.status or "").lower(), 7), -float(job.created_at or 0))


async def _lookup_job_for_file(
    redis: Redis, course_id: str, canvas_file_id: str
) -> str | None:
    """The job to show for a Canvas file, or None when the watcher hasn't
    seen the file.

    A PDF uploaded again gets a new file id under the same name, and Files
    may show any of the copies, so every job in the course with that name
    is a candidate and the best ranked one wins (``_job_rank``).
    """
    fid = str(canvas_file_id)

    # A byte-identical copy (one in a module, say) points at the job made for
    # the copy that was converted.
    alias = await get_file_alias(redis, course_id, fid)
    if alias:
        if await get_job(redis, alias) is not None:
            return alias
        # The job it pointed at is gone (deleted file, retention, erasure);
        # fall through to this file's own records.

    jobs = await list_course_jobs(redis, course_id)
    matches = [j for j in jobs if str(j.canvas_file_id) == fid]
    if not matches:
        return None
    name = next((j.canvas_file_name for j in matches if j.canvas_file_name), "")
    candidates = [j for j in jobs if j.canvas_file_name == name] if name else matches
    return min(candidates, key=_job_rank).reflow_job_id


def _accessibility_score_from_wcag(report: Any) -> int:
    """0-100 from the WCAG checks on the accessible HTML: 12 off per error
    (missing alt text, headings, language), 3 per warning."""
    errors = sum(1 for f in report.findings if f.severity == "error")
    warnings = sum(1 for f in report.findings if f.severity == "warning")
    return max(0, min(100, 100 - 12 * errors - 3 * warnings))


async def _compute_score(job_id: str, redis: Redis | None = None) -> Score:
    """The dial's score: the WCAG checks run on the HTML students get, so
    faculty edits move it. "unscanned" while there is no HTML yet."""
    from ..canvas.panorama import severity_of

    if redis is None:
        return Score(score=None, severity=None,
                     available_formats=list(LIVE_FORMATS), status="unscanned")
    try:
        rendered = await _resolve_html(redis, job_id)
        report = run_wcag_checks(html_full_document(rendered))
        score = _accessibility_score_from_wcag(report)
        return Score(score=score, severity=severity_of(score),
                     available_formats=list(LIVE_FORMATS), status="scored",
                     checks=accessible_version_summary(report.findings))
    except ContentUnavailableError as exc:
        logger.debug("No score yet for %s: %s", job_id, exc)
    except HTTPException as exc:
        # _resolve_html answers "no document yet" with 404, 409 or 410.
        if exc.status_code in (404, 409, 410):
            logger.debug("No score yet for %s: %s", job_id, exc.detail)
        else:
            logger.exception("Accessibility (WCAG) score failed for %s", job_id)
    except Exception:
        logger.exception("Accessibility (WCAG) score failed for %s", job_id)
    return Score(score=None, severity=None,
                 available_formats=list(LIVE_FORMATS), status="unscanned")


async def _fetch_markdown(redis: Redis, job_id: str) -> str:
    job = await get_job(redis, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job")
    try:
        return await load_markdown(redis, job)
    except ContentUnavailableError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


async def _maybe_pii_gate_response(
    job_id: str,
    job: Any,
    fmt: str,
    *,
    session_id: str | None = None,
) -> Response | None:
    """The privacy decision, for a document the privacy check held.

    ``None`` when the document is not waiting for one. The HTML format gets
    the decision page; any other format a 409 that points at it.
    """
    if getattr(job, "status", None) != "awaiting_approval":
        return None

    from ._pii_approval_page import render_pii_approval_page

    findings = list((job.privacy_check or {}).get("findings") or [])
    if fmt == "html":
        page = render_pii_approval_page(
            job_id=job_id,
            file_name=getattr(job, "canvas_file_name", None),
            course_id=getattr(job, "canvas_course_id", None),
            findings=findings,
            decision_url=f"/canvas/panorama/pii-decision/{job_id}",
            csrf_token=_csrf_token_for(session_id) if session_id else None,
        )
        return HTMLResponse(page, status_code=200)
    return JSONResponse(
        status_code=409,
        content={
            "detail": "This document is waiting for a privacy decision. Open its "
            "HTML view to approve or deny it.",
            "status": "awaiting_approval",
            "approval_url": f"/canvas/panorama/alt/{job_id}/html",
        },
    )


async def _build_canonical_html(redis: Redis, job_id: str) -> RenderedPage:
    """Iris's document for the job, sanitized."""
    job = await get_job(redis, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job")
    try:
        return await load_rendered(redis, job)
    except ContentUnavailableError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


async def _resolve_html(redis: Redis, job_id: str) -> RenderedPage:
    """The instructor's edit when there is one, otherwise Iris's document."""
    job = await get_job(redis, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job")
    try:
        return await resolved_document(redis, job)
    except ContentUnavailableError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


def _attachment(job: Any, ext: str, *, suffix: str = "", name: str | None = None) -> dict[str, str]:
    """``Content-Disposition`` for a download of ``job`` as ``.ext``.

    The file is named after the document (``Week 3.epub``, not
    ``Week 3.pdf.epub``). Header values are Latin-1, so the plain
    ``filename`` is ASCII and the real name rides in ``filename*``.
    """
    if not name:
        name = title_for(job) + (f".{suffix}" if suffix else "") + f".{ext}"
    ascii_name = "".join(
        c if (c.isascii() and (c.isalnum() or c in "-._ ()")) else "_" for c in name
    ).strip() or f"document.{ext}"
    return {
        "Content-Disposition": (
            f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"
        ),
    }


# A new conversion waits in awaiting_review until staff publish it
# (``canvas.publishing``). Every decision goes in the audit log.


async def _require_instructor(
    redis: Redis,
    session_id: str | None,
    job_id: str,
):
    """(job, session) for staff of the job's course who have accepted the
    current disclaimer; otherwise raise. Puts the actor in the log context."""
    from ..logging_setup import course_id_var, user_id_var

    if not session_id:
        raise HTTPException(status_code=401, detail="No LTI session")
    sess = await open_session(redis, session_id)
    if sess is None:
        raise HTTPException(status_code=401, detail="Expired LTI session")
    from ..lti.roles import is_staff

    if not is_staff(sess.roles):
        raise HTTPException(status_code=403, detail="Instructor role required")
    from ..canvas.disclaimer import DISCLAIMER_FIRST, has_accepted

    if not await has_accepted(redis, sess.user_id):
        raise HTTPException(status_code=403, detail=DISCLAIMER_FIRST)
    job = await get_job(redis, job_id)
    if job is None or job.canvas_course_id != sess.course_id:
        raise HTTPException(status_code=404, detail="Unknown job")

    user_id_var.set(sess.user_id)
    course_id_var.set(sess.course_id)

    return job, sess


# Every state-changing request needs two things besides a session: a CSRF
# token (an HMAC of the session id, fetched from GET /canvas/panorama/csrf
# and sent back as X-CSRF-Token) and an Origin that ``connector.origins``
# trusts.

def _csrf_secret() -> bytes:
    """The key CSRF tokens are signed with: ``CSRF_SECRET_KEY``.

    Production does not start without it. A development setup without one
    derives the key from a constant; tokens stay tied to the session id.
    """
    raw = settings.csrf_secret_key.get_secret_value().strip() if settings.csrf_secret_key else ""
    if raw:
        return raw.encode("utf-8")
    seed = f"equalify-iris-canvas:csrf:{settings.lti_public_key_path}"
    return hashlib.sha256(seed.encode("utf-8")).digest()


def _csrf_token_for(session_id: str) -> str:
    return hmac.new(_csrf_secret(), session_id.encode("utf-8"), hashlib.sha256).hexdigest()


def _require_csrf(session_id: str | None, supplied: str | None) -> None:
    if not session_id:
        raise HTTPException(status_code=401, detail="No LTI session")
    if not supplied:
        raise HTTPException(status_code=403, detail="Missing X-CSRF-Token header")
    expected = _csrf_token_for(session_id)
    if not hmac.compare_digest(expected, supplied):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")


@router.get("/csrf")
async def get_csrf(
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    redis: Redis = Depends(get_redis_client),
) -> JSONResponse:
    """The CSRF token for the current session; 401 without one, 403 for a
    page on another campus's Canvas."""
    if not session_id or await open_session(redis, session_id) is None:
        raise HTTPException(status_code=401, detail="No LTI session")
    return JSONResponse({"csrf_token": _csrf_token_for(session_id)})


def _client_ip(request: Request) -> str | None:
    """The client's address for the audit log: the first X-Forwarded-For
    entry (the connector runs behind a reverse proxy), else the peer."""
    xff = request.headers.get("x-forwarded-for")
    if xff:
        first = xff.split(",", 1)[0].strip()
        if first:
            return first[:64]
    if request.client and request.client.host:
        return request.client.host
    return None


@router.post("/pii-decision/{job_id}")
async def pii_decision(
    job_id: str,
    request: Request,
    decision: str = Body(..., embed=True),
    justification: str = Body(..., embed=True),
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    redis: Redis = Depends(get_redis_client),
) -> JSONResponse:
    """An instructor's decision on a document the privacy check held.

    ``approved`` sends it to Iris (the bridge uploads it on its next tick);
    ``denied`` sends nothing. A reason of at least 10 characters is
    required, and the decision goes to the audit log with it.
    """
    decision = (decision or "").strip().lower()
    if decision not in ("approved", "denied"):
        raise HTTPException(
            status_code=400,
            detail="decision must be 'approved' or 'denied'",
        )
    justification = (justification or "").strip()
    if len(justification) < 10:
        raise HTTPException(
            status_code=400,
            detail="justification must be at least 10 characters",
        )
    if len(justification) > 1000:
        raise HTTPException(
            status_code=400,
            detail="justification must be at most 1000 characters",
        )

    job, sess = await _require_instructor(redis, session_id, job_id)
    _require_csrf(session_id, csrf_token)
    require_trusted_origin(request)
    await enforce_rate_limit(redis, bucket="pii_decision", actor=sess.user_id, limit=10, window_seconds=60)
    if job.status != "awaiting_approval":
        # Decided already, in another tab or by someone else.
        raise HTTPException(
            status_code=409,
            detail="This document is not waiting for a privacy decision.",
        )

    from ..canvas.iris_jobs import decide_privacy

    outcome = await decide_privacy(
        redis, job, approved=decision == "approved", user_id=sess.user_id,
    )
    if outcome == "over_budget":
        raise HTTPException(
            status_code=409,
            detail=(
                "This course has reached its monthly conversion budget, so the "
                "document was not sent. Ask your Canvas administrator."
            ),
        )

    await append_approval_event(
        redis,
        job_id=job_id,
        action="pii_approve" if decision == "approved" else "pii_deny",
        actor_user_id=sess.user_id,
        actor_name=sess.user_name,
        comment=justification,
        actor_ip=_client_ip(request),
        course_id=sess.course_id,
    )
    logger.info(
        "Privacy decision %s for job=%s by user=%s course=%s",
        decision, job_id, sess.user_id, sess.course_id,
    )
    return JSONResponse({"ok": True, "decision": decision, "next_status": job.status})


def _actor(sess: Any, request: Request) -> Actor:
    return Actor(user_id=sess.user_id, name=sess.user_name, ip=_client_ip(request), course_id=sess.course_id)


@router.post("/approve/{job_id}")
async def approve_job(
    job_id: str,
    request: Request,
    comment: str | None = Body(default=None, embed=True),
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    redis: Redis = Depends(get_redis_client),
) -> JSONResponse:
    """Publish the accessible version (``canvas.publishing.publish``).
    Instructors of the course, with the CSRF token."""
    job, sess = await _require_instructor(redis, session_id, job_id)
    _require_csrf(session_id, csrf_token)
    require_trusted_origin(request)
    await enforce_rate_limit(redis, bucket="approve", actor=sess.user_id, limit=30, window_seconds=60)
    if job.status in ("failed", "processing", "awaiting_approval", "denied"):
        raise HTTPException(status_code=409, detail="There is no converted document to publish yet.")
    warnings = await publish(redis, job, actor=_actor(sess, request), comment=comment)
    return JSONResponse({"ok": True, "status": "published", "warnings": warnings})


@router.post("/reject/{job_id}")
async def reject_job(
    job_id: str,
    request: Request,
    comment: str | None = Body(default=None, embed=True),
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    redis: Redis = Depends(get_redis_client),
) -> JSONResponse:
    """Keep the accessible version from students: it stays a draft."""
    job, sess = await _require_instructor(redis, session_id, job_id)
    _require_csrf(session_id, csrf_token)
    require_trusted_origin(request)
    await enforce_rate_limit(redis, bucket="reject", actor=sess.user_id, limit=30, window_seconds=60)
    warnings = await withdraw(
        redis, job, status="rejected", action="reject", actor=_actor(sess, request), comment=comment,
    )
    return JSONResponse({"ok": True, "status": "rejected", "warnings": warnings})


@router.post("/unpublish/{job_id}")
async def unpublish_job(
    job_id: str,
    request: Request,
    comment: str | None = Body(default=None, embed=True),
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    redis: Redis = Depends(get_redis_client),
) -> JSONResponse:
    """Take a published version down: back to a draft, with its Canvas page
    and HTML file unpublished. Publishing again brings both back."""
    job, sess = await _require_instructor(redis, session_id, job_id)
    _require_csrf(session_id, csrf_token)
    require_trusted_origin(request)
    await enforce_rate_limit(redis, bucket="unpublish", actor=sess.user_id, limit=30, window_seconds=60)
    warnings = await withdraw(
        redis, job, status="awaiting_review", action="unpublish", actor=_actor(sess, request), comment=comment,
    )
    return JSONResponse({"ok": True, "status": "awaiting_review", "warnings": warnings})
