"""The accessible document for a job, as every surface reads it.

The Canvas page, the alternative formats, the checks and score, the review
screen and the editor all load the document here, so they show the same
content with the same figures. The bridge stores the document when Iris
finishes (``state.put_iris_body``); nothing here calls Iris.
"""

from __future__ import annotations

import logging

from redis.asyncio import Redis

from .iris_output import apply_figures, figures_from_manifest, html_to_markdown
from .rendering import RenderedPage, render_html_body
from .sanitize import sanitize_html
from .state import CanvasJob, get_iris_body

logger = logging.getLogger(__name__)

_SOURCE_EXTENSIONS = (".pdf",)


class ContentUnavailableError(Exception):
    """The job has no document to show yet.

    ``status_code`` is what an HTTP handler should answer with.
    """

    def __init__(self, message: str, *, status_code: int = 409) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def title_for(job: CanvasJob | None) -> str:
    """The document's title: its file name without the extension."""
    if job is None or not job.canvas_file_name:
        return "Document"
    name = str(job.canvas_file_name).strip()
    lower = name.lower()
    for ext in _SOURCE_EXTENSIONS:
        if lower.endswith(ext):
            name = name[: -len(ext)]
            break
    return name.strip() or "Document"


async def load_iris_body(redis: Redis, job: CanvasJob) -> str:
    body = await get_iris_body(redis, job.reflow_job_id)
    if body is None:
        raise ContentUnavailableError(
            "Iris is still converting this document.", status_code=409,
        )
    return body


async def _body_with_figures(redis: Redis, job: CanvasJob) -> str:
    body = await load_iris_body(redis, job)
    return apply_figures(
        body, job.figure_canvas_urls, manifest=figures_from_manifest(job.iris_figures),
    )


async def load_rendered(
    redis: Redis,
    job: CanvasJob,
    *,
    original_pdf_url: str | None = None,
) -> RenderedPage:
    """The job's accessible document, sanitized.

    Figures point at the Canvas files the bridge uploaded. A figure that
    could not be found in the PDF is shown as its description (see
    ``iris_output.apply_figures``).
    """
    rendered = render_html_body(
        await _body_with_figures(redis, job),
        title=title_for(job),
        lang=job.content_lang,
        original_pdf_url=original_pdf_url,
    )
    rendered.html = sanitize_html(rendered.html)
    return rendered


async def load_markdown(redis: Redis, job: CanvasJob) -> str:
    """The Markdown format, derived from the HTML (which stays canonical)."""
    return html_to_markdown(sanitize_html(await _body_with_figures(redis, job)))
