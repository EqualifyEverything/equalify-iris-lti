"""What production insists on at startup, and who CORS answers."""

from __future__ import annotations

import pytest
from connector.config import settings
from connector.main import _check_secrets
from pydantic import SecretStr


def test_production_will_not_start_without_its_keys(monkeypatch):
    monkeypatch.setattr(settings, "token_encryption_key", None)
    monkeypatch.setattr(settings, "csrf_secret_key", SecretStr("  "))
    with pytest.raises(RuntimeError) as refused:
        _check_secrets()
    assert "TOKEN_ENCRYPTION_KEY and CSRF_SECRET_KEY" in str(refused.value)

    monkeypatch.setattr(settings, "environment", "dev")
    _check_secrets()  # development starts, with a warning


def test_production_starts_with_both_keys():
    _check_secrets()


def test_cors_answers_trusted_origins_only(client):
    preflight = {"Access-Control-Request-Method": "POST"}
    ok = client.options("/canvas/panorama/csrf", headers={"Origin": "https://canvas.instructure.com", **preflight})
    assert ok.headers.get("access-control-allow-origin") == "https://canvas.instructure.com"
    assert ok.headers.get("access-control-allow-credentials") == "true"

    other = client.options("/canvas/panorama/csrf", headers={"Origin": "https://evil.example", **preflight})
    assert "access-control-allow-origin" not in other.headers

    simple = client.get("/health", headers={"Origin": "https://canvas.instructure.com"})
    assert simple.headers.get("access-control-allow-origin") == "https://canvas.instructure.com"
