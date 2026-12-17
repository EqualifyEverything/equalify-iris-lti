"""Print new values for the two secrets the connector needs in production.

Usage::

    python -m connector.tools.generate_keys

Prints ``KEY=value`` lines to paste into ``.env``; it doesn't touch the file.
Each value is 32 random bytes from ``secrets.token_urlsafe``.

* ``TOKEN_ENCRYPTION_KEY`` encrypts the instructors' Canvas tokens in Redis.
  Changing it makes the stored tokens unreadable, so every instructor has to
  authorize Canvas again.
* ``CSRF_SECRET_KEY`` signs the CSRF tokens on the state-changing requests.
  Changing it only voids the tokens in open pages, which fetch new ones.
"""

from __future__ import annotations

import secrets
import sys


def main() -> int:
    token_key = secrets.token_urlsafe(32)
    csrf_key = secrets.token_urlsafe(32)
    print(
        "# Paste these into .env. Before changing either one on a running "
        "server, read the notes at the top of connector/tools/generate_keys.py."
    )
    print(f"TOKEN_ENCRYPTION_KEY={token_key}")
    print(f"CSRF_SECRET_KEY={csrf_key}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
