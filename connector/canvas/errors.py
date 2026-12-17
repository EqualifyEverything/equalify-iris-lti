"""Exception types for the Canvas API client."""

from __future__ import annotations


class CanvasApiError(Exception):
    """A non-success answer from Canvas: the HTTP status, a short message,
    and Canvas's own explanation (``body``, cut to 300 characters).

    Canvas answers 403 for "you may not create pages", "this page is
    locked" and "your token lacks this scope" alike; the body says which.
    """

    _BODY_LIMIT = 300

    def __init__(self, status_code: int, message: str, body: str = "") -> None:
        self.body = (body or "").strip()[: self._BODY_LIMIT]
        detail = f"Canvas API {status_code}: {message}"
        if self.body:
            detail = f"{detail}: {self.body}"
        super().__init__(detail)
        self.status_code = status_code
        self.message = message
