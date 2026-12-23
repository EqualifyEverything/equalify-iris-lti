"""The FastAPI app and its two background workers.

Routes: ``/health``, the LTI 1.3 endpoints (``/lti/*``, with
``/lti/register`` for campuses joining) and the Canvas routers
(``/canvas/admin``, ``/canvas/consent``, ``/canvas/oauth``,
``/canvas/panorama``, ``/canvas/review``).

Every request starts with no campus (``CampusMiddleware``) and picks its
campus from its session, its launch or its Origin (``connector.campus``).

Workers, started with the app when ``LTI_ENABLED`` is true, each going over
every active campus in turn:

* ``canvas_watcher`` finds new PDFs in Canvas courses and sends them to
  Equalify Iris.
* ``bridge_worker`` polls Iris and turns finished conversions into draft
  Canvas pages.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from connector.api import campuses, canvas_admin, canvas_consent, canvas_oauth, canvas_panorama, canvas_review
from connector.campus import scope as campus_scope
from connector.campus.store import list_campuses
from connector.config import settings
from connector.dependencies import _get_redis_pool
from connector.logging_setup import configure_logging
from connector.lti import registration
from connector.lti import router as lti_router
from connector.origins import is_trusted_origin, trusted_origins
from connector.workers.bridge_worker import start_bridge
from connector.workers.canvas_watcher import start_canvas_watcher

logger = logging.getLogger("connector")

_PANORAMA_JS_PATH = Path(__file__).resolve().parent / "web" / "canvas_review" / "panorama.js"


def _secret(value: object) -> str:
    getter = getattr(value, "get_secret_value", None)
    return (getter() if getter else str(value or "")).strip()


def _check_secrets() -> None:
    """Refuse to start in production without the two keys the connector signs
    and encrypts with, and say so loudly when Iris gets no token.

    A development setup (``ENVIRONMENT=dev``) starts anyway, with a warning.
    """
    missing = [
        name
        for name, value in (
            ("TOKEN_ENCRYPTION_KEY", settings.token_encryption_key),
            ("CSRF_SECRET_KEY", settings.csrf_secret_key),
        )
        if not _secret(value)
    ]
    if missing:
        message = (
            f"{' and '.join(missing)} not set. Generate them with "
            "`python -m connector.tools.generate_keys` and add them to .env."
        )
        if str(settings.environment).lower() != "dev":
            raise RuntimeError(message)
        logger.warning("%s Starting anyway because ENVIRONMENT=dev.", message)

    # Iris has no user accounts: an Iris that answers without a token lets
    # anyone who reaches it read every document the connector sent it.
    from connector.config import PUBLIC_IRIS_URL
    from connector.conversion.iris.client import uses_public_iris

    if uses_public_iris():
        logger.info(
            "Converting with the public Iris at %s, the default. It is open: anyone "
            "who can reach it can read what it converted, so keep the privacy check "
            "on. For an Iris of your own, set IRIS_API_BASE_URL and IRIS_API_TOKEN.",
            PUBLIC_IRIS_URL,
        )
    elif not _secret(settings.iris_api_token):
        logger.critical(
            "IRIS_API_TOKEN is not set, so Iris is called without a token. Set "
            "server.api_token in Iris and the same value here."
        )
    if not trusted_origins():
        logger.critical(
            "No trusted origins: set CANVAS_API_URL (or CANVAS_ALLOWED_ORIGINS) "
            "and LTI_PUBLIC_URL. Until then every state-changing request is refused."
        )


async def _audit_conversion_service() -> None:
    """One look at Iris at startup: reachable, and taking our token.

    Only logged: Iris may start after the connector, and the bridge retries
    on its own. An Iris of your own that anyone can read without a token, or
    one that refuses the token, is logged as critical.
    """
    from connector.conversion import ConversionError, get_conversion_service

    service = get_conversion_service()
    name = service.display_name
    health = await service.health()
    if not health.reachable:
        logger.warning(
            "%s not reachable at %s (%s). Conversions wait until it is.",
            name, service.base_url, "; ".join(health.reasons),
        )
        return
    if not health.ready:
        logger.warning(
            "%s at %s is not ready (%s). Conversions wait until it is.",
            name, service.base_url, "; ".join(health.reasons),
        )
    try:
        open_deployment = await service.allows_anonymous()
    except ConversionError as exc:
        logger.warning("%s gate probe failed: %s", name, exc)
        open_deployment = False
    if open_deployment and not service.is_public:
        logger.critical(
            "%s at %s answers without a token. Anyone who can reach it can "
            "list and read every converted course document. Set a token there "
            "and here (%s), and keep it off the public internet.",
            name, service.base_url, service.credentials_hint.rstrip("."),
        )
    else:
        try:
            await service.check_credentials()
        except ConversionError as exc:
            if exc.is_auth_failure:
                logger.critical(
                    "%s rejects our token (%s). Every upload will fail until this is fixed: %s",
                    name, exc.status_code, service.credentials_hint,
                )
            else:
                logger.warning("%s credential check failed: %s", name, exc)
    pages: int | str | None = None
    tagged = False
    try:
        capabilities = await service.capabilities()
        pages = capabilities.max_pages or "no limit"
        tagged = capabilities.tagged_pdf
    except ConversionError:
        pass
    logger.info(
        "%s %s at %s (pages per session: %s, tagged PDF: %s)",
        name, health.version or "?", service.base_url, pages, "yes" if tagged else "no",
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # JSON logs in production, text in dev (LOG_FORMAT overrides), with the
    # request, user and course on each line.
    configure_logging(settings.log_level)
    logger.info(
        "connector starting up: environment=%s iris_api_base_url=%s lti_enabled=%s",
        settings.environment,
        settings.iris_api_base_url,
        settings.lti_enabled,
    )

    _check_secrets()
    if settings.lti_enabled:
        try:
            await asyncio.wait_for(_audit_conversion_service(), timeout=15)
        except Exception:  # an audit must never block boot
            logger.warning("Conversion service startup check did not complete", exc_info=True)

    # The workers share the request handlers' Redis connection pool.
    import redis.asyncio as redis_module

    redis_client = redis_module.Redis(connection_pool=_get_redis_pool())
    shutdown_event = asyncio.Event()

    # The campuses, read once so the CORS check knows their origins.
    try:
        campuses = await list_campuses(redis_client, fresh=True)
        logger.info("serving %d campus(es): %s", len(campuses), ", ".join(c.slug for c in campuses))
    except Exception:  # the home campus still comes from the environment
        logger.warning("Could not read the campuses from Redis", exc_info=True)

    watcher_task: asyncio.Task[None] | None = None
    bridge_task: asyncio.Task[None] | None = None
    if settings.lti_enabled:
        watcher_task = asyncio.create_task(
            start_canvas_watcher(redis_client, shutdown_event=shutdown_event),
            name="canvas_watcher",
        )
        bridge_task = asyncio.create_task(
            start_bridge(redis_client, shutdown_event=shutdown_event),
            name="conversion_bridge",
        )
        logger.info("started background workers (watcher + bridge)")
    else:
        logger.info("LTI disabled; workers not started")

    try:
        yield
    finally:
        logger.info("connector shutting down")
        shutdown_event.set()
        pending = [t for t in (watcher_task, bridge_task) if t is not None]
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=10.0)
            except TimeoutError:
                logger.warning("workers did not exit within 10s; cancelling them")
                for t in pending:
                    t.cancel()


app = FastAPI(
    title="Equalify Iris for Canvas",
    description=(
        "Canvas LTI 1.3 connector bridging Canvas LMS to the Equalify Iris "
        "accessible-HTML service. See docs/ARCHITECTURE.md for the architecture."
    ),
    version="0.1.0",
    lifespan=lifespan,
)


class _TrustedOriginCORS(CORSMiddleware):
    """CORS for the script that runs in Canvas Files: any campus's Canvas
    (``connector.origins.is_trusted_origin``), read on each request."""

    def is_allowed_origin(self, origin: str) -> bool:
        return is_trusted_origin(origin)


class CampusMiddleware:
    """Start every request with no campus, and note its Origin header for
    ``lti.session.open_session``."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        origin = ""
        for name, value in scope.get("headers") or []:
            if name == b"origin":
                origin = value.decode("latin-1").strip().rstrip("/")
                break
        tokens = campus_scope.start_request("" if origin == "null" else origin)
        try:
            await self.app(scope, receive, send)
        finally:
            campus_scope.end_request(tokens)


app.add_middleware(
    _TrustedOriginCORS,
    allow_origins=[],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    # A browser reads "*" literally on a request made with credentials, so
    # the overlay's downloads (which send the LTI cookie, for instructor
    # previews) need the download's file name listed by name.
    expose_headers=["*", "Content-Disposition", "X-Accessible-Pdf"],
)
app.add_middleware(CampusMiddleware)

app.include_router(lti_router)
app.include_router(registration.router)
app.include_router(canvas_consent.router)
app.include_router(canvas_oauth.router)
app.include_router(canvas_panorama.router)
app.include_router(canvas_review.router)
app.include_router(canvas_admin.router)
app.include_router(campuses.router)


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe used by Docker and orchestrators."""
    return {"status": "ok"}


@app.get("/panorama.js", include_in_schema=False)
@app.get("/lti/panorama.js", include_in_schema=False)
async def panorama_js() -> Response:
    """The overlay script the Canvas theme loads. ``/lti/panorama.js`` is
    where the upstream connector's theme script asks for it."""
    if not _PANORAMA_JS_PATH.exists():
        return Response(status_code=404, content="// panorama.js bundle not found")
    return Response(
        content=_PANORAMA_JS_PATH.read_bytes(),
        media_type="application/javascript",
        headers={
            # Never cached, by browsers or by a CDN in front of the connector,
            # so a new version reaches Canvas on the next page load.
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "CDN-Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )
