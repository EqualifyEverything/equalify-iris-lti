"""Converting with the public Iris at UIC, the default, or an Iris of your own."""

from __future__ import annotations

import logging
import time

import pytest
from connector.canvas.state import ConsentRecord, consent_version, needs_consent
from connector.config import PUBLIC_IRIS_URL, Settings, settings
from connector.conversion.iris.client import normalize_base_url, uses_public_iris
from connector.lti.routes import SESSION_COOKIE
from connector.lti.session import SessionPayload, new_session_id, put_session

PUBLIC = "https://iris.equalify.uic.edu"


def test_the_public_iris_is_the_default():
    assert PUBLIC_IRIS_URL == PUBLIC
    assert Settings.model_fields["iris_api_base_url"].default == PUBLIC
    assert normalize_base_url("") == PUBLIC and uses_public_iris("")


def test_the_public_iris_is_recognized_however_it_is_written():
    assert uses_public_iris(PUBLIC) and uses_public_iris("https://iris.equalify.uic.edu/v1/")
    assert uses_public_iris("HTTPS://Iris.Equalify.UIC.edu")
    assert not uses_public_iris("http://iris:8080")
    assert not uses_public_iris("https://iris.equalify.uic.edu.example.com")


def test_moving_to_the_public_iris_asks_for_the_disclaimer_again(monkeypatch):
    accepted = ConsentRecord(user_id="u", user_name=None, user_email=None, course_id="c1",
                             version=consent_version(), agreed_at=time.time())
    assert not needs_consent(accepted)
    monkeypatch.setattr(settings, "iris_api_base_url", PUBLIC)
    assert consent_version().endswith("-public")
    assert needs_consent(accepted)


@pytest.mark.asyncio
async def test_the_disclaimer_says_where_documents_go(client, redis_client, monkeypatch):
    sid = new_session_id()
    await put_session(redis_client, sid, SessionPayload(user_id="u", user_name="Pat", user_email=None,
                                                        course_id="c1", roles=[]))
    client.cookies.set(SESSION_COOKIE, sid)
    own = client.get("/canvas/consent").text
    assert "your institution's" in own and "public" not in own.lower().split("disclaimer version")[0]
    monkeypatch.setattr(settings, "iris_api_base_url", PUBLIC)
    public = client.get("/canvas/consent").text
    assert "iris.equalify.uic.edu" in public and "nothing private" in public


def test_startup_notes_the_public_iris_without_an_alarm(monkeypatch, caplog):
    from connector.main import _check_secrets

    monkeypatch.setattr(settings, "iris_api_token", None)
    monkeypatch.setattr(settings, "iris_api_base_url", PUBLIC)
    with caplog.at_level(logging.INFO, logger="connector"):
        _check_secrets()
    public = [r for r in caplog.records if "public Iris" in r.getMessage()]
    assert public and public[0].levelno == logging.INFO
    assert not any(r.levelno >= logging.WARNING and "Iris" in r.getMessage() for r in caplog.records)

    caplog.clear()
    monkeypatch.setattr(settings, "iris_api_base_url", "http://iris:8080")
    with caplog.at_level(logging.WARNING, logger="connector"):
        _check_secrets()
    assert any(r.levelno == logging.CRITICAL and "IRIS_API_TOKEN" in r.getMessage() for r in caplog.records)
