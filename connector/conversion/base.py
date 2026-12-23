"""What the connector needs from a conversion service, in its own terms.

A conversion service turns a PDF into accessible HTML. Equalify Iris is the
only one so far (:mod:`connector.conversion.iris`); another is added as an
adapter that implements :class:`ConversionService`. The pipeline
(``connector.canvas.iris_jobs``), the workers, the startup check and
preflight use this interface, never a service's HTTP API.

The interface has only what the connector uses. Its names describe the
connector's needs, not any one service's endpoints, and it returns only the
types below, so nothing outside an adapter knows a service's status strings,
error codes or reply shapes.

A submitted part is known by a *reference*: a string the adapter returns from
:meth:`ConversionService.submit` and is given back on every later call. The
connector stores it (as a job part's ``session_id``, the name the stored
records already use) and never looks inside it.

See docs/CONVERSION_SERVICES.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol


class ConversionStatus(StrEnum):
    """Where one submitted part is.

    ``UNKNOWN`` is a status the adapter does not recognize. The connector
    keeps waiting on it, as on any unexpected answer.
    """

    QUEUED = "queued"
    RUNNING = "running"
    READY = "ready"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


IN_FLIGHT = frozenset({ConversionStatus.QUEUED, ConversionStatus.RUNNING})


class ConversionError(Exception):
    """A call to a conversion service that did not succeed.

    ``status_code`` is the HTTP status (``None`` for a transport failure),
    ``code`` the service's machine-readable error code when it sent one, and
    ``retry_after`` the seconds the service asked us to wait.
    ``may_have_reached`` is set on a failed submission whose request may have
    arrived in full anyway (the answer timed out or was cut off, or a gateway
    gave up waiting): the service may have started converting regardless.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        retry_after: float | None = None,
        details: dict[str, Any] | None = None,
        may_have_reached: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.retry_after = retry_after
        self.details = details or {}
        self.may_have_reached = may_have_reached

    @property
    def is_transient(self) -> bool:
        """Worth trying again later: unreachable, busy, or throttling us."""
        return self.status_code is None or self.status_code in (429, 502, 503, 504)

    @property
    def is_auth_failure(self) -> bool:
        """The service refused our credentials."""
        return self.status_code in (401, 403)

    @property
    def is_lost(self) -> bool:
        """The service itself says the part is gone (deleted or expired).

        Which codes say so is the service's own business, so an adapter's
        error class overrides this. A plain 404 is not enough: it can come
        from a wrong base URL or a proxy, and forgetting a part that may
        still be converting would convert, and pay for, it twice.
        """
        return False

    def __str__(self) -> str:
        bits = [self.message]
        if self.status_code is not None:
            bits.append(f"(HTTP {self.status_code}{', ' + self.code if self.code else ''})")
        return " ".join(bits)


class TaggedPdfUnavailable(Exception):  # noqa: N818 - a reason, not a failure
    """A document cannot have a tagged PDF; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ServiceHealth:
    """One look at a conversion service (:meth:`ConversionService.health`).

    ``reachable``: something answered at the base URL.
    ``ready``: it says it can convert now.
    ``recognized``: the answer looks like the service we expect.
    ``reasons``: why it is unreachable or not ready.
    """

    reachable: bool
    ready: bool
    recognized: bool
    version: str | None = None
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Capabilities:
    """What this deployment takes and makes.

    ``max_pages`` is the most pages one submission may have, ``None`` for no
    limit. ``tagged_pdf`` says whether :meth:`ConversionService.tagged_pdf`
    can work here.
    """

    max_pages: int | None
    tagged_pdf: bool = False


@dataclass(frozen=True)
class Submission:
    """A part the service accepted. ``raw_status`` is the service's own word
    for where it is, stored on the job part."""

    ref: str
    raw_status: str


@dataclass(frozen=True)
class PartStatus:
    """Where one submitted part is.

    ``raw_status`` is the service's own word, stored on the job part;
    ``status`` is what the connector acts on. ``lost`` means the service no
    longer has the part, and the other fields then say nothing.
    """

    status: ConversionStatus
    raw_status: str = ""
    lost: bool = False
    error: str | None = None
    phase: str | None = None


@dataclass(frozen=True)
class TaggedPdf:
    """A tagged copy of a part's original PDF, with the tagger's warnings."""

    pdf: bytes
    warnings: list[str] = field(default_factory=list)


class ConversionService(Protocol):
    """A service that converts PDFs to accessible HTML."""

    #: The service's name in logs and messages.
    display_name: str
    #: How an operator fixes credentials the service refuses, as a sentence.
    credentials_hint: str
    base_url: str

    @property
    def is_public(self) -> bool:
        """A service known to be open to anyone, where that is a disclosed
        choice rather than a misconfiguration."""
        ...

    # ---- the deployment ---------------------------------------------------

    async def health(self) -> ServiceHealth:
        """Is it up, ready, and the service we expect? Never raises
        :class:`ConversionError`."""
        ...

    async def allows_anonymous(self) -> bool:
        """True when it answers a caller with no credentials, who could then
        read every document the connector converted."""
        ...

    async def check_credentials(self) -> None:
        """Raise :class:`ConversionError` (``is_auth_failure``) when the
        service refuses our credentials."""
        ...

    async def capabilities(self, *, use_cache: bool = True) -> Capabilities:
        """What this deployment takes and makes. May be cached briefly."""
        ...

    # ---- converting -------------------------------------------------------

    async def submit(self, filename: str, pdf_bytes: bytes) -> Submission:
        """Send one part to be converted.

        Adapters never retry this: a submission that arrived may already be
        paid for. The caller decides, using ``may_have_reached``.
        """
        ...

    async def statuses(self, refs: list[str]) -> list[PartStatus]:
        """Where each of ``refs`` is, in the same order. A part the service
        lost comes back with ``lost=True``; any other failure raises."""
        ...

    def normalize_status(self, raw_status: str | None) -> ConversionStatus:
        """What a stored ``raw_status`` of this service means."""
        ...

    async def fetch_html(self, ref: str) -> str:
        """A finished part's HTML. Raises :class:`ConversionError` with
        ``is_lost`` when the service no longer has it."""
        ...

    async def usage(self, refs: list[str]) -> dict[str, Any] | None:
        """What converting ``refs`` used, with ``cost_cents`` when the cost is
        known; ``None`` when the service can't say. Never raises
        :class:`ConversionError`."""
        ...

    async def accept(self, ref: str) -> bool:
        """Tell the service a person accepted this part's output. False when
        there was nothing to do, which includes a service with no such
        notion."""
        ...

    async def tagged_pdf(self, ref: str) -> TaggedPdf:
        """The part's original PDF, tagged. Raises
        :class:`TaggedPdfUnavailable` when the service can't give one."""
        ...
