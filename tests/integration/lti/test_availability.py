"""Where the tool works: Canvas decides.

The watcher works in a course only while Canvas lists the app's course
navigation tab there, which it does only where an admin made the app
available (Admin > Apps > Availability and Exceptions).
"""

from __future__ import annotations

from types import SimpleNamespace

from connector.config import settings
from connector.lti.availability import available_in_canvas, canvas_tool_id
from connector.workers.canvas_watcher import _allowed_by_canvas

from tests.integration.iris_fakes import _run

PROD = SimpleNamespace(platform_id="prod", deployment_id="4321:0a1b2c3d4e5f60718293a4b5c6d7e8f901234567")
APP_TAB = {"id": "context_external_tool_4321", "label": "Equalify Iris"}
OTHER_TAB = {"id": "context_external_tool_15074", "label": "Zoom"}


class _Course:
    """Answers GET /api/v1/courses/:id/tabs the way Canvas does, and counts."""

    def __init__(self, tabs: list[dict] | None = None, error: Exception | None = None) -> None:
        self.tabs, self.error, self.calls = tabs or [], error, 0

    async def list_course_tabs(self, course_id: str) -> list[dict]:
        self.calls += 1
        if self.error:
            raise self.error
        return self.tabs


def test_canvas_tool_id_is_the_deployment_ids_first_part():
    assert canvas_tool_id(PROD.deployment_id) == "4321"
    assert canvas_tool_id("29113:abc") == "29113"
    assert canvas_tool_id("") is None and canvas_tool_id(None) is None and canvas_tool_id("x:1") is None


def test_a_course_with_the_apps_tab_is_in_and_the_answer_is_kept(redis_client):
    course = _Course([OTHER_TAB, APP_TAB])
    assert _run(available_in_canvas(redis_client, course, "40001", PROD)) is True
    assert _run(available_in_canvas(redis_client, course, "40001", PROD)) is True
    assert course.calls == 1


def test_a_hidden_tab_still_counts(redis_client):
    course = _Course([{**APP_TAB, "hidden": True}])
    assert _run(available_in_canvas(redis_client, course, "40001", PROD)) is True


def test_a_course_without_it_is_out_and_that_is_kept_too(redis_client):
    course = _Course([OTHER_TAB])
    assert _run(available_in_canvas(redis_client, course, "40002", PROD)) is False
    assert _run(available_in_canvas(redis_client, course, "40002", PROD)) is False
    assert course.calls == 1


def test_no_answer_from_canvas_means_out_and_is_asked_again(redis_client):
    course = _Course(error=RuntimeError("Canvas said 503"))
    assert _run(available_in_canvas(redis_client, course, "40001", PROD)) is False
    assert _run(available_in_canvas(redis_client, course, "40001", PROD)) is False
    assert course.calls == 2


def test_answers_are_kept_per_canvas_instance(redis_client):
    beta = SimpleNamespace(platform_id="beta", deployment_id="29113:abc")
    assert _run(available_in_canvas(redis_client, _Course([APP_TAB]), "40001", PROD)) is True
    assert _run(available_in_canvas(redis_client, _Course([APP_TAB]), "40001", beta)) is False


def test_no_tool_id_means_out(redis_client):
    odd = SimpleNamespace(platform_id="odd", deployment_id="not-canvas")
    assert _run(available_in_canvas(redis_client, _Course([APP_TAB]), "40001", odd)) is False


def test_the_check_can_be_turned_off(redis_client, monkeypatch):
    monkeypatch.setattr(settings, "canvas_check_availability", False)
    course = _Course([OTHER_TAB])
    assert _run(available_in_canvas(redis_client, course, "40002", PROD)) is True
    assert course.calls == 0


def test_the_watcher_asks_canvas_except_for_operator_listed_courses(redis_client):
    assert _run(_allowed_by_canvas(redis_client, _Course([OTHER_TAB]), "40002", PROD)) is False
    assert _run(_allowed_by_canvas(redis_client, _Course([APP_TAB]), "40001", PROD)) is True
    assert _run(_allowed_by_canvas(redis_client, _Course([OTHER_TAB]), "40002", None)) is True
