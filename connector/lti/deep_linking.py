"""LTI Deep Linking 2.0 from the Rich Content Editor (``editor_button``).

Faculty pick documents from their course whose accessible PDF is tagged, and
the tool answers Canvas with a signed ``LtiDeepLinkingResponse`` holding links
to those PDFs. Canvas inserts them where the editor's cursor is.

Set up as Instructure's Deep Linking page (``file.content_item``) describes:
an ``editor_button`` placement with ``message_type: LtiDeepLinkingRequest``.
Canvas fully supports the ``html`` content item and the ``link`` item's
``title``. The response JWT and its form post follow IMS Deep Linking 2.0,
which that page links to.

Links point at the connector's "Searchable PDF" format
(``/canvas/panorama/alt/<job>/ocr``): Iris's tagged copy of the original, or
the connector's tagged rendering of faculty edits. Only published documents
are offered; that endpoint serves them to anyone with the link.

Nothing here sets cookies. Canvas opens the picker in an iframe, where the
browser may block them, so the launch context waits in Redis under a random
one-time token that the form carries.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import HTMLResponse
from jwcrypto import jwk, jwt
from redis.asyncio import Redis

from ..campus.scope import enter
from ..campus.store import get_campus
from ..canvas.tenant import tk
from ..config import settings
from ..origins import origin_of
from .config import get_lti_settings
from .html import esc, new_nonce, page
from .jwt_validation import DEEP_LINKING_SETTINGS_CLAIM, LaunchClaims
from .roles import is_staff

logger = logging.getLogger(__name__)

CONTEXT_KEY = tk("canvas:dl:{token}")
CONTEXT_TTL_SECONDS = 3600
RESPONSE_TTL_SECONDS = 300
_TOKEN_SHAPE = re.compile(r"[A-Za-z0-9_-]{32,128}")

MESSAGE_TYPE = "https://purl.imsglobal.org/spec/lti/claim/message_type"
VERSION = "https://purl.imsglobal.org/spec/lti/claim/version"
DEPLOYMENT_ID = "https://purl.imsglobal.org/spec/lti/claim/deployment_id"
CONTENT_ITEMS = "https://purl.imsglobal.org/spec/lti-dl/claim/content_items"
DATA = "https://purl.imsglobal.org/spec/lti-dl/claim/data"

TOOL_NAME = "Equalify Iris"


@dataclass(frozen=True)
class TaggedDoc:
    job_id: str
    title: str
    file_name: str
    pages: int | None


def public_base(request: Request) -> str:
    configured = (settings.lti_public_url or "").strip().rstrip("/")
    return configured or str(request.base_url).rstrip("/")


def pdf_url(base: str, job_id: str) -> str:
    return f"{base}/canvas/panorama/alt/{quote(job_id, safe='')}/ocr"


def link_text(doc: TaggedDoc) -> str:
    return f"{doc.title} (accessible PDF)"


def _course_usable(course_id: str) -> bool:
    # Outside a course Canvas leaves "$Canvas.course.id" unexpanded.
    return bool(course_id) and not course_id.startswith("$")


def _doc(job: Any) -> TaggedDoc:
    from ..canvas.content import title_for

    pages = job.source_page_count if isinstance(job.source_page_count, int) else None
    return TaggedDoc(job.reflow_job_id, title_for(job), str(job.canvas_file_name or ""), pages)


async def tagged_documents(redis: Redis, course_id: str) -> list[TaggedDoc]:
    """The course's published documents, by title. Each has a tagged PDF:
    Iris's copy, or the connector's rendering of the HTML when the document
    was edited or Iris could not tag it."""
    from ..canvas.state import list_course_jobs

    docs = [
        _doc(job)
        for job in await list_course_jobs(redis, course_id)
        if job.status == "published"
    ]
    docs.sort(key=lambda d: (d.title.casefold(), d.job_id))
    return docs


async def _published(redis: Redis, course_id: str, job_ids: list[str]) -> list[TaggedDoc]:
    """``job_ids`` that are still published and in ``course_id``."""
    from ..canvas.state import get_job

    out: list[TaggedDoc] = []
    for job_id in job_ids:
        job = await get_job(redis, job_id)
        if (
            job is not None
            and job.status == "published"
            and str(job.canvas_course_id) == str(course_id)
        ):
            out.append(_doc(job))
    out.sort(key=lambda d: (d.title.casefold(), d.job_id))
    return out


async def start(request: Request, redis: Redis, claims: LaunchClaims) -> HTMLResponse:
    """Answer a validated ``LtiDeepLinkingRequest`` with the picker.

    Reads only the connector's own records: no Canvas API calls, no platform
    or course registry writes, no cookies. That keeps it safe to run from
    Canvas beta and test too.
    """
    dl = claims.raw.get(DEEP_LINKING_SETTINGS_CLAIM) or {}
    accept_types = [t for t in (dl.get("accept_types") or []) if isinstance(t, str)]
    context: dict[str, Any] = {
        "return_url": dl["deep_link_return_url"],
        "has_data": "data" in dl,
        "data": dl.get("data"),
        "accept_types": accept_types,
        "accept_multiple": bool(dl.get("accept_multiple", False)),
        "issuer": claims.issuer,
        "client_id": claims.audience,
        "deployment_id": claims.deployment_id,
        "course_id": claims.course_id,
        "course_title": claims.course_title,
        "user_id": claims.user_id,
        "environment": claims.environment,
        "campus": claims.campus,
        "base": public_base(request),
        "job_ids": [],
    }

    token = secrets.token_urlsafe(32)
    if not is_staff(claims.roles):
        problem = ("Only course staff can insert accessible PDFs",
                   "Instructors, TAs and course designers can add these links.")
    elif not _course_usable(claims.course_id):
        problem = ("Open the editor in a course",
                   "Equalify Iris links a course's documents, so this works only in a course.")
    elif await _needs_disclaimer(redis, claims.user_id):
        # The same rule as the course navigation launch: nothing in this tool
        # until its user has accepted the current Iris disclaimer. Accepting
        # happens in Equalify Iris (course navigation), which runs in
        # its own tab; this picker runs in Canvas's iframe without cookies.
        problem = ("Accept the Iris disclaimer first",
                   "Before you add accessible PDFs, open Equalify Iris in this course's "
                   "navigation and accept the Iris disclaimer. Then come back here.")
    elif not {"html", "link"} & set(accept_types):
        problem = ("Links can't go here",
                   "This part of Canvas doesn't accept links from this tool.")
    else:
        problem = None

    # A launch that can't pick anything can still answer Canvas (Close sends
    # an empty selection), but never with documents, whatever the form says.
    context["allowed"] = problem is None
    docs: list[TaggedDoc] = []
    if problem is None:
        docs = await tagged_documents(redis, claims.course_id)
        context["job_ids"] = [d.job_id for d in docs]
    await _save(redis, token, context)

    logger.info(
        "deep linking picker: course=%s env=%s staff=%s accept=%s multiple=%s",
        claims.course_id, claims.environment, is_staff(claims.roles),
        ",".join(accept_types), context["accept_multiple"],
    )
    if problem is not None:
        return _message_page(token, *problem)
    return picker_page(token, docs, context)


async def _needs_disclaimer(redis: Redis, user_id: str) -> bool:
    """True until the user has accepted the current Iris disclaimer."""
    from ..canvas.state import get_consent, needs_consent

    return needs_consent(await get_consent(redis, user_id))


async def _save(redis: Redis, token: str, context: dict[str, Any]) -> None:
    await redis.set(CONTEXT_KEY.format(token=token), json.dumps(context), ex=CONTEXT_TTL_SECONDS)


async def _load(redis: Redis, token: str) -> dict[str, Any] | None:
    if not _TOKEN_SHAPE.fullmatch(token or ""):
        return None
    raw: Any = await redis.get(CONTEXT_KEY.format(token=token))
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


async def respond(request: Request, redis: Redis) -> HTMLResponse:
    """The picker's submit: sign the selection (or nothing, on Cancel) and
    send it back to Canvas."""
    form = await request.form()
    token = str(form.get("token") or "")
    action = str(form.get("action") or "insert")
    chosen = [str(v) for v in form.getlist("doc")]

    context = await _load(redis, token)
    campus = await get_campus(redis, str(context.get("campus") or "")) if context else None
    if context is None or campus is None:
        return _message_page(
            None,
            "This selection has expired",
            "Close this window and open Equalify Iris from the editor's Apps menu again.",
            status_code=400,
        )
    await enter(redis, campus)

    items: list[dict[str, Any]] = []
    # The disclaimer may have changed while the picker was open: check again
    # before sending anything.
    if context.get("allowed") and await _needs_disclaimer(redis, str(context.get("user_id") or "")):
        context["allowed"] = False
    if action != "cancel" and context.get("allowed"):
        offered = set(context.get("job_ids") or [])
        picked = [job_id for job_id in dict.fromkeys(chosen) if job_id in offered]
        docs = await _published(redis, str(context["course_id"]), picked)
        if not context.get("accept_multiple"):
            docs = docs[:1]
        if not docs:
            current = await tagged_documents(redis, str(context["course_id"]))
            context["job_ids"] = [d.job_id for d in current]
            await _save(redis, token, context)
            return picker_page(token, current, context, error="Choose at least one document.")
        items = content_items(docs, context)
        await _warm(redis, [d.job_id for d in docs])

    # One answer per launch: a second submit finds nothing to answer.
    await redis.delete(CONTEXT_KEY.format(token=token))
    signed = build_response_jwt(context, items)
    logger.info(
        "deep linking response: course=%s env=%s items=%d",
        context.get("course_id"), context.get("environment"), len(items),
    )
    return autopost_page(str(context["return_url"]), signed)


def content_items(docs: list[TaggedDoc], context: dict[str, Any]) -> list[dict[str, Any]]:
    """One ``html`` item when Canvas takes HTML (a single link, or a list of
    them), else one ``link`` item per document."""
    links = [(link_text(d), pdf_url(str(context["base"]), d.job_id)) for d in docs]
    if "html" in (context.get("accept_types") or []):
        anchors = [f'<a href="{esc(url)}">{esc(text)}</a>' for text, url in links]
        markup = anchors[0] if len(anchors) == 1 else (
            "<ul>" + "".join(f"<li>{a}</li>" for a in anchors) + "</ul>"
        )
        return [{"type": "html", "html": markup}]
    return [{"type": "link", "url": url, "title": text} for text, url in links]


def build_response_jwt(
    context: dict[str, Any], items: list[dict[str, Any]], *, now: int | None = None,
) -> str:
    """The ``LtiDeepLinkingResponse``, signed with the tool's key. Its ``kid``
    is the key's thumbprint, the same one ``/lti/jwks`` publishes."""
    cfg = get_lti_settings()
    key = jwk.JWK.from_pem(Path(cfg.private_key_path).read_bytes())
    issued = int(time.time()) if now is None else now
    claims: dict[str, Any] = {
        "iss": context["client_id"],
        "aud": context["issuer"],
        "iat": issued,
        "exp": issued + RESPONSE_TTL_SECONDS,
        "nonce": secrets.token_urlsafe(16),
        "jti": secrets.token_urlsafe(16),
        MESSAGE_TYPE: "LtiDeepLinkingResponse",
        VERSION: "1.3.0",
        DEPLOYMENT_ID: context["deployment_id"],
        CONTENT_ITEMS: items,
    }
    if context.get("has_data"):
        claims[DATA] = context.get("data")
    token = jwt.JWT(header={"alg": "RS256", "typ": "JWT", "kid": key.thumbprint()}, claims=claims)
    token.make_signed_token(key)
    return token.serialize()


async def _warm(redis: Redis, job_ids: list[str]) -> None:
    """Have Iris tag any of these not tagged yet, so students who follow the
    new links get the PDF at once. Runs in the background."""
    from ..canvas import iris_tagged_pdf
    from ..canvas.state import get_edited_html, get_job

    for job_id in job_ids:
        try:
            job = await get_job(redis, job_id)
            if job is not None and not await get_edited_html(redis, job_id):
                iris_tagged_pdf.warm_tagged_pdf(job)
        except Exception:  # never fail the insert over this
            logger.exception("deep linking: could not queue the tagged PDF for %s", job_id)


def _meta(doc: TaggedDoc) -> str:
    parts = [doc.file_name] if doc.file_name else []
    if doc.pages:
        parts.append(f"{doc.pages} page" + ("" if doc.pages == 1 else "s"))
    return ", ".join(parts)


_FILTER_SCRIPT = """
(function(){
var box=document.getElementById("doc-filter-box");var input=document.getElementById("doc-filter");
if(!box||!input){return;}
box.hidden=false;
var items=[].slice.call(document.querySelectorAll(".docs li"));
var count=document.getElementById("doc-count");
input.addEventListener("input",function(){
var q=input.value.trim().toLowerCase();var shown=0;
items.forEach(function(li){var hit=!q||li.textContent.toLowerCase().indexOf(q)!==-1;li.hidden=!hit;if(hit){shown++;}});
count.textContent=shown+(shown===1?" document":" documents")+" shown";
});
})();
"""


def picker_page(
    token: str, docs: list[TaggedDoc], context: dict[str, Any], *, error: str | None = None,
) -> HTMLResponse:
    nonce = new_nonce()
    multiple = bool(context.get("accept_multiple"))
    course = context.get("course_title") or "this course"
    hidden = f'<input type="hidden" name="token" value="{esc(token)}">'

    if not docs:
        body = (
            "<main>"
            "<h1>Insert accessible PDFs</h1>"
            '<div class="note">'
            f"<p><strong>No accessible PDFs in {esc(course)} yet.</strong></p>"
            "<p>Documents show up here once they&rsquo;re converted and approved in "
            "Equalify Iris, in the course navigation.</p>"
            "</div>"
            f'<form method="post" action="/lti/deep-link/respond">{hidden}'
            '<div class="actions"><button type="submit" name="action" value="cancel" '
            'class="primary">Close</button></div>'
            "</form></main>"
        )
        return page("Insert accessible PDFs", body, nonce=nonce)

    kind = "checkbox" if multiple else "radio"
    rows = "".join(
        "<li><label>"
        f'<input type="{kind}" name="doc" value="{esc(d.job_id)}">'
        f'<span><span class="title">{esc(d.title)}</span>'
        + (f'<span class="meta">{esc(_meta(d))}</span>' if _meta(d) else "")
        + "</span></label></li>"
        for d in docs
    )
    alert = f'<div class="alert" role="alert"><p>{esc(error)}</p></div>' if error else ""
    filter_box = (
        '<div class="filter" id="doc-filter-box" hidden>'
        '<label for="doc-filter">Filter documents</label>'
        '<input id="doc-filter" type="search" autocomplete="off">'
        '<p id="doc-count" class="count" role="status"></p>'
        "</div>"
        if len(docs) > 8 else ""
    )
    insert_label = "Insert links" if multiple else "Insert link"
    pick = "Pick the documents to link." if multiple else "Pick the document to link."
    body = (
        "<main>"
        "<h1>Insert accessible PDFs</h1>"
        f'<p class="lede">{pick} Each link opens the document&rsquo;s tagged PDF, which '
        "screen readers can follow by its headings, lists and tables.</p>"
        f"{alert}"
        f'<form method="post" action="/lti/deep-link/respond">{hidden}'
        f"{filter_box}"
        f"<fieldset><legend>Approved documents in {esc(course)}</legend>"
        f'<ul class="docs">{rows}</ul></fieldset>'
        '<div class="actions">'
        f'<button type="submit" name="action" value="insert" class="primary">{insert_label}</button>'
        '<button type="submit" name="action" value="cancel">Cancel</button>'
        "</div></form></main>"
    )
    return page(
        "Insert accessible PDFs", body, nonce=nonce,
        script=_FILTER_SCRIPT if filter_box else "",
    )


def _message_page(
    token: str | None, heading: str, detail: str, *, status_code: int = 200,
) -> HTMLResponse:
    """A short explanation, with a Close button that tells Canvas nothing was
    picked (so its window closes) whenever there is a launch to answer."""
    close = (
        '<form method="post" action="/lti/deep-link/respond">'
        f'<input type="hidden" name="token" value="{esc(token)}">'
        '<div class="actions"><button type="submit" name="action" value="cancel" '
        'class="primary">Close</button></div></form>'
        if token else ""
    )
    body = (
        "<main>"
        f"<h1>{esc(heading)}</h1>"
        f'<p class="lede">{esc(detail)}</p>'
        f"{close}</main>"
    )
    return page(heading, body, nonce=new_nonce(), status_code=status_code)


def autopost_page(return_url: str, signed_jwt: str) -> HTMLResponse:
    """Post the response to Canvas the way the spec asks: an auto-submitted
    form with the token in a ``JWT`` field."""
    body = (
        "<main><h1>Sending to Canvas</h1>"
        f'<form id="dl-return" method="post" action="{esc(return_url)}">'
        f'<input type="hidden" name="JWT" value="{esc(signed_jwt)}">'
        '<p class="lede" role="status">Adding your selection&hellip;</p>'
        '<noscript><div class="actions"><button type="submit" class="primary">'
        "Continue</button></div></noscript>"
        "</form></main>"
    )
    return page(
        "Sending to Canvas",
        body,
        nonce=new_nonce(),
        form_action=origin_of(return_url),
        script='document.getElementById("dl-return").submit();',
    )


def info_page() -> HTMLResponse:
    """What someone sees opening the deep linking address directly."""
    return _message_page(
        None,
        TOOL_NAME,
        "Open Equalify Iris from the Rich Content Editor in a Canvas course: "
        "it's under the editor's Apps button.",
    )
