"""Equalify Iris as a :class:`~connector.conversion.base.ConversionService`.

What Iris's answers mean to the connector is decided here: its status
strings, how its health answer identifies it, how its token counts become a
cost, which errors on closing a session matter, and how to wait for its PDF
tagger. The HTTP calls are :class:`~connector.conversion.iris.client.IrisClient`'s.

One submitted part is one Iris session, and its reference is the session id.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from ...config import settings
from ..base import (
    Capabilities,
    ConversionStatus,
    PartStatus,
    ServiceHealth,
    Submission,
    TaggedPdf,
    TaggedPdfUnavailable,
)
from .client import (
    STATUS_CLOSED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_READY,
    STATUS_RUNNING,
    IrisApiError,
    IrisClient,
    IrisTaggedPdf,
    uses_public_iris,
)

logger = logging.getLogger(__name__)

# What GET /v1/health calls itself.
_SERVICE_ID = "equalify-iris"

_STATUSES = {
    STATUS_QUEUED: ConversionStatus.QUEUED,
    STATUS_RUNNING: ConversionStatus.RUNNING,
    STATUS_READY: ConversionStatus.READY,
    # Closed: a person accepted the output, which can still be read.
    STATUS_CLOSED: ConversionStatus.READY,
    STATUS_FAILED: ConversionStatus.FAILED,
}

# How often to ask again when Iris answers "busy" (it tags two PDFs at a
# time) or asks us to slow down, and the longest single wait.
_BUSY_ATTEMPTS = 4
_BUSY_WAIT_CAP_SECONDS = 15.0

_TOKEN_FIELDS = ("input", "output", "cache_read", "cache_write")


class IrisService:
    """One Iris deployment: the current campus's, unless given a client."""

    display_name = "Iris"
    credentials_hint = "IRIS_API_TOKEN must equal Iris's server.api_token."

    def __init__(self, client: IrisClient | None = None) -> None:
        self._client = client or IrisClient()
        self.base_url = self._client.base_url

    @property
    def is_public(self) -> bool:
        return uses_public_iris(self.base_url)

    # ---- the deployment ---------------------------------------------------

    async def health(self) -> ServiceHealth:
        """Iris has no "up but not ready": when it answers, it is ready."""
        try:
            body: Any = await self._client.health()
        except IrisApiError as exc:
            return ServiceHealth(reachable=False, ready=False, recognized=False, reasons=[str(exc)])
        except ValueError:
            return ServiceHealth(
                reachable=True, ready=False, recognized=False,
                reasons=["/v1/health did not answer with JSON"],
            )
        if not isinstance(body, dict):
            body = {}
        version = body.get("version")
        return ServiceHealth(
            reachable=True, ready=True, recognized=body.get("service") == _SERVICE_ID,
            version=str(version) if version is not None else None,
        )

    async def allows_anonymous(self) -> bool:
        return await self._client.is_open()

    async def check_credentials(self) -> None:
        await self._client.me()

    async def capabilities(self, *, use_cache: bool = True) -> Capabilities:
        limits = await self._client.limits(use_cache=use_cache)
        return Capabilities(max_pages=limits.max_pages, tagged_pdf=limits.tagged_pdf)

    # ---- converting -------------------------------------------------------

    async def submit(self, filename: str, pdf_bytes: bytes) -> Submission:
        created = await self._client.create_session(filename, pdf_bytes)
        return Submission(
            ref=str(created["session_id"]),
            raw_status=str(created.get("status") or STATUS_QUEUED),
        )

    async def statuses(self, refs: list[str]) -> list[PartStatus]:
        """One call per session. A session Iris deleted or expired
        (``expired_at`` on its status, or 404/410) is lost."""
        return [await self._status(ref) for ref in refs]

    async def _status(self, ref: str) -> PartStatus:
        try:
            session = await self._client.get_session(ref)
        except IrisApiError as exc:
            if not exc.is_lost:
                raise
            return PartStatus(ConversionStatus.UNKNOWN, lost=True)
        if session.get("expired_at"):
            return PartStatus(ConversionStatus.UNKNOWN, lost=True)
        raw = str(session.get("status") or "")
        return PartStatus(
            self.normalize_status(raw), raw,
            error=str(session.get("error") or "") or None,
            phase=str(session.get("phase") or "") or None,
        )

    def normalize_status(self, raw_status: str | None) -> ConversionStatus:
        return _STATUSES.get(raw_status or "", ConversionStatus.UNKNOWN)

    async def fetch_html(self, ref: str) -> str:
        return await self._client.get_output(ref)

    async def usage(self, refs: list[str]) -> dict[str, Any] | None:
        """Iris's token counts summed over the sessions, priced with the
        ``IRIS_PRICE_*`` settings when they are set."""
        totals: dict[str, Any] = {k: 0 for k in _TOKEN_FIELDS}
        totals["model_calls"] = 0
        models: set[str] = set()
        got_any = False
        for ref in refs:
            try:
                diag = await self._client.get_diagnostics(ref)
            except IrisApiError as exc:
                logger.info("Iris diagnostics unavailable for %s: %s", ref, exc)
                continue
            got_any = True
            tokens = diag.get("tokens") or {}
            for k in _TOKEN_FIELDS:
                totals[k] += int(tokens.get(k) or 0)
            totals["model_calls"] += int((diag.get("model_calls") or {}).get("count") or 0)
            for agent in (diag.get("by_agent") or {}).values():
                models.update(str(m) for m in (agent.get("models") or []))
        if not got_any:
            return None
        totals["models"] = sorted(models)
        totals["sessions"] = len(refs)
        cost = _cost_cents(totals)
        if cost is not None:
            totals["cost_cents"] = cost
        return totals

    async def accept(self, ref: str) -> bool:
        try:
            await self._client.close_session(ref)
        except IrisApiError as exc:
            # 409: already closed or re-running; 404/410: gone. Nothing to do.
            if exc.status_code in (404, 409, 410):
                return False
            raise
        return True

    async def tagged_pdf(self, ref: str) -> TaggedPdf:
        tagged = await self._tag(ref)
        return TaggedPdf(tagged.pdf, tagged.warning_codes)

    async def _tag(self, ref: str) -> IrisTaggedPdf:
        for attempt in range(1, _BUSY_ATTEMPTS + 1):
            try:
                return await self._client.tagged_pdf(ref)
            except IrisApiError as exc:
                if exc.status_code in (429, 503) and attempt < _BUSY_ATTEMPTS:
                    await asyncio.sleep(min(exc.retry_after or 5.0, _BUSY_WAIT_CAP_SECONDS))
                    continue
                raise TaggedPdfUnavailable(_why_untagged(exc, ref)) from exc
        raise TaggedPdfUnavailable(f"Iris stayed busy tagging session {ref}")


def _why_untagged(exc: IrisApiError, session_id: str) -> str:
    code = exc.code or ""
    if code == "tagged_pdf_unavailable":
        return "this Iris does not make tagged PDFs"
    if code in ("session_not_found", "session_expired") or exc.status_code == 410:
        return f"Iris no longer has session {session_id}"
    if code == "no_source_pdf":
        return f"session {session_id} was not made from one PDF"
    if code == "invalid_state":
        return f"session {session_id} has not finished"
    if exc.status_code == 504 or code == "timeout":
        return f"Iris timed out tagging session {session_id}"
    if exc.status_code in (400, 422):
        return f"Iris's tagger refused session {session_id} ({code or exc.status_code})"
    return str(exc)


def _cost_cents(totals: dict[str, Any]) -> int | None:
    prices = {
        "input": float(settings.iris_price_input_per_mtok_usd or 0),
        "output": float(settings.iris_price_output_per_mtok_usd or 0),
        "cache_read": float(settings.iris_price_cache_read_per_mtok_usd or 0),
        "cache_write": float(settings.iris_price_cache_write_per_mtok_usd or 0),
    }
    if not any(prices.values()):
        return None
    usd = sum(int(totals.get(k) or 0) / 1_000_000 * price for k, price in prices.items())
    return int(round(usd * 100))
