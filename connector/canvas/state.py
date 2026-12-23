"""Redis-backed mapping between Canvas files and conversion jobs.

Keys:
  eq-pdf:canvas:job:{job_id}                   String  job ↔ canvas mapping (JSON)
  eq-pdf:canvas:course:{course_id}:processed   Set     canvas file ids already
                                                       submitted (idempotency)
  eq-pdf:canvas:iris-body:{job_id}             String  the converted document,
                                                       stitched from its parts

The job id is the record's primary key, a UUID the connector makes. The
field keeps the name ``reflow_job_id`` so records written by the upstream
connector still load. The Iris session ids live in ``iris_parts``.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Literal

from redis.asyncio import Redis

from ..campus.scope import current
from .tenant import HOME, ck

logger = logging.getLogger(__name__)

JOB_KEY = ck("canvas:job:{job_id}")
PROCESSED_KEY = ck("canvas:course:{course_id}:processed")
# A Canvas file's page slug, kept across re-conversions (each a new job) so
# the bridge updates the same page instead of creating another.
FILE_PAGE_KEY = ck("canvas:course:{course_id}:file-page:{file_id}")

JobStatus = Literal[
    "processing",
    # The privacy check found personal information: nothing has been sent to
    # Iris, and an instructor decides whether to send it (privacy_check.py).
    "awaiting_approval",
    # An instructor decided not to send it.
    "denied",
    "awaiting_review",
    "published",
    "rejected",
    "failed",
    # Converted, but Canvas refused the page write (usually a token without
    # the Pages scope). The bridge retries it every tick.
    "page_failed",
]


@dataclass
class CanvasJob:
    reflow_job_id: str
    canvas_file_id: str
    canvas_file_name: str
    canvas_course_id: str
    canvas_user_id: str
    status: JobStatus
    created_at: float
    canvas_page_id: str | None = None
    canvas_page_url: str | None = None
    error: str | None = None
    # The LTI platform the job belongs to. None for courses scanned with
    # CANVAS_API_TOKEN instead of a registered platform.
    platform_id: str | None = None
    # Figure reference -> URL of the copy the bridge uploaded to the course.
    figure_canvas_urls: dict | None = None
    # One entry per part of the source PDF, in page order:
    #   {"index", "first_page", "last_page", "session_id", "status", "error"}
    # ``session_id`` is None until that part has been uploaded; a part that
    # could not be uploaded yet (Iris busy, rate-limited, down) is retried
    # by the bridge on its next tick.
    iris_parts: list | None = None
    source_page_count: int | None = None
    source_sha256: str | None = None
    # Set when the conversion completes: the figure manifest
    # (see iris_output.IrisFigure), what Iris reported about the document
    # (failed / uncorrected pages, open issues), and its token usage.
    iris_figures: list | None = None
    iris_report: dict | None = None
    iris_usage: dict | None = None
    # BCP 47 language of the converted document, as Iris reported it.
    content_lang: str | None = None
    # Figure refs whose pixels could not be matched in the source PDF; they
    # render as their descriptions and are not looked for again.
    iris_figures_unmatched: list | None = None
    # Set when the stale-job sweeper failed this job because Iris showed no
    # sign of working on it (unreachable, most likely). Unlike a failure Iris
    # reported, that one can heal: the bridge keeps checking the sessions and
    # resumes the job if Iris comes back with them.
    iris_stalled_at: float | None = None
    # What the spend cap charged at submission, so completion can true it up.
    reserved_cost_cents: int | None = None
    completed_at: float | None = None
    # What the privacy check found before the document went to Iris
    # (privacy_check.PrivacyResult.to_dict), and the instructor's decision
    # when it held the document: {"decision", "user_id", "at"}.
    privacy_check: dict | None = None
    privacy_decision: dict | None = None
    # The accessible HTML file publishing saves in Files (``publishing``):
    # its Canvas file id, when the current version was asked for (publishing,
    # or an edit while published), and which request the file now in Canvas
    # answers. The bridge writes the file while the two times differ.
    html_file_id: str | None = None
    html_file_wanted_at: float | None = None
    html_file_made_at: float | None = None


_JOB_FIELDS = frozenset(f.name for f in dataclasses.fields(CanvasJob))


def new_job_id() -> str:
    """A fresh job id. Iris jobs can span several Iris sessions, so the id is
    the connector's own rather than any one session's. Outside the home
    campus it starts with the campus (``<slug>.<uuid>``): links to a
    document's formats carry nothing else that says whose it is."""
    campus = current()
    return str(uuid.uuid4()) if campus.is_home else f"{campus.slug}.{uuid.uuid4()}"


def campus_of_job(job_id: str) -> str:
    """The slug of the campus a job id belongs to."""
    head, dot, _ = (job_id or "").partition(".")
    return head if dot else HOME


def job_from_dict(data: dict[str, Any]) -> CanvasJob:
    """Build a CanvasJob, ignoring fields this version does not know.

    Lets a record written by a newer connector be read by this one instead
    of failing the whole request on an unexpected keyword. The job remembers
    what it looked like when read, so :func:`put_job` can write back only
    what its holder changed (see there).
    """
    job = CanvasJob(**{k: v for k, v in data.items() if k in _JOB_FIELDS})
    _remember(job, asdict(job))
    return job


# Several workers hold copies of the same job at once (the watcher, the
# bridge, the stale-job sweeper and the API). Writing a whole stale copy back
# would undo what the others saved in between, and for Iris that can mean
# forgetting a session id and paying for that part again. So a job read from
# Redis remembers its state at read time, and put_job applies only the fields
# its holder changed onto the record as it is now, atomically.

_LOADED_ATTR = "_state_when_read"
_MISSING = object()


def _plain(value: Any) -> Any:
    """A deep copy in exactly the shape JSON gives back (lists, not tuples)."""
    return json.loads(json.dumps(value))


def _remember(job: CanvasJob, state: dict[str, Any]) -> None:
    object.__setattr__(job, _LOADED_ATTR, _plain(state))


def _parts_shape(parts: Any) -> list[tuple[Any, Any, Any]] | None:
    if not isinstance(parts, list) or not all(isinstance(p, dict) for p in parts):
        return None
    return [(p.get("index"), p.get("first_page"), p.get("last_page")) for p in parts]


def _merge_parts(stored: Any, loaded: Any, mine: Any) -> Any:
    """Per part, per key: this writer's changes on top of the stored parts."""
    mine_shape = _parts_shape(mine)
    if mine_shape is None or mine_shape != _parts_shape(loaded):
        return mine  # this writer re-planned the parts: its list is the plan
    if _parts_shape(stored) != mine_shape:
        return stored  # re-planned by someone else since; this writer's edits are moot
    merged = []
    for s_part, l_part, m_part in zip(stored, loaded, mine, strict=True):
        part = dict(s_part)
        for key, value in m_part.items():
            if l_part.get(key, _MISSING) != value:
                part[key] = value
        merged.append(part)
    return merged


def _merge_job(stored: dict[str, Any], loaded: dict[str, Any], mine: dict[str, Any]) -> dict[str, Any]:
    out = dict(stored)
    for name, value in mine.items():
        before = loaded.get(name, _MISSING)
        if before is not _MISSING and value == before:
            continue  # not changed by this writer: keep what is stored now
        if name == "iris_parts" and before is not _MISSING:
            out[name] = _merge_parts(stored.get(name), before, value)
        else:
            out[name] = value
    return out


def _adopt(job: CanvasJob, payload: dict[str, Any]) -> None:
    """Bring the in-memory job up to what was written.

    Part dicts are updated in place, so code iterating over a job's parts
    while saving after each one keeps working on the live objects.
    """
    for name in _JOB_FIELDS:
        if name not in payload:
            continue
        value = _plain(payload[name])
        current = getattr(job, name)
        if (
            name == "iris_parts"
            and isinstance(current, list)
            and isinstance(value, list)
            and len(current) == len(value)
            and all(isinstance(c, dict) for c in current)
        ):
            for cur, new in zip(current, value, strict=True):
                cur.clear()
                cur.update(new)
            continue
        setattr(job, name, value)


class _ConditionFailedError(Exception):
    """The stored record no longer matches what the writer required."""


async def _write_merged(
    redis: Redis,
    key: str,
    loaded: dict[str, Any],
    mine: dict[str, Any],
    only_if: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Merge-and-write under WATCH; ``None`` when the record is gone.

    Raises :class:`_ConditionFailedError` when ``only_if`` names a field whose
    stored value is no longer the one given.
    """
    from redis.exceptions import WatchError

    for _ in range(25):
        async with redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key)
                raw = await pipe.get(key)
                if raw is None:
                    return None
                stored = json.loads(raw)
                for name, expected in (only_if or {}).items():
                    if stored.get(name) != expected:
                        raise _ConditionFailedError(name)
                payload = _merge_job(stored, loaded, mine)
                pipe.multi()
                pipe.set(key, json.dumps(payload))
                await pipe.execute()
                return payload
            except WatchError:
                continue
    raise RuntimeError(f"job record {key} kept changing while being written")


async def already_processed(
    redis: Redis, course_id: str, canvas_file_id: str
) -> bool:
    return bool(
        await redis.sismember(
            PROCESSED_KEY.format(course_id=course_id), canvas_file_id
        )
    )


async def mark_processed(redis: Redis, course_id: str, canvas_file_id: str) -> None:
    await redis.sadd(PROCESSED_KEY.format(course_id=course_id), canvas_file_id)


async def clear_processed(redis: Redis, course_id: str, canvas_file_id: str) -> None:
    """Drop a file's "already processed" marker, so the watcher converts it
    again on its next pass ("Try again", ``iris_jobs.requeue_job``, a file
    that changed while it was converting)."""
    await redis.srem(PROCESSED_KEY.format(course_id=course_id), canvas_file_id)


# PDFs an instructor picked on the course page. The watcher converts them on
# its next pass wherever they are in the course, and forgets each one once it
# has been handled (or turns out to be gone).
REQUESTED_KEY = ck("canvas:course:{course_id}:requested")


async def request_conversion(redis: Redis, course_id: str, file_ids: list[str]) -> None:
    if file_ids:
        await redis.sadd(REQUESTED_KEY.format(course_id=course_id), *file_ids)


async def requested_files(redis: Redis, course_id: str) -> set[str]:
    raw = await redis.smembers(REQUESTED_KEY.format(course_id=course_id))
    return {m.decode() if isinstance(m, bytes) else str(m) for m in raw}


async def forget_requests(redis: Redis, course_id: str, file_ids: set[str] | list[str]) -> None:
    if file_ids:
        await redis.srem(REQUESTED_KEY.format(course_id=course_id), *file_ids)


# Course-wide conversion is off until someone turns it on. Until then the
# watcher converts new uploads and the drop folder only, so a faculty member
# can try one file without sending everything they ever uploaded.

OPTIN_KEY = ck("canvas:course:{course_id}:optin")


async def is_course_enabled(redis: Redis, course_id: str) -> bool:
    return bool(await redis.exists(OPTIN_KEY.format(course_id=course_id)))


async def set_course_enabled(
    redis: Redis, course_id: str, *, enabled: bool, actor: str = "",
) -> None:
    """Turn full-course scanning on or off.

    Stores who turned it on and when, so there is a record of who allowed
    processing for the course.
    """
    key = OPTIN_KEY.format(course_id=course_id)
    if enabled:
        await redis.set(key, json.dumps({"actor": actor, "at": time.time()}))
    else:
        await redis.delete(key)


async def get_course_optin(redis: Redis, course_id: str) -> dict[str, Any] | None:
    """Return ``{"actor", "at"}`` for an enabled course, else ``None``."""
    raw = await redis.get(OPTIN_KEY.format(course_id=course_id))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


# When converting new uploads began in a course (settings.canvas_convert_new_uploads):
# set on the watcher's first scan of the course and then kept, so a PDF uploaded
# before it is left alone.
UPLOADS_SINCE_KEY = ck("canvas:course:{course_id}:uploads_since")


async def get_uploads_since(redis: Redis, course_id: str) -> float | None:
    raw = await redis.get(UPLOADS_SINCE_KEY.format(course_id=course_id))
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


async def start_uploads_since(redis: Redis, course_id: str, *, now: float | None = None) -> float:
    """The course's start time for converting new uploads, set now if it has none."""
    started = time.time() if now is None else now
    await redis.set(UPLOADS_SINCE_KEY.format(course_id=course_id), repr(started), nx=True)
    kept = await get_uploads_since(redis, course_id)
    return started if kept is None else kept


# The drop folder's name as the course has it, for the review page.
DROP_FOLDER_NAME_KEY = ck("canvas:course:{course_id}:dropfolder-name")


async def remember_drop_folder_name(redis: Redis, course_id: str, name: str) -> None:
    await redis.set(DROP_FOLDER_NAME_KEY.format(course_id=course_id), name)


async def get_drop_folder_name(redis: Redis, course_id: str) -> str | None:
    raw = await redis.get(DROP_FOLDER_NAME_KEY.format(course_id=course_id))
    if not raw:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


# Faculty copy a PDF into the drop folder, so the converted file has a
# different Canvas id from the one students open in Modules or Pages. The
# content hash recognizes the same document under another file id, and the
# accessible version is attached to every copy.

CONTENT_HASH_KEY = ck("canvas:course:{course_id}:hash:{sha256}")


async def get_job_for_hash(
    redis: Redis, course_id: str, sha256: str,
) -> str | None:
    raw = await redis.get(
        CONTENT_HASH_KEY.format(course_id=course_id, sha256=sha256)
    )
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


async def put_job_for_hash(
    redis: Redis, course_id: str, sha256: str, reflow_job_id: str,
) -> None:
    """Remember which job converted this content, so a re-drop of the same
    file is recognized instead of paid for again."""
    await redis.set(
        CONTENT_HASH_KEY.format(course_id=course_id, sha256=sha256),
        reflow_job_id,
    )


# Maps a file to the job of another file with the same content. The overlay
# uses it so the accessible version shows on the copy students open (often
# the one linked from a module), not only on the copy in the drop folder.
FILE_ALIAS_KEY = ck("canvas:course:{course_id}:file-alias:{file_id}")


async def get_file_alias(
    redis: Redis, course_id: str, file_id: str,
) -> str | None:
    raw = await redis.get(
        FILE_ALIAS_KEY.format(course_id=course_id, file_id=file_id)
    )
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


async def put_file_alias(
    redis: Redis, course_id: str, file_id: str, reflow_job_id: str,
) -> None:
    await redis.set(
        FILE_ALIAS_KEY.format(course_id=course_id, file_id=file_id),
        reflow_job_id,
    )


async def put_job(
    redis: Redis, job: CanvasJob, *, only_if: dict[str, Any] | None = None,
) -> bool:
    """Save a job. Returns False when nothing was written.

    A job built in code (a new one) is written as is. A job read from Redis
    writes back only the fields its holder changed since reading it, merged
    onto the record as stored now (see the section above), and is then
    brought up to date with what other writers saved meanwhile. A job that
    was deleted after it was read (the file was removed, retention, erasure)
    is not recreated.

    ``only_if`` makes the write conditional on stored values, for writers
    acting on a judgment that is only valid while those values hold (the
    stale-job sweeper failing a job that is still ``processing``).
    """
    key = JOB_KEY.format(job_id=job.reflow_job_id)
    mine = _plain(asdict(job))
    loaded = getattr(job, _LOADED_ATTR, None)
    if loaded is None:
        if only_if:
            raise ValueError("only_if needs a job that was read from Redis")
        payload: dict[str, Any] | None = mine
        await redis.set(key, json.dumps(mine))
    else:
        try:
            payload = await _write_merged(redis, key, loaded, mine, only_if)
        except _ConditionFailedError:
            return False
        if payload is None:
            logger.info(
                "Job %s was deleted while being updated; not recreating it",
                job.reflow_job_id,
            )
            return False
        _adopt(job, payload)
    _remember(job, payload)
    # The overlay caches scores for a day; clear it so a status change shows
    # at once. A failed delete must not break the status write.
    try:
        await redis.delete(ck("canvas:score:{job_id}").format(job_id=job.reflow_job_id))
    except Exception:
        pass
    return True


async def get_job(redis: Redis, reflow_job_id: str) -> CanvasJob | None:
    raw: Any = await redis.get(JOB_KEY.format(job_id=reflow_job_id))
    if raw is None:
        return None
    return job_from_dict(json.loads(raw))


# Iris deletes sessions when its retention runs out, and a document converted
# in parts has no single session to read from, so the stitched body is kept
# here next to its job.

IRIS_BODY_KEY = ck("canvas:iris-body:{job_id}")
# Set (with a TTL) whenever the bridge sees a part queued or running in
# Iris, so the stale-job sweeper can tell "Iris is busy" from "nothing is
# happening". Long documents legitimately take more than an hour.
IRIS_ACTIVITY_KEY = ck("canvas:iris-activity:{job_id}")
# Figure uploads: a "wait before trying again" marker after a failed
# attempt, and the number of attempts, so a document whose figures cannot be
# uploaded is not downloaded again on every tick.
IRIS_FIGURES_RETRY_KEY = ck("canvas:iris-figures-retry:{job_id}")
IRIS_FIGURES_ATTEMPTS_KEY = ck("canvas:iris-figures-attempts:{job_id}")


def _text(raw: Any) -> str | None:
    if raw is None:
        return None
    return raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)


async def get_iris_body(redis: Redis, job_id: str) -> str | None:
    return _text(await redis.get(IRIS_BODY_KEY.format(job_id=job_id)))


async def put_iris_body(redis: Redis, job_id: str, body_html: str) -> None:
    await redis.set(IRIS_BODY_KEY.format(job_id=job_id), body_html)


async def mark_iris_activity(redis: Redis, job_id: str, ttl_seconds: int) -> None:
    await redis.set(
        IRIS_ACTIVITY_KEY.format(job_id=job_id), str(time.time()), ex=max(60, int(ttl_seconds)),
    )


async def has_recent_iris_activity(redis: Redis, job_id: str) -> bool:
    return bool(await redis.exists(IRIS_ACTIVITY_KEY.format(job_id=job_id)))


def content_keys(job_id: str) -> list[str]:
    """Every per-job key holding converted content or derived state.

    One list so the purge paths (deleted file, retention, erasure) cannot
    drift apart as content keys are added.
    """
    return [
        IRIS_BODY_KEY.format(job_id=job_id),
        IRIS_ACTIVITY_KEY.format(job_id=job_id),
        IRIS_FIGURES_RETRY_KEY.format(job_id=job_id),
        IRIS_FIGURES_ATTEMPTS_KEY.format(job_id=job_id),
        EDITED_HTML_KEY.format(job_id=job_id),
        ck("canvas:score:{job_id}").format(job_id=job_id),
    ]


def forget_job_files(job_id: str) -> None:
    """Delete what the connector keeps on disk for a job: the tagged PDF
    Iris made for its "Searchable PDF" (see ``tagged_pdf_store``).

    Every path that deletes :func:`content_keys` calls this too, so a
    purged, expired or erased document leaves no copy behind.
    """
    from .tagged_pdf_store import forget

    try:
        forget(job_id)
    except Exception:  # a purge goes on regardless
        logger.exception("Could not delete the stored files of job %s", job_id)


async def get_file_page(redis: Redis, course_id: str, file_id: str) -> str | None:
    raw: Any = await redis.get(
        FILE_PAGE_KEY.format(course_id=course_id, file_id=file_id)
    )
    if raw is None:
        return None
    return raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)


async def put_file_page(
    redis: Redis, course_id: str, file_id: str, page_ref: str
) -> None:
    if not page_ref:
        return
    await redis.set(
        FILE_PAGE_KEY.format(course_id=course_id, file_id=file_id), page_ref
    )


async def purge_job(redis: Redis, job: CanvasJob) -> None:
    """Forget a job and every trace that would resurrect or display it, when
    the Canvas file behind it is gone or has been replaced.

    A processed marker left behind would stop a re-upload of the same file
    from converting; a page mapping left behind would aim a future
    conversion at the deleted document's page.
    """
    course = job.canvas_course_id
    await redis.delete(JOB_KEY.format(job_id=job.reflow_job_id))
    for key in content_keys(job.reflow_job_id):
        await redis.delete(key)
    forget_job_files(job.reflow_job_id)
    await forget_hash_pointer(redis, job)
    if job.canvas_file_id:
        await redis.srem(PROCESSED_KEY.format(course_id=course), job.canvas_file_id)
        await redis.delete(
            FILE_PAGE_KEY.format(course_id=course, file_id=job.canvas_file_id)
        )
        await redis.delete(
            FILE_ALIAS_KEY.format(course_id=course, file_id=job.canvas_file_id)
        )


async def forget_hash_pointer(redis: Redis, job: CanvasJob) -> None:
    """Drop the content-hash pointer to ``job`` (if it still points there),
    so the same bytes uploaded again are converted rather than aliased onto
    a job that no longer exists."""
    sha = job.source_sha256
    if not sha or not job.canvas_course_id:
        return
    hash_key = CONTENT_HASH_KEY.format(course_id=job.canvas_course_id, sha256=sha)
    if _text(await redis.get(hash_key)) == job.reflow_job_id:
        await redis.delete(hash_key)


async def forget_job_pointers(redis: Redis, job: CanvasJob) -> None:
    """Drop every pointer that leads to ``job``: its content hash and the
    file aliases of byte-identical copies. For erasure; it scans the
    course's aliases."""
    await forget_hash_pointer(redis, job)
    if not job.canvas_course_id:
        return
    pattern = FILE_ALIAS_KEY.format(course_id=job.canvas_course_id, file_id="*")
    cursor = 0
    while True:
        cursor, keys = await redis.scan(cursor=cursor, match=pattern, count=200)
        for raw in keys:
            if _text(await redis.get(raw)) == job.reflow_job_id:
                await redis.delete(raw)
        if cursor == 0:
            break


async def list_course_jobs(redis: Redis, course_id: str) -> list[CanvasJob]:
    """Every bridge record belonging to one course, oldest first.

    Scanning is fine at course scale: one course holds tens of records, not
    thousands, and the review page is opened by hand rather than polled.
    """
    out: list[CanvasJob] = []
    cursor = 0
    pattern = JOB_KEY.format(job_id="*")
    while True:
        cursor, keys = await redis.scan(cursor=cursor, match=pattern, count=200)
        for raw_key in keys:
            key = raw_key.decode() if isinstance(raw_key, bytes) else str(raw_key)
            raw: Any = await redis.get(key)
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if str(data.get("canvas_course_id") or "") != str(course_id):
                continue
            try:
                out.append(job_from_dict(data))
            except TypeError:
                # Record written by an older schema. Skip rather than break
                # the whole listing for one stale key.
                continue
        if cursor == 0:
            break
    out.sort(key=lambda j: j.created_at)
    return out


EDITED_HTML_KEY = ck("canvas:edited:{job_id}")


async def get_edited_html(redis: Redis, job_id: str) -> str | None:
    raw: Any = await redis.get(EDITED_HTML_KEY.format(job_id=job_id))
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    return str(raw)


async def put_edited_html(redis: Redis, job_id: str, html: str) -> None:
    """Save a faculty edit: every format is made from it from then on."""
    await redis.set(EDITED_HTML_KEY.format(job_id=job_id), html)


async def clear_edited_html(redis: Redis, job_id: str) -> None:
    await redis.delete(EDITED_HTML_KEY.format(job_id=job_id))


# Bump this when the disclaimer wording changes: everyone accepts it again.
CURRENT_CONSENT_VERSION = "2.1"


def consent_version() -> str:
    """The version of the disclaimer people accept here. Where documents go is
    part of it: the public Iris, the shared Iris another campus runs, or the
    campus's own. Moving from one to another asks everyone again."""
    from ..conversion.iris.client import uses_public_iris

    if uses_public_iris():
        return f"{CURRENT_CONSENT_VERSION}-public"
    campus = current()
    if not campus.is_home and campus.iris() is None:
        return f"{CURRENT_CONSENT_VERSION}-shared"
    return CURRENT_CONSENT_VERSION


CONSENT_KEY = ck("canvas:consent:{user_id}")
CONSENT_AUDIT_KEY = ck("canvas:consent:audit")


@dataclass
class ConsentRecord:
    user_id: str
    user_name: str | None
    user_email: str | None
    course_id: str | None
    version: str
    agreed_at: float  # unix seconds
    user_agent: str | None = None
    ip: str | None = None


async def get_consent(redis: Redis, user_id: str) -> ConsentRecord | None:
    raw: Any = await redis.get(CONSENT_KEY.format(user_id=user_id))
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        return ConsentRecord(**data)
    except (json.JSONDecodeError, TypeError) as exc:
        logger.warning("Corrupt consent record for %s: %s", user_id, exc)
        return None


async def put_consent(redis: Redis, record: ConsentRecord) -> None:
    """Save the acceptance, and add it to the consent log, which keeps every
    acceptance (who, when, which version, from which address)."""
    payload = json.dumps(asdict(record))
    await redis.set(CONSENT_KEY.format(user_id=record.user_id), payload)
    await redis.rpush(CONSENT_AUDIT_KEY.format(), payload)


# One entry per approve, reject, unpublish, replace or privacy decision.
APPROVAL_AUDIT_KEY = ck("canvas:approval:audit")


async def append_approval_event(
    redis: Redis,
    *,
    job_id: str,
    action: str,
    actor_user_id: str,
    actor_name: str | None,
    comment: str | None = None,
    actor_ip: str | None = None,
    course_id: str | None = None,
) -> None:
    """Append an event to the audit log. ``action`` is one of approve,
    reject, unpublish, replace, pii_approve or pii_deny."""
    payload = json.dumps({
        "job_id": job_id,
        "action": action,
        "actor_user_id": actor_user_id,
        "actor_name": actor_name,
        "actor_ip": actor_ip,
        "course_id": course_id,
        "comment": comment,
        "at": time.time(),
    })
    await redis.rpush(APPROVAL_AUDIT_KEY.format(), payload)


async def list_approval_events(redis: Redis, *, since: float | None = None) -> list[dict[str, Any]]:
    """Every approval event, oldest first, from ``since`` on when given."""
    raw = await redis.lrange(APPROVAL_AUDIT_KEY.format(), 0, -1)
    out: list[dict[str, Any]] = []
    for item in raw:
        try:
            decoded = item.decode() if isinstance(item, bytes) else str(item)
            data = json.loads(decoded)
        except (json.JSONDecodeError, AttributeError):
            continue
        at = data.get("at")
        if since is not None and (at is None or at < since):
            continue
        out.append(data)
    return out


def needs_consent(record: ConsentRecord | None) -> bool:
    if record is None:
        return True
    return record.version != consent_version()


async def purge_old_canvas_records(
    redis: Redis,
    *,
    job_retention_seconds: int,
    audit_retention_seconds: int,
) -> dict[str, int]:
    """Delete jobs and audit entries older than their retention windows.

    The watcher calls this every few hours. Jobs and audit entries have
    separate windows, so audit history can outlive the jobs it describes;
    0 or less keeps them forever. Published documents are never purged.
    Returns ``{bucket: count_removed}`` for the log.
    """
    now = time.time()
    out = {"jobs_removed": 0, "audit_events_removed": 0}

    if job_retention_seconds > 0:
        cutoff = now - job_retention_seconds
        cursor = 0
        while True:
            cursor, keys = await redis.scan(
                cursor=cursor, match=ck("canvas:job:*").format(), count=200
            )
            for raw_key in keys:
                key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
                job_id = key.rsplit(":", 1)[-1]
                job = await get_job(redis, job_id)
                if job is None:
                    continue
                if (job.created_at or 0) > cutoff:
                    continue
                # A published document stays as long as students use it.
                if job.status == "published":
                    continue
                await redis.delete(key)
                for content_key in content_keys(job_id):
                    await redis.delete(content_key)
                forget_job_files(job_id)
                await forget_hash_pointer(redis, job)
                out["jobs_removed"] += 1
            if cursor == 0:
                break

    # Events are appended in time order, so the old ones are at the head of
    # the list. LTRIM drops them in one atomic step and keeps any event
    # appended meanwhile. An entry that cannot be read stops the trim.
    if audit_retention_seconds > 0:
        cutoff = now - audit_retention_seconds
        old = 0
        for item in await redis.lrange(APPROVAL_AUDIT_KEY.format(), 0, -1):
            decoded = item.decode() if isinstance(item, bytes) else str(item)
            try:
                at = json.loads(decoded).get("at")
            except (json.JSONDecodeError, TypeError, AttributeError):
                break
            if not isinstance(at, (int, float)) or at >= cutoff:
                break
            old += 1
        if old:
            await redis.ltrim(APPROVAL_AUDIT_KEY.format(), old, -1)
            out["audit_events_removed"] = old

    return out
