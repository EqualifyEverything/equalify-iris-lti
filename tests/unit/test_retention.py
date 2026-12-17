"""The retention sweep: old drafts go, published documents stay, and old
audit entries are trimmed without losing ones written meanwhile."""

from __future__ import annotations

import json
import time

import fakeredis.aioredis
import pytest
from connector.canvas.state import (
    APPROVAL_AUDIT_KEY,
    CanvasJob,
    get_job,
    purge_old_canvas_records,
    put_job,
)

DAY = 86400


def _job(job_id: str, status: str, age_days: float) -> CanvasJob:
    return CanvasJob(
        reflow_job_id=job_id, canvas_file_id=f"f-{job_id}", canvas_file_name=f"{job_id}.pdf",
        canvas_course_id="c1", canvas_user_id="u1", status=status,
        created_at=time.time() - age_days * DAY,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_old_jobs_go_but_published_documents_stay() -> None:
    redis = fakeredis.aioredis.FakeRedis()
    await put_job(redis, _job("old-draft", "awaiting_review", 100))
    await put_job(redis, _job("old-published", "published", 100))
    await put_job(redis, _job("new-draft", "awaiting_review", 1))
    out = await purge_old_canvas_records(redis, job_retention_seconds=90 * DAY, audit_retention_seconds=0)
    assert out["jobs_removed"] == 1
    assert await get_job(redis, "old-draft") is None
    assert await get_job(redis, "old-published") is not None
    assert await get_job(redis, "new-draft") is not None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_old_audit_entries_are_trimmed_from_the_head() -> None:
    redis = fakeredis.aioredis.FakeRedis()
    now = time.time()
    for at in (now - 400 * DAY, now - 380 * DAY, now - 10 * DAY):
        await redis.rpush(APPROVAL_AUDIT_KEY.format(), json.dumps({"at": at, "action": "approve"}))
    out = await purge_old_canvas_records(redis, job_retention_seconds=0, audit_retention_seconds=365 * DAY)
    assert out["audit_events_removed"] == 2
    left = [json.loads(e) for e in await redis.lrange(APPROVAL_AUDIT_KEY.format(), 0, -1)]
    assert [round((now - e["at"]) / DAY) for e in left] == [10]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_unreadable_audit_entry_and_everything_after_it_stay() -> None:
    redis = fakeredis.aioredis.FakeRedis()
    old = time.time() - 400 * DAY
    await redis.rpush(APPROVAL_AUDIT_KEY.format(), json.dumps({"at": old}), "not json", json.dumps({"at": old}))
    out = await purge_old_canvas_records(redis, job_retention_seconds=0, audit_retention_seconds=365 * DAY)
    assert out["audit_events_removed"] == 1
    assert await redis.llen(APPROVAL_AUDIT_KEY.format()) == 2
