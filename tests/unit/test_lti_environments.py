"""Which Canvas environments may launch the tool for a campus, and with
which endpoints.

Instructure's LTI docs give the trio: canvas[.beta|.test].instructure.com
issuers, sso[.beta|.test].canvaslms.com authorize and JWKS hosts.
"""

from __future__ import annotations

from dataclasses import replace

from connector.campus.model import Campus
from connector.lti.environments import environment_for_issuer, environments

PROD = Campus(
    slug="school",
    issuer="https://canvas.instructure.com",
    auth_login_url="https://sso.canvaslms.com/api/lti/authorize_redirect",
    jwks_url="https://sso.canvaslms.com/api/lti/security/jwks",
)


def test_canvas_cloud_production_also_accepts_beta_and_test():
    found = {e.name: e for e in environments(PROD)}
    assert set(found) == {"production", "beta", "test"}
    assert found["beta"].issuer == "https://canvas.beta.instructure.com"
    assert found["beta"].auth_login_url == "https://sso.beta.canvaslms.com/api/lti/authorize_redirect"
    assert found["beta"].jwks_url == "https://sso.beta.canvaslms.com/api/lti/security/jwks"
    assert found["test"].auth_login_url == "https://sso.test.canvaslms.com/api/lti/authorize_redirect"
    assert found["test"].oidc_origin == "https://sso.test.canvaslms.com"


def test_lookups_are_exact():
    assert environment_for_issuer("https://canvas.beta.instructure.com", PROD).name == "beta"
    assert environment_for_issuer("https://canvas.beta.instructure.com/", PROD) is None
    assert environment_for_issuer("https://evil.instructure.com", PROD) is None
    assert environment_for_issuer("", PROD) is None


def test_beta_and_test_can_be_turned_off(monkeypatch):
    from connector.config import settings

    monkeypatch.setattr(settings, "lti_accept_canvas_beta_test", False)
    assert [e.name for e in environments(PROD)] == ["production"]


def test_a_campus_registered_in_beta_has_no_sandboxes():
    beta = replace(
        PROD,
        issuer="https://canvas.beta.instructure.com",
        auth_login_url="https://sso.beta.canvaslms.com/api/lti/authorize_redirect",
        jwks_url="https://sso.beta.canvaslms.com/api/lti/security/jwks",
    )
    assert [(e.name, e.issuer) for e in environments(beta)] == [
        ("production", "https://canvas.beta.instructure.com"),
    ]


def test_self_hosted_canvas_gets_no_sandboxes():
    hosted = replace(
        PROD,
        issuer="https://canvas.example.edu",
        auth_login_url="https://canvas.example.edu/api/lti/authorize_redirect",
        jwks_url="https://canvas.example.edu/api/lti/security/jwks",
    )
    assert [e.issuer for e in environments(hosted)] == ["https://canvas.example.edu"]


def test_older_canvas_hosts_map_too():
    older = replace(
        PROD,
        auth_login_url="https://canvas.instructure.com/api/lti/authorize_redirect",
        jwks_url="https://canvas.instructure.com/api/lti/security/jwks",
    )
    beta = environment_for_issuer("https://canvas.beta.instructure.com", older)
    assert beta.jwks_url == "https://canvas.beta.instructure.com/api/lti/security/jwks"
