"""The tool's public key for LTI 1.3, published at ``/lti/jwks``.

The tool signs its deep linking responses with its private key, and Canvas
checks them against this. The keys are files (``./keys``, made by
``scripts/generate_lti_keys.sh`` and mounted read-only), never environment
variables, so they can't end up in a log by accident.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jwcrypto import jwk

from .config import get_lti_settings


def jwks_document() -> dict[str, Any]:
    """The JWKS Canvas reads from ``/lti/jwks``. The ``kid`` is the key's
    thumbprint, so it stays the same across restarts."""
    key = jwk.JWK.from_pem(Path(get_lti_settings().public_key_path).read_bytes())
    public_jwk = key.export_public(as_dict=True)
    public_jwk.setdefault("kid", key.thumbprint())
    public_jwk["use"] = "sig"
    public_jwk["alg"] = "RS256"
    return {"keys": [public_jwk]}
