"""Turning a Canvas file into what Iris accepts.

Iris takes PDFs, and at most ``GET /v1/limits``'s ``pdf.max_pages`` pages
per session (25 on current builds). A longer PDF is cut into consecutive
parts, each part becomes its own Iris session, and the bridge stitches the
parts' HTML back into one document (``iris_output``).

Iris reviews one part at a time, so a table or sentence that runs across a
cut is not joined, and heading levels are checked within a part. Parts are
as large as Iris allows, and cuts fall between pages.
"""

from __future__ import annotations

import fitz  # PyMuPDF


class DocumentPrepError(Exception):
    """The file cannot be turned into something Iris accepts.

    The message is written for the faculty member who uploaded the file: it
    is shown on the document's row as the reason it was not converted.
    """


def _open_pdf(pdf_bytes: bytes) -> fitz.Document:
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:  # any parser failure means "not a PDF we can read"
        raise DocumentPrepError("This file is not a readable PDF.") from exc
    if doc.needs_pass and not doc.authenticate(""):
        doc.close()
        raise DocumentPrepError(
            "This PDF is password-protected. Remove the password and upload it again."
        )
    return doc


def pdf_page_count(pdf_bytes: bytes) -> int:
    doc = _open_pdf(pdf_bytes)
    try:
        return int(doc.page_count)
    finally:
        doc.close()


def plan_parts(page_count: int, max_pages: int) -> list[tuple[int, int]]:
    """Consecutive ``(first_page, last_page)`` ranges of at most ``max_pages``.

    Parts are balanced (26 pages at a cap of 25 become 13 + 13, not 25 + 1),
    so no part is a lone page with nothing around it for Iris to read.
    """
    if page_count <= 0:
        return []
    max_pages = max(1, int(max_pages))
    n_parts = -(-page_count // max_pages)  # ceil
    base, extra = divmod(page_count, n_parts)
    ranges: list[tuple[int, int]] = []
    start = 1
    for i in range(n_parts):
        size = base + (1 if i < extra else 0)
        ranges.append((start, start + size - 1))
        start += size
    return ranges


def part_bytes(pdf_bytes: bytes, first_page: int, last_page: int, total_pages: int) -> bytes:
    """Cut one part again, for a part whose upload is retried later.

    The same source always gives the same pages.
    """
    if first_page == 1 and last_page == total_pages:
        return pdf_bytes
    doc = _open_pdf(pdf_bytes)
    try:
        out = fitz.open()
        try:
            out.insert_pdf(doc, from_page=first_page - 1, to_page=last_page - 1)
            return out.tobytes(garbage=3, deflate=True)
        finally:
            out.close()
    finally:
        doc.close()
