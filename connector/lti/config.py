"""The LTI settings that apply to every campus, pulled from the top-level
``Settings`` object. Each campus's own (its issuer, keys and deployments) are
on its ``connector.campus.model.Campus``."""

from __future__ import annotations

from dataclasses import dataclass

from ..config import settings


@dataclass(frozen=True)
class LtiSettings:
    enabled: bool
    private_key_path: str
    public_key_path: str
    state_ttl_seconds: int
    state_check: bool = True
    accept_beta_test: bool = True


def get_lti_settings() -> LtiSettings:
    """Read on every call, so tests that patch settings see the change."""
    return LtiSettings(
        enabled=bool(settings.lti_enabled),
        private_key_path=settings.lti_private_key_path,
        public_key_path=settings.lti_public_key_path,
        state_ttl_seconds=int(settings.lti_state_ttl_seconds),
        state_check=bool(settings.lti_state_check),
        accept_beta_test=bool(settings.lti_accept_canvas_beta_test),
    )
