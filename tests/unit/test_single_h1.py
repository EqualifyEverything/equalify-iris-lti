"""One top-level heading per document, in every format that wraps the body:
the document's own H1 when it has one, the file name otherwise."""

from __future__ import annotations

import io
import re
import zipfile

from connector.canvas.alt_formats import (
    READER_TEMPLATE,
    document_heading,
    html_full_document,
    render_epub,
    render_reader_html,
)
from connector.canvas.rendering import RenderedPage

WITH_H1 = RenderedPage(
    title="week1-water-cycle", html="<p>Banner</p><h1>The <em>Water</em> Cycle</h1><p>Text</p>", lang="es",
)
WITHOUT_H1 = RenderedPage(title="week1-water-cycle", html="<h2>Overview</h2><p>Text</p>")


def _h1s(text: str) -> int:
    return len(re.findall(r"<h1[\s>]", text))


def test_the_document_heading_wins_over_the_file_name():
    assert document_heading(WITH_H1) == ("The Water Cycle", "")
    assert document_heading(WITHOUT_H1) == ("week1-water-cycle", "<h1>week1-water-cycle</h1>")


def test_html_and_reader():
    for page in (html_full_document(WITH_H1), render_reader_html(WITH_H1)):
        assert _h1s(page) == 1 and "The Water Cycle" in page.split("</title>")[0]
        assert '<html lang="es">' in page
    for page in (html_full_document(WITHOUT_H1), render_reader_html(WITHOUT_H1)):
        assert _h1s(page) == 1 and "<h1>week1-water-cycle</h1>" in page


def test_epub_chapter_is_not_empty_and_has_one_h1():
    with zipfile.ZipFile(io.BytesIO(render_epub(WITH_H1))) as book:
        chapter = book.read("EPUB/content.xhtml").decode("utf-8")
    assert "Text" in chapter and _h1s(chapter) == 1


def test_epub_empty_body_still_has_a_heading():
    rendered = RenderedPage(title="Empty document", html="")
    with zipfile.ZipFile(io.BytesIO(render_epub(rendered))) as book:
        chapter = book.read("EPUB/content.xhtml").decode("utf-8")
    assert "<h1>Empty document</h1>" in chapter


def test_epub_retains_page_list():
    rendered = RenderedPage(
        title="Document",
        html='<span epub:type="pagebreak" id="page-1" aria-label="Page 1"></span><p>Text</p>',
    )
    with zipfile.ZipFile(io.BytesIO(render_epub(rendered))) as book:
        nav = book.read("EPUB/nav.xhtml").decode("utf-8")
    assert 'epub:type="page-list"' in nav
    assert 'content.xhtml#page-1' in nav


def test_reader_dictionary_never_writes_markup():
    assert "pop.innerHTML" not in READER_TEMPLATE
