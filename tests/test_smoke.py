"""Smoke tests: the connector package imports and exposes the routers we expect.

These catch wiring mistakes: a router dropped from ``main.py``, or a
module that fails at import time.
"""

import pytest


@pytest.mark.unit
def test_main_imports() -> None:
    """Every connector module imports."""
    import connector.main

    assert connector.main.app.title == "Equalify Iris for Canvas"


@pytest.mark.unit
def test_expected_routes_mounted() -> None:
    """Every router is wired into the app. Read from ``app.openapi()``:
    FastAPI keeps included routers as placeholders in ``app.routes``."""
    from connector.main import app

    paths = set(app.openapi()["paths"].keys())

    assert "/health" in paths
    assert "/lti/config.json" in paths
    assert "/lti/jwks" in paths
    assert "/lti/login" in paths
    assert "/lti/launch" in paths

    for prefix in ("/canvas/admin", "/canvas/consent", "/canvas/oauth", "/canvas/panorama", "/canvas/review"):
        assert any(p.startswith(prefix) for p in paths), (
            f"No routes mounted under {prefix}"
        )
