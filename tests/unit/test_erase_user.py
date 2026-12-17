"""Tests for the per-user erasure tool.

A pseudonym must be the same every time for one user and key, and
different for different users.
"""

from __future__ import annotations

import json

import fakeredis.aioredis
import pytest
from connector.canvas.tenant import tk
from connector.tools.erase_user import _erase, _pseudonymize


@pytest.mark.unit
def test_pseudonym_is_deterministic_given_same_pepper(monkeypatch) -> None:
    """Audit entries pseudonymized at different times still match up."""
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "test-pepper")
    a = _pseudonymize("user-1")
    b = _pseudonymize("user-1")
    assert a == b


@pytest.mark.unit
def test_pseudonym_changes_when_pepper_rotates(monkeypatch) -> None:
    """A new key breaks the link between old audit entries and the user."""
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "pepper-a")
    a = _pseudonymize("user-1")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "pepper-b")
    b = _pseudonymize("user-1")
    assert a != b


@pytest.mark.unit
def test_pseudonym_distinguishes_users(monkeypatch) -> None:
    """Two users never share a pseudonym."""
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "test-pepper")
    a = _pseudonymize("user-1")
    b = _pseudonymize("user-2")
    assert a != b


@pytest.mark.unit
def test_pseudonym_prefix_marks_erasure(monkeypatch) -> None:
    """The ``erased:`` prefix tells a pseudonym from a real id."""
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "test-pepper")
    assert _pseudonymize("user-1").startswith("erased:")


@pytest.mark.unit
def test_pseudonym_without_pepper_still_works(monkeypatch) -> None:
    """With neither secret set the pseudonym still works, though anyone
    can then recompute it from a user id. Production refuses to start
    without the secrets."""
    monkeypatch.delenv("TOKEN_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("CSRF_SECRET_KEY", raising=False)
    out = _pseudonymize("user-1")
    assert out.startswith("erased:")
    assert len(out) > len("erased:")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_erase_removes_the_stored_document_and_names_the_iris_sessions() -> None:
    """The connector's own copy of a converted document goes with the job;
    Iris's copy cannot be deleted over its API, so the operator is told
    which sessions to remove on the Iris host."""
    redis = fakeredis.aioredis.FakeRedis()
    job = {
        "reflow_job_id": "job-1", "canvas_user_id": "u-1", "canvas_course_id": "c-1",
        "backend": "iris",
        "iris_parts": [{"index": 1, "session_id": "ses_a"}, {"index": 2, "session_id": "ses_b"}],
    }
    other = {**job, "reflow_job_id": "job-2", "canvas_user_id": "u-2", "iris_parts": [{"session_id": "ses_c"}]}
    await redis.set(tk("canvas:job:job-1"), json.dumps(job))
    await redis.set(tk("canvas:job:job-2"), json.dumps(other))
    await redis.set(tk("canvas:iris-body:job-1"), "<p>converted</p>")
    await redis.set(tk("canvas:iris-body:job-2"), "<p>someone else's</p>")

    dry = await _erase(redis, "u-1", commit=False)
    assert dry["iris_sessions"] == ["ses_a", "ses_b"]
    assert await redis.exists(tk("canvas:iris-body:job-1"))

    done = await _erase(redis, "u-1", commit=True)
    assert done["jobs_deleted"] == 1 and done["iris_sessions"] == ["ses_a", "ses_b"]
    assert not await redis.exists(tk("canvas:iris-body:job-1"))
    assert await redis.exists(tk("canvas:iris-body:job-2"))
