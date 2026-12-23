"""The disclaimer faculty accept before using the tool.

A launch sends anyone who has not accepted the current version here. The
acceptance is stored with an entry in an append-only audit log in Redis, so
"who agreed to what, when, and from where" has an answer, and nobody is
asked again until the version (``state.consent_version``) changes.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import APIRouter, Cookie, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from redis.asyncio import Redis

from ..canvas.disclaimer import safe_next as _safe_next_path
from ..canvas.state import (
    ConsentRecord,
    consent_version,
    get_consent,
    needs_consent,
    put_consent,
)
from ..dependencies import get_redis_client
from ..lti.routes import SESSION_COOKIE
from ..lti.session import open_session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/canvas/consent", tags=["canvas-consent"])


async def _current_session(
    redis: Redis,
    session_id: str | None,
) -> Any:
    if not session_id:
        raise HTTPException(status_code=401, detail="No LTI session")
    sess = await open_session(redis, session_id)
    if sess is None:
        raise HTTPException(status_code=401, detail="Expired LTI session")
    return sess


def _where_documents_go() -> str:
    """The disclaimer's sentence about where documents are sent: the public
    Iris, the shared one the home campus runs, or the campus's own."""
    from ..campus.scope import current
    from ..config import settings
    from ..conversion.iris.client import uses_public_iris
    from ..lti.html import esc

    if uses_public_iris():
        return (
            "Each page of a document is sent, as an image, to the <strong>public</strong> "
            "Equalify Iris service at iris.equalify.uic.edu, which uses a third-party AI "
            "model to write the accessible version. That service is open: anyone who can "
            "reach it can see what it converted. Convert only documents with nothing "
            "private in them."
        )
    campus = current()
    if campus.is_home or campus.iris() is not None:
        return (
            "Each page of a document is sent, as an image, to your institution's "
            "Equalify Iris service, which uses a third-party AI model to write the "
            "accessible version."
        )
    runner = esc(str(settings.campus_name or "").strip())
    return (
        "Each page of a document is sent, as an image, to the Equalify Iris service "
        f"{'that ' + runner + ' runs' if runner else 'run'} for the campuses that use "
        "this tool, which uses a third-party AI model to write the accessible version."
    )


def _security_headers() -> dict[str, str]:
    """Headers for every page this module serves. Only this institution's
    Canvas may frame the disclaimer (``connector.origins.frame_ancestors``);
    a Canvas origin missing from that list shows as a blank page inside
    Canvas, with the reason in the browser console."""
    from ..origins import frame_ancestors

    return {
        "Content-Security-Policy": (
            "default-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            f"frame-ancestors {' '.join(frame_ancestors())}; "
            "base-uri 'self'; "
            "form-action 'self'"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
        "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    }


@router.get("", response_class=HTMLResponse)
async def consent_page(
    request: Request,
    next: str = "/canvas/review",
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    redis: Redis = Depends(get_redis_client),
) -> HTMLResponse:
    """Render the consent / authorization page for the current LTI session."""
    from .canvas_panorama import _csrf_token_for

    sess = await open_session(redis, session_id)
    if sess is None:
        # Opened from a link (the Files overlay's "Read and accept", say)
        # without a launch behind it: say how to get here properly rather
        # than answering with a bare 401.
        return HTMLResponse(_NO_SESSION_PAGE, status_code=401, headers=_security_headers())
    existing = await get_consent(redis, sess.user_id)
    already_consented = existing is not None and not needs_consent(existing)
    return HTMLResponse(
        _render_page(
            user_name=sess.user_name or "",
            next_url=_safe_next_path(next),
            already_consented=already_consented,
            current_version=consent_version(),
            previous_version=existing.version if existing else None,
            csrf_token=_csrf_token_for(session_id or ""),
        ),
        headers=_security_headers(),
    )


_NO_SESSION_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Equalify Iris</title>
<style>body{font:16px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif;color:#1a2233;
margin:0;padding:2rem 1rem;}main{max-width:40rem;margin:0 auto;}
h1{font-size:1.4rem;margin:0 0 .5rem;}</style></head>
<body><main>
<h1>Open Equalify Iris from your course</h1>
<p>To read and accept the Iris disclaimer, open Equalify Iris in your course
navigation in Canvas. It shows the disclaimer there.</p>
</main></body></html>"""


@router.post("")
async def consent_submit(
    request: Request,
    agree_processing: str = Form(default=""),
    agree_pii: str = Form(default=""),
    agree_responsibility: str = Form(default=""),
    next_url: str = Form(default="/canvas/review"),
    csrf_token: str = Form(default=""),
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    redis: Redis = Depends(get_redis_client),
) -> RedirectResponse:
    """Record the faculty acknowledgment and redirect back into the app."""
    from .canvas_panorama import _require_csrf

    sess = await _current_session(redis, session_id)
    # The page's own token: the session cookie travels cross-site, so without
    # it another site's form could record an acceptance nobody read.
    _require_csrf(session_id, csrf_token)

    # All three checkboxes must be checked. If any is missing, re-render the
    # page with an error rather than recording a partial consent.
    if not (agree_processing and agree_pii and agree_responsibility):
        raise HTTPException(
            status_code=400,
            detail="You must agree to all three clauses to use Iris.",
        )

    record = ConsentRecord(
        user_id=sess.user_id,
        user_name=sess.user_name,
        user_email=sess.user_email,
        course_id=sess.course_id,
        version=consent_version(),
        agreed_at=time.time(),
        user_agent=request.headers.get("user-agent"),
        ip=request.client.host if request.client else None,
    )
    await put_consent(redis, record)
    logger.info(
        "Consent recorded: user=%s version=%s course=%s",
        sess.user_id,
        consent_version(),
        sess.course_id,
    )
    # 303 forces a GET on the next URL (we just POSTed). Only this site's own
    # paths: the form field is whatever the browser sent.
    return RedirectResponse(url=_safe_next_path(next_url), status_code=303)


@router.get("/status")
async def consent_status(
    session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    redis: Redis = Depends(get_redis_client),
) -> JSONResponse:
    """``{agreed, version, agreed_at}`` for the current user, for the
    overlay's disclaimer notice."""
    if not session_id:
        # No session: answer rather than 401, so the overlay copes when it
        # loads without an LTI launch.
        return JSONResponse({"agreed": False, "reason": "no_session"})
    sess = await open_session(redis, session_id)
    if sess is None:
        return JSONResponse({"agreed": False, "reason": "expired_session"})
    record = await get_consent(redis, sess.user_id)
    if record is None:
        return JSONResponse({
            "agreed": False,
            "reason": "never_consented",
            "current_version": consent_version(),
        })
    if needs_consent(record):
        return JSONResponse({
            "agreed": False,
            "reason": "version_changed",
            "previous_version": record.version,
            "current_version": consent_version(),
        })
    return JSONResponse({
        "agreed": True,
        "version": record.version,
        "agreed_at": record.agreed_at,
        "current_version": consent_version(),
    })


def _render_page(
    *,
    user_name: str,
    next_url: str,
    already_consented: bool,
    current_version: str,
    previous_version: str | None,
    csrf_token: str = "",
) -> str:
    import html as _html

    safe_user = (user_name or "").replace("<", "&lt;").replace(">", "&gt;")
    safe_next = _html.escape(next_url or "/canvas/review", quote=True)
    safe_token = _html.escape(csrf_token, quote=True)
    banner = ""
    if already_consented:
        banner = (
            '<div role="status" class="banner ok">You have already '
            "acknowledged the current disclaimer. You can proceed.</div>"
        )
    elif previous_version is not None:
        banner = (
            f'<div role="status" class="banner warn">The disclaimer was '
            f"updated (v{previous_version} → v{current_version}). Please "
            "re-acknowledge before continuing.</div>"
        )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Authorization &amp; Disclaimer | Equalify Iris</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    :root {{
      --bg: #f7f9fc;
      --card: #ffffff;
      --ink: #1a2233;
      --muted: #5d6b85;
      --accent: #1f4e79;
      --accent-hover: #163960;
      --warn-bg: #fff4e5;
      --warn-border: #f0b878;
      --ok-bg: #e8f1e4;
      --ok-border: #7cb56e;
      --border: #d8dee9;
      --error: #b3261e;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 0;
      background: var(--bg);
      font: 16px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
      color: var(--ink);
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
    }}
    main {{
      max-width: 760px;
      width: 100%;
      margin: 24px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      box-shadow: 0 4px 24px rgba(0,0,0,0.06);
      padding: 32px 36px;
    }}
    h1 {{
      font-size: 24px;
      margin: 0 0 8px;
      color: var(--accent);
    }}
    .lede {{ color: var(--muted); margin: 0 0 20px; }}
    .banner {{
      padding: 12px 14px;
      border-radius: 6px;
      margin-bottom: 18px;
      font-size: 14px;
    }}
    .banner.ok {{ background: var(--ok-bg); border: 1px solid var(--ok-border); }}
    .banner.warn {{ background: var(--warn-bg); border: 1px solid var(--warn-border); }}
    h2 {{ font-size: 16px; margin: 22px 0 8px; }}
    ul {{ margin: 0 0 16px 22px; padding: 0; }}
    li {{ margin-bottom: 6px; }}
    .checks {{
      margin: 24px 0 16px;
      padding: 18px 20px;
      background: #f4f7fb;
      border: 1px solid var(--border);
      border-radius: 6px;
    }}
    .checks label {{
      display: flex;
      align-items: flex-start;
      gap: 10px;
      padding: 8px 0;
      cursor: pointer;
    }}
    .checks input[type=checkbox] {{
      margin-top: 4px;
      width: 18px;
      height: 18px;
      flex: 0 0 18px;
      cursor: pointer;
    }}
    .checks input[type=checkbox]:focus-visible {{
      outline: 3px solid var(--accent);
      outline-offset: 2px;
    }}
    .actions {{
      display: flex;
      gap: 12px;
      align-items: center;
      margin-top: 8px;
    }}
    button.primary {{
      background: var(--accent);
      color: #fff;
      border: none;
      padding: 10px 22px;
      border-radius: 6px;
      font-size: 15px;
      font-weight: 600;
      cursor: pointer;
    }}
    button.primary:hover {{ background: var(--accent-hover); }}
    button.primary:disabled {{
      background: #b8c2d2;
      cursor: not-allowed;
    }}
    a.cancel {{
      color: var(--muted);
      text-decoration: none;
      font-size: 14px;
    }}
    a.cancel:hover {{ text-decoration: underline; }}
    .meta {{
      margin-top: 28px;
      padding-top: 16px;
      border-top: 1px solid var(--border);
      color: var(--muted);
      font-size: 13px;
    }}
    code {{
      background: #ecf0f6;
      padding: 1px 6px;
      border-radius: 3px;
      font-size: 13px;
    }}
    #error {{ color: var(--error); font-size: 14px; min-height: 1em; }}
    .sr-only {{
      position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
      overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
    }}
  </style>
</head>
<body>
  <main role="main">
    <h1>Authorization &amp; Disclaimer</h1>
    <p class="lede">Welcome{(' ' + safe_user) if safe_user else ''}. Before using
       Iris, please review and acknowledge the items below.</p>
    {banner}

    <h2>What Iris does</h2>
    <ul>
      <li>Iris converts the PDFs <strong>you upload to Canvas</strong> into
          accessible versions for students: a Canvas page, a tagged PDF, an
          ePub, plain text and a read-aloud view.</li>
      <li>{_where_documents_go()}</li>
      <li>Before a document is sent, its text is checked for some kinds of
          personal information: Social Security, payment card and student ID
          numbers, dates of birth, and lists of email addresses or phone
          numbers. A document with any of them waits for an instructor to
          approve or deny it. The check does <strong>not</strong> find names,
          cannot read handwriting, and redacts nothing.</li>
      <li>An audit log records when you use the tool, which files were
          processed, and every publishing and privacy decision.</li>
    </ul>

    <h2>What you are agreeing to</h2>
    <form id="consent-form" method="POST" action="/canvas/consent">
      <input type="hidden" name="next_url" value="{safe_next}">
      <input type="hidden" name="csrf_token" value="{safe_token}">
      <div class="checks" role="group" aria-labelledby="checks-label">
        <span id="checks-label" class="sr-only">Acknowledgment checkboxes</span>
        <label>
          <input type="checkbox" name="agree_processing" value="yes" required>
          <span>I authorize Iris to process documents I upload to Canvas
                through the AI provider for the purpose of generating accessible
                formats.</span>
        </label>
        <label>
          <input type="checkbox" name="agree_pii" value="yes" required>
          <span>I understand that documents are checked for only some kinds of
                personal information and that nothing is redacted, and I will not
                upload, or place in the conversion folder, documents that contain
                sensitive personal data (graded papers with feedback, rosters,
                student records, etc.).</span>
        </label>
        <label>
          <input type="checkbox" name="agree_responsibility" value="yes" required>
          <span>I remain responsible for the content of materials I upload.
                Iris is an accessibility-conversion assistant, not a content
                review service, and I will review the generated outputs before
                publishing them to students.</span>
        </label>
      </div>
      <p id="error" aria-live="polite"></p>
      <div class="actions">
        <button type="submit" class="primary" id="agree-btn" disabled>
          I Agree &amp; Continue
        </button>
        <a class="cancel" href="about:blank" onclick="window.history.back();return false;">
          Cancel
        </a>
      </div>
    </form>

    <div class="meta">
      Disclaimer version <code>v{current_version}</code>. You may revoke this
      authorization by contacting your campus LMS administrator. A complete
      record of when you acknowledged this notice (and from what IP address)
      is kept for compliance review.
    </div>
  </main>
  <script>
    (function() {{
      var form = document.getElementById("consent-form");
      var btn = document.getElementById("agree-btn");
      var boxes = form.querySelectorAll('input[type=checkbox]');
      function refresh() {{
        var all = true;
        boxes.forEach(function(b) {{ if (!b.checked) all = false; }});
        btn.disabled = !all;
      }}
      boxes.forEach(function(b) {{ b.addEventListener("change", refresh); }});
      refresh();
    }})();
  </script>
</body>
</html>"""
