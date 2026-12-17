"""Logging: JSON lines in production, plain text in development.

``LOG_FORMAT=text|json`` overrides the default. Context variables carry the
request id, the LTI user and the course through async code, and with the
campus being worked for (``connector.campus.scope``) every log line includes
the ones that are set, so code only has to call ``logger.info(...)``.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
import time
from typing import Any

# None outside a request (workers, startup), so those lines omit the field.
request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)
user_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "user_id", default=None
)
course_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "course_id", default=None
)


class _Campus:
    """The campus being worked for, read like the context variables."""

    def get(self) -> str | None:
        from .campus.scope import current_or_none

        campus = current_or_none()
        return campus.slug if campus is not None else None


campus_var = _Campus()


# Standard ``logging.LogRecord`` attribute names. Anything else in
# ``record.__dict__`` is a caller's ``extra`` and becomes a top-level field.
_RESERVED_ATTRS = frozenset(
    {
        "args", "asctime", "created", "exc_info", "exc_text", "filename",
        "funcName", "levelname", "levelno", "lineno", "module", "msecs",
        "message", "msg", "name", "pathname", "process", "processName",
        "relativeCreated", "stack_info", "thread", "threadName",
        "taskName",
    }
)


class JsonFormatter(logging.Formatter):
    """Format a ``LogRecord`` as a single-line JSON document.

    Fields:
      * ``ts``        - ISO-8601 UTC timestamp with millisecond precision
      * ``level``     - "INFO", "WARNING", ...
      * ``logger``    - dotted logger name, such as "connector.workers.canvas_watcher"
      * ``msg``       - the formatted log message
      * ``request_id``, ``user_id``, ``course_id``, ``tenant`` when set
      * exception info inline (``exc_type``, ``exc_msg``, ``exc_trace``)
      * any ``extra={...}`` keys the caller passed in
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": _isoformat_utc(record.created),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }

        # Pull context vars at format time so each line reflects the current
        # async task's identity, not the task that submitted the log.
        for key, var in (
            ("request_id", request_id_var),
            ("user_id", user_id_var),
            ("course_id", course_id_var),
            ("campus", campus_var),
        ):
            value = var.get()
            if value is not None:
                payload[key] = value

        # Any caller-supplied ``extra={...}`` keys ride along at top level.
        for attr, value in record.__dict__.items():
            if attr in _RESERVED_ATTRS or attr.startswith("_"):
                continue
            try:
                json.dumps(value)  # cheap is-serializable probe
                payload[attr] = value
            except (TypeError, ValueError):
                payload[attr] = repr(value)

        if record.exc_info:
            exc_type, exc_value, _tb = record.exc_info
            payload["exc_type"] = exc_type.__name__ if exc_type else None
            payload["exc_msg"] = str(exc_value) if exc_value else None
            payload["exc_trace"] = self.formatException(record.exc_info)

        return json.dumps(payload, separators=(",", ":"), default=str)


def _isoformat_utc(epoch_seconds: float) -> str:
    """An epoch float as ISO-8601 in UTC, to the millisecond."""
    msec = int((epoch_seconds - int(epoch_seconds)) * 1000)
    return f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(epoch_seconds))}.{msec:03d}Z"


class TextFormatter(logging.Formatter):
    """One plain-text line per record, with the same context fields, for
    development."""

    def format(self, record: logging.LogRecord) -> str:
        ctx_parts = []
        for key, var in (
            ("rid", request_id_var),
            ("uid", user_id_var),
            ("cid", course_id_var),
            ("campus", campus_var),
        ):
            value = var.get()
            if value is not None:
                ctx_parts.append(f"{key}={value}")
        ctx = " ".join(ctx_parts)
        ctx_str = f" [{ctx}]" if ctx else ""

        base = (
            f"{_isoformat_utc(record.created)} {record.levelname:7s} "
            f"{record.name}{ctx_str} - {record.getMessage()}"
        )
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
        return base


def configure_logging(level: str = "INFO", fmt: str | None = None) -> None:
    """Initialize the root logger with the chosen formatter.

    ``fmt`` defaults to the ``LOG_FORMAT`` environment variable, then to
    "text" in development (``ENVIRONMENT=dev``) and "json" otherwise. Calling
    it again replaces the handlers.
    """
    if fmt is None:
        from .config import settings

        fmt = os.environ.get("LOG_FORMAT") or (
            "text" if str(settings.environment).lower() == "dev" else "json"
        )

    root = logging.getLogger()
    # Drop existing handlers so no line is written twice.
    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())
    root.addHandler(handler)
    root.setLevel(level.upper())

    # These log every request at INFO; WARNING is enough.
    for noisy in ("urllib3", "httpcore", "httpx", "python_multipart"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
