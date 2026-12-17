"""Which origins may frame the tool and call it with a session, for the home
campus (``.env``)."""

from __future__ import annotations

import pytest
from connector.config import settings
from connector.origins import (
    canvas_origins_of,
    frame_ancestors,
    require_trusted_origin,
    trusted_origins,
)
from fastapi import HTTPException
from starlette.requests import Request


def canvas_origins() -> list[str]:
    return canvas_origins_of(settings.canvas_api_url)


def _request(**headers: str) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "method": "POST", "path": "/", "headers": raw})


@pytest.fixture
def school(monkeypatch):
    monkeypatch.setattr(settings, "canvas_api_url", "https://school.instructure.com")
    monkeypatch.setattr(settings, "canvas_allowed_origins", "")
    monkeypatch.setattr(settings, "consent_extra_frame_ancestors", "")
    monkeypatch.setattr(settings, "lti_public_url", "https://iris.school.edu")


def test_an_instructure_school_brings_its_beta_and_test_hosts(school):
    assert canvas_origins() == [
        "https://school.instructure.com",
        "https://school.beta.instructure.com",
        "https://school.test.instructure.com",
    ]
    assert trusted_origins() == canvas_origins() + ["https://iris.school.edu"]


def test_canvas_on_its_own_domain_is_trusted_by_that_name_only(school, monkeypatch):
    monkeypatch.setattr(settings, "canvas_api_url", "https://canvas.school.edu/")
    assert canvas_origins() == ["https://canvas.school.edu"]
    assert "https://*.instructure.com" not in frame_ancestors()


def test_an_explicit_list_replaces_the_canvas_part(school, monkeypatch):
    monkeypatch.setattr(settings, "canvas_allowed_origins", "https://Canvas.School.edu/, https://other.edu")
    assert trusted_origins() == ["https://canvas.school.edu", "https://other.edu", "https://iris.school.edu"]


def test_extra_frame_ancestors_count_only_when_they_are_exact(school, monkeypatch):
    monkeypatch.setattr(settings, "consent_extra_frame_ancestors", "https://*.school.edu,https://lms.school.edu")
    assert "https://*.school.edu" in frame_ancestors()
    assert "https://lms.school.edu" in trusted_origins()
    assert not any("*" in o for o in trusted_origins())


def test_nothing_configured_frames_nowhere(monkeypatch):
    monkeypatch.setattr(settings, "canvas_api_url", None)
    monkeypatch.setattr(settings, "consent_extra_frame_ancestors", "")
    assert frame_ancestors() == ["'none'"]


def test_a_write_from_canvas_passes_and_one_from_elsewhere_does_not(school):
    require_trusted_origin(_request(Origin="https://school.beta.instructure.com"))
    require_trusted_origin(_request(Origin="https://iris.school.edu"))
    with pytest.raises(HTTPException) as refused:
        require_trusted_origin(_request(Origin="https://evil.instructure.com"))
    assert refused.value.status_code == 403
    # A trusted Referer does not rescue a foreign Origin.
    with pytest.raises(HTTPException):
        require_trusted_origin(_request(Origin="https://evil.example", Referer="https://school.instructure.com/x"))


def test_without_an_origin_the_referer_decides(school):
    require_trusted_origin(_request(Origin="null", Referer="https://school.instructure.com/courses/1/files"))
    with pytest.raises(HTTPException):
        require_trusted_origin(_request(Origin="null"))
    with pytest.raises(HTTPException):
        require_trusted_origin(_request())


def test_with_nothing_to_go_on_only_development_lets_writes_through(monkeypatch):
    for name in ("canvas_api_url", "lti_public_url"):
        monkeypatch.setattr(settings, name, None)
    monkeypatch.setattr(settings, "canvas_allowed_origins", "")
    monkeypatch.setattr(settings, "consent_extra_frame_ancestors", "")
    with pytest.raises(HTTPException):
        require_trusted_origin(_request(Origin="https://anything.example"))
    monkeypatch.setattr(settings, "environment", "dev")
    require_trusted_origin(_request(Origin="https://anything.example"))
