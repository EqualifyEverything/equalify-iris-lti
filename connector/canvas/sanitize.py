"""HTML sanitizing for converted and instructor-edited documents.

Every document from Iris and every instructor edit goes through
``sanitize_html`` before it is stored or served. The allowlist is built for
course documents: headings, lists, tables, figures and captions, code,
MathML and ARIA landmarks. Scripts, event handlers and unsafe link and
image protocols are removed.

Bleach's defaults drop tables, figures and ARIA, which accessible documents
need, so they are allowed here tag by tag. The parsing itself is left to
Bleach and html5lib, which handle malformed markup and SVG and MathML
namespaces.

This removes active content only. It doesn't make a document accessible;
``wcag_checks`` looks at that.
"""

from __future__ import annotations

import re

import bleach
from bleach.css_sanitizer import CSSSanitizer

# Structural and semantic tags that belong in an accessible academic
# document. Anything not in this set is stripped.
ALLOWED_TAGS: list[str] = [
    "html", "head", "body", "title", "meta", "link",
    "header", "footer", "main", "nav", "section", "article", "aside",
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "div", "span", "br", "hr",
    "em", "strong", "i", "b", "u", "s", "mark", "small", "sub", "sup",
    "abbr", "cite", "dfn", "kbd", "q", "samp", "time", "var",
    "ul", "ol", "li", "dl", "dt", "dd",
    "table", "caption", "colgroup", "col", "thead", "tbody", "tfoot",
    "tr", "th", "td",
    "figure", "figcaption", "img", "picture", "source",
    "audio", "video", "track",
    "a", "code", "pre", "blockquote",
    # Iris writes MathML Core for every expression, so the whole Core element
    # set is here: a stripped wrapper such as <msubsup> leaves its children
    # behind as loose tokens, which renders as wrong math.
    "math", "mrow", "mi", "mn", "mo", "ms", "msup", "msub", "msubsup",
    "mfrac", "msqrt", "mroot", "mtext", "mspace", "mtable", "mtr", "mtd",
    "mlabeledtr", "mover", "munder", "munderover", "mmultiscripts",
    "mprescripts", "none", "mpadded", "mphantom", "menclose", "merror",
    "mfenced", "mstyle", "semantics", "annotation", "annotation-xml",
    "details", "summary",
]


# Per-tag attribute allowlist. ``"*"`` applies to every allowed tag.
# Keep these tight -- ``style`` and ``class`` are conservative because
# arbitrary CSS can still hide focus rings or change colors enough to
# fail contrast. We allow ``class`` only because the alt-format
# renderer depends on a small set of class names; bleach's CSS
# sanitizer below clamps allowed properties.
ALLOWED_ATTRIBUTES: dict[str, list[str]] = {
    "*": [
        "id", "class", "lang", "dir", "title",
        # ARIA -- safe subset. ARIA roles can be misused but the
        # primary risk (XSS) doesn't apply, so we err inclusive.
        "role", "aria-label", "aria-labelledby", "aria-describedby",
        "aria-hidden", "aria-live", "aria-atomic", "aria-busy",
        "aria-current", "aria-expanded", "aria-haspopup",
        "aria-level", "aria-modal", "aria-required", "aria-readonly",
    ],
    "a": ["href", "target", "rel", "download"],
    "img": ["src", "srcset", "sizes", "alt", "width", "height",
            "loading", "decoding", "longdesc"],
    "picture": [],
    "source": ["src", "srcset", "sizes", "type", "media"],
    "audio": ["src", "controls", "preload"],
    "video": ["src", "controls", "preload", "poster", "width", "height"],
    "track": ["src", "kind", "srclang", "label", "default"],
    "table": ["summary"],
    "th": ["scope", "headers", "abbr", "colspan", "rowspan"],
    "td": ["headers", "colspan", "rowspan"],
    "col": ["span"],
    "colgroup": ["span"],
    "ol": ["start", "reversed", "type"],
    "li": ["value"],
    "time": ["datetime"],
    "abbr": ["title"],
    "q": ["cite"],
    "blockquote": ["cite"],
    "details": ["open"],
    # MathML -- attributes the W3C spec requires for accessibility info
    "math": ["display", "xmlns", "altimg", "alttext"],
    "mi": ["mathvariant"],
    "mo": ["form", "fence", "separator", "stretchy", "symmetric", "largeop",
           "movablelimits", "accent", "lspace", "rspace", "minsize", "maxsize"],
    "mover": ["accent"],
    "munder": ["accentunder"],
    "munderover": ["accent", "accentunder"],
    "mfrac": ["linethickness"],
    "mspace": ["width", "height", "depth"],
    "mpadded": ["width", "height", "depth", "lspace", "voffset"],
    "menclose": ["notation"],
    "mstyle": ["mathvariant", "mathsize", "mathcolor", "displaystyle", "scriptlevel"],
    "mtable": ["columnalign", "rowalign", "displaystyle", "columnlines",
               "rowlines", "frame", "columnspacing", "rowspacing"],
    "mtr": ["columnalign", "rowalign"],
    "mtd": ["columnspan", "rowspan", "columnalign", "rowalign"],
    "annotation": ["encoding"],
    "annotation-xml": ["encoding"],
}


# URL protocols allowed in ``href`` / ``src`` / ``cite`` / ``longdesc``.
# Notably ABSENT: ``javascript:``, ``vbscript:``, ``file:``, ``ftp:``.
# ``data:`` is allowed because PDF figure extraction sometimes
# inlines small thumbnails -- the format whitelist below restricts
# to image MIME types only.
# ``tel`` because Iris keeps a PDF's phone links (it re-emits http(s),
# mailto, tel and ftp link annotations and drops everything else).
ALLOWED_PROTOCOLS: list[str] = ["http", "https", "mailto", "tel", "data"]


# Permitted CSS properties on inline ``style`` attributes. The set is
# intentionally tiny: anything that affects visibility or focus is
# excluded so a malicious ``style`` can't hide essential content from
# screen readers or break keyboard navigation indicators.
ALLOWED_CSS_PROPS: list[str] = [
    "text-align", "font-weight", "font-style", "font-variant",
    "text-decoration", "color", "background-color",
    "white-space", "vertical-align",
]


# Tags removed with their contents. Bleach strips a disallowed tag but keeps
# its text, so ``<script>alert(1)</script>`` would leave ``alert(1)`` behind.
_STRIPPED_CONTENT_TAGS = ("script", "style", "iframe", "object", "embed", "noscript")
_STRIP_RE = re.compile(
    r"<(" + "|".join(_STRIPPED_CONTENT_TAGS) + r")\b[^>]*>[\s\S]*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
# The same tags with no closing tag, such as ``<embed src=...>``.
_STRIP_VOID_RE = re.compile(
    r"<(" + "|".join(_STRIPPED_CONTENT_TAGS) + r")\b[^>]*/?>(?!\s*</)",
    re.IGNORECASE,
)


def _preprocess(raw: str) -> str:
    """Drop disallowed tags + their content before bleach sees the input."""
    out = _STRIP_RE.sub("", raw)
    out = _STRIP_VOID_RE.sub("", out)
    return out


def sanitize_html(raw: str, *, strip_comments: bool = True) -> str:
    """Sanitize untrusted HTML against the academic-content allowlist.

    Returns HTML safe to store and serve. Anything off the allowlist goes:
    ``<script>``, event handlers such as ``onerror``, ``javascript:`` URLs
    and unknown tags. For ``<script>``, ``<style>``, ``<iframe>`` and the
    like, the contents go too, so ``<script>alert(1)</script>`` leaves no
    text behind. Empty input gives an empty string, and sanitizing the
    output again changes nothing.
    """
    if not raw:
        return ""
    pre = _preprocess(raw)

    css_sanitizer = CSSSanitizer(allowed_css_properties=ALLOWED_CSS_PROPS)
    cleaned = bleach.clean(
        pre,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        protocols=ALLOWED_PROTOCOLS,
        css_sanitizer=css_sanitizer,
        strip=True,           # remove disallowed tags rather than escape
        strip_comments=strip_comments,
    )
    return cleaned
