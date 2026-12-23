"""Iris behind the conversion interface, the steps that rely on the interface
alone, and the startup check that reads it."""

from __future__ import annotations

import logging
import time

import fakeredis.aioredis
import httpx
import pytest
import respx
from connector.canvas import iris_jobs
from connector.canvas.state import CanvasJob, put_job
from connector.config import PUBLIC_IRIS_URL, settings
from connector.conversion import (
    Capabilities,
    ConversionError,
    ConversionService,
    ConversionStatus,
    PartStatus,
    get_conversion_service,
)
from connector.conversion.iris import client as iris_client
from connector.conversion.iris.client import IrisApiError, IrisClient
from connector.conversion.iris.service import IrisService

BASE = "http://iris.test"


@pytest.fixture(autouse=True)
def _iris(monkeypatch):
    monkeypatch.setattr(settings, "iris_api_base_url", BASE)
    monkeypatch.setattr(settings, "iris_api_token", "s3cret")
    monkeypatch.setattr(iris_client, "_RETRY_BASE_DELAY", 0.0)
    monkeypatch.setattr(iris_client, "_limits_cache", {})


def _error(status: int, code: str = "x") -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": "no"}})


def _ok(body) -> httpx.Response:
    return httpx.Response(200, json=body)


# ---- the Iris adapter -------------------------------------------------------


def test_the_service_is_the_configured_iris():
    service: ConversionService = get_conversion_service()
    assert isinstance(service, IrisService)
    assert service.base_url == BASE and not service.is_public
    assert IrisService(IrisClient(base_url=PUBLIC_IRIS_URL)).is_public


def test_only_iris_saying_so_means_a_part_is_lost():
    assert IrisApiError("x", status_code=404, code="session_not_found").is_lost
    assert IrisApiError("x", status_code=410, code="session_expired").is_lost
    assert not IrisApiError("x", status_code=404).is_lost  # a proxy, a wrong URL
    assert not ConversionError("x", status_code=404).is_lost


@pytest.mark.parametrize(("status", "transient", "auth"), [
    (None, True, False), (429, True, False), (503, True, False),
    (401, False, True), (403, False, True), (422, False, False), (500, False, False),
])
def test_what_an_error_status_means(status, transient, auth):
    exc = ConversionError("x", status_code=status)
    assert (exc.is_transient, exc.is_auth_failure) == (transient, auth)


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "reachable", "ready", "recognized"), [
    (_ok({"status": "ok", "service": "equalify-iris", "version": "1.4.0"}), True, True, True),
    (_ok({"status": "ok"}), True, True, False),
    (httpx.Response(200, text="<html>"), True, False, False),
    (_error(500), False, False, False),
])
async def test_health(answer, reachable, ready, recognized):
    with respx.mock:
        respx.get(f"{BASE}/v1/health").mock(return_value=answer)
        health = await IrisService().health()
    assert (health.reachable, health.ready, health.recognized) == (reachable, ready, recognized)
    assert health.reasons or ready


@pytest.mark.asyncio
@respx.mock
async def test_statuses_come_back_in_order_with_lost_parts_marked():
    for ref, answer in {
        "a": _ok({"status": "running", "phase": "review"}),
        "b": _error(404, "session_not_found"),
        "c": _error(410, "session_expired"),
        "d": _ok({"status": "ready_for_review", "expired_at": "2026-12-01T00:00:00Z"}),
        "e": _ok({"status": "failed", "error": "page 3 was too large"}),
        "f": _ok({"status": "closed"}),
    }.items():
        respx.get(f"{BASE}/v1/sessions/{ref}").mock(return_value=answer)
    lost = PartStatus(ConversionStatus.UNKNOWN, lost=True)
    assert await IrisService().statuses(list("abcdef")) == [
        PartStatus(ConversionStatus.RUNNING, "running", phase="review"),
        lost, lost, lost,
        PartStatus(ConversionStatus.FAILED, "failed", error="page 3 was too large"),
        PartStatus(ConversionStatus.READY, "closed"),
    ]


@pytest.mark.asyncio
@respx.mock
async def test_a_status_that_cannot_be_read_raises():
    respx.get(f"{BASE}/v1/sessions/a").mock(return_value=httpx.Response(404, text="nope"))
    with pytest.raises(ConversionError):
        await IrisService().statuses(["a"])


def test_an_unfamiliar_status_is_unknown():
    assert IrisService().normalize_status("something_new") is ConversionStatus.UNKNOWN
    assert IrisService().normalize_status(None) is ConversionStatus.UNKNOWN


@pytest.mark.asyncio
@respx.mock
async def test_accept_ignores_sessions_with_nothing_to_close():
    route = respx.post(f"{BASE}/v1/sessions/a/close").mock(return_value=_ok({}))
    assert await IrisService().accept("a") is True
    for status in (404, 409, 410):
        route.mock(return_value=_error(status))
        assert await IrisService().accept("a") is False
    route.mock(return_value=_error(500))
    with pytest.raises(ConversionError):
        await IrisService().accept("a")


@pytest.mark.asyncio
@respx.mock
async def test_usage_sums_what_it_can_read_and_prices_it(monkeypatch):
    monkeypatch.setattr(settings, "iris_price_input_per_mtok_usd", 3.0)
    monkeypatch.setattr(settings, "iris_price_output_per_mtok_usd", 15.0)
    respx.get(f"{BASE}/v1/sessions/a/diagnostics").mock(return_value=_ok(
        {"tokens": {"input": 1_000_000, "output": 100_000}, "model_calls": {"count": 4}}))
    respx.get(f"{BASE}/v1/sessions/b/diagnostics").mock(return_value=_error(410))
    usage = await IrisService().usage(["a", "b"])
    assert usage is not None and usage["model_calls"] == 4 and usage["cost_cents"] == 450
    assert await IrisService().usage(["b"]) is None


# ---- a service that is not Iris ----------------------------------------------


class OtherService(IrisService):
    """A service with other limits and statuses, and no Iris behind it."""

    display_name = "Other"

    def __init__(self, *, max_pages: int | None = None, status: PartStatus | None = None):
        super().__init__()
        self.max_pages, self.status = max_pages, status

    async def capabilities(self, *, use_cache: bool = True) -> Capabilities:
        return Capabilities(max_pages=self.max_pages)

    async def statuses(self, refs: list[str]) -> list[PartStatus]:
        assert self.status is not None
        return [self.status for _ in refs]


@pytest.mark.asyncio
async def test_a_service_with_no_page_limit_gets_whole_documents(monkeypatch):
    monkeypatch.setattr(settings, "iris_max_pages_per_session", 0)
    assert await iris_jobs.max_pages_per_session(OtherService(max_pages=None)) is None
    assert await iris_jobs.max_pages_per_session(OtherService(max_pages=30)) == 30
    monkeypatch.setattr(settings, "iris_max_pages_per_session", 10)
    assert await iris_jobs.max_pages_per_session(OtherService(max_pages=None)) == 10
    assert await iris_jobs.max_pages_per_session(OtherService(max_pages=30)) == 10

    job = iris_jobs.new_job(
        course_id="c1", file_id="f1", filename="a.pdf", uploader="u1", platform_id=None,
        prepared=iris_jobs.PreparedDocument(b"", 400, "sha"), max_pages=None, reserved_cents=None,
    )
    assert [(p["first_page"], p["last_page"]) for p in job.iris_parts or []] == [(1, 400)]


@pytest.mark.asyncio
async def test_a_cancelled_part_fails_and_can_be_sent_again():
    redis = fakeredis.aioredis.FakeRedis()
    job = CanvasJob(
        reflow_job_id="job-1", canvas_file_id="f1", canvas_file_name="a.pdf", canvas_course_id="c1",
        canvas_user_id="u1", status="processing", created_at=time.time(),
        iris_parts=[{"index": 0, "first_page": 1, "last_page": 2, "session_id": "a", "status": "running"}],
    )
    await put_job(redis, job)
    state = await iris_jobs.poll_parts(
        redis, OtherService(status=PartStatus(ConversionStatus.CANCELLED, "cancelled")), job)
    assert state.failed and "cancelled" in str(state.error)
    job.status = "failed"
    await put_job(redis, job)
    assert (await iris_jobs.requeue_job(redis, job)).outcome == "resend"
    assert iris_jobs.pending_parts(job)


# ---- the startup check --------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("me", "level", "says"), [
    ([_ok({})], logging.CRITICAL, "answers without a token"),
    ([_error(401), _error(401)], logging.CRITICAL, "IRIS_API_TOKEN must equal"),
    ([_error(401), _ok({})], logging.INFO, "Iris 1.4.0 at http://iris.test (pages per session: 25, tagged PDF: yes)"),
])
async def test_the_startup_check(me, level, says, caplog):
    from connector.main import _audit_conversion_service

    caplog.set_level(logging.INFO, logger="connector")
    with respx.mock:
        respx.get(f"{BASE}/v1/health").mock(return_value=_ok({"service": "equalify-iris", "version": "1.4.0"}))
        respx.get(f"{BASE}/v1/limits").mock(return_value=_ok({"pdf": {"max_pages": 25}, "tagged_pdf": True}))
        respx.get(f"{BASE}/v1/me").mock(side_effect=me)
        await _audit_conversion_service()
    assert max(r.levelno for r in caplog.records) == level
    assert any(r.levelno == level and says in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@respx.mock
async def test_the_startup_check_stops_when_iris_is_down(caplog):
    from connector.main import _audit_conversion_service

    respx.get(f"{BASE}/v1/health").mock(side_effect=httpx.ConnectError("refused"))
    await _audit_conversion_service()
    assert "Iris not reachable at http://iris.test" in caplog.text and "refused" in caplog.text
