"""Encryption for secrets kept in Redis.

OAuth tokens are encrypted with AES-GCM, under a key derived from
``TOKEN_ENCRYPTION_KEY``, before they are stored. That protects a copy of
the Redis data; Redis itself still needs a password and a private network.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

# Bound into every ciphertext; changing it makes stored tokens unreadable.
_AAD = b"reflow:tok:v1"

_fixed_key_warned = False


def _encryption_key() -> bytes:
    """The AES-GCM key for secrets kept in Redis, from ``TOKEN_ENCRYPTION_KEY``.

    Production does not start without it (``connector.main``). A development
    setup without one uses a fixed key, which anyone with this source knows.
    """
    from ..config import settings

    secret = settings.token_encryption_key.get_secret_value().strip() if settings.token_encryption_key else ""
    if secret:
        return hashlib.sha256(secret.encode("utf-8")).digest()
    global _fixed_key_warned
    if not _fixed_key_warned:
        logger.warning("TOKEN_ENCRYPTION_KEY is unset; Canvas tokens are encrypted with a fixed development key")
        _fixed_key_warned = True
    return hashlib.sha256(b"equalify-reflow:token-encryption:v1").digest()


def encrypt_secret(plain: str) -> str:
    """Encrypt a secret for storage: base64 of 0x01, a 12-byte nonce and
    the AES-GCM ciphertext. The leading byte names the format."""
    if not plain:
        return ""
    nonce = os.urandom(12)
    ct = AESGCM(_encryption_key()).encrypt(nonce, plain.encode("utf-8"), _AAD)
    return base64.urlsafe_b64encode(b"\x01" + nonce + ct).decode("ascii")


def decrypt_secret(encoded: str) -> str:
    """Reverse ``encrypt_secret``.

    A value that isn't in that format is returned as it is: it was stored
    before tokens were encrypted. A value that is, but fails to decrypt
    (wrong key, tampering), raises ``RuntimeError``.
    """
    if not encoded:
        return ""
    try:
        blob = base64.urlsafe_b64decode(encoded.encode("ascii"))
    except ValueError:
        return encoded
    if len(blob) < 13 or blob[0] != 0x01:
        return encoded
    try:
        return AESGCM(_encryption_key()).decrypt(blob[1:13], blob[13:], _AAD).decode("utf-8")
    except Exception as exc:
        raise RuntimeError(f"Token decrypt failed: {exc}") from exc
