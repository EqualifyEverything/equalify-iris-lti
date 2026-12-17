"""Structured audit lines, written to the ``connector.canvas.audit`` logger.

Each line is one JSON object with an ``event`` field, so a log shipper can
index it. Token grants and the operator tools in ``connector/tools`` write
here; instructors' decisions go to the approval log in Redis
(``state.append_approval_event``).

Common fields: ``event``, ``platform`` (platform id), ``user`` (Canvas user
id, the LTI ``sub``), ``course``, and ``scope_hash`` (a short hash of a
scope list, so calls with the same token can be matched without listing
the scopes). Tokens, JWTs, email addresses and file contents never go in.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

_audit = logging.getLogger("connector.canvas.audit")


def _scope_fingerprint(scopes: list[str] | tuple[str, ...] | None) -> str:
    """Order-independent 12-char hash of a scope set."""
    if not scopes:
        return "none"
    blob = "\n".join(sorted(scopes)).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:12]


def emit(event: str, **fields: Any) -> None:
    """Write one audit line at INFO. ``scopes`` is logged as its hash."""
    payload: dict[str, Any] = {"event": event}
    for k, v in fields.items():
        if v is None:
            continue
        if k == "scopes":
            payload["scope_hash"] = _scope_fingerprint(v)
            continue
        payload[k] = v
    try:
        _audit.info(json.dumps(payload, default=str))
    except Exception:  # auditing must never raise
        _audit.info("audit-emit-failed event=%s", event)


def emit_operator_action(action: str, **fields: Any) -> None:
    """Write an ``operator_action`` line for a command-line tool.

    Adds the system account (``os_user``), ``host`` and ``pid`` to the
    caller's fields. Logged at WARNING so it shows up in a search for
    warnings; operators act rarely, so it doesn't crowd out real ones.
    """
    import os
    import socket

    try:
        os_user = os.environ.get("USER") or os.environ.get("USERNAME") or "?"
    except Exception:
        os_user = "?"
    try:
        host = socket.gethostname()
    except Exception:
        host = "?"

    payload: dict[str, Any] = {
        "event": "operator_action",
        "action": action,
        "os_user": os_user,
        "host": host,
        "pid": os.getpid(),
    }
    for k, v in fields.items():
        if v is None:
            continue
        payload[k] = v
    try:
        _audit.warning(json.dumps(payload, default=str))
    except Exception:
        _audit.warning("audit-emit-failed event=operator_action action=%s", action)
