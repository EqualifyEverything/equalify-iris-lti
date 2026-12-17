"""Copy figure images out of the source PDF.

Iris reads page images and returns no image files: each ``<img>`` it writes
carries a description and a placeholder naming its page.
``extract_iris_figures`` maps each page's placeholders to that page's
embedded images in reading order. It skips scanned-page backgrounds, tiny
images and running-head furniture (an image on at least half the pages, and
at least three, that always sits in the top or bottom margin or is always
small). It returns nothing for a page whose match is ambiguous: a wrong
picture under a right description is worse than the description alone,
which is what the page shows instead.

A figure drawn as vector graphics (most charts) has no embedded image to
copy, and is shown as its description too.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import fitz  # PyMuPDF

logger = logging.getLogger(__name__)


class PdfFigureNotFoundError(Exception):
    """No image in the PDF could be used for a figure."""


@dataclass(frozen=True)
class ExtractedFigure:
    """Bytes + content type for one image lifted from the source PDF."""

    image_bytes: bytes
    content_type: str  # ``image/png``, ``image/jpeg``, etc.


# Formats browsers show directly; anything else (JPEG 2000, TIFF, BMP) is
# converted to PNG.
_WEB_NATIVE_EXTS = {"png", "jpg", "jpeg", "gif"}

_EXT_TO_CONTENT_TYPE = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
}


def _image_bytes(doc: fitz.Document, page: fitz.Page, info: dict[str, Any]) -> ExtractedFigure:
    """Bytes for one image use on a page: the embedded raster when there is
    one, otherwise a render of the area it occupies."""
    xref = int(info.get("xref") or 0)
    if xref > 0:
        try:
            img = doc.extract_image(xref)
        except Exception:  # fall through to rendering the region
            img = None
        if img and img.get("image"):
            ext = str(img.get("ext") or "png").lower()
            if ext in _WEB_NATIVE_EXTS:
                return ExtractedFigure(image_bytes=img["image"], content_type=_EXT_TO_CONTENT_TYPE[ext])
            try:
                pix = fitz.Pixmap(img["image"])
                if pix.alpha or pix.n > 4:
                    pix = fitz.Pixmap(fitz.csRGB, pix)
                return ExtractedFigure(image_bytes=pix.tobytes("png"), content_type="image/png")
            except Exception:
                pass
    clip = fitz.Rect(info["bbox"]) & page.rect
    if clip.is_empty:
        raise PdfFigureNotFoundError("image has no visible area on the page")
    pix = page.get_pixmap(clip=clip, dpi=200)
    return ExtractedFigure(image_bytes=pix.tobytes("png"), content_type="image/png")


# Below this, an image is an icon, a bullet or a rule rather than a figure a
# placeholder could be describing: half an inch on either side, or 0.5% of
# the page.
_MIN_SIDE_PT = 36.0
_MIN_AREA_FRACTION = 0.005
# An image drawn on this many pages, and on at least half of them, is page
# furniture (a logo in the running head) that a page agent describes once,
# if at all.
_FURNITURE_MIN_PAGES = 3


# A running head or foot lives in the top or bottom band of the page.
_MARGIN_BAND = 0.15
# ...or is small wherever it sits (a corner logo, a section icon).
_FURNITURE_MAX_AREA_FRACTION = 0.03


def _furniture_xrefs(doc: fitz.Document) -> set[int]:
    """Images that are page furniture: drawn on many pages, always in the
    margins or always small.

    Repetition alone is not enough. A course packet can legitimately repeat
    a diagram on half its pages, and PyMuPDF stores identical image bytes
    once, so every repeat shares an xref. What marks a running-head logo is
    repetition *and* placement.
    """
    pages_with: dict[int, int] = {}
    always_furniture_like: dict[int, bool] = {}
    for pno in range(doc.page_count):
        page = doc[pno]
        h = page.rect.height or 1.0
        area = (page.rect.width * page.rect.height) or 1.0
        seen: set[int] = set()
        for info in page.get_image_info(xrefs=True):
            xref = int(info.get("xref") or 0)
            bbox = info.get("bbox")
            if xref <= 0 or not bbox:
                continue
            in_margin = bbox[3] <= _MARGIN_BAND * h or bbox[1] >= (1 - _MARGIN_BAND) * h
            small = _bbox_area(bbox) <= _FURNITURE_MAX_AREA_FRACTION * area
            always_furniture_like[xref] = always_furniture_like.get(xref, True) and (in_margin or small)
            seen.add(xref)
        for xref in seen:
            pages_with[xref] = pages_with.get(xref, 0) + 1
    return {
        x for x, n in pages_with.items()
        if n >= _FURNITURE_MIN_PAGES and n * 2 >= doc.page_count and always_furniture_like.get(x)
    }


def _bbox_area(bbox: Any) -> float:
    return max(0.0, (bbox[2] - bbox[0])) * max(0.0, (bbox[3] - bbox[1]))


def _figure_candidates(
    page: fitz.Page, furniture: set[int], *, include_furniture: bool = False,
) -> list[dict[str, Any]]:
    page_area = page.rect.width * page.rect.height or 1.0
    out = []
    for info in page.get_image_info(xrefs=True):
        bbox = info.get("bbox")
        if not bbox:
            continue
        w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        area = _bbox_area(bbox)
        if area >= 0.95 * page_area:          # scanned-page background
            continue
        if w < _MIN_SIDE_PT or h < _MIN_SIDE_PT or area < _MIN_AREA_FRACTION * page_area:
            continue
        if not include_furniture and int(info.get("xref") or 0) in furniture:
            continue
        out.append(info)
    return out


def _reading_order(infos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Rows first (10pt bands absorb small baseline differences between
    # side-by-side images), then left to right.
    return sorted(infos, key=lambda i: (round(i["bbox"][1] / 10.0), i["bbox"][0]))


# Text blocks narrower than this many characters say nothing about layout
# (page numbers, captions under a single image).
_LAYOUT_MIN_BLOCK_CHARS = 20
_LAYOUT_MIN_TEXT_CHARS = 200
_GUTTER_SLACK_PT = 6.0


def _side(info: dict[str, Any], mid: float) -> str:
    x0, _y0, x1, _y1 = info["bbox"]
    if x1 <= mid + _GUTTER_SLACK_PT:
        return "L"
    if x0 >= mid - _GUTTER_SLACK_PT:
        return "R"
    return "S"  # spans the gutter


def _column_order(page: fitz.Page, infos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The order a reader of a two-column page meets these images: down the
    left column, then the right, with full-width images separating bands."""
    mid = page.rect.width / 2

    def y(i: dict[str, Any]) -> float:
        return float(i["bbox"][1])

    def center(i: dict[str, Any]) -> float:
        return (float(i["bbox"][1]) + float(i["bbox"][3])) / 2

    spans = sorted((i for i in infos if _side(i, mid) == "S"), key=y)
    cols = [i for i in infos if _side(i, mid) != "S"]
    ordered: list[dict[str, Any]] = []
    top = float("-inf")
    for boundary in [*spans, None]:
        bottom = y(boundary) if boundary is not None else float("inf")
        band = [i for i in cols if top <= center(i) < bottom]
        ordered += sorted((i for i in band if _side(i, mid) == "L"), key=y)
        ordered += sorted((i for i in band if _side(i, mid) == "R"), key=y)
        if boundary is not None:
            ordered.append(boundary)
            top = bottom
    return ordered


def _two_column_text(page: fitz.Page) -> bool | None:
    """Whether the page's text is set in two columns; ``None`` when there is
    too little text to tell (a scan, a figure page)."""
    mid = page.rect.width / 2
    left = right = spanning = 0
    for block in page.get_text("blocks"):
        x0, _y0, x1, _y1, text = block[:5]
        n = len(str(text or "").strip())
        if n < _LAYOUT_MIN_BLOCK_CHARS:
            continue
        if x1 <= mid + _GUTTER_SLACK_PT:
            left += n
        elif x0 >= mid - _GUTTER_SLACK_PT:
            right += n
        else:
            spanning += n
    total = left + right + spanning
    if total < _LAYOUT_MIN_TEXT_CHARS:
        return None
    columns = left + right
    return columns >= 0.7 * total and min(left, right) >= 0.2 * columns


def _placeholder_order(
    page: fitz.Page, chosen: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """Put the chosen images in the order Iris wrote their placeholders.

    Iris writes a page in reading order, which on a two-column page runs
    down the left column first. When rows-then-columns and columns-first
    disagree, the page's text decides; with no text to go by, decline.
    """
    rows = _reading_order(chosen)
    if len(chosen) < 2:
        return rows
    columns = _column_order(page, chosen)
    if [id(i) for i in columns] == [id(i) for i in rows]:
        return rows
    two_column = _two_column_text(page)
    if two_column is None:
        return None
    return columns if two_column else rows


def _choose(cands: list[dict[str, Any]], wanted: int) -> list[dict[str, Any]] | None:
    """Pick ``wanted`` images from the page's candidates, or decline.

    Equal counts map one-to-one in reading order. When the page has more
    candidates than placeholders, the largest ``wanted`` are used only if
    they are clearly larger than the rest (twice the area of the next one).
    Otherwise there is no telling which images the placeholders meant, and
    a wrong picture under a right description is worse than none.
    """
    if wanted <= 0 or not cands:
        return None
    if len(cands) == wanted:
        return _reading_order(cands)
    if len(cands) < wanted:
        return None
    by_size = sorted(cands, key=lambda i: _bbox_area(i["bbox"]), reverse=True)
    if _bbox_area(by_size[wanted - 1]["bbox"]) < 2 * _bbox_area(by_size[wanted]["bbox"]):
        return None
    return _reading_order(by_size[:wanted])


def extract_iris_figures(
    pdf_bytes: bytes,
    placeholders_by_page: dict[int, list[tuple[str, bool]]],
) -> dict[str, ExtractedFigure]:
    """Lift the pictures Iris described out of the source PDF.

    Iris reads rasterized pages, so it cannot hand back image files; each
    ``<img>`` it writes names the page it is on and nothing about where on
    the page. ``placeholders_by_page`` maps a 1-based source page to that
    page's figure refs in document order, each with whether it is
    decorative. For every page whose images can be matched unambiguously
    (see :func:`_choose`) the result maps ref -> image bytes; refs on pages
    that cannot be matched are simply absent, and the renderer shows their
    descriptions instead.

    Matching is tried first with every placeholder on the page, then with
    the informative ones only (decorative images are often the rules and
    bullets the size filter already removed), and only then with page
    furniture back among the candidates (for the page agent that described
    the running-head logo too, as Iris's prompt asks it to).
    """
    out: dict[str, ExtractedFigure] = {}
    if not placeholders_by_page:
        return out
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        furniture = _furniture_xrefs(doc)
        for page_no, refs in placeholders_by_page.items():
            if not (1 <= page_no <= doc.page_count) or not refs:
                continue
            page = doc[page_no - 1]
            every = [ref for ref, _decorative in refs]
            informative = [ref for ref, decorative in refs if not decorative]
            attempts: list[tuple[bool, list[str]]] = [(False, every)]
            if informative and len(informative) != len(every):
                attempts.append((False, informative))
            attempts.append((True, every))
            if informative and len(informative) != len(every):
                attempts.append((True, informative))
            chosen: list[dict[str, Any]] | None = None
            targets: list[str] = []
            n_cands = 0
            for include_furniture, wanted in attempts:
                cands = _figure_candidates(page, furniture, include_furniture=include_furniture)
                n_cands = max(n_cands, len(cands))
                chosen = _choose(cands, len(wanted))
                if chosen is not None:
                    chosen = _placeholder_order(page, chosen)
                if chosen is not None:
                    targets = wanted
                    break
            if chosen is None:
                logger.info(
                    "Iris figures: page %d has %d placeholder(s) and up to %d candidate "
                    "image(s); not matching", page_no, len(refs), n_cands,
                )
                continue
            for ref, info in zip(targets, chosen, strict=True):
                try:
                    out[ref] = _image_bytes(doc, page, info)
                except Exception as exc:  # one bad image must not sink the rest
                    logger.info("Iris figures: could not lift %s from page %d: %s", ref, page_no, exc)
        return out
    finally:
        doc.close()
