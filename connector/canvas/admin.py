"""What a campus's admin page shows and changes, and who may open it.

Root account administrators in the campus's Canvas may always open it (the
launch's ``$Canvas.user.isRootAccountAdmin``). So may the people added on the
page, Canvas administrators or not, and on the home campus the people listed
in ``TOOL_ADMINS`` (Canvas user IDs). The page adds a person by login ID, the
username they sign in to Canvas with (``$Canvas.user.loginId``; a NetID at
many schools), or by Canvas user ID, the number in their Canvas profile's
address (``/users/12345``). They see usage across the campus's courses and can
change the settings in ``EDITABLE`` and who else may open the page.

A change is kept in Redis with the campus's data and applies to that campus
alone, from the next request or worker pass on, with no restart. It stands
until it is changed again or reset, which brings back the deployment's value
from the environment.
"""

from __future__ import annotations

import calendar
import json
import logging
import time
from collections import Counter
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import TypeAdapter, ValidationError
from redis.asyncio import Redis

from ..campus.scope import current, replace_overrides, setting
from ..config import Settings, settings
from .identity import same_canvas_user
from .spend_cap import get_campus_spend_cents, get_monthly_spend_cents
from .state import job_from_dict, list_approval_events
from .tenant import HOME, campus_prefix, ck

if TYPE_CHECKING:
    from ..campus.model import Campus

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Editable:
    group: str
    label: str
    help: str = ""


EDITABLE: dict[str, Editable] = {
    "canvas_convert_new_uploads": Editable(
        "Conversion", "Convert PDFs as they are uploaded to a course",
        "PDFs that were in a course before stay as they are unless an instructor picks them.",
    ),
    "canvas_require_course_optin": Editable(
        "Conversion", "Convert a course's existing PDFs only when an instructor turns that on",
        "Off converts every PDF in every course the tool works in.",
    ),
    "iris_max_document_pages": Editable(
        "Conversion", "Longest PDF to convert, in pages", "0 means no limit.",
    ),
    "privacy_check": Editable(
        "Privacy check", "Check documents for personal information before they go to Iris",
        "A document with a Social Security number, card number, birth date, student id or a long "
        "list of contacts waits for an instructor's decision.",
    ),
    "privacy_check_list_size": Editable(
        "Privacy check", "Hold a document listing at least this many email addresses or phone numbers",
    ),
    "privacy_check_ocr_pages": Editable(
        "Privacy check", "Scanned pages to read for the check", "0 skips scanned pages.",
    ),
    "privacy_check_hold_unchecked": Editable(
        "Privacy check", "Also hold documents with scanned pages the check could not read",
    ),
    "canvas_monthly_spend_cap_usd_default": Editable(
        "Spending", "Monthly spending cap per course, in US dollars", "0 means no cap.",
    ),
    "canvas_monthly_spend_cap_overrides": Editable(
        "Spending", "Caps for particular courses",
        'Course id and dollars, as JSON: {"12345": 250}. Blank for none.',
    ),
}

_OVERRIDES = "admin:settings"
_OVERRIDES_KEY = ck(_OVERRIDES)
_LOG_KEY = ck("admin:settings:log")
_PEOPLE_KEY = ck("admin:people")
_LOG_KEEP = 200

NOT_AN_ADMIN = (
    "This page is for the administrators of Equalify Iris. To get access, ask one of them "
    "to add you by your login ID, the username you sign in to Canvas with."
)

# How a person added on the page is identified.
LOGIN_ID = "login_id"
CANVAS_USER_ID = "canvas_user_id"
_KIND_LABEL = {LOGIN_ID: "login ID", CANVAS_USER_ID: "Canvas user ID"}


def _ids(raw: str) -> frozenset[str]:
    return frozenset(part.strip() for part in str(raw or "").split(",") if part.strip())


def admin_ids() -> frozenset[str]:
    """``TOOL_ADMINS``: Canvas user IDs on the home campus, from the environment."""
    return _ids(settings.tool_admins) if current().is_home else frozenset()


def operator_ids() -> frozenset[str]:
    """``SERVICE_OPERATORS``, or ``TOOL_ADMINS`` when that is blank: who runs the
    service for every campus. Canvas user IDs on the home campus."""
    return _ids(settings.service_operators) or _ids(settings.tool_admins)


def is_operator(campus_slug: str, canvas_user_id: str | None) -> bool:
    """Someone on the home campus listed as running the service."""
    return campus_slug in ("", HOME) and bool(canvas_user_id) and any(
        same_canvas_user(canvas_user_id, other) for other in operator_ids()
    )


def _person_key(kind: str, value: str) -> str:
    return f"{kind}:{value.lower() if kind == LOGIN_ID else value}"


async def added_people(redis: Redis) -> dict[str, dict[str, Any]]:
    """The people added on the admin page, by key (``login_id:<id>`` or
    ``canvas_user_id:<id>``), each with its kind and value."""
    out: dict[str, dict[str, Any]] = {}
    for key, value in (await redis.hgetall(_PEOPLE_KEY.format())).items():
        try:
            entry = json.loads(_decode(value))
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and entry.get("kind") in _KIND_LABEL and entry.get("value"):
            out[_decode(key)] = entry
    return out


async def may_administer(
    redis: Redis, *, root_admin: bool, canvas_user_id: str | None, login_id: str | None = None,
) -> bool:
    """For the current campus: a root account administrator in its Canvas, or
    someone added on its admin page (or, on the home campus, listed in
    ``TOOL_ADMINS``)."""
    if root_admin:
        return True
    added = (await added_people(redis)).values()
    ids = admin_ids() | {str(e["value"]) for e in added if e["kind"] == CANVAS_USER_ID}
    if canvas_user_id and any(same_canvas_user(canvas_user_id, other) for other in ids):
        return True
    login = str(login_id or "").strip().lower()
    return bool(login) and any(e["kind"] == LOGIN_ID and str(e["value"]).lower() == login for e in added)


async def people(redis: Redis) -> list[dict[str, Any]]:
    """Who may open the admin page besides root account administrators."""
    rows: list[dict[str, Any]] = [
        {"key": _person_key(CANVAS_USER_ID, cid), "kind": CANVAS_USER_ID, "value": cid, "name": "",
         "source": "environment"}
        for cid in sorted(admin_ids(), key=lambda v: (len(v), v))
    ]
    seen = {row["key"] for row in rows}
    added = await added_people(redis)
    for key, who in sorted(added.items(), key=lambda kv: (str(kv[1].get("name") or "").lower(), kv[0])):
        if key not in seen:
            rows.append({
                "key": key, "kind": who["kind"], "value": who["value"], "name": who.get("name", ""),
                "source": "page", "added_by": who.get("added_by"), "added_at": who.get("added_at"),
            })
    return rows


def _who(kind: str, value: str, name: str) -> str:
    named = f"{_KIND_LABEL[kind]} {value}"
    return f"{name} ({named})" if name else named


async def add_person(redis: Redis, kind: str, value: str, name: str, *, by: str) -> None:
    """Let someone open the admin page, by login ID or Canvas user ID.
    ValueError, saying why, when the value can't be one."""
    value = str(value or "").strip()
    if kind == LOGIN_ID:
        if not value or len(value) > 100 or any(ch.isspace() for ch in value):
            raise ValueError("Enter the login ID the person signs in to Canvas with, such as jdoe12.")
    elif kind == CANVAS_USER_ID:
        if not value.isdigit() or len(value) > 20:
            raise ValueError(
                "A Canvas user ID is a number: the one at the end of the person's Canvas profile "
                "address, such as 12345 in /users/12345."
            )
    else:
        raise ValueError("Add a person by login ID or by Canvas user ID.")
    name = " ".join(str(name or "").split())[:120]
    entry = {"kind": kind, "value": value, "name": name, "added_by": by, "added_at": time.time()}
    await redis.hset(_PEOPLE_KEY.format(), _person_key(kind, value), json.dumps(entry))
    await log_change(redis, by=by, text=f"added {_who(kind, value, name)} to the people who can open this page")
    logger.info("Admin %s added %s %s to the tool's administrators", by, _KIND_LABEL[kind], value)


async def remove_person(redis: Redis, key: str, *, by: str) -> bool:
    """Take someone added on the page off it, by the key ``people`` gives.
    False when they were not on it."""
    was = (await added_people(redis)).get(str(key or ""))
    if was is None:
        return False
    await redis.hdel(_PEOPLE_KEY.format(), key)
    who = _who(was["kind"], str(was["value"]), str(was.get("name") or ""))
    await log_change(redis, by=by, text=f"removed {who} from the people who can open this page")
    logger.info("Admin %s removed %s %s from the tool's administrators", by, _KIND_LABEL[was["kind"]], was["value"])
    return True


async def log_change(redis: Redis, **entry: Any) -> None:
    """A line in the current campus's change log, which its admin page shows."""
    key = _LOG_KEY.format()
    await redis.lpush(key, json.dumps({"at": time.time(), **entry}))
    await redis.ltrim(key, 0, _LOG_KEEP - 1)


@cache
def _environment() -> Settings:
    """The settings as the environment and ``.env`` give them."""
    return Settings()


def environment_value(name: str) -> Any:
    return getattr(_environment(), name)


def validate(name: str, value: Any) -> Any:
    """``value`` as setting ``name`` takes it, or ValueError saying why not."""
    if name not in EDITABLE:
        raise ValueError(f"{name} cannot be changed here")
    field = Settings.model_fields[name]
    if field.annotation is bool and isinstance(value, str):
        value = value.strip().lower() in ("1", "true", "on", "yes")
    kind: Any = Annotated[field.annotation, *field.metadata] if field.metadata else field.annotation
    try:
        checked: Any = TypeAdapter(kind).validate_python(value)
    except ValidationError as exc:
        raise ValueError(exc.errors()[0].get("msg", "not a valid value")) from exc
    if name == "canvas_monthly_spend_cap_overrides" and str(checked).strip():
        try:
            caps = json.loads(str(checked))
        except json.JSONDecodeError as exc:
            raise ValueError('Write the caps as JSON, like {"12345": 250}') from exc
        if not isinstance(caps, dict) or not all(
            str(k).isdigit() and isinstance(v, int) and not isinstance(v, bool) and v >= 0 for k, v in caps.items()
        ):
            raise ValueError('Each cap is a course id and a whole number of dollars, like {"12345": 250}')
        checked = json.dumps({str(k): v for k, v in caps.items()}, separators=(",", ":"))
    return checked


def _decode(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def campus_overrides(redis: Redis, campus: Campus) -> dict[str, Any]:
    """The settings ``campus``'s admins changed, checked again: a value that is
    no longer valid, or a setting no longer on the page, is left out."""
    raw = await redis.hgetall(f"{campus_prefix(campus.slug)}:{_OVERRIDES}")
    out: dict[str, Any] = {}
    for key, value in raw.items():
        name = _decode(key)
        if name not in EDITABLE:
            continue
        try:
            out[name] = validate(name, json.loads(_decode(value)))
        except (json.JSONDecodeError, ValueError):
            logger.warning("Campus %s: ignoring the saved value of %s, which is not valid any more",
                           campus.slug, name)
    return out


async def save(redis: Redis, changes: dict[str, Any], *, by: str) -> None:
    """Save ``changes`` (setting name to value) for the current campus. A value
    equal to the environment's resets the setting. Every change is logged.
    Raises ValueError, naming the setting, when a value is not valid; nothing
    is saved then."""
    checked: dict[str, Any] = {}
    for name, value in changes.items():
        try:
            checked[name] = validate(name, value)
        except ValueError as exc:
            raise ValueError(f"{EDITABLE[name].label if name in EDITABLE else name}: {exc}") from exc
    for name, value in checked.items():
        old = setting(name)
        if value == old:
            continue
        if value == environment_value(name):
            await redis.hdel(_OVERRIDES_KEY.format(), name)
        else:
            await redis.hset(_OVERRIDES_KEY.format(), name, json.dumps(value))
        await log_change(redis, by=by, name=name, old=old, new=value)
        logger.info("Admin %s changed %s from %r to %r on campus %s", by, name, old, value, current().slug)
    replace_overrides(await campus_overrides(redis, current()))


async def describe(redis: Redis) -> dict[str, Any]:
    """The editable settings as the admin page shows them, and recent changes."""
    stored = await campus_overrides(redis, current())
    rows = []
    for name, meta in EDITABLE.items():
        annotation = Settings.model_fields[name].annotation
        rows.append({
            "name": name,
            "group": meta.group,
            "label": meta.label,
            "help": meta.help,
            "kind": "bool" if annotation is bool else "int" if annotation is int else "text",
            "value": setting(name),
            "environment": environment_value(name),
            "changed": name in stored,
        })
    log = [json.loads(_decode(item)) for item in await redis.lrange(_LOG_KEY.format(), 0, 19)]
    for entry in log:
        if "name" in entry:
            entry["label"] = EDITABLE[entry["name"]].label if entry["name"] in EDITABLE else entry["name"]
    campus = current()
    try:
        key_set = bool(campus.api_client_id and campus.api_secret())
    except RuntimeError:  # stored under another TOKEN_ENCRYPTION_KEY
        key_set = False
    return {
        "settings": rows, "changes": log, "people": await people(redis),
        "campus": {"name": campus.label, "home": campus.is_home, "paused": not campus.active,
                   "api_client_id": campus.api_client_id, "api_key_set": key_set},
    }


def _month_start(now: float | None = None) -> float:
    """The start of the current month, UTC, as the spend caps count it."""
    t = time.gmtime(now if now is not None else time.time())
    return float(calendar.timegm((t.tm_year, t.tm_mon, 1, 0, 0, 0)))


async def usage(redis: Redis) -> dict[str, Any]:
    """Counts across the campus's courses: documents by status, pages
    converted, this month's spending, and what instructors decided this month."""
    month_start = _month_start()
    by_status: Counter[str] = Counter()
    courses: dict[str, dict[str, Any]] = {}
    pages_total = pages_month = 0
    cursor = 0
    while True:
        cursor, keys = await redis.scan(cursor=cursor, match=ck("canvas:job:*").format(), count=500)
        for value in (await redis.mget(keys)) if keys else []:
            if not value:
                continue
            try:
                job = job_from_dict(json.loads(_decode(value)))
            except (json.JSONDecodeError, TypeError):
                continue
            by_status[str(job.status)] += 1
            row = courses.setdefault(job.canvas_course_id, {
                "course_id": job.canvas_course_id, "documents": 0, "published": 0, "pages": 0,
            })
            row["documents"] += 1
            row["published"] += int(job.status == "published")
            if job.completed_at and job.source_page_count:
                row["pages"] += job.source_page_count
                pages_total += job.source_page_count
                if job.completed_at >= month_start:
                    pages_month += job.source_page_count
        if cursor == 0:
            break
    spend_month = 0
    for course_id, row in courses.items():
        row["spend_month_cents"] = await get_monthly_spend_cents(redis, course_id)
        spend_month += row["spend_month_cents"]
    decisions = Counter(str(e.get("action")) for e in await list_approval_events(redis, since=month_start))
    from ..conversion import get_conversion_service

    campus = current()
    service = get_conversion_service()
    return {
        "campus": {"name": campus.label, "home": campus.is_home,
                   "cap_cents": campus.monthly_cap_usd * 100,
                   "spend_this_month_cents": await get_campus_spend_cents(redis)},
        "iris": {"url": service.base_url, "public": service.is_public,
                 "shared": campus.iris() is None and not campus.is_home},
        "documents": sum(by_status.values()),
        "by_status": dict(by_status),
        "courses": sorted(courses.values(), key=lambda r: (-r["documents"], r["course_id"])),
        "pages_converted": pages_total,
        "pages_converted_this_month": pages_month,
        "spend_this_month_cents": spend_month,
        "decisions_this_month": dict(decisions),
        "month_start": month_start,
    }
