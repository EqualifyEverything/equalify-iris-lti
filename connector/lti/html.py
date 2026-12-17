"""Small HTML pages the LTI handshake serves itself.

The platform-storage login and check pages, the sandbox notice and the deep
linking picker all render inside Canvas (in a new tab or in Canvas's iframe),
so they are plain server-rendered HTML with no external assets. Each response
gets its own CSP nonce; scripts and styles run only with it.

The look follows Canvas's own (Lato, Canvas's text and brand-blue colors), so
a page shown in a Canvas modal reads as part of Canvas.
"""

from __future__ import annotations

import html
import json
import secrets
from typing import Any

from fastapi.responses import HTMLResponse

from ..origins import frame_ancestors

_STYLE = """
*{box-sizing:border-box}
html{color-scheme:light}
body{margin:0;background:#fff;color:#273540;
 font-family:"Lato Extended",Lato,"Helvetica Neue",Helvetica,Arial,sans-serif;
 font-size:1rem;line-height:1.5}
main{padding:1.25rem 1.5rem 1.5rem;max-width:46rem}
h1{font-size:1.375rem;line-height:1.25;margin:0 0 .5rem;font-weight:700}
p{margin:0 0 1rem}
.lede{color:#4a5b68;max-width:38rem}
a{color:#0374b5}
fieldset{border:0;margin:0;padding:0;min-width:0}
legend{font-weight:700;padding:0;margin:0 0 .5rem}
.filter{margin:0 0 .75rem}
.filter label{display:block;font-weight:700;margin-bottom:.25rem}
.filter input{width:100%;max-width:24rem;font:inherit;padding:.375rem .5rem;
 border:1px solid #8d959f;border-radius:.25rem}
.docs{list-style:none;margin:0;padding:0;border-top:1px solid #e3e6e8}
.docs li{border-bottom:1px solid #e3e6e8}
.docs label{display:flex;gap:.75rem;align-items:flex-start;padding:.75rem .5rem;cursor:pointer}
.docs label:hover{background:#f5f8fa}
.docs li:has(input:checked) label{background:#eef6fb}
.docs input{flex:none;width:1.125rem;height:1.125rem;margin:.2rem 0 0;accent-color:#0374b5}
.docs .title{display:block;font-weight:700;overflow-wrap:anywhere}
.docs .meta{display:block;color:#4a5b68;font-size:.875rem;overflow-wrap:anywhere}
.alert{border-left:4px solid #e0061f;background:#fdf3f4;padding:.5rem .75rem;margin:0 0 1rem}
.alert p:last-child,.note p:last-child{margin-bottom:0}
.count{margin:.25rem 0 0;color:#4a5b68;font-size:.875rem}
.count:empty{display:none}
.note{border-left:4px solid #0374b5;background:#f2f8fc;padding:.5rem .75rem;margin:0 0 1rem}
h2{font-size:1.125rem;margin:1.5rem 0 .5rem}
ul,ol{margin:0 0 1rem;padding-left:1.25rem}
code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.875rem;
 background:#f5f5f5;border:1px solid #e3e6e8;border-radius:.25rem;padding:.0625rem .25rem;overflow-wrap:anywhere}
pre{background:#f5f5f5;border:1px solid #e3e6e8;border-radius:.25rem;padding:.5rem .75rem;
 white-space:pre-wrap;overflow-wrap:anywhere}
.field{margin:0 0 .75rem}
.field label{display:block;font-weight:700;margin-bottom:.25rem}
.field input{width:100%;max-width:24rem;font:inherit;padding:.375rem .5rem;
 border:1px solid #8d959f;border-radius:.25rem}
.field .help{display:block;color:#4a5b68;font-size:.875rem;margin-top:.25rem}
.actions{position:sticky;bottom:0;display:flex;flex-wrap:wrap;gap:.5rem;
 background:#fff;border-top:1px solid #e3e6e8;margin-top:1rem;padding:.75rem 0 1.25rem}
button{font:inherit;font-weight:700;border-radius:.25rem;padding:.5rem 1rem;cursor:pointer;
 border:1px solid #c7cdd1;background:#f5f5f5;color:#273540}
button.primary{background:#0374b5;border-color:#0374b5;color:#fff}
button.primary:hover{background:#02659f}
button:focus-visible,input:focus-visible,a:focus-visible{outline:2px solid #0374b5;outline-offset:2px}
[hidden]{display:none!important}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
"""


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def script_json(value: Any) -> str:
    """JSON safe to place inside a <script> element."""
    return (
        json.dumps(value)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def page(
    title: str,
    body: str,
    *,
    nonce: str,
    form_action: str = "'self'",
    script: str = "",
    status_code: int = 200,
    ancestors: list[str] | None = None,
) -> HTMLResponse:
    """One self-contained page with a nonce-locked CSP. ``ancestors`` replaces
    the origins that may frame it (``origins.frame_ancestors``)."""
    script_tag = f'<script nonce="{nonce}">{script}</script>' if script else ""
    document = (
        "<!doctype html>"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{esc(title)}</title>"
        f'<style nonce="{nonce}">{_STYLE}</style>'
        f"</head><body>{body}{script_tag}</body></html>"
    )
    csp = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; "
        f"style-src 'nonce-{nonce}'; "
        "img-src 'self' data:; "
        f"form-action {form_action}; "
        f"frame-ancestors {' '.join(ancestors or frame_ancestors())}; "
        "base-uri 'none'"
    )
    return HTMLResponse(
        document,
        status_code=status_code,
        headers={
            "Content-Security-Policy": csp,
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "strict-origin-when-cross-origin",
        },
    )


def new_nonce() -> str:
    return secrets.token_urlsafe(16)
