"""Shared pytest fixtures."""

from __future__ import annotations

import pytest
from pydantic import SecretStr


@pytest.fixture(autouse=True)
def _test_settings(monkeypatch, tmp_path):
    """Settings every test starts from: production rules with test keys, one
    trusted Canvas origin, a local Iris instead of the public default, tagged
    PDFs in a folder of the test's own, and no OCR in the privacy check unless
    a test asks for it."""
    from connector.config import settings

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "iris_api_base_url", "http://localhost:8080")
    monkeypatch.setattr(settings, "token_encryption_key", SecretStr("test-token-encryption-key"))
    monkeypatch.setattr(settings, "csrf_secret_key", SecretStr("test-csrf-secret-key"))
    monkeypatch.setattr(settings, "canvas_allowed_origins", "https://canvas.instructure.com")
    monkeypatch.setattr(settings, "iris_tagged_pdf_dir", str(tmp_path / "tagged-pdf"))
    monkeypatch.setattr(settings, "privacy_check_ocr_pages", 0)


@pytest.fixture(autouse=True)
def _home_campus(monkeypatch):
    """Code a test calls directly works for the home campus, as a request from
    it would. A request through the app starts with no campus and finds its
    own (``CampusMiddleware``). Campuses read from an earlier test's Redis are
    forgotten."""
    from connector.campus import scope, store
    from connector.campus.model import home_campus

    monkeypatch.setattr(store, "_records", {})
    monkeypatch.setattr(store, "_read_at", 0.0)
    monkeypatch.setattr(store, "_read_from", None)
    token = scope._scope.set(scope._Scope(home_campus()))
    yield
    scope._scope.reset(token)
