"""The format menu's check of the accessible version, in words."""

from __future__ import annotations

import pytest
from connector.canvas.accessibility_summary import accessible_version_summary
from connector.canvas.wcag_checks import WcagFinding


@pytest.mark.unit
def test_the_accessible_version_groups_findings_worst_first() -> None:
    findings = [
        WcagFinding("img-decorative-needs-confirm", "info", "1.1.1", "Decorative image"),
        WcagFinding("heading-level-skip", "warning", "1.3.1", "h2 to h4"),
        WcagFinding("img-alt-missing", "error", "1.1.1", "No alt"),
        WcagFinding("img-alt-missing", "error", "1.1.1", "No alt"),
        WcagFinding("title-too-short", "warning", "2.4.2", "Short title"),
    ]
    summary = accessible_version_summary(findings)
    assert (summary["errors"], summary["warnings"], summary["confirm"]) == (2, 2, 1)
    assert summary["items"] == [
        {"label": "2 images have no description", "severity": "error", "rule": "img-alt-missing"},
        {"label": "1 heading skips a level", "severity": "warning", "rule": "heading-level-skip"},
        {"label": "The page title is very short", "severity": "warning", "rule": "title-too-short"},
        {"label": "1 image is marked decorative: check that it carries no information",
         "severity": "info", "rule": "img-decorative-needs-confirm"},
    ]


@pytest.mark.unit
def test_findings_as_dicts_and_unknown_rules() -> None:
    summary = accessible_version_summary([
        {"rule_id": "new-rule", "severity": "warning", "message": "A new check said this. And more."},
    ])
    assert summary["items"] == [
        {"label": "A new check said this.", "severity": "warning", "rule": "new-rule"},
    ]
    assert accessible_version_summary(None) == {"errors": 0, "warnings": 0, "confirm": 0, "items": []}
