"""The alternative formats, made from a document's accessible HTML.

The HTML (Iris's, or the faculty-edited version) is the source for every
other format, so an improvement to it reaches all of them. Iris writes math
as MathML (with the LaTeX in ``alttext``) and marks print pages with
``<hr role="doc-pagebreak">``; plain text and the tagged PDF get the LaTeX
and no page rules instead (``_text_pipeline_html``).

Each renderer takes a RenderedPage and returns bytes or a string, with no
web framework involved.
"""

from __future__ import annotations

import html as _html
import io
import re
import uuid

from .iris_output import mathml_to_latex, strip_pagebreaks
from .rendering import RenderedPage

_H1_RE = re.compile(r"<h1[\s>][\s\S]*?</h1>", re.IGNORECASE)
_TAGS_RE = re.compile(r"<[^>]+>")


def document_heading(rendered: RenderedPage) -> tuple[str, str]:
    """``(page title, heading to add above the body)``.

    A document that has its own ``<h1>`` keeps it as the only one, and its
    text becomes the page title ("Week 1 Reading: The Water Cycle" rather
    than the file name). One without gets the title as its ``<h1>``.
    """
    match = _H1_RE.search(rendered.html or "")
    if match:
        text = _html.unescape(_TAGS_RE.sub(" ", match.group(0)))
        text = re.sub(r"\s+", " ", text).strip()
        return (text or rendered.title or "Document"), ""
    return rendered.title, f"<h1>{_escape(rendered.title)}</h1>"


def _lang(rendered: RenderedPage) -> str:
    lang = str(getattr(rendered, "lang", "") or "en").strip()
    return lang if re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,8})*", lang) else "en"


def _text_pipeline_html(rendered: RenderedPage) -> str:
    """The body as the text-only renderers want it: math as LaTeX, no
    page-break rules."""
    return strip_pagebreaks(mathml_to_latex(rendered.html or ""))


def html_full_document(rendered: RenderedPage) -> str:
    """The body fragment as a standalone HTML page."""
    title, heading = document_heading(rendered)
    return (
        f"<!doctype html><html lang=\"{_lang(rendered)}\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{_escape(title)}</title>"
        "<style>body{font-family:Georgia,serif;max-width:48rem;margin:2rem auto;"
        "padding:0 1rem;line-height:1.65;color:#1d1d1d;}"
        "img{max-width:100%;height:auto;}"
        "table{border-collapse:collapse;width:100%;margin:1rem 0;}"
        "th,td{border:1px solid #ccc;padding:0.5rem;text-align:left;}"
        "h1,h2,h3,h4{font-family:system-ui,sans-serif;}</style>"
        f"</head><body>{heading}{rendered.html}</body></html>"
    )


_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ENTITIES = {"&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"',
             "&apos;": "'", "&#39;": "'", "&nbsp;": " "}


def html_to_plain_text(rendered: RenderedPage) -> str:
    """The document as plain text. Math is written as its LaTeX, since
    MathML without its tags reads ``x²`` as "x 2"."""
    text = _TAG_RE.sub(" ", _text_pipeline_html(rendered))
    for ent, repl in _ENTITIES.items():
        text = text.replace(ent, repl)
    text = _WS_RE.sub(" ", text).strip()
    return text


def _epub_pagebreaks(body: str) -> str:
    if "doc-pagebreak" not in body:
        return body

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(body, "html.parser")
    used_ids = {str(tag["id"]) for tag in soup.find_all(id=True)}
    index = 1
    for marker in soup.find_all(role="doc-pagebreak"):
        types = str(marker.get("epub:type") or "").split()
        if "pagebreak" not in types:
            marker["epub:type"] = " ".join([*types, "pagebreak"])
        if not marker.get("id"):
            while f"epub-page-{index}" in used_ids:
                index += 1
            marker_id = f"epub-page-{index}"
            marker["id"] = marker_id
            used_ids.add(marker_id)
            index += 1
    return str(soup)


def render_epub(rendered: RenderedPage) -> bytes:
    """The document as an EPUB 3 file."""
    from ebooklib import epub

    title, heading = document_heading(rendered)
    book = epub.EpubBook()
    book.set_identifier(f"accessible-document-{uuid.uuid4()}")
    book.set_title(title or "Accessible Document")
    book.set_language(_lang(rendered))
    book.add_author("Equalify")

    chapter = epub.EpubHtml(
        title=title or "Document",
        file_name="content.xhtml",
        lang=_lang(rendered),
    )
    # No XML declaration: lxml refuses a str that declares an encoding, and
    # ebooklib then writes an empty chapter. ebooklib adds its own.
    chapter.content = (
        "<html><head>"
        f"<title>{_escape(title)}</title></head>"
        f"<body>{heading}{_epub_pagebreaks(rendered.html)}</body></html>"
    )
    book.add_item(chapter)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.toc = (epub.Link("content.xhtml", title or "Document", "main"),)
    book.spine = ["nav", chapter]

    buf = io.BytesIO()
    epub.write_epub(buf, book)
    return buf.getvalue()


def _escape(s: str) -> str:
    if not s:
        return ""
    return (
        s.replace("&", "&amp;")
         .replace("<", "&lt;")
         .replace(">", "&gt;")
         .replace("\"", "&quot;")
    )


def render_tagged_pdf(rendered: RenderedPage, *, base_url: str | None = None) -> bytes:
    """Render the accessible HTML as a tagged PDF (PDF/UA-1) with WeasyPrint.

    Used for "Searchable PDF" when Iris's tagged copy of the original will
    not do: the document was edited by faculty (Iris tags from its own
    HTML), or Iris could not tag it. ``base_url`` resolves the figures'
    relative URLs.

    Raises ``RuntimeError`` when WeasyPrint or its system libraries are
    missing, which the endpoint answers with a 503.
    """
    try:
        from weasyprint import HTML
    except OSError as exc:
        raise RuntimeError(
            f"WeasyPrint is missing a system library ({exc}); the image needs "
            "pango, cairo and gdk-pixbuf."
        ) from exc

    from .math_render import mathify_html

    # WeasyPrint lays out neither MathML nor JavaScript, so math becomes
    # LaTeX and then an SVG image with the LaTeX as its alt text.
    text_ready = RenderedPage(
        title=rendered.title, html=_text_pipeline_html(rendered), lang=_lang(rendered),
    )
    html_doc = mathify_html(html_full_document(text_ready))
    # pdf_variant="pdf/ua-1" is what writes the structure tree; it has to be
    # a keyword argument.
    return HTML(string=html_doc, base_url=base_url).write_pdf(pdf_variant="pdf/ua-1")


READER_TEMPLATE = """<!doctype html>
<html lang=\"__RFLANG__\">
<head>
<meta charset=\"utf-8\">
<title>__RFTITLE__ | Reader</title>
<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">
<style>
:root {{ --bg: #fdf6e3; --fg: #1d1d1d; --accent: #0a5fb5; --focus: #ffeb99; }}
body {{ background: var(--bg); color: var(--fg); font-family: Georgia, serif;
       max-width: 42rem; margin: 0 auto; padding: 4rem 1.5rem 8rem;
       line-height: 1.8; font-size: 1.15rem; }}
body.dyslexia {{ font-family: 'OpenDyslexic','Comic Sans MS',sans-serif; letter-spacing: 0.04em; }}
body.dark {{ --bg: #1d1d1d; --fg: #f8f9fa; }}
h1, h2, h3 {{ font-family: system-ui, sans-serif; color: var(--accent); }}
img {{ max-width: 100%; height: auto; }}
.line-focus p, .line-focus li {{ opacity: 0.45; transition: opacity 200ms; }}
.line-focus p.is-current, .line-focus li.is-current {{ opacity: 1; background: var(--focus); padding: 0 0.25rem; }}
.toolbar {{ position: fixed; top: 0; left: 0; right: 0; background: rgba(255,255,255,0.96);
            border-bottom: 1px solid #ccc; padding: 0.5rem 1rem; display: flex; gap: 0.4rem;
            align-items: center; flex-wrap: wrap; z-index: 1000; }}
.toolbar button, .toolbar select {{ background: #fff; border: 1px solid #ccc; padding: 0.35rem 0.7rem;
            border-radius: 4px; cursor: pointer; font: inherit; }}
.toolbar button:hover {{ background: #f0f0f0; }}
.toolbar button[aria-pressed=\"true\"] {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
.toolbar .label {{ font-size: 0.8rem; color: #555; margin-right: 0.25rem; }}
.spacer {{ flex: 1; }}
body.dark .toolbar {{ background: rgba(40,40,40,0.96); color: #f8f9fa; }}
body.dark .toolbar button, body.dark .toolbar select {{ background: #2a2a2a; color: #f8f9fa; border-color: #555; }}
.dictionary-popup {{ position: absolute; background: #fff; border: 1px solid #888; border-radius: 6px;
            box-shadow: 0 4px 12px rgba(0,0,0,0.2); padding: 0.5rem 0.75rem; max-width: 22rem;
            font-size: 0.9rem; z-index: 2000; }}
</style>
</head>
<body>
<div class=\"toolbar\" role=\"toolbar\" aria-label=\"Reader controls\">
  <span class=\"label\">Read aloud</span>
  <button id=\"play\" aria-pressed=\"false\"><span aria-hidden=\"true\">▶</span> Play</button>
  <button id=\"stop\"><span aria-hidden=\"true\">■</span> Stop</button>
  <select id=\"voice\" aria-label=\"Voice\"></select>
  <select id=\"rate\" aria-label=\"Speed\">
    <option value=\"0.8\">0.8×</option><option value=\"1\" selected>1×</option>
    <option value=\"1.2\">1.2×</option><option value=\"1.5\">1.5×</option>
  </select>
  <span class=\"spacer\"></span>
  <span class=\"label\">Font</span>
  <button id=\"font-smaller\" aria-label=\"Smaller\">A−</button>
  <button id=\"font-larger\" aria-label=\"Larger\">A+</button>
  <button id=\"dyslexia\" aria-pressed=\"false\" title=\"Dyslexia-friendly font\">Dyslexia</button>
  <button id=\"dark\" aria-pressed=\"false\" title=\"Dark theme\">Dark</button>
  <button id=\"focus\" aria-pressed=\"false\" title=\"Highlight current line\">Focus</button>
</div>
<article id=\"content\">
__RFHEADING__
__RFBODY__
</article>
<script>
(function () {{
  var article = document.getElementById('content');
  var playBtn = document.getElementById('play');
  var stopBtn = document.getElementById('stop');
  var voiceSel = document.getElementById('voice');
  var rateSel = document.getElementById('rate');
  var smaller = document.getElementById('font-smaller');
  var larger = document.getElementById('font-larger');
  var dys = document.getElementById('dyslexia');
  var dark = document.getElementById('dark');
  var focusBtn = document.getElementById('focus');
  var synth = window.speechSynthesis;
  if (!synth) {{
    playBtn.disabled = true; stopBtn.disabled = true; voiceSel.disabled = true;
  }}

  function populateVoices() {{
    if (!synth) return;
    var voices = synth.getVoices() || [];
    voiceSel.innerHTML = '';
    voices.forEach(function (v, i) {{
      var opt = document.createElement('option');
      opt.value = String(i);
      opt.textContent = v.name + ' (' + v.lang + ')';
      if (v.default) opt.selected = true;
      voiceSel.appendChild(opt);
    }});
  }}
  populateVoices();
  if (synth) synth.onvoiceschanged = populateVoices;

  var paragraphs = Array.prototype.slice.call(article.querySelectorAll('p, li, h1, h2, h3, h4'));
  var idx = -1;
  var playing = false;

  function readNext() {{
    idx++;
    if (idx >= paragraphs.length) {{ stop(); return; }}
    var el = paragraphs[idx];
    paragraphs.forEach(function (p) {{ p.classList.remove('is-current'); }});
    el.classList.add('is-current');
    el.scrollIntoView({{ block: 'center', behavior: 'smooth' }});
    var utter = new SpeechSynthesisUtterance(el.textContent.trim());
    var voices = synth.getVoices() || [];
    var sel = voices[parseInt(voiceSel.value)];
    if (sel) utter.voice = sel;
    utter.rate = parseFloat(rateSel.value);
    utter.onend = function () {{ if (playing) readNext(); }};
    synth.speak(utter);
  }}
  function play() {{ playing = true; playBtn.setAttribute('aria-pressed', 'true'); readNext(); }}
  function stop() {{ playing = false; idx = -1; playBtn.setAttribute('aria-pressed', 'false');
                     synth && synth.cancel(); paragraphs.forEach(function (p) {{ p.classList.remove('is-current'); }}); }}

  playBtn.addEventListener('click', function () {{ if (!playing) play(); else stop(); }});
  stopBtn.addEventListener('click', stop);

  var size = 1.15;
  function setSize(s) {{ size = Math.max(0.7, Math.min(2.5, s)); document.body.style.fontSize = size + 'rem'; }}
  smaller.addEventListener('click', function () {{ setSize(size - 0.1); }});
  larger.addEventListener('click', function () {{ setSize(size + 0.1); }});

  dys.addEventListener('click', function () {{
    var on = document.body.classList.toggle('dyslexia');
    dys.setAttribute('aria-pressed', on ? 'true' : 'false');
  }});

  dark.addEventListener('click', function () {{
    var on = document.body.classList.toggle('dark');
    dark.setAttribute('aria-pressed', on ? 'true' : 'false');
  }});

  focusBtn.addEventListener('click', function () {{
    var on = document.body.classList.toggle('line-focus');
    focusBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
  }});

  // A definition for the selected word, from the Free Dictionary API.
  article.addEventListener('click', function (e) {{
    var sel = window.getSelection();
    var word = sel.toString().trim();
    if (!word || word.indexOf(' ') >= 0) return;
    var existing = document.querySelector('.dictionary-popup');
    if (existing) existing.remove();
    var pop = document.createElement('div');
    pop.className = 'dictionary-popup';
    pop.style.left = (e.pageX + 10) + 'px';
    pop.style.top = (e.pageY + 10) + 'px';
    pop.textContent = 'Looking up "' + word + '"…';
    document.body.appendChild(pop);
    fetch('https://api.dictionaryapi.dev/api/v2/entries/en/' + encodeURIComponent(word))
      .then(function (r) {{ return r.json(); }})
      .then(function (j) {{
        if (Array.isArray(j) && j[0] && j[0].meanings && j[0].meanings[0]) {{
          var m = j[0].meanings[0];
          var def = (m.definitions && m.definitions[0] && m.definitions[0].definition) || '(no definition)';
          // Text only: the word is the reader's selection and the definition
          // comes from a third party, so neither may become markup here.
          var strong = document.createElement('strong');
          strong.textContent = word;
          var em = document.createElement('em');
          em.textContent = '(' + (m.partOfSpeech || '') + ')';
          pop.textContent = '';
          pop.appendChild(strong);
          pop.appendChild(document.createTextNode(' '));
          pop.appendChild(em);
          pop.appendChild(document.createElement('br'));
          pop.appendChild(document.createTextNode(def));
        }} else {{
          pop.textContent = 'No definition found for "' + word + '".';
        }}
      }})
      .catch(function () {{ pop.textContent = 'Dictionary lookup failed.'; }});
    setTimeout(function () {{ pop.remove(); }}, 10000);
  }});
}})();
</script>
</body>
</html>
"""


def render_reader_html(rendered: RenderedPage) -> str:
    """A standalone reading page: read-aloud with the browser's own speech
    (voice and speed), line focus, text size, a dyslexia-friendly font, a
    dark theme, and a dictionary lookup on a selected word.
    """
    # The template doubles its own braces for str.format(), which is called
    # with no arguments only to undo that. The title and body go in with
    # str.replace(), since a document's braces (math, code) would break
    # format().
    title, heading = document_heading(rendered)
    page = READER_TEMPLATE.format()
    page = page.replace("__RFLANG__", _lang(rendered))
    page = page.replace("__RFTITLE__", _escape(title or "Document"))
    page = page.replace("__RFHEADING__", heading)
    page = page.replace("__RFBODY__", rendered.html or "")
    return page
