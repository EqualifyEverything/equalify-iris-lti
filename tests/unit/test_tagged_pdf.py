"""The tagged PDF the connector renders itself.

The tagged PDF must have a real structure tree (headings, paragraphs,
lists, tables: what Acrobat's accessibility checker reads). WeasyPrint
writes one only when ``pdf_variant`` is passed.

The PDF is parsed with ``pikepdf`` rather than searched as bytes, because
WeasyPrint puts the catalog in a compressed object stream, where a byte
search finds nothing.
"""

from __future__ import annotations

import io

import pikepdf
import pytest
from connector.canvas.alt_formats import render_tagged_pdf
from connector.canvas.rendering import RenderedPage


@pytest.mark.unit
def test_render_tagged_pdf_emits_pdf_ua_structure_tree() -> None:
    """The PDF carries the catalog entries Acrobat reads for its
    Accessibility Tags panel."""
    page = RenderedPage(
        title="Test doc",
        html=(
            "<h1>A heading</h1>"
            "<p>A paragraph with <strong>emphasis</strong>.</p>"
            "<h2>Subheading</h2>"
            "<ul><li>One</li><li>Two</li></ul>"
        ),
    )
    pdf_bytes = render_tagged_pdf(page)

    assert pdf_bytes.startswith(b"%PDF-1.7"), "PDF/UA-1 mandates PDF 1.7"

    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        catalog = pdf.Root
        # Catalog must reference the structure root and mark the doc
        # as a Tagged PDF; Acrobat checks both before reading the tree.
        assert "/StructTreeRoot" in catalog, (
            "no /StructTreeRoot in catalog: pdf_variant kwarg was "
            "dropped, output has no tags (this is the regression we're "
            "guarding against)"
        )
        assert "/MarkInfo" in catalog, "no /MarkInfo entry on catalog"
        assert bool(catalog["/MarkInfo"]["/Marked"]) is True, (
            "MarkInfo present but Marked != true"
        )
        # Acrobat refuses to show the doc title from the metadata until
        # this is on; WeasyPrint sets it for pdf/ua-1.
        assert "/ViewerPreferences" in catalog
        assert catalog["/ViewerPreferences"].get("/DisplayDocTitle") is True

        # Walk the structure tree to confirm semantic tags actually
        # made it in (not just an empty StructTreeRoot).
        struct_root = catalog["/StructTreeRoot"]
        assert "/K" in struct_root
        tags_found = _collect_struct_tags(struct_root)
        assert "H1" in tags_found, f"no H1 in struct tree (found: {tags_found})"
        assert "H2" in tags_found, f"no H2 in struct tree (found: {tags_found})"
        assert "P" in tags_found, f"no P in struct tree (found: {tags_found})"
        assert "L" in tags_found, f"no L (list) in struct tree (found: {tags_found})"


@pytest.mark.unit
def test_standalone_figures_are_siblings_of_paragraphs_not_children() -> None:
    """PDF/UA-1 wants a standalone figure beside the paragraphs in the
    structure tree, not inside one."""
    # A 1x1 PNG as a data URI keeps the test offline.
    tiny_png = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAA"
        "C0lEQVR42mNgAAIAAAUAAarVyFEAAAAASUVORK5CYII="
    )
    page = RenderedPage(
        title="Figure placement test",
        html=(
            "<p>Some prose paragraph.</p>"
            f"<figure><img src='{tiny_png}' alt='caption'></figure>"
            "<p>Another paragraph.</p>"
        ),
    )
    pdf_bytes = render_tagged_pdf(page)
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        struct_root = pdf.Root["/StructTreeRoot"]
        # Walk top-level structure elements and check the Figure parent
        # is NOT a P element. (The Document is the only allowed parent.)
        figure_parents = _find_parents_of(struct_root, child_tag="Figure")
        assert figure_parents, "no Figure found in structure tree"
        assert "P" not in figure_parents, (
            f"Figure nested inside P (parents found: {figure_parents}): "
            "the standalone-image-to-figure promotion regressed"
        )


def _find_parents_of(
    obj, *, child_tag: str, depth: int = 0, parents: set[str] | None = None
) -> set[str]:
    """Walk the tree collecting the ``/S`` of every node that has at
    least one direct child with structure type ``child_tag``."""
    if parents is None:
        parents = set()
    if depth > 50:
        return parents
    try:
        children = obj.get("/K")
        if children is None:
            return parents
        # ``/K`` may be a single Dictionary, a single int (MCID), or an
        # Array; pikepdf.Array isn't a Python list so a plain
        # ``isinstance(_, list)`` check would skip iteration. Normalize
        # via ``iter`` and ignore non-iterables.
        try:
            iter(children)
            iterable = list(children) if not isinstance(children, pikepdf.Dictionary) else [children]
        except TypeError:
            iterable = [children]
        for child in iterable:
            if isinstance(child, pikepdf.Dictionary):
                child_s = child.get("/S")
                if child_s is not None and str(child_s).lstrip("/") == child_tag:
                    parent_s = obj.get("/S")
                    if parent_s is not None:
                        parents.add(str(parent_s).lstrip("/"))
                _find_parents_of(
                    child, child_tag=child_tag, depth=depth + 1, parents=parents,
                )
    except (AttributeError, TypeError, KeyError):
        pass
    return parents


def _collect_struct_tags(obj, depth: int = 0, found: set[str] | None = None) -> set[str]:
    """Walk the StructElem tree gathering every ``/S`` (structure type)."""
    if found is None:
        found = set()
    if depth > 50:
        return found  # cycle guard
    try:
        s = obj.get("/S")
        if s is not None:
            found.add(str(s).lstrip("/"))
        children = obj.get("/K")
        if children is None:
            return found
        try:
            iter(children)
            iterable = (
                list(children)
                if not isinstance(children, pikepdf.Dictionary) else [children]
            )
        except TypeError:
            iterable = [children]
        for child in iterable:
            if isinstance(child, pikepdf.Dictionary):
                _collect_struct_tags(child, depth + 1, found)
    except (AttributeError, TypeError, KeyError):
        pass
    return found
