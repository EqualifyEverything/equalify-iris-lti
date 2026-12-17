"""Where a campus's data lives in Redis, and what happens to work that names
no campus."""

from __future__ import annotations

import fakeredis.aioredis
import pytest
from connector.campus import scope
from connector.campus.model import Campus, slug_from_name, valid_slug
from connector.canvas import tagged_pdf_store
from connector.canvas.state import JOB_KEY, campus_of_job, new_job_id
from connector.canvas.tenant import ck, tk
from redis.exceptions import DataError

OTHER = Campus(slug="other", name="Other State")


@pytest.fixture
def other_campus():
    token = scope._scope.set(scope._Scope(OTHER))
    yield
    scope._scope.reset(token)


def test_the_home_campus_keeps_its_keys_where_they_were():
    assert JOB_KEY.format(job_id="j1") == "eq-pdf:canvas:job:j1"
    assert tk("svc:campuses") == "eq-pdf:svc:campuses"


def test_another_campus_keys_go_under_its_slug(other_campus):
    assert JOB_KEY.format(job_id="j1") == "eq-pdf:c:other:canvas:job:j1"
    assert ck("lti:course:{course_id}:canvas_available", platform="p1").format(course_id="7") == (
        "eq-pdf:c:other:p:p1:lti:course:7:canvas_available"
    )


def test_work_without_a_campus_fails_instead_of_guessing():
    token = scope._scope.set(None)
    try:
        with pytest.raises(scope.NoCampusError):
            JOB_KEY.format(job_id="j1")
        with pytest.raises(scope.NoCampusError):
            scope.setting("privacy_check")
    finally:
        scope._scope.reset(token)


@pytest.mark.asyncio
async def test_a_campus_key_used_without_formatting_is_refused_by_redis():
    redis = fakeredis.aioredis.FakeRedis()
    with pytest.raises(DataError):
        await redis.get(JOB_KEY)  # type: ignore[arg-type]
    await redis.aclose()


def test_job_ids_name_their_campus(other_campus):
    job_id = new_job_id()
    assert job_id.startswith("other.") and campus_of_job(job_id) == "other"
    assert campus_of_job("0f8fad5b-d9cb-469f-a165-70867728950e") == "home"
    assert tagged_pdf_store._SAFE_ID.fullmatch(job_id)


@pytest.mark.parametrize("job_id", ["..", ".", "../etc", "a/b", "", ".hidden"])
def test_unsafe_ids_never_become_folders(job_id):
    assert tagged_pdf_store.job_dir(job_id) is None


def test_slugs():
    assert slug_from_name("Example State University!") == "example-state-university"
    assert valid_slug("example-state")
    for bad in ("home", "default", "invites", "svc", "a", "-x", "x-", "a--b", "Upper", "dot.ted", "x" * 41):
        assert not valid_slug(bad), bad
