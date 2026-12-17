"""Cutting documents into parts Iris accepts (its /v1/limits page cap)."""

from __future__ import annotations

import fitz
import pytest
from connector.canvas.iris_documents import (
    DocumentPrepError,
    part_bytes,
    pdf_page_count,
    plan_parts,
)


def _pdf(pages: int, *, link_on: int | None = None) -> bytes:
    doc = fitz.open()
    for n in range(1, pages + 1):
        page = doc.new_page()
        page.insert_text((72, 72), f"Page {n}")
        if link_on == n:
            page.insert_link({
                "kind": fitz.LINK_URI, "from": fitz.Rect(72, 60, 200, 80),
                "uri": "https://example.edu/syllabus",
            })
    return doc.tobytes()


@pytest.mark.parametrize(
    ("pages", "cap", "expected"),
    [
        (0, 25, []),
        (1, 25, [(1, 1)]),
        (25, 25, [(1, 25)]),
        # Balanced, not greedy: 25 + 1 would strand one page in a session
        # with nothing around it for Iris's reviewer to read against.
        (26, 25, [(1, 13), (14, 26)]),
        (51, 25, [(1, 17), (18, 34), (35, 51)]),
        (100, 25, [(1, 25), (26, 50), (51, 75), (76, 100)]),
    ],
)
def test_plan_parts(pages, cap, expected):
    assert plan_parts(pages, cap) == expected


def test_a_document_that_fits_is_passed_through_byte_for_byte():
    # Iris tags the PDF it was given, so a whole document goes as it is.
    raw = _pdf(10)
    assert plan_parts(10, 25) == [(1, 10)]
    assert part_bytes(raw, 1, 10, 10) is raw


def test_a_long_document_is_cut_on_page_boundaries_in_order():
    raw = _pdf(30)
    assert plan_parts(30, 25) == [(1, 15), (16, 30)]
    second = fitz.open(stream=part_bytes(raw, 16, 30, 30), filetype="pdf")
    assert second.page_count == 15
    assert "Page 16" in second[0].get_text()
    assert "Page 30" in second[-1].get_text()


def test_link_annotations_survive_the_cut():
    # Iris reads link targets out of the file (rasterizing loses them) and
    # treats them as ground truth, so a part must keep its page's links.
    second = fitz.open(stream=part_bytes(_pdf(30, link_on=20), 16, 30, 30), filetype="pdf")
    uris = [link.get("uri") for page in second for link in page.get_links()]
    assert "https://example.edu/syllabus" in uris


def test_cutting_a_part_again_gives_the_same_pages():
    # A part whose upload waited is cut again from the source later.
    raw = _pdf(30)
    a = fitz.open(stream=part_bytes(raw, 16, 30, 30), filetype="pdf")
    b = fitz.open(stream=part_bytes(raw, 16, 30, 30), filetype="pdf")
    assert [p.get_text() for p in a] == [p.get_text() for p in b]


def test_password_protected_pdf_is_refused_with_a_reason():
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "secret")
    locked = doc.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")
    with pytest.raises(DocumentPrepError, match="password"):
        pdf_page_count(locked)


def test_not_a_pdf_is_refused_with_a_reason():
    with pytest.raises(DocumentPrepError, match="not a readable PDF"):
        pdf_page_count(b"PK\x03\x04 this is a zip")
