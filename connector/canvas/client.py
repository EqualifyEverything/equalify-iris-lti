"""Async client for the Canvas REST API.

Two ways to authenticate, chosen by how the client is built:

* ``CanvasClient.from_user_token(redis, platform, user_id)``: an instructor's
  own OAuth token, refreshed when it expires. Canvas Cloud's REST API takes
  only user tokens, so this is the one that does the work.
* ``CanvasClient(base_url=..., api_token=...)``: a fixed token
  (``CANVAS_API_TOKEN``), for courses listed in ``CANVAS_WATCHED_COURSES``
  and for local development.

Every call gets its headers from ``_headers()``. A 401 on a user token
refreshes it and the call is tried once more; a second 401 goes to the
caller as a permission problem.
"""

from __future__ import annotations

import asyncio
import email.utils
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from ..config import settings
from .errors import CanvasApiError

logger = logging.getLogger(__name__)

# Canvas answers 429 or a 5xx now and then under load, and a connection can
# drop in the middle of a large download. Reads are tried three times, one
# and then two seconds apart; any other error goes straight to the caller.
_READ_ATTEMPTS = 3
_READ_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

DEFAULT_TIMEOUT = 30.0

# Canvas's file storage can answer "slow down" (429, or 503) to the upload
# itself. Each try starts the upload over, because a refused upload URL is
# not guaranteed to work a second time. Retry-After is honored up to a cap so
# one figure cannot hold the bridge for long; the bridge retries the figure
# again later if these tries run out.
_STORE_ATTEMPTS = 3
_STORE_THROTTLED = frozenset({429, 503})
_STORE_WAIT_CAP_SECONDS = 30.0


async def _read_with_retries(call: Callable[[], Awaitable[Any]], op: str) -> Any:
    """``await call()``, tried again after a passing Canvas or network error."""
    for attempt in range(1, _READ_ATTEMPTS + 1):
        try:
            return await call()
        except CanvasApiError as exc:
            if exc.status_code not in _READ_RETRY_STATUSES or attempt == _READ_ATTEMPTS:
                raise
            reason = str(exc.status_code)
        except httpx.TransportError as exc:
            if attempt == _READ_ATTEMPTS:
                raise
            reason = type(exc).__name__
        wait = float(2 ** (attempt - 1))
        logger.info("Canvas %s failed (%s); trying again in %.0fs", op, reason, wait)
        await asyncio.sleep(wait)
    raise AssertionError("unreachable")


def _retry_after_seconds(resp: httpx.Response, default: float) -> float:
    """How long to wait before trying again: Retry-After if usable, else ``default``."""
    raw = (resp.headers.get("Retry-After") or "").strip()
    wait = default
    if raw:
        try:
            wait = float(raw)
        except ValueError:
            try:
                when = email.utils.parsedate_to_datetime(raw)
                wait = (when - datetime.now(when.tzinfo or UTC)).total_seconds()
            except (TypeError, ValueError):
                wait = default
    return max(1.0, min(wait, _STORE_WAIT_CAP_SECONDS))


class CanvasClient:

    def __init__(
        self,
        base_url: str | None = None,
        api_token: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.base_url = (base_url or settings.canvas_api_url or "").rstrip("/")
        if not self.base_url:
            raise ValueError("CanvasClient: base_url is required")
        token = api_token or _resolve_default_token()
        self._static_headers: dict[str, str] | None = {"Authorization": f"Bearer {token}"}
        self._timeout = timeout
        # Set only by from_user_token.
        self._redis: Any | None = None
        self._platform: Any | None = None
        self._user_id: str | None = None

    @classmethod
    def from_user_token(
        cls,
        redis: Any,
        platform: Any,
        user_id: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> CanvasClient:
        """A client that acts with an instructor's OAuth token. ``user_id`` is
        the session's (the LTI ``sub``); the instructor must already have
        authorized Canvas."""
        inst = cls.__new__(cls)
        api_base = (platform.canvas_api_base or "").rstrip("/")
        if api_base.endswith("/api/v1"):
            inst.base_url = api_base[: -len("/api/v1")]
        else:
            inst.base_url = api_base
        if not inst.base_url:
            raise ValueError(
                "CanvasClient.from_user_token: platform.canvas_api_base empty"
            )
        inst._timeout = timeout
        inst._static_headers = None
        inst._redis = redis
        inst._platform = platform
        inst._user_id = user_id
        return inst

    async def _headers(self, *, force_refresh: bool = False) -> dict[str, str]:
        """The Authorization header for one API call: the fixed token, or the
        user's stored access token, refreshed through the stored refresh
        token when it has expired or ``force_refresh`` is set."""
        if self._static_headers is not None:
            return dict(self._static_headers)
        return await self._user_token_headers(force_refresh=force_refresh)

    async def _user_token_headers(self, *, force_refresh: bool) -> dict[str, str]:
        from .user_oauth import (
            UserOAuthError,
            drop_user_token,
            get_user_token,
            put_user_token,
            refresh_user_token,
        )

        token = await get_user_token(
            self._redis, self._platform.platform_id, self._user_id
        )
        if token is None:
            raise CanvasApiError(
                401,
                f"No user OAuth token stored for user_id={self._user_id} "
                f"on platform={self._platform.platform_id}. The user has "
                "not yet completed the Canvas authorize flow.",
            )

        if force_refresh or token.is_expired():
            if not token.refresh_token:
                # No refresh token -> can't silently renew. Bubble up as
                # 401 so the surrounding LTI flow can re-prompt consent.
                await drop_user_token(
                    self._redis, self._platform.platform_id, self._user_id
                )
                raise CanvasApiError(
                    401,
                    "Stored user token expired and has no refresh_token; "
                    "user must re-authorize via /canvas/oauth/authorize.",
                )
            try:
                token = await refresh_user_token(
                    self._platform,
                    refresh_token=token.refresh_token,
                    canvas_user_id=token.canvas_user_id,
                )
            except UserOAuthError as exc:
                logger.warning(
                    "User token refresh failed for user=%s platform=%s: %s",
                    self._user_id, self._platform.platform_id, exc,
                )
                await drop_user_token(
                    self._redis, self._platform.platform_id, self._user_id
                )
                raise CanvasApiError(
                    401,
                    f"User token refresh failed: {exc}; re-authorize needed.",
                ) from exc
            await put_user_token(
                self._redis, self._platform.platform_id, self._user_id, token,
            )
        return {"Authorization": f"Bearer {token.access_token}"}

    async def _request_with_401_retry(
        self,
        do_request: Callable[[dict[str, str]], Awaitable[httpx.Response]],
        op: str,
    ) -> httpx.Response:
        """Run ``do_request`` once, refresh on 401, run again at most once."""
        headers = await self._headers()
        resp = await do_request(headers)
        if resp.status_code != 401 or self._static_headers is not None:
            return resp
        logger.info("Canvas %s -> 401; refreshing the user token and trying once more", op)
        headers = await self._headers(force_refresh=True)
        return await do_request(headers)

    async def list_course_tabs(self, course_id: str) -> list[dict[str, Any]]:
        """The course's navigation tabs as this user sees them. Canvas lists an
        app's tab (``context_external_tool_<id>``) only where the app is
        available; for teachers it includes hidden tabs, marked hidden."""

        url = f"{self.base_url}/api/v1/courses/{course_id}/tabs"
        return await self._get_paged(url, {"per_page": "100"})

    async def list_course_pdfs(self, course_id: str) -> list[dict[str, Any]]:

        url = f"{self.base_url}/api/v1/courses/{course_id}/files"
        params = {"content_types[]": "application/pdf", "per_page": "100"}
        return await self._get_paged(url, params)

    async def list_course_pdfs_since(self, course_id: str, since: float) -> list[dict[str, Any]]:
        """PDFs added to the course's files at or after ``since`` (epoch
        seconds). Canvas sorts them newest first and paging stops at the first
        older one, so a large course costs one request a pass."""

        url = f"{self.base_url}/api/v1/courses/{course_id}/files"
        params = {
            "content_types[]": "application/pdf",
            "sort": "created_at",
            "order": "desc",
            "per_page": "50",
        }
        rows = await self._get_paged(
            url, params, until=lambda page: any(_created_at(f) < since for f in page),
        )
        return [f for f in rows if _created_at(f) >= since]

    async def set_file_locked(self, file_id: str, locked: bool) -> dict[str, Any]:
        """Unpublish (``locked``) or publish a file. Students do not see an
        unpublished file in Files."""
        url = f"{self.base_url}/api/v1/files/{file_id}"

        async def _do(headers: dict[str, str]) -> httpx.Response:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.put(url, headers=headers, json={"locked": locked})

        resp = await self._request_with_401_retry(_do, "update file")
        self._raise_for_status(resp, "update file")
        return resp.json()

    async def set_file_availability(self, file_id: str, availability: dict[str, Any]) -> dict[str, Any]:
        """Set when and to whom a file is available: ``locked`` (unpublished),
        ``hidden`` (only with a link), ``unlock_at``, ``lock_at`` and
        ``visibility_level``, as Canvas's "Update file" API takes them."""
        url = f"{self.base_url}/api/v1/files/{file_id}"

        async def _do(headers: dict[str, str]) -> httpx.Response:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.put(url, headers=headers, json=availability)

        resp = await self._request_with_401_retry(_do, "update file")
        self._raise_for_status(resp, "update file")
        return resp.json()

    async def get_file_metadata(self, file_id: str) -> dict[str, Any]:

        url = f"{self.base_url}/api/v1/files/{file_id}"

        async def _do(headers: dict[str, str]) -> httpx.Response:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.get(url, headers=headers)

        resp = await self._request_with_401_retry(_do, "GET file metadata")
        self._raise_for_status(resp, "GET file metadata")
        return resp.json()

    async def list_modules(self, course_id: str) -> list[dict[str, Any]]:
        url = f"{self.base_url}/api/v1/courses/{course_id}/modules"
        return await self._get_paged(url, {"per_page": "100"})

    async def list_module_items(self, course_id: str, module_id: str) -> list[dict[str, Any]]:
        url = f"{self.base_url}/api/v1/courses/{course_id}/modules/{module_id}/items"
        return await self._get_paged(url, {"per_page": "100"})

    async def list_course_folders(self, course_id: str) -> list[dict[str, Any]]:
        url = f"{self.base_url}/api/v1/courses/{course_id}/folders"
        return await self._get_paged(url, {"per_page": "100"})

    async def list_folder_files(self, folder_id: str) -> list[dict[str, Any]]:
        url = f"{self.base_url}/api/v1/folders/{folder_id}/files"
        return await self._get_paged(url, {"per_page": "100"})

    async def create_course_folder(
        self, course_id: str, name: str, *, parent_folder_path: str = "",
    ) -> dict[str, Any] | None:
        """Create a folder in the course's Files (the drop folder).

        ``parent_folder_path`` defaults to the course files root. Returns the
        Canvas folder, or None when Canvas refused, usually because the token
        may not manage files there.
        """
        url = f"{self.base_url}/api/v1/courses/{course_id}/folders"
        payload: dict[str, Any] = {
            "name": name,
            "parent_folder_path": parent_folder_path,
        }

        async def _do(headers: dict[str, str]) -> httpx.Response:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.post(url, headers=headers, json=payload)

        resp = await self._request_with_401_retry(_do, "create course folder")
        if resp.is_error:
            logger.warning(
                "create_course_folder(%s, %r) returned %s: %s",
                course_id, name, resp.status_code, resp.text[:200],
            )
            return None
        return resp.json()

    async def download_file(self, file_id: str) -> bytes:

        url = f"{self.base_url}/api/v1/files/{file_id}"

        async def _do_download() -> bytes:
            async def _meta(headers: dict[str, str]) -> httpx.Response:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    return await client.get(url, headers=headers)

            meta_resp = await self._request_with_401_retry(_meta, "GET file metadata")
            self._raise_for_status(meta_resp, "GET file metadata")
            meta = meta_resp.json()
            download_url = meta.get("url")
            if not download_url:
                raise CanvasApiError(404, f"File {file_id} has no download URL")

            # The download URL carries its own credentials (a presigned S3
            # link, or a ``verifier`` parameter on Canvas Cloud). Canvas
            # answers 401 when a bearer token comes with a verifier, so the
            # URL is fetched with no auth header.
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                file_resp = await client.get(download_url, follow_redirects=True)
            self._raise_for_status(file_resp, "download file")
            return file_resp.content

        return await _read_with_retries(_do_download, f"download of file {file_id}")

    async def upload_course_file(
        self,
        course_id: str,
        filename: str,
        content: bytes,
        *,
        content_type: str = "application/octet-stream",
        folder_path: str = "",
        folder_id: str | None = None,
        on_duplicate: str = "overwrite",
    ) -> dict[str, Any]:
        """Upload a file into a course via Canvas's 3-step upload flow.

        1. POST to ``/courses/:id/files`` to get a pre-signed ``upload_url``
           + ``upload_params``.
        2. POST the bytes to that storage URL with no bearer; the params
           are signed. Storage answers with the file JSON (201) or a 3xx
           whose ``Location`` finalizes the upload.
        3. If redirected, GET ``Location`` (with our bearer) to get the
           final file object.

        The file goes in ``folder_id`` when given, else in ``folder_path``,
        a course-relative folder created if missing (``"Iris Generated
        Images"``). Returns the Canvas file object, which includes ``id`` and
        ``url`` (a directly embeddable link).
        """
        init_url = f"{self.base_url}/api/v1/courses/{course_id}/files"
        init_payload: dict[str, Any] = {
            "name": filename,
            "size": len(content),
            "content_type": content_type,
            "on_duplicate": on_duplicate,
        }
        if folder_id:
            init_payload["parent_folder_id"] = str(folder_id)
        elif folder_path:
            init_payload["parent_folder_path"] = folder_path

        async def _init(headers: dict[str, str]) -> httpx.Response:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.post(init_url, headers=headers, json=init_payload)

        files = {"file": (filename, content, content_type)}
        for attempt in range(1, _STORE_ATTEMPTS + 1):
            init_resp = await self._request_with_401_retry(_init, "init file upload")
            self._raise_for_status(init_resp, "init file upload")
            init = init_resp.json()
            upload_url = init.get("upload_url")
            upload_params = init.get("upload_params") or {}
            if not upload_url:
                raise CanvasApiError(502, "Canvas file upload: no upload_url returned")

            # Step 2. The upload_params are the credentials, so no auth
            # header; the redirect is followed by hand, with the bearer.
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                store_resp = await client.post(
                    upload_url, data=upload_params, files=files, follow_redirects=False
                )
            if store_resp.status_code not in _STORE_THROTTLED:
                break
            retry_after = store_resp.headers.get("Retry-After")
            if attempt == _STORE_ATTEMPTS:
                logger.warning(
                    "Canvas file storage refused %s with %d on all %d tries (Retry-After %r)",
                    filename, store_resp.status_code, _STORE_ATTEMPTS, retry_after,
                )
                break
            wait = _retry_after_seconds(store_resp, default=2.0 * attempt)
            logger.warning(
                "Canvas file storage answered %d for %s (Retry-After %r); "
                "starting the upload again in %.0fs (try %d of %d)",
                store_resp.status_code, filename, retry_after, wait,
                attempt + 1, _STORE_ATTEMPTS,
            )
            await asyncio.sleep(wait)

        if store_resp.status_code in (200, 201):
            try:
                return store_resp.json()
            except ValueError:
                pass
        location = store_resp.headers.get("Location")
        if location:
            async def _confirm(headers: dict[str, str]) -> httpx.Response:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    # Canvas wants an empty POST/GET to finalize; GET works.
                    return await client.get(location, headers=headers)

            confirm_resp = await self._request_with_401_retry(_confirm, "confirm file upload")
            self._raise_for_status(confirm_resp, "confirm file upload")
            return confirm_resp.json()
        self._raise_for_status(store_resp, "store file upload")
        return {}

    async def create_page(
        self,
        course_id: str,
        title: str,
        body_html: str,
        *,
        published: bool = False,
        notify_of_update: bool = False,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/api/v1/courses/{course_id}/pages"
        payload = {
            "wiki_page": {
                "title": title,
                "body": body_html,
                "published": published,
                "notify_of_update": notify_of_update,
            }
        }

        async def _do(headers: dict[str, str]) -> httpx.Response:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.post(url, headers=headers, json=payload)

        resp = await self._request_with_401_retry(_do, "create page")
        self._raise_for_status(resp, "create page")
        return resp.json()

    @staticmethod
    def _page_ref(page_url_or_slug: str) -> str:
        """The page slug Canvas's API takes, from a stored page URL or a slug."""
        s = (page_url_or_slug or "").strip()
        if "/pages/" in s:
            s = s.split("/pages/", 1)[1]
        s = s.split("?", 1)[0].split("#", 1)[0]
        return s.strip("/")

    async def update_page(
        self,
        course_id: str,
        page_ref: str,
        title: str,
        body_html: str,
        *,
        published: bool | None = None,
    ) -> dict[str, Any]:
        """Replace a page's title and body.

        Raises ``CanvasApiError(404)`` when the page does not exist, so the
        bridge can create it instead. The page stays published or a draft
        unless ``published`` says otherwise.
        """
        ref = self._page_ref(page_ref)
        url = f"{self.base_url}/api/v1/courses/{course_id}/pages/{ref}"
        wiki_page: dict[str, Any] = {"title": title, "body": body_html}
        if published is not None:
            wiki_page["published"] = published
        payload = {"wiki_page": wiki_page}

        async def _do(headers: dict[str, str]) -> httpx.Response:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.put(url, headers=headers, json=payload)

        resp = await self._request_with_401_retry(_do, "update page")
        self._raise_for_status(resp, "update page")
        return resp.json()

    async def publish_page(self, course_id: str, page_url: str) -> dict[str, Any]:
        ref = self._page_ref(page_url)
        url = f"{self.base_url}/api/v1/courses/{course_id}/pages/{ref}"

        async def _do(headers: dict[str, str]) -> httpx.Response:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.put(
                    url, headers=headers, json={"wiki_page": {"published": True}},
                )

        resp = await self._request_with_401_retry(_do, "publish page")
        self._raise_for_status(resp, "publish page")
        return resp.json()

    async def unpublish_page(self, course_id: str, page_url: str) -> dict[str, Any]:
        ref = self._page_ref(page_url)
        url = f"{self.base_url}/api/v1/courses/{course_id}/pages/{ref}"

        async def _do(headers: dict[str, str]) -> httpx.Response:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.put(
                    url, headers=headers, json={"wiki_page": {"published": False}},
                )

        resp = await self._request_with_401_retry(_do, "unpublish page")
        self._raise_for_status(resp, "unpublish page")
        return resp.json()

    async def list_pages(self, course_id: str) -> list:
        url = f"{self.base_url}/api/v1/courses/{course_id}/pages"
        return await self._get_paged(url, {"per_page": "100", "published": "true"})

    async def get_page(self, course_id: str, page_url: str) -> dict:
        ref = self._page_ref(page_url)
        full_url = f"{self.base_url}/api/v1/courses/{course_id}/pages/{ref}"

        async def _do(headers: dict[str, str]) -> httpx.Response:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.get(full_url, headers=headers)

        resp = await self._request_with_401_retry(_do, "GET page")
        self._raise_for_status(resp, "GET page")
        return resp.json()

    async def list_discussion_topics(self, course_id: str, include_announcements: bool = True) -> list:
        topics = []
        for params in ([{"per_page": "100"}] +
                       ([{"per_page": "100", "only_announcements": "true"}] if include_announcements else [])):
            url = f"{self.base_url}/api/v1/courses/{course_id}/discussion_topics"
            try:
                topics.extend(await self._get_paged(url, params))
            except CanvasApiError as exc:
                logger.debug("discussion_topics listing failed: %s", exc)
        return topics

    async def list_assignments(self, course_id: str) -> list:
        url = f"{self.base_url}/api/v1/courses/{course_id}/assignments"
        return await self._get_paged(url, {"per_page": "100"})

    async def list_quizzes(self, course_id: str) -> list:
        url = f"{self.base_url}/api/v1/courses/{course_id}/quizzes"
        return await self._get_paged(url, {"per_page": "100"})

    async def get_course_syllabus(self, course_id: str) -> dict:
        url = f"{self.base_url}/api/v1/courses/{course_id}"

        async def _do(headers: dict[str, str]) -> httpx.Response:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.get(
                    url, headers=headers, params={"include[]": "syllabus_body"},
                )

        resp = await self._request_with_401_retry(_do, "GET course syllabus")
        self._raise_for_status(resp, "GET course syllabus")
        return resp.json()

    async def _get_paged(
        self,
        url: str,
        params: dict[str, str],
        *,
        until: Callable[[list[dict[str, Any]]], bool] | None = None,
    ) -> list[dict[str, Any]]:
        """Walk Canvas's Link-header pagination, returning all rows, or the
        rows up to and including the first page ``until`` says is the last."""

        async def _fetch_one(
            client: httpx.AsyncClient, u: str, p: dict[str, str] | None
        ) -> httpx.Response:
            async def _go() -> httpx.Response:
                async def _req(headers: dict[str, str]) -> httpx.Response:
                    return await client.get(u, headers=headers, params=p)
                resp = await self._request_with_401_retry(_req, "list (paged)")
                self._raise_for_status(resp, "list (paged)")
                return resp

            return await _read_with_retries(_go, "list")

        results: list[dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            next_url: str | None = url
            next_params: dict[str, str] | None = params
            while next_url:
                resp = await _fetch_one(client, next_url, next_params)
                page = resp.json()
                results.extend(page)
                if until is not None and until(page):
                    break
                next_url = _next_link(resp.headers.get("Link"))
                next_params = None
        return results

    def _raise_for_status(self, resp: httpx.Response, op: str) -> None:
        if resp.is_success:
            return
        body = resp.text[:500]
        # A 404 is often expected ("does this page exist yet?"), so it is
        # logged quietly. Anything else is logged with what Canvas said.
        if resp.status_code == 404:
            logger.debug("Canvas %s -> 404: %s", op, body)
        else:
            logger.warning(
                "Canvas %s -> %d: %s", op, resp.status_code, body
            )
        raise CanvasApiError(resp.status_code, f"{op} failed", body)


def _next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        seg = part.strip()
        if seg.endswith('rel="next"'):
            return seg.split(";", 1)[0].strip().strip("<>")
    return None


def _created_at(file_meta: dict[str, Any]) -> float:
    """A Canvas file's ``created_at`` in epoch seconds; 0 when missing or
    unreadable, so such a file never counts as new."""
    raw = str(file_meta.get("created_at") or "")
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.timestamp()


def _resolve_default_token() -> str:
    """``CANVAS_API_TOKEN``, which only the home campus's work may use."""
    from ..campus.scope import current_or_none

    campus = current_or_none()
    if campus is not None and not campus.is_home:
        raise ValueError(f"CanvasClient: CANVAS_API_TOKEN is the home campus's, not {campus.slug}'s")
    token = settings.canvas_api_token
    if not token:
        raise ValueError("CanvasClient: settings.canvas_api_token is required")
    if hasattr(token, "get_secret_value"):
        token = token.get_secret_value()
    return str(token)
