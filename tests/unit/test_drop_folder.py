"""The drop folder: found however faculty type its name, and created in a
course that has none."""

from __future__ import annotations

from typing import Any

import fakeredis.aioredis
import pytest
from connector.canvas.state import get_drop_folder_name
from connector.workers.canvas_watcher import _discover_drop_folder_files

DROP = "Iris - Convert to Accessible"
PDF = {"id": "f1", "display_name": "Week 1.pdf", "content-type": "application/pdf", "size": 10}


class Canvas:
    def __init__(self, folders: list[dict[str, Any]] | None = None) -> None:
        self.folders = folders or []
        self.created: list[str] = []

    async def list_course_folders(self, course_id: str) -> list[dict[str, Any]]:
        return self.folders

    async def list_folder_files(self, folder_id: str) -> list[dict[str, Any]]:
        return [PDF]

    async def create_course_folder(self, course_id: str, name: str) -> dict[str, Any]:
        self.created.append(name)
        return {"id": "new"}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_course_without_one_gets_one() -> None:
    redis = fakeredis.aioredis.FakeRedis()
    canvas = Canvas([])
    assert await _discover_drop_folder_files(canvas, "c1", DROP, redis) == {}
    assert canvas.created == [DROP]
    assert await get_drop_folder_name(redis, "c1") == DROP


@pytest.mark.unit
@pytest.mark.asyncio
async def test_it_is_created_once_per_retry_window() -> None:
    redis = fakeredis.aioredis.FakeRedis()
    canvas = Canvas([])
    await _discover_drop_folder_files(canvas, "c1", DROP, redis)
    await _discover_drop_folder_files(canvas, "c1", DROP, redis)
    assert canvas.created == [DROP]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_folder_names_are_matched_however_faculty_type_them() -> None:
    redis = fakeredis.aioredis.FakeRedis()
    canvas = Canvas([{"id": "x", "name": "iris - convert to ACCESSIBLE"}])
    assert list(await _discover_drop_folder_files(canvas, "c1", DROP, redis)) == ["f1"]
    assert canvas.created == []
    assert await get_drop_folder_name(redis, "c1") == "iris - convert to ACCESSIBLE"
