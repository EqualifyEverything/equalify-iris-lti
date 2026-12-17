"""A fake Canvas for driving the LTI handshake through the real app.

Canvas's signing key lives here; the tool's own keypair is written per test.
The fixtures that point the connector at this fake are in this folder's
``conftest.py``.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from jwcrypto import jwk, jwt

PROD_ISS = "https://canvas.instructure.com"
BETA_ISS = "https://canvas.beta.instructure.com"
TEST_ISS = "https://canvas.test.instructure.com"
CLIENT_ID = "10000000000042"
DEPLOYMENT_ID = "4242:abcdef0123456789"
TOOL = "https://tool.example.edu"
RETURN_URL = "https://school.instructure.com/courses/c1/deep_linking_response?modal=true"

INSTRUCTOR = ["http://purl.imsglobal.org/vocab/lis/v2/membership#Instructor"]
LEARNER = [
    "http://purl.imsglobal.org/vocab/lis/v2/membership#Learner",
    "http://purl.imsglobal.org/vocab/lis/v2/institution/person#Instructor",
]

DL_SETTINGS = "https://purl.imsglobal.org/spec/lti-dl/claim/deep_linking_settings"

_PLATFORM_KEY = jwk.JWK.generate(kty="RSA", size=2048, kid="canvas-test-key")
_PLATFORM_KEYSET = jwk.JWKSet()
_PLATFORM_KEYSET.add(jwk.JWK.from_json(_PLATFORM_KEY.export_public()))


def editor_settings(**overrides: Any) -> dict[str, Any]:
    """deep_linking_settings shaped like Canvas's editor_button request."""
    base: dict[str, Any] = {
        "deep_link_return_url": RETURN_URL,
        "accept_types": ["link", "file", "html", "ltiResourceLink", "image"],
        "accept_presentation_document_targets": ["embed", "iframe", "window"],
        "accept_media_types": "image/*,text/html,application/vnd.ims.lti.v1.ltilink,*/*",
        "accept_multiple": True,
        "auto_create": False,
        "data": "canvas-opaque-data-token",
    }
    base.update(overrides)
    return base


def id_token(
    *,
    nonce: str,
    iss: str = PROD_ISS,
    message_type: str = "LtiResourceLinkRequest",
    roles: list[str] | None = None,
    course_id: str = "c1",
    dl_settings: dict[str, Any] | None = None,
    target: str = "/canvas/review",
    in_course: bool = True,
    client_id: str = CLIENT_ID,
    deployment_id: str = DEPLOYMENT_ID,
    root_admin: bool = False,
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": iss,
        "aud": client_id,
        "sub": "user-1",
        "exp": now + 600,
        "iat": now,
        "nonce": nonce,
        "name": "Pat Faculty",
        "email": "pat@example.edu",
        "https://purl.imsglobal.org/spec/lti/claim/message_type": message_type,
        "https://purl.imsglobal.org/spec/lti/claim/version": "1.3.0",
        "https://purl.imsglobal.org/spec/lti/claim/deployment_id": deployment_id,
        "https://purl.imsglobal.org/spec/lti/claim/roles": INSTRUCTOR if roles is None else roles,
        "https://purl.imsglobal.org/spec/lti/claim/custom": {
            "course_id": course_id, "user_id": "77", "login_id": "pfac77",
            "root_admin": "true" if root_admin else "false",
        },
        "https://purl.imsglobal.org/spec/lti/claim/context": {"id": "ctx-hash", "title": "Biology 101"},
        "https://purl.imsglobal.org/spec/lti/claim/target_link_uri": f"{TOOL}{target}",
    }
    if not in_course:
        # An account navigation launch: Canvas sends no course, and leaves
        # $Canvas.course.id as it is.
        del claims["https://purl.imsglobal.org/spec/lti/claim/context"]
        claims["https://purl.imsglobal.org/spec/lti/claim/custom"]["course_id"] = "$Canvas.course.id"
    if dl_settings is not None:
        claims[DL_SETTINGS] = dl_settings
    token = jwt.JWT(header={"alg": "RS256", "kid": _PLATFORM_KEY.get("kid")}, claims=claims)
    token.make_signed_token(_PLATFORM_KEY)
    return token.serialize()


def login(
    client, iss: str = PROD_ISS, *, storage_target: str | None = None, client_id: str = CLIENT_ID,
):
    """Run /lti/login; return (response, state, nonce), state and nonce taken
    from the authorize URL the tool sends the browser to."""
    data = {
        "iss": iss,
        "login_hint": "hint-1",
        "lti_message_hint": "msg-1",
        "target_link_uri": f"{TOOL}/canvas/review",
        "client_id": client_id,
    }
    if storage_target:
        data["lti_storage_target"] = storage_target
    resp = client.post("/lti/login", data=data, follow_redirects=False)
    if resp.status_code == 302:
        url = resp.headers["location"]
    elif resp.status_code == 200:
        found = re.search(r'id="lti-login">(.*?)</script>', resp.text, re.S)
        assert found, resp.text
        url = json.loads(found.group(1))["auth_url"]
    else:
        return resp, None, None
    query = parse_qs(urlparse(url).query)
    return resp, query["state"][0], query["nonce"][0]


def launch(client, state: str, token: str):
    return client.post(
        "/lti/launch", data={"id_token": token, "state": state}, follow_redirects=False,
    )


def hidden_value(html: str, name: str) -> str:
    found = re.search(rf'name="{name}" value="([^"]*)"', html)
    assert found, f"no {name} field in page"
    return found.group(1)
