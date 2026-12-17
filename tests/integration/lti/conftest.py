"""Fixtures for the LTI handshake tests.

``lti_env`` points the connector's LTI settings at a Canvas Cloud production
configuration, writes the tool a keypair, and serves the fake Canvas key set
(``fakes.py``) as every Canvas JWKS, recording which JWKS URL was asked for.
``https_client`` drives the real app over https, so the Secure state cookie
round-trips.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from jwcrypto import jwk
from pydantic import SecretStr

from tests.integration.lti.fakes import (
    _PLATFORM_KEYSET,
    CLIENT_ID,
    DEPLOYMENT_ID,
    PROD_ISS,
    TOOL,
)


@pytest.fixture
def lti_env(monkeypatch, tmp_path):
    from connector.config import settings
    from connector.lti import jwt_validation
    private = tmp_path / "lti_private.pem"
    public = tmp_path / "lti_public.pem"
    tool_key = jwk.JWK.generate(kty="RSA", size=2048)
    private.write_bytes(tool_key.export_to_pem(private_key=True, password=None))
    public.write_bytes(tool_key.export_to_pem())
    for name, value in {
        # Switched on once the app has started (see ``https_client``): at
        # startup it would also start the Canvas workers and an Iris check.
        "lti_enabled": False,
        "lti_issuer": PROD_ISS,
        "lti_client_id": CLIENT_ID,
        "lti_deployment_id": DEPLOYMENT_ID,
        "lti_auth_login_url": "https://sso.canvaslms.com/api/lti/authorize_redirect",
        "lti_jwks_url": "https://sso.canvaslms.com/api/lti/security/jwks",
        "lti_private_key_path": str(private),
        "lti_public_key_path": str(public),
        "lti_public_url": TOOL,
        "lti_state_check": True,
        "lti_accept_canvas_beta_test": True,
        "canvas_api_url": "https://school.instructure.com",
        "canvas_oauth_client_id": "10000000000077",
        "canvas_oauth_client_secret": SecretStr("api-key-secret"),
    }.items():
        monkeypatch.setattr(settings, name, value)

    fetched: list[str] = []

    async def fake_jwks(url: str) -> jwk.JWKSet:
        fetched.append(url)
        return _PLATFORM_KEYSET

    monkeypatch.setattr(jwt_validation, "_fetch_platform_jwks", fake_jwks)
    return SimpleNamespace(fetched=fetched, private=private, public=public)


@pytest.fixture
def https_client(app, lti_env, monkeypatch):
    """A client on https, so the Secure state cookie round-trips."""
    from connector.config import settings
    from starlette.testclient import TestClient

    with TestClient(app, base_url=TOOL) as client:
        monkeypatch.setattr(settings, "lti_enabled", True)
        yield client
