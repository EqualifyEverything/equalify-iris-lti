"""The accessible version's automated WCAG checks, in plain words, as the
format menu reports them (findings from ``wcag_checks``)."""

from __future__ import annotations

from typing import Any

# The connector's own checks on the accessible HTML. Errors and warnings
# lower the score; "confirm" items (info) are judgment calls the checks
# cannot make, such as whether an image marked decorative really is.
_ACCESSIBLE: dict[str, tuple[str, str | None]] = {
    "img-decorative-needs-confirm": (
        "{n} image is marked decorative: check that it carries no information",
        "{n} images are marked decorative: check that they carry no information",
    ),
    "img-alt-missing": ("{n} image has no description", "{n} images have no description"),
    "img-alt-too-short": ("{n} image description is very short", "{n} image descriptions are very short"),
    "multiple-h1": ("More than one top-level heading", None),
    "no-h1": ("No top-level heading", None),
    "no-headings": ("No headings", None),
    "heading-level-skip": ("{n} heading skips a level", "{n} headings skip a level"),
    "table-missing-th": ("{n} table has no header cells", "{n} tables have no header cells"),
    "table-th-needs-scope": (
        "{n} table’s header cells aren’t tied to their data",
        "{n} tables’ header cells aren’t tied to their data",
    ),
    "table-no-caption": ("{n} table has no caption", "{n} tables have no caption"),
    "link-name-missing": ("{n} link has no text", "{n} links have no text"),
    "link-generic-text": ("{n} link says only “click here” or similar", "{n} links say only “click here” or similar"),
    "control-name-missing": ("{n} control has no name", "{n} controls have no name"),
    "lang-attribute-missing": ("The language isn’t set", None),
    "title-missing": ("No page title", None),
    "title-too-short": ("The page title is very short", None),
    "font-element-present": ("Old <font> styling is present", None),
    "empty-document": ("The accessible version is empty", None),
    "malformed-html": ("The accessible version couldn’t be read", None),
    "check-runner-unavailable": ("The checks couldn’t run", None),
}
_SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}


def _say(table: dict[str, tuple[str, str | None]], key: str, n: int) -> str | None:
    words = table.get(key)
    if words is None:
        return None
    singular, plural = words
    text = singular if (n == 1 or plural is None) else plural
    return text.replace("{n}", str(n))


def _first_sentence(text: str, limit: int = 160) -> str:
    text = " ".join(str(text or "").split())
    cut = text.find(". ")
    if 0 < cut < limit:
        return text[: cut + 1]
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def accessible_version_summary(findings: list[Any] | None) -> dict[str, Any]:
    """The automated checks on the accessible HTML, grouped by rule."""
    groups: dict[str, dict[str, Any]] = {}
    for f in findings or []:
        rule_id = str(getattr(f, "rule_id", "") or (f.get("rule_id") if isinstance(f, dict) else ""))
        severity = str(getattr(f, "severity", "") or (f.get("severity") if isinstance(f, dict) else "") or "info")
        message = str(getattr(f, "message", "") or (f.get("message") if isinstance(f, dict) else ""))
        group = groups.setdefault(rule_id or message, {
            "rule": rule_id, "severity": severity, "count": 0, "message": message,
        })
        group["count"] += 1
        if _SEVERITY_ORDER.get(severity, 3) < _SEVERITY_ORDER.get(group["severity"], 3):
            group["severity"] = severity
    items = []
    for g in sorted(groups.values(), key=lambda g: (_SEVERITY_ORDER.get(g["severity"], 3), -g["count"])):
        label = _say(_ACCESSIBLE, g["rule"], g["count"]) or _first_sentence(g["message"])
        items.append({"label": label, "severity": g["severity"], "rule": g["rule"]})
    count = {s: sum(g["count"] for g in groups.values() if g["severity"] == s) for s in _SEVERITY_ORDER}
    return {"errors": count["error"], "warnings": count["warning"], "confirm": count["info"], "items": items}
