"""Deleting a PDF in Canvas must erase the connector's record of it.

Otherwise the review screen keeps a row nobody can act on, and the bridge
keeps retrying a document that no longer exists. The job record is not
enough on its own: a leftover processed marker stops a re-upload of the
same file from ever converting, and a leftover page mapping aims the next
conversion at the deleted document's page.
"""

from __future__ import annotations

import fakeredis.aioredis
import pytest
import pytest_asyncio
from connector.canvas.state import (
    CanvasJob,
    get_file_page,
    get_job,
    mark_processed,
    purge_job,
    put_file_page,
    put_job,
)

COURSE = "40001"
FILE_ID = "7275464"
JOB_ID = "job-abc"


@pytest_asyncio.fixture
async def redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=False)
    try:
        yield client
    finally:
        await client.aclose()


def _job(status: str = "awaiting_review") -> CanvasJob:
    return CanvasJob(
        reflow_job_id=JOB_ID,
        canvas_file_id=FILE_ID,
        canvas_file_name="01 SPRITE Chimera Student Module_pdf.pdf",
        canvas_course_id=COURSE,
        canvas_user_id="u1",
        status=status,
        created_at=100.0,
    )


@pytest.mark.asyncio
async def test_purge_removes_the_record(redis):
    await put_job(redis, _job())
    assert await get_job(redis, JOB_ID) is not None

    await purge_job(redis, _job())

    assert await get_job(redis, JOB_ID) is None


@pytest.mark.asyncio
async def test_purge_frees_the_file_for_reconversion(redis):
    """The processed marker is what stops a second conversion.

    If it survives the purge, uploading the same document again is
    ignored, with no error anywhere.
    """
    await mark_processed(redis, COURSE, FILE_ID)

    await purge_job(redis, _job())

    from connector.canvas.state import already_processed

    assert await already_processed(redis, COURSE, FILE_ID) is False


@pytest.mark.asyncio
async def test_purge_forgets_the_canvas_page_mapping(redis):
    """Otherwise the next conversion writes into the deleted document's page."""
    await put_file_page(redis, COURSE, FILE_ID, "some-slug")

    await purge_job(redis, _job())

    assert await get_file_page(redis, COURSE, FILE_ID) is None


@pytest.mark.asyncio
async def test_purge_leaves_other_documents_alone(redis):
    """A purge is surgical. Deleting one PDF must not disturb the course."""
    other = CanvasJob(
        reflow_job_id="job-other",
        canvas_file_id="999",
        canvas_file_name="untouched.pdf",
        canvas_course_id=COURSE,
        canvas_user_id="u1",
        status="published",
        created_at=100.0,
    )
    await put_job(redis, other)
    await mark_processed(redis, COURSE, "999")
    await put_job(redis, _job())

    await purge_job(redis, _job())

    assert await get_job(redis, "job-other") is not None

    from connector.canvas.state import already_processed

    assert await already_processed(redis, COURSE, "999") is True
