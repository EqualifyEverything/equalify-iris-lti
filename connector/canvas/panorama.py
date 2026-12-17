"""Score and issue types for the Files overlay.

The dial shows a 0-100 score from the WCAG checks run on the accessible
HTML (``api.canvas_panorama._compute_score``), bucketed by ``severity_of``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Severity = Literal["red", "amber", "green", "dark-green"]


@dataclass
class Score:
    # None with status "unscanned": there is no HTML to check yet.
    score: int | None
    severity: Severity | None
    available_formats: list[str] = field(default_factory=list)
    status: Literal["scored", "unscanned"] = "scored"
    # What the checks found, grouped and in plain words
    # (``accessibility_summary.accessible_version_summary``).
    checks: dict[str, Any] | None = None


def severity_of(score: int) -> Severity:
    if score >= 90:
        return "dark-green"
    if score >= 67:
        return "green"
    if score >= 33:
        return "amber"
    return "red"
