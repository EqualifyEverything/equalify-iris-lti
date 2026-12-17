"""The privacy decision page for a document the privacy check held.

Shows what the check found (kinds, counts and pages, never the values),
takes a reason, and posts approve or deny to
``/canvas/panorama/pii-decision/{job_id}``. Self-contained: inline CSS and
one small script, nothing loaded from elsewhere.
"""

from __future__ import annotations

import html as _html
from typing import Any


def _safe(text: Any) -> str:
    return _html.escape(str(text or ""))


def _pages(pages: list[Any]) -> str:
    nums = [str(p) for p in pages or []]
    if len(nums) > 10:
        return ", ".join(nums[:10]) + f" and {len(nums) - 10} more"
    return ", ".join(nums)


def render_pii_approval_page(
    *,
    job_id: str,
    file_name: str | None,
    course_id: str | None,
    findings: list[dict[str, Any]],
    decision_url: str,
    csrf_token: str | None = None,
) -> str:
    """A complete HTML page with the decision form.

    ``csrf_token`` is sent as ``X-CSRF-Token``; without it the decision
    endpoint refuses the post.
    """
    rows = "\n".join(
        f"        <tr><td>{_safe(f.get('label') or f.get('kind'))}</td>"
        f"<td>{_safe(f.get('count'))}</td><td>{_safe(_pages(f.get('pages') or []))}</td></tr>"
        for f in findings
    )
    if rows:
        findings_table = f"""
    <table>
      <caption>What the privacy check found</caption>
      <thead><tr><th scope="col">What</th><th scope="col">Times found</th><th scope="col">Pages</th></tr></thead>
      <tbody>
{rows}
      </tbody>
    </table>"""
    else:
        findings_table = "<p>The check held this document but recorded no details.</p>"

    title = _safe(file_name) or "this document"
    csrf = repr(csrf_token) if csrf_token else "null"

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Privacy check: {title}</title>
  <style>
    :root {{
      --bg: #f7f8fa; --card: #fff; --ink: #1a1f29; --muted: #5b6573;
      --line: #e3e6eb; --accent: #2563eb;
      --approve: #15803d; --approve-hover: #166534;
      --deny: #b91c1c; --deny-hover: #991b1b;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      font: 15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif;
      background: var(--bg); color: var(--ink); margin: 0; padding: 32px 16px;
    }}
    main {{
      max-width: 720px; margin: 0 auto; background: var(--card);
      border: 1px solid var(--line); border-radius: 8px; padding: 28px 32px;
    }}
    h1 {{ font-size: 20px; margin: 0 0 8px; }}
    p {{ margin: 8px 0; }}
    .muted {{ color: var(--muted); font-size: 14px; }}
    table {{ width: 100%; border-collapse: collapse; margin: 16px 0 24px; font-size: 14px; }}
    caption {{ text-align: left; font-weight: 600; padding-bottom: 8px; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--line); }}
    th {{ background: #f0f3f7; font-weight: 600; }}
    label {{ display: block; font-weight: 600; margin: 16px 0 6px; }}
    textarea {{
      width: 100%; min-height: 96px; padding: 10px; border: 1px solid #8a96a3;
      border-radius: 6px; font: inherit; resize: vertical;
    }}
    textarea:focus, button:focus {{ outline: 2px solid var(--accent); outline-offset: 2px; }}
    .actions {{ display: flex; gap: 12px; margin-top: 20px; }}
    button {{
      flex: 1; padding: 10px 16px; font: inherit; font-weight: 600; color: #fff;
      border: 0; border-radius: 6px; cursor: pointer;
    }}
    button[disabled] {{ opacity: 0.5; cursor: not-allowed; }}
    .approve {{ background: var(--approve); }}
    .approve:hover:not([disabled]) {{ background: var(--approve-hover); }}
    .deny {{ background: var(--deny); }}
    .deny:hover:not([disabled]) {{ background: var(--deny-hover); }}
    #status {{ margin-top: 16px; padding: 10px 14px; border-radius: 6px; font-size: 14px; }}
    #status:empty {{ display: none; }}
    #status.error {{ background: #fee2e2; color: #7f1d1d; }}
    #status.ok {{ background: #dcfce7; color: #14532d; }}
    .meta {{ font-size: 13px; color: var(--muted); margin-top: 24px; }}
  </style>
</head>
<body>
<main>
  <h1>Decide whether to send this document to Iris</h1>
  <p>Before a document goes to Iris, it is checked for personal information.
  The check found the items below in <strong>{title}</strong>, so nothing has
  been sent yet.</p>
  <p class="muted">If you approve, the document goes to Iris, whose AI provider
  reads every page. If you deny, nothing is sent and no accessible version is
  made. Your decision and your reason are logged.</p>
{findings_table}
  <p class="muted">The check lists what it found, not the values themselves.
  Open the original file to see them.</p>

  <form id="pii-form" novalidate>
    <label for="justification">Reason for your decision (at least 10 characters)</label>
    <textarea id="justification" name="justification" minlength="10" maxlength="1000"
              placeholder="For example: the numbers are sample data in a textbook exercise, not real student records."></textarea>
    <div class="actions">
      <button type="button" class="approve" id="approve-btn">Approve and send to Iris</button>
      <button type="button" class="deny" id="deny-btn">Deny</button>
    </div>
    <div id="status" role="status" aria-live="polite"></div>
    <p class="meta">Job ID: <code>{_safe(job_id)}</code><br>
    Course ID: <code>{_safe(course_id)}</code></p>
  </form>
</main>

<script>
(function () {{
  const decisionUrl = {decision_url!r};
  const statusBox = document.getElementById("status");
  const reason = document.getElementById("justification");
  const buttons = [document.getElementById("approve-btn"), document.getElementById("deny-btn")];

  function say(kind, text) {{
    statusBox.className = kind;
    statusBox.textContent = text;
  }}

  async function submit(decision) {{
    const justification = (reason.value || "").trim();
    if (justification.length < 10) {{
      say("error", "Enter a reason of at least 10 characters.");
      reason.focus();
      return;
    }}
    buttons.forEach((b) => (b.disabled = true));
    say("ok", "Saving your decision...");
    try {{
      const headers = {{ "Content-Type": "application/json" }};
      const csrf = {csrf};
      if (csrf) headers["X-CSRF-Token"] = csrf;
      const resp = await fetch(decisionUrl, {{
        method: "POST",
        credentials: "include",
        headers: headers,
        body: JSON.stringify({{ decision: decision, justification: justification }}),
      }});
      const payload = await resp.json().catch(() => ({{}}));
      if (!resp.ok) {{
        throw new Error(payload.detail || ("HTTP " + resp.status));
      }}
      say("ok", decision === "approved"
        ? "Approved. The document is on its way to Iris; the accessible version appears in a few minutes."
        : "Denied. Nothing was sent to Iris.");
    }} catch (err) {{
      say("error", "Your decision was not saved: " + (err && err.message ? err.message : err));
      buttons.forEach((b) => (b.disabled = false));
    }}
  }}

  document.getElementById("approve-btn").addEventListener("click", () => submit("approved"));
  document.getElementById("deny-btn").addEventListener("click", () => submit("denied"));
}})();
</script>
</body>
</html>
"""
