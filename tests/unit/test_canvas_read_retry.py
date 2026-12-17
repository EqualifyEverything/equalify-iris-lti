"""Reads from Canvas survive a passing 429, 5xx or dropped connection."""

from __future__ import annotations

import httpx
import pytest
import respx
from connector.canvas import client as client_module
from connector.canvas.client import CanvasClient
from connector.canvas.errors import CanvasApiError

BASE = "https://canvas.test"
FILES = f"{BASE}/api/v1/courses/7/files"


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    seen: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        seen.append(seconds)

    monkeypatch.setattr(client_module.asyncio, "sleep", fake_sleep)
    return seen


@pytest.mark.asyncio
async def test_a_busy_canvas_is_asked_again(waits: list[float]) -> None:
    with respx.mock() as router:
        router.get(FILES).mock(side_effect=[
            httpx.Response(503),
            httpx.ConnectError("reset"),
            httpx.Response(200, json=[{"id": 1, "display_name": "a.pdf"}]),
        ])
        rows = await CanvasClient(base_url=BASE, api_token="t").list_course_pdfs("7")
    assert [r["id"] for r in rows] == [1]
    assert waits == [1.0, 2.0]


@pytest.mark.asyncio
async def test_a_refusal_is_not_retried(waits: list[float]) -> None:
    with respx.mock() as router:
        route = router.get(FILES).mock(return_value=httpx.Response(403, json={"errors": "no"}))
        with pytest.raises(CanvasApiError) as refused:
            await CanvasClient(base_url=BASE, api_token="t").list_course_pdfs("7")
    assert refused.value.status_code == 403
    assert route.call_count == 1 and waits == []


@pytest.mark.asyncio
async def test_three_failures_reach_the_caller(waits: list[float]) -> None:
    with respx.mock() as router:
        router.get(FILES).mock(return_value=httpx.Response(502))
        with pytest.raises(CanvasApiError):
            await CanvasClient(base_url=BASE, api_token="t").list_course_pdfs("7")
    assert waits == [1.0, 2.0]
