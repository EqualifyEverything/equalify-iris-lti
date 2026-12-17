"""LaTeX math to inline SVG, for the tagged PDF the connector makes itself.

WeasyPrint runs no JavaScript, so MathJax can't draw math in that PDF. Each
math span is drawn here with matplotlib's ``mathtext`` (a LaTeX subset that
needs no TeX install) and embedded as an ``<img>`` with an SVG data URI and
the LaTeX as its alt text. The tagged PDF keeps the alt text, so a screen
reader reads the LaTeX, as it would from MathJax.

mhchem chemistry (``\\ce{...}``, ``\\pu{...}``) is turned into plain LaTeX
first. Only the common cases are handled: subscripts after element symbols
and reaction arrows.
"""

from __future__ import annotations

import base64
import io
import logging
import re
from html import escape as _esc

import matplotlib

# ``Agg`` needs no display. It has to be set before Figure is imported.
matplotlib.use("Agg")
from matplotlib.figure import Figure

logger = logging.getLogger(__name__)


# The math delimiters, capturing the LaTeX inside. Chemistry is converted
# first (its braces would otherwise run into the inline ``$...$`` pattern),
# then display math (``$$``, ``\[``), then inline math (``$``, ``\(``).
_DISPLAY_DOLLAR = re.compile(r"\$\$([\s\S]+?)\$\$")
_DISPLAY_BRACKET = re.compile(r"\\\[([\s\S]+?)\\\]")
_INLINE_DOLLAR = re.compile(r"\$(?!\s)([^\$\n]*?[^\s\$])\$")
_INLINE_PAREN = re.compile(r"\\\(([\s\S]+?)\\\)")
_CHEM_CE = re.compile(r"\\ce\{([^{}]+)\}")
_CHEM_PU = re.compile(r"\\pu\{([^{}]+)\}")


def render_latex_to_svg_data_uri(
    latex: str, *, display: bool = False, fontsize: int = 12
) -> str | None:
    """Render LaTeX math to an SVG data URI.

    mathtext has no ``\\displaystyle``, so ``display`` math is drawn at a
    larger size instead. Returns ``None`` on failure, so the caller keeps
    the LaTeX text rather than losing the math.
    """
    try:
        fig = Figure(figsize=(0.001, 0.001))
        fig.patch.set_alpha(0)
        text = f"${latex}$"
        effective_fontsize = int(fontsize * 1.4) if display else fontsize
        ax = fig.add_axes((0, 0, 1, 1))
        ax.set_axis_off()
        ax.text(0.5, 0.5, text, fontsize=effective_fontsize, ha="center", va="center")
        buf = io.BytesIO()
        fig.savefig(
            buf,
            format="svg",
            bbox_inches="tight",
            pad_inches=0.02,
            transparent=True,
        )
        svg = buf.getvalue()
        encoded = base64.b64encode(svg).decode("ascii")
        return f"data:image/svg+xml;base64,{encoded}"
    except Exception as exc:  # mathtext raises many kinds of error
        logger.debug("latex SVG render failed for %r: %s", latex[:80], exc)
        return None


def preprocess_chemistry(ce_content: str) -> str:
    """Translate the common mhchem subset into plain LaTeX.

    Handled:
      * Digit-after-element subscripts: ``H2O`` -> ``H_{2}O``,
        ``CaCl2`` -> ``CaCl_{2}``.
      * Reaction arrows: ``->`` -> ``\\rightarrow``,
        ``<->`` -> ``\\rightleftharpoons``.
      * Charges are left as they are; they arrive as ``^{...}`` already.

    Not handled (will pass through as plain text, possibly mangled):
      * Stoichiometry coefficients prefixing formulas (``2H2O``)
      * Isotope mass-number / charge sandwiches (``^{14}C``)
      * Bond notation (``-``, ``=``, ``\\equiv``)
      * Phases (``(s)``, ``(aq)``)
    """
    s = ce_content
    # Equilibrium ``<->`` must run before the reaction arrow ``->`` or
    # the right half (``->``) gets gobbled by the simpler rule.
    s = re.sub(r"<->", r"\\rightleftharpoons ", s)
    s = re.sub(r"->", r"\\rightarrow ", s)
    s = re.sub(r"([A-Za-z\)\]])(\d+)", r"\1_{\2}", s)
    return s


def _replace_or_keep(
    match: re.Match[str],
    *,
    display: bool,
    chemistry: bool = False,
) -> str:
    """Return an ``<img>`` for the matched span; on render failure,
    keep the original markup so the page still shows the math text."""
    src = match.group(1)
    latex = preprocess_chemistry(src) if chemistry else src
    data_uri = render_latex_to_svg_data_uri(latex, display=display)
    if data_uri is None:
        return match.group(0)
    klass = "math-display" if display else "math-inline"
    return (
        f'<img class="{klass}" alt="{_esc(src)}" src="{data_uri}" '
        f'style="vertical-align: middle;" />'
    )


def mathify_html(html: str) -> str:
    """Replace LaTeX/mhchem spans in ``html`` with inline SVG ``<img>``.

    Idempotency: the produced ``<img>`` tags don't contain ``$`` or
    ``\\[`` markers, so re-running this on its own output is a no-op.
    """
    out = _CHEM_CE.sub(
        lambda m: _replace_or_keep(m, display=False, chemistry=True), html
    )
    out = _CHEM_PU.sub(
        lambda m: _replace_or_keep(m, display=False, chemistry=True), out
    )
    out = _DISPLAY_DOLLAR.sub(lambda m: _replace_or_keep(m, display=True), out)
    out = _DISPLAY_BRACKET.sub(lambda m: _replace_or_keep(m, display=True), out)
    out = _INLINE_DOLLAR.sub(lambda m: _replace_or_keep(m, display=False), out)
    out = _INLINE_PAREN.sub(lambda m: _replace_or_keep(m, display=False), out)
    return out
