/*
 * Equalify Iris for Canvas: the overlay in Canvas Files and course pages.
 *
 * It marks PDFs in Files rows, module items and links to /files/<id> with a
 * dial. The dial opens the alternative formats menu. Instructors can also
 * edit the accessible HTML there, and a saved edit becomes the source of
 * every other format (Canvas page, tagged PDF, ePub, plain text, reader).
 */
(function () {
  "use strict";

  var SCRIPT = document.currentScript || (function () {
    var all = document.querySelectorAll('script[src*="/panorama.js"]');
    return all[all.length - 1] || null;
  })();
  var ORIGIN = (function () { if (!SCRIPT) return ""; try { return new URL(SCRIPT.src).origin; } catch (_) { return ""; } })();
  if (!ORIGIN) { console.warn("[iris] panorama.js could not tell where it was loaded from; not starting"); return; }
  // One overlay per page, however many loaders include this file (a theme
  // can carry an old loader and a new one at once while it moves from one
  // to the other): every copy would put its own dial on every link.
  if (window.__irisPanoramaLoaded) return;
  window.__irisPanoramaLoaded = true;

  var STATE = { courseId: null, userRole: null, scoresByFilename: null, csrfToken: null, oauth: null };
  // Files the connector converts: PDFs, as in the watcher.
  var CONVERTIBLE_EXT_RE = /\.pdf$/i;
  var FILE_HREF_RE = /\/files\/(\d+)(?:[\/?#"']|$)/;
  // The accessible-version link inside a published Canvas Page points at the
  // tool endpoint ``/canvas/panorama/alt/<job_id>/<fmt>``. Its dial shows the
  // score of the converted document, not of the source PDF.
  var ACCESSIBLE_HREF_RE = /\/canvas\/panorama\/alt\/([^\/?#]+)\//;
  // Colors meet WCAG 2.1 AA non-text contrast (3:1 against the row
  // background) and text contrast (4.5:1 against white) for the percentage
  // inside the dial.
  var COLORS = { "red": "#b00020", "amber": "#8a5500", "green": "#2e7d32",
                 "dark-green": "#155724", "unscanned": "#6b7280" };

  // The formats the menu lists, grouped by what a student does with them.
  // ``download`` formats are fetched and saved without leaving Canvas;
  // the others open in a new tab. Plain text and Markdown are served too
  // (/alt/<job>/txt and /markdown) but not listed.
  var FORMAT_GROUPS = [
    { id: "read",      label: "Read online" },
    { id: "document",  label: "Download" }
  ];
  var FORMATS = [
    { id: "html",      group: "read",     label: "Accessible HTML" },
    { id: "immersive", group: "read",     label: "Immersive Reader" },
    { id: "ocr",       group: "document", label: "Searchable PDF", download: true },
    { id: "epub",      group: "document", label: "ePub",           download: true }
  ];

  function getEnv() {
    var env = window.ENV || {};
    var cid = (env.COURSE && env.COURSE.id) || env.COURSE_ID || env.course_id;
    if (!cid && typeof env.context_asset_string === "string" && env.context_asset_string.indexOf("course_") === 0) {
      cid = env.context_asset_string.slice("course_".length);
    }
    if (!cid) { var m = location.pathname.match(/\/courses\/(\d+)/); if (m) cid = m[1]; }
    STATE.courseId = cid ? String(cid) : null;
    var roles = env.current_user_roles || [];
    STATE.userRole = (roles.indexOf("teacher") >= 0 || roles.indexOf("ta") >= 0 || roles.indexOf("admin") >= 0)
      ? "Instructor" : "Student";
  }

  async function loadScoresByFilename() {
    if (!STATE.courseId) return {};
    try {
      var r = await fetch(
        ORIGIN + "/canvas/panorama/scored_files?course_id=" + encodeURIComponent(STATE.courseId),
        // With the LTI cookie: drafts and documents still converting (the
        // hourglass) are shown only to course staff signed in to Equalify
        // Iris; everyone else gets published documents.
        { credentials: "include" }
      );
      if (!r.ok) return {};
      var data = await r.json();
      STATE.scoresByFilename = data.by_filename || {};
      return STATE.scoresByFilename;
    } catch (e) { console.warn("[iris] scored_files failed", e); return {}; }
  }

  // The session's CSRF token, which every change sends. Without a session
  // (401) changes fail and the overlay only reads.
  async function loadCsrfToken() {
    try {
      var r = await fetch(
        ORIGIN + "/canvas/panorama/csrf",
        { credentials: "include" }
      );
      if (!r.ok) { STATE.csrfToken = null; return null; }
      var data = await r.json();
      STATE.csrfToken = data.csrf_token || null;
      return STATE.csrfToken;
    } catch (e) {
      console.warn("[iris] csrf token fetch failed", e);
      STATE.csrfToken = null;
      return null;
    }
  }

  function csrfHeaders() {
    var h = { "Content-Type": "application/json" };
    if (STATE.csrfToken) h["X-CSRF-Token"] = STATE.csrfToken;
    return h;
  }

  // Consent and authorization status for the current LTI session. The LTI
  // launch is what enforces consent; this only lets the modal footer link to
  // the terms and prompt instructors who never launched the tool.
  async function loadConsentStatus() {
    try {
      var r = await fetch(
        ORIGIN + "/canvas/consent/status",
        { credentials: "include" }
      );
      if (!r.ok) { STATE.consent = { agreed: false, reason: "fetch_failed" }; return STATE.consent; }
      STATE.consent = await r.json();
      return STATE.consent;
    } catch (e) {
      console.warn("[iris] consent status fetch failed", e);
      STATE.consent = { agreed: false, reason: "network_error" };
      return STATE.consent;
    }
  }

  // Whether the instructor has authorized the connector in Canvas to read
  // their files and write pages (separate from accepting the disclaimer).
  // Without it the workers cannot act for them, so the menu asks for it.
  async function loadOAuthStatus() {
    try {
      var r = await fetch(
        ORIGIN + "/canvas/panorama/oauth_status",
        { credentials: "include" }
      );
      if (!r.ok) { STATE.oauth = { authorized: false, is_instructor: false, has_session: false }; return STATE.oauth; }
      STATE.oauth = await r.json();
      return STATE.oauth;
    } catch (e) {
      console.warn("[iris] oauth status fetch failed", e);
      STATE.oauth = { authorized: false, is_instructor: false, has_session: false };
      return STATE.oauth;
    }
  }

  // Canvas authorization in a popup, so the instructor stays on the page.
  // The callback's page messages back when it is done.
  function openAuthPopup() {
    var url = ORIGIN + "/canvas/oauth/authorize?popup=1";
    var w = 600, h = 720;
    var y = window.top.outerHeight ? Math.max(0, (window.top.outerHeight - h) / 2) : 80;
    var x = window.top.outerWidth ? Math.max(0, (window.top.outerWidth - w) / 2) : 80;
    var popup = window.open(
      url, "iris_authorize",
      "width=" + w + ",height=" + h + ",left=" + x + ",top=" + y + ",menubar=no,toolbar=no"
    );
    if (!popup) {
      // Popup blocked: open a new tab instead.
      window.open(url, "_blank", "noopener");
    }
    return popup;
  }

  // One-time listener: when the popup reports success, re-check status and
  // re-scan so badges/prompts update without a page reload.
  function _installOAuthMessageListener() {
    if (_installOAuthMessageListener._done) return;
    _installOAuthMessageListener._done = true;
    window.addEventListener("message", function (ev) {
      if (!ev || ev.origin !== ORIGIN) return;
      var d = ev.data;
      if (!d || d.type !== "iris-oauth" || !d.ok) return;
      loadOAuthStatus().then(function () {
        var banner = document.getElementById("iris-pn-auth-banner");
        if (banner && STATE.oauth && STATE.oauth.authorized) {
          banner.outerHTML = "";
        }
        try { scheduleScan(); } catch (_) {}
      });
    }, false);
  }

  function fmtConsentDate(epoch) {
    if (!epoch) return "";
    try {
      var d = new Date(epoch * 1000);
      return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
    } catch (_) { return ""; }
  }

  function cleanFilename(text) {
    if (!text) return "";
    // Canvas prefixes filenames in screen-reader spans by file type:
    // "PDF File <name>", "Doc File <name>", "Word File <name>", etc.
    // Strip any "<type> File " or plain "File " prefix so the cleaned
    // filename matches the API's by_filename keys exactly.
    return text.trim()
      .replace(/^(?:PDF|Word|Doc|Document|Excel|Spreadsheet|PowerPoint|Slide|Slides|Image|Audio|Video|Text|HTML|EPub)?\s*File\s+/i, "")
      .trim();
  }

  // Screen-reader-only spans often hold the file name with "PDF File" in
  // front, so a plain scan matches them and puts the dial in the checkbox
  // column instead of the name cell. This catches Instructure's class and
  // the common ``sr-only`` names.
  var _SR_ONLY_RE = /\b(screenReaderContent|sr-only|visually-?hidden)\b/;
  function _isScreenReaderOnly(el) {
    var cls = el.className;
    if (typeof cls !== "string") return false;
    return _SR_ONLY_RE.test(cls);
  }

  function findFileRows() {
    var rows = document.querySelectorAll('[data-testid="table-row"]');
    var out = [];
    for (var i = 0; i < rows.length; i++) {
      var row = rows[i];
      if (row.dataset.irisDecorated) continue;
      // The new Files page marks the name cell, so look there first, then
      // fall back to the whole row.
      var nameCell = row.querySelector('[data-testid="table-cell-name"]');
      var scanRoots = nameCell ? [nameCell, row] : [row];
      var filename = "";
      var filenameSpan = null;
      for (var r = 0; r < scanRoots.length && !filename; r++) {
        var spans = scanRoots[r].querySelectorAll("span");
        for (var j = 0; j < spans.length; j++) {
          // Only leaf spans hold the bare file name. Canvas puts the file
          // icon (whose SVG has a ``<title>PDF File</title>``) and the name
          // in one outer span, so its text reads "PDF FileNotes.pdf",
          // which ends in .pdf but matches no file.
          if (spans[j].children.length > 0) continue;
          if (_isScreenReaderOnly(spans[j])) continue;
          var t = cleanFilename(spans[j].textContent);
          if (CONVERTIBLE_EXT_RE.test(t)) {
            filename = t;
            filenameSpan = spans[j];
            break;
          }
        }
      }
      if (!filename) continue;
      out.push({ row: row, filename: filename, filenameSpan: filenameSpan, nameCell: nameCell });
    }
    return out;
  }

  function findModuleFiles() {
    var items = document.querySelectorAll(
      'li.context_module_item.type_file, li.context_module_item.File, li.context_module_item[class*="attachment"]'
    );
    var out = [];
    for (var i = 0; i < items.length; i++) {
      var item = items[i];
      if (item.dataset.irisDecorated) continue;
      var titleEl = item.querySelector('.ig-title, .item_name a, a.title');
      var filename = titleEl ? titleEl.textContent.trim() : item.textContent.trim().split(/\s{2,}/)[0];
      if (!filename || !CONVERTIBLE_EXT_RE.test(filename)) continue;
      out.push({ item: item, filename: filename, anchor: titleEl || item });
    }
    return out;
  }

  function findFileLinkAnchors() {
    // Links to files anywhere in Canvas's content.
    var out = [];
    var links = document.querySelectorAll('a[href*="/files/"]');
    for (var i = 0; i < links.length; i++) {
      var a = links[i];
      if (a.dataset.irisDecorated) continue;
      // A Files table row is decorated as a row (findFileRows).
      if (a.closest('[data-testid="table-row"]')) continue;
      var href = a.getAttribute("href") || "";
      var m = href.match(FILE_HREF_RE);
      if (!m) continue;
      if (/\/files\/folder\//.test(href)) continue;
      out.push({ anchor: a, fileId: m[1] });
    }

    // Iframe-embedded PDF previews. Canvas's WYSIWYG inserts iframes
    // pointing to ``/courses/.../files/<id>/preview`` for inline file
    // previews. These don't have an ``href`` like an anchor, so we
    // synthesize a placeholder anchor sibling that the rest of the
    // overlay can attach to.
    var iframeSelectors = [
      'iframe.preview_overlay',
      'iframe[src*="/files/"][src*="/preview"]',
      'iframe.preview_iframe',
    ];
    iframeSelectors.forEach(function (sel) {
      var frames = document.querySelectorAll(sel);
      for (var i = 0; i < frames.length; i++) {
        var f = frames[i];
        if (f.dataset.irisDecorated) continue;
        var src = f.getAttribute("src") || "";
        var m = src.match(FILE_HREF_RE);
        if (!m) continue;
        // Synthesize an anchor next to the iframe so the existing
        // button-attachment code path works unchanged.
        var anchor = document.createElement("a");
        anchor.href = src;
        anchor.style.display = "none";
        anchor.dataset.irisSynthesized = "1";
        f.parentNode.insertBefore(anchor, f);
        f.dataset.irisDecorated = "1";
        seen.add(anchor);
        out.push({ anchor: anchor, fileId: m[1], iframeHost: f });
      }
    });

    return out;
  }

  async function fetchScoresByFileId(fileIds) {
    if (!STATE.courseId || !fileIds.length) return {};
    var url = ORIGIN + "/canvas/panorama/score?course_id=" + encodeURIComponent(STATE.courseId)
            + "&file_ids=" + fileIds.join(",");
    var r = await fetch(url, { credentials: "include" });
    if (!r.ok) return {};
    var data = await r.json();
    return data.scores || {};
  }

  // Accessible-version links point at the tool endpoint
  // ``/canvas/panorama/alt/<job_id>/<fmt>``. Collect them so the link inside
  // a published Canvas Page shows the converted document's score.
  function findAccessibleLinks() {
    var links = document.querySelectorAll('a[href*="/canvas/panorama/alt/"]');
    var seen = new Set();
    var out = [];
    for (var i = 0; i < links.length; i++) {
      var a = links[i];
      if (a.dataset.irisDecorated || seen.has(a)) continue;
      // Only decorate links in Canvas's own content. The overlay's formats
      // menu, student prompt and editor are full of these links too, and
      // they must not get a dial. Everything the overlay draws has an
      // ``iris-pn-`` class, so skip anchors inside one.
      if (a.closest('[class*="iris-pn"]')) continue;
      var href = a.getAttribute("href") || "";
      var m = href.match(ACCESSIBLE_HREF_RE);
      if (!m) continue;
      seen.add(a);
      out.push({ anchor: a, jobId: decodeURIComponent(m[1]) });
    }
    return out;
  }

  async function fetchScoresByJobId(jobIds) {
    if (!jobIds.length) return {};
    var url = ORIGIN + "/canvas/panorama/score_by_job?job_ids=" + jobIds.map(encodeURIComponent).join(",");
    var r = await fetch(url, { credentials: "include" });
    if (!r.ok) return {};
    var data = await r.json();
    return data.scores || {};
  }

  // Local mirror of the backend severity buckets, for the rare case a
  // payload carries a score without its severity.
  function severityFor(score) {
    if (typeof score !== "number") return "unscanned";
    if (score >= 90) return "dark-green";
    if (score >= 67) return "green";
    if (score >= 33) return "amber";
    return "red";
  }

  // Does the accessible version have something an instructor should fix
  // or improve: an error or a warning on the automated checks? Items to
  // confirm by eye (an image marked decorative) don't count; the menu
  // lists them.
  function _needsWork(payload) {
    if (!payload || payload.status !== "scored" || typeof payload.score !== "number") return false;
    var c = payload.checks;
    return c ? !!(c.errors || c.warnings) : payload.score < 100;
  }

  var _CHECK_VIEW = { score: 100, label: "✓", color: COLORS.green, severity: "green" };

  function _scoreView(payload, note) {
    var sc = payload.score;
    var sev = payload.severity || severityFor(sc);
    return { score: sc, label: sc + "%", color: COLORS[sev] || COLORS.red, severity: sev,
             title: "Accessible version: " + sc + " out of 100 on the automated checks." + (note || "") + " Open the formats menu.",
             aria: "Accessible version scores " + sc + " out of 100 on the automated checks." + (note || "")
                   + " Open the alternative formats menu." };
  }

  // What the dial beside a file shows. It speaks for the accessible
  // version, the thing students get, not for the original file.
  //
  // Students get a dial only once the document is published (see
  // shouldDecorate), and it says one thing: there is an accessible version.
  // Instructors get what needs doing: review a draft, wait for a
  // conversion, look at a failure, or fix the accessible version (its
  // score, shown only when something needs fixing). A check means
  // published and passing.
  function dialView(payload) {
    var js = String(payload.job_status || "").toLowerCase();
    if (STATE.userRole !== "Instructor") {
      return Object.assign({}, _CHECK_VIEW, {
        title: "Accessible version available. Open the formats menu.",
        aria: "Accessible version available. Open the alternative formats menu." });
    }
    if (js === "awaiting_approval") {
      return { score: 0, label: "!", color: COLORS.amber, severity: "amber",
               title: "Privacy check: decide whether to send it to Iris.",
               aria: "The privacy check found personal information. Open the menu to decide whether to send this document to Iris." };
    }
    if (js === "awaiting_review") {
      return { score: 0, label: "!", color: COLORS.amber, severity: "amber",
               title: "Draft: review it and publish it for students.",
               aria: "Draft accessible version. Open the menu to review and publish it for students." };
    }
    if (js === "processing") {
      return { score: 0, label: "⧗", color: COLORS.unscanned, severity: "unscanned", busy: true,
               title: "Converting. Check back in a few minutes.",
               aria: "Converting. Check back in a few minutes." };
    }
    if (js === "failed" || js === "denied" || js === "rejected") {
      return { score: 0, label: "!", color: COLORS.red, severity: "red",
               title: "Conversion needs attention. Open the menu for details.",
               aria: "Conversion needs attention. Open the menu for details." };
    }
    if (js === "page_failed") {
      // The conversion finished but Canvas refused the page (usually a
      // missing Pages permission on the connected account): an action.
      return { score: 0, label: "!", color: COLORS.amber, severity: "amber",
               title: "The Canvas page couldn’t be created. Open the menu for details.",
               aria: "The Canvas page couldn't be created. Open the menu for details." };
    }
    if (_needsWork(payload)) return _scoreView(payload);
    if (js === "published") {
      var passes = payload.status === "scored" && typeof payload.score === "number";
      return Object.assign({}, _CHECK_VIEW, {
        title: passes ? "Published. The accessible version passes the automated checks." : "Published. Open the formats menu.",
        aria: (passes ? "Published. The accessible version passes the automated checks." : "Published.")
              + " Open the alternative formats menu." });
    }
    return { score: 0, label: "—", color: COLORS.unscanned, severity: "unscanned",
             title: "Open the formats menu.",
             aria: "Open the alternative formats menu." };
  }

  // The dial on the accessible version's own link, inside the published
  // Canvas page. Same rule: a check, or for instructors the score when the
  // accessible version needs fixing.
  function accessibleDialView(payload) {
    var js = String((payload && payload.job_status) || "").toLowerCase();
    if (js === "processing") {
      return { score: 0, label: "⧗", color: COLORS.unscanned, severity: "unscanned", busy: true,
               title: "Converting. Check back in a few minutes.",
               aria: "Converting. Check back in a few minutes." };
    }
    if (STATE.userRole === "Instructor" && _needsWork(payload)) return _scoreView(payload);
    return Object.assign({}, _CHECK_VIEW, {
      title: "Accessible version. Open the formats menu.",
      aria: "Accessible version. Open the alternative formats menu." });
  }

  // A published document's HTML version, as a plainly named link beside the
  // PDF for everyone: the HTML file in Files once the bridge has saved it,
  // the connector's copy until then.
  function makeHtmlLink(payload, filename) {
    var a = document.createElement("a");
    a.className = "iris-pn-html-link";
    a.dataset.irisDecorated = "1";  // not a file for the next scan to look up
    a.href = payload.html_file_url ||
      (ORIGIN + "/canvas/panorama/alt/" + encodeURIComponent(payload.job_id) + "/html");
    a.appendChild(document.createTextNode("Accessible HTML"));
    var more = document.createElement("span");
    more.className = "iris-pn-sr";
    more.textContent = " version of " + filename;
    a.appendChild(more);
    return a;
  }

  function isPublished(payload) {
    return !!payload && String(payload.job_status || "").toLowerCase() === "published";
  }

  // Only files Iris has converted or is converting get a dial: a link to
  // anything else would open an empty menu. Students see it once the
  // document is published, when they can open the formats.
  function shouldDecorate(payload) {
    if (!payload || !payload.job_id) return false;
    return STATE.userRole === "Instructor" || isPublished(payload);
  }

  // The dial's label: a number with a small "%", or one centered glyph
  // (—, …, !, ✓). ``sizes`` is {num, pct, single}, for the row dial and the
  // menu's larger one.
  function _dialTextSvg(label, color, sizes) {
    var s = sizes || { num: 14, pct: 7, single: 16 };
    var fam = "system-ui,-apple-system,Segoe UI,sans-serif";
    var pctMatch = String(label).match(/^(\d+)%$/);
    if (pctMatch) {
      var num = pctMatch[1];
      // Three digits get a slightly smaller font to fit inside the ring.
      var nfs = num.length >= 3 ? Math.max(s.num - 1, 10) : s.num;
      return (
        '<text x="18" y="21.5" text-anchor="middle" font-weight="700" font-family="' + fam + '" fill="' + color + '" letter-spacing="-0.4">' +
        '<tspan font-size="' + nfs + '">' + num + '</tspan>' +
        '<tspan font-size="' + s.pct + '" dy="-3" dx="0.5">%</tspan>' +
        '</text>'
      );
    }
    // One glyph, set a little lower so it looks centered.
    return (
      '<text class="iris-pn-glyph" x="18" y="22.5" text-anchor="middle" font-size="' + s.single + '" font-weight="700" font-family="' + fam + '" fill="' + color + '">' + label + '</text>'
    );
  }

  function makeDial(payload, filename, opts) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn._iris = { payload: payload, filename: filename, opts: opts };
    _paintDial(btn);
    btn.addEventListener("click", function (e) {
      e.preventDefault(); e.stopPropagation();
      openFormatsModal(payload, filename);
    });
    return btn;
  }

  // After Publish, Reject or Unpublish, every dial for that document says
  // its new state without a reload, and opens a menu that matches. Dials
  // are repainted in place, so the one that opened the menu still takes
  // focus back when it closes.
  var _STATUS_AFTER = { approve: "published", reject: "rejected", unpublish: "awaiting_review" };

  function _restatusDials(jobId, action) {
    var status = _STATUS_AFTER[action];
    if (!jobId || !status) return;
    var dials = document.querySelectorAll(".iris-pn-dial");
    for (var i = 0; i < dials.length; i++) {
      var bound = dials[i]._iris;
      if (!bound || bound.payload.job_id !== jobId) continue;
      bound.payload.job_status = status;
      _paintDial(dials[i]);
    }
  }

  function _paintDial(btn) {
    var bound = btn._iris;
    var payload = bound.payload, opts = bound.opts;
    var v = (opts && opts.accessible) ? accessibleDialView(payload) : dialView(payload);
    var score = v.score;
    var severity = v.severity;
    var color = v.color;
    var label = v.label;
    btn.className = "iris-pn-dial iris-pn-sev-" + severity + (v.busy ? " iris-pn-busy" : "");
    btn.title = v.title;
    btn.setAttribute("aria-label", v.aria);
    // r = 15.9155 makes the circumference 100, so stroke-dasharray takes the
    // percentage as it is.
    btn.innerHTML =
      '<svg viewBox="0 0 36 36" width="36" height="36" aria-hidden="true">' +
      '  <circle cx="18" cy="18" r="15.9155" fill="none" stroke="#eef0f3" stroke-width="2.6"/>' +
      (score > 0
        ? '  <circle cx="18" cy="18" r="15.9155" fill="none" stroke="' + color + '" stroke-width="2.6"' +
          '          stroke-dasharray="' + score + ' ' + (100 - score) + '" stroke-dashoffset="25"' +
          '          stroke-linecap="' + (score >= 100 ? 'butt' : 'round') + '" transform="rotate(-90 18 18)"/>'
        : '') +
      _dialTextSvg(label, color, { num: 14, pct: 7, single: 16 }) +
      '</svg>';
  }

  // Downloads go through fetch rather than a plain link: ``download`` is
  // ignored on a link to another site, which would take the Canvas tab away.
  // This keeps the person on the page, says what is being prepared (a
  // Searchable PDF can take a minute the first time), and explains a failure.
  var DOWNLOAD_EXT = { ocr: "pdf", epub: "epub" };

  function _say(statusEl, text) {
    if (!statusEl) return;
    statusEl.textContent = "";
    // A fresh node each time, so the same message twice is announced twice.
    setTimeout(function () { statusEl.textContent = text; }, 50);
  }

  function _downloadName(disposition, fallback) {
    if (!disposition) return fallback;
    var m = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(disposition);
    if (m) {
      try { return decodeURIComponent(m[1].trim()); } catch (e) { /* fall through */ }
    }
    m = /filename\s*=\s*"([^"]+)"/i.exec(disposition);
    return m ? m[1] : fallback;
  }

  function _wireDownload(el, url, fmt, filename, statusEl) {
    el.addEventListener("click", function (e) {
      // Open-in-new-tab and similar clicks keep the browser's own behavior.
      if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      e.preventDefault();
      if (el.getAttribute("aria-busy") === "true") return;
      var stem = String(filename || "document").replace(/\.[A-Za-z0-9]{1,5}$/, "");
      var fallback = stem + "." + (DOWNLOAD_EXT[fmt.id] || "bin");
      el.setAttribute("aria-busy", "true");
      el.classList.add("is-busy");
      var typeEl = el.querySelector(".iris-pn-format-type");
      var typeText = typeEl ? typeEl.textContent : "";
      if (typeEl) typeEl.textContent = "Preparing\u2026";
      _say(statusEl, "Preparing " + fmt.label + "\u2026");
      // With credentials: an instructor's draft preview needs the LTI
      // cookie. A published document needs none and works either way.
      fetch(url, { credentials: "include" })
        .then(function (r) {
          if (!r.ok) {
            return r.json().catch(function () { return {}; }).then(function (body) {
              var err = new Error(body && typeof body.detail === "string" ? body.detail : "");
              err.status = r.status;
              throw err;
            });
          }
          var name = _downloadName(r.headers.get("Content-Disposition"), fallback);
          return r.blob().then(function (blob) {
            var href = URL.createObjectURL(blob);
            var a = document.createElement("a");
            a.href = href;
            a.download = name;
            a.style.display = "none";
            document.body.appendChild(a);
            a.click();
            setTimeout(function () { URL.revokeObjectURL(href); a.remove(); }, 60000);
            _say(statusEl, fmt.label + " downloaded (" + name + ").");
          });
        })
        .catch(function (err) {
          console.warn("[iris] download failed", fmt.id, err);
          var status = err && err.status;
          // Two cases a plain navigation still handles: the request never got
          // an answer this page may read (a CORS or network failure), and an
          // instructor's draft refused because the browser kept the LTI
          // cookie out of a cross-site fetch (Safari does). A navigation is
          // first-party, and every download is an attachment, so the browser
          // saves it and Canvas stays put.
          if (!status || (status === 403 && STATE.userRole === "Instructor")) {
            _say(statusEl, "Downloading " + fmt.label + "…");
            window.location.href = url;
            return;
          }
          // 4xx details are written for people ("pending faculty review",
          // "under development"); anything else gets a plain sentence.
          var msg = (status < 500 && err.message)
            ? err.message
            : "It could not be prepared right now. Please try again in a few minutes.";
          _say(statusEl, fmt.label + ": " + msg);
        })
        .then(function () {
          el.removeAttribute("aria-busy");
          el.classList.remove("is-busy");
          if (typeEl) typeEl.textContent = typeText;
        });
    });
  }


  var FORMAT_TEXT = {
    html:      { desc: "A web page that works with screen readers, zoom and text-to-speech.", type: "Opens in a new tab", kind: "page" },
    immersive: { desc: "Reads aloud, with larger text, a dark theme and a reading line.", type: "Opens in a new tab", kind: "page" },
    ocr:       { desc: "The original pages, tagged for screen readers and search.", type: "PDF", kind: "file" },
    epub:      { desc: "An e-book for apps such as Apple Books and Thorium Reader.", type: "EPUB", kind: "file" }
  };

  function _isInstructor() { return STATE.userRole === "Instructor"; }

  function _previewSuffix(payload) {
    return (payload.job_status !== "published" && _isInstructor()) ? "?preview=1" : "";
  }

  function _altHref(payload, fmtId) {
    return ORIGIN + "/canvas/panorama/alt/" + encodeURIComponent(payload.job_id || "") + "/" + fmtId + _previewSuffix(payload);
  }

  // The accessible Canvas page, unless this IS that page.
  function _canvasPageLink(payload) {
    var href = _canvasPageHref(payload);
    if (!href) return "";
    try {
      if (new URL(href, location.href).pathname.replace(/\/$/, "") === location.pathname.replace(/\/$/, "")) return "";
    } catch (e) { /* show the link */ }
    return href;
  }

  function openFormatsModal(payload, filename) {
    var existing = document.getElementById("iris-pn-modal");
    if (existing) existing.remove();
    // The dial on a link inside a page passes the link's words ("Original
    // PDF"); the job knows the file's real name.
    var name = payload.file_name || filename || "Document";
    var instructor = _isInstructor();

    var overlay = document.createElement("div");
    overlay.id = "iris-pn-modal";
    overlay.className = "iris-pn-modal";

    var modal = document.createElement("div");
    modal.className = "iris-pn-modal-card";
    modal.setAttribute("role", "dialog");
    modal.setAttribute("aria-modal", "true");
    modal.setAttribute("aria-labelledby", "iris-pn-modal-title");
    modal.innerHTML =
      '<div class="iris-pn-modal-header">' +
      '  <div class="iris-pn-modal-titles">' +
      '    <h2 id="iris-pn-modal-title">' + esc(name) + '</h2>' +
      '    <p>Alternative formats' + (payload.edited && instructor ? ' <span class="iris-pn-edited">Edited by faculty</span>' : '') + '</p>' +
      '  </div>' +
      '  <button class="iris-pn-modal-close" type="button" aria-label="Close">' +
      '    <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false"><path d="M3.5 3.5l9 9m0-9l-9 9" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>' +
      '  </button>' +
      '</div>' +
      '<div class="iris-pn-modal-body">' +
        (instructor ? _renderAuthBanner() + _renderConsentBanner() : '') +
        (instructor ? _renderApprovalBar(payload) : '') +
        (instructor ? _renderChecks(payload) : _renderStudentPrimary(payload)) +
        '<section class="iris-pn-formats" aria-labelledby="iris-pn-formats-title">' +
        '  <h3 id="iris-pn-formats-title" class="iris-pn-section-title">' + (instructor ? 'Formats for students' : 'Other formats') + '</h3>' +
        '  <div class="iris-pn-modal-grid"></div>' +
        '</section>' +
      '</div>' +
      (instructor ? '<div class="iris-pn-modal-footer">' + _renderConsentFooter() + '</div>' : '');

    overlay.appendChild(modal);
    document.body.appendChild(overlay);

    // Keyboard handling for the modal: focus moves in, Tab stays inside,
    // Escape closes it, and focus returns to where it was.
    var previouslyFocused = document.activeElement;
    _wcagify_modal(overlay, modal, previouslyFocused);

    _buildFormats(modal.querySelector(".iris-pn-modal-grid"), payload, name);

    function close() { overlay.remove(); }
    overlay.addEventListener("click", function (e) { if (e.target === overlay) close(); });
    modal.querySelector(".iris-pn-modal-close").addEventListener("click", close);

    // "Authorize Iris" (instructors who haven't connected their Canvas
    // account). Opens the consent popup; the message listener refreshes
    // status on success.
    var authBtn = modal.querySelector(".iris-pn-auth-btn");
    if (authBtn) {
      authBtn.addEventListener("click", function (e) {
        e.preventDefault();
        _installOAuthMessageListener();
        openAuthPopup();
      });
    }

    // Re-check consent on open so the "Authorize Iris" notice disappears for
    // instructors who already accepted, including in another tab, and the
    // footer says when.
    if (instructor) {
      loadConsentStatus().then(function (c) {
        if (!c || !c.agreed) return;
        var cb = modal.querySelector("#iris-pn-consent-banner");
        if (cb) cb.remove();
        var ft = modal.querySelector(".iris-pn-modal-footer .iris-pn-footer-text");
        if (ft) ft.innerHTML = _consentAgreedText(c);
      }).catch(function () {});
    }

    // Publish / Reject / Unpublish, and the privacy decision.
    _wireApprovalActions(modal, payload, function () { close(); openFormatsModal(payload, filename); });

    var editBtn = modal.querySelector(".iris-pn-edit-btn");
    if (editBtn) {
      editBtn.addEventListener("click", function () {
        openHtmlEditor(payload, name);
      });
    }

    document.addEventListener("keydown", function escK(e) {
      if (e.key === "Escape") {
        var m = document.getElementById("iris-pn-modal");
        var ed = document.getElementById("iris-pn-editor");
        if (ed) ed.remove();
        else if (m) {
          m.remove();
          try { if (previouslyFocused && previouslyFocused.focus) previouslyFocused.focus(); } catch (_) { /* gone */ }
        }
        document.removeEventListener("keydown", escK);
      }
    });
  }

  // Students: the accessible version is the answer, so it comes first.
  function _renderStudentPrimary(payload) {
    if (!payload.job_id) return "";
    var href = _canvasPageLink(payload) || _altHref(payload, "html");
    return '<section class="iris-pn-student-cta">' +
      '  <a class="iris-pn-student-primary" href="' + esc(href) + '" target="_blank" rel="noopener">' +
      '    <span class="iris-pn-student-primary-text">Open the accessible version</span>' +
      '    <span class="iris-pn-student-primary-hint">Opens in a new tab</span>' +
      '  </a>' +
      '  <p class="iris-pn-student-note">Made for screen readers, zoom and text-to-speech. The original file is unchanged.</p>' +
      '</section>';
  }

  // The format list: what a student can open or download, grouped by what
  // they would do with it.
  function _buildFormats(grid, payload, name) {
    var available = payload.available_formats || ["html"];
    // A student's first button opens the accessible HTML when there is no
    // Canvas page to send them to; it needn't be listed again under it.
    var shown = (!_isInstructor() && !_canvasPageLink(payload)) ? ["html"] : [];
    var status = document.createElement("p");
    status.className = "iris-pn-fmt-status";
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    FORMAT_GROUPS.forEach(function (group) {
      var rows = [];
      FORMATS.filter(function (f) { return f.group === group.id; }).forEach(function (fmt) {
        if (shown.indexOf(fmt.id) >= 0) return;
        if (available.indexOf(fmt.id) < 0 || !payload.job_id) return;
        rows.push(_formatRow(fmt, payload, name, status));
      });
      if (!rows.length) return;
      var section = document.createElement("div");
      section.className = "iris-pn-fmt-group";
      var title = document.createElement("h4");
      title.className = "iris-pn-fmt-group-label";
      title.textContent = group.label;
      var list = document.createElement("ul");
      list.className = "iris-pn-fmt-list";
      rows.forEach(function (row) {
        var li = document.createElement("li");
        li.appendChild(row);
        list.appendChild(li);
      });
      section.appendChild(title);
      section.appendChild(list);
      grid.appendChild(section);
    });
    grid.appendChild(status);
  }

  function _formatRow(fmt, payload, name, statusEl) {
    var text = FORMAT_TEXT[fmt.id] || { desc: "", type: "", kind: "page" };
    var descId = "iris-pn-fmt-desc-" + fmt.id;
    var el = document.createElement("a");
    el.className = "iris-pn-format";
    el.innerHTML =
      '<span class="iris-pn-format-name">' + esc(fmt.label) + '</span>' +
      '<span class="iris-pn-format-type">' + esc(text.type) + '</span>' +
      '<span class="iris-pn-format-desc" id="' + descId + '">' + esc(text.desc) + '</span>';
    el.setAttribute("aria-describedby", descId);
    el.href = _altHref(payload, fmt.id);
    if (fmt.download) {
      el.setAttribute("aria-label", "Download " + fmt.label + " (" + text.type + ")");
      _wireDownload(el, el.href, fmt, name, statusEl);
    } else {
      el.target = "_blank";
      el.rel = "noopener";
      el.setAttribute("aria-label", fmt.label + ", opens in a new tab");
    }
    return el;
  }


  function _renderChecks(payload) {
    if (!payload.job_id) return "";
    return '<section class="iris-pn-checks" aria-label="Accessibility checks">' +
      _renderAccessibleCheck(payload) +
      '</section>';
  }

  var _SEVERITY_WORD = { error: "Fix", warning: "Improve", info: "Review" };

  function _renderAccessibleCheck(payload) {
    var scored = payload.status === "scored" && typeof payload.score === "number";
    var checks = payload.checks || null;
    var verdict, tone;
    if (!scored) {
      verdict = String(payload.job_status || "") === "processing" ? "Being converted" : "Not checked yet";
      tone = "muted";
    } else if (checks && !checks.errors && !checks.warnings) {
      verdict = "Passes the automated checks";
      tone = "good";
    } else if (checks) {
      var parts = [];
      if (checks.errors) parts.push(checks.errors + (checks.errors === 1 ? " problem" : " problems") + " to fix");
      if (checks.warnings) parts.push(checks.warnings + (checks.warnings === 1 ? " thing" : " things") + " to improve");
      verdict = parts.join(", ");
      verdict = verdict.charAt(0).toUpperCase() + verdict.slice(1);
      tone = checks.errors ? "problem" : "caution";
    } else {
      verdict = payload.score + " out of 100 on the automated checks";
      tone = payload.score >= 90 ? "good" : (payload.score >= 67 ? "caution" : "problem");
    }
    var items = (checks && checks.items) || [];
    var list = items.length
      ? '<ul class="iris-pn-check-items">' + items.slice(0, 4).map(function (it) {
          var sev = it.severity in _SEVERITY_WORD ? it.severity : "info";
          return '<li><span class="iris-pn-sev iris-pn-sev--' + sev + '">' + _SEVERITY_WORD[sev] + '</span> ' + esc(it.label) + '</li>';
        }).join("") + '</ul>'
      : "";
    var score = scored
      ? '<p class="iris-pn-check-note">Automated score: ' + payload.score + ' out of 100. Automated checks find structure problems; they can’t judge whether descriptions are right.</p>'
      : "";
    var page = _canvasPageLink(payload);
    var actions =
      '<div class="iris-pn-check-actions">' +
      (page ? '<a class="iris-pn-action" href="' + esc(page) + '" target="_blank" rel="noopener" aria-label="Open in Canvas, opens in a new tab">Open in Canvas</a>' : '') +
      '<button class="iris-pn-action iris-pn-edit-btn" type="button">Edit</button>' +
      '</div>';
    return '<div class="iris-pn-check iris-pn-check--accessible">' +
      '  <h3 class="iris-pn-section-title">Accessible version</h3>' +
      '  <p class="iris-pn-check-verdict is-' + tone + '">' + esc(verdict) + '</p>' +
      list + score + actions +
      '</div>';
  }

  // The HTML editor, with a live preview: loads /edit/{job_id}, saves with PUT.
  async function openHtmlEditor(payload, filename) {
    var jobId = payload.job_id;
    if (!jobId) return;
    var existing = document.getElementById("iris-pn-editor");
    if (existing) existing.remove();

    var overlay = document.createElement("div");
    overlay.id = "iris-pn-editor";
    overlay.className = "iris-pn-editor";
    overlay.innerHTML =
      '<div class="iris-pn-editor-card">' +
      '  <div class="iris-pn-editor-head">' +
      '    <div class="iris-pn-editor-titles">' +
      '      <h2>Edit Accessible HTML</h2>' +
      '      <p>' + esc(filename || "Document") + ' <span id="iris-pn-editor-state"></span></p>' +
      '    </div>' +
      '    <button class="iris-pn-editor-close" type="button" aria-label="Close">&times;</button>' +
      '  </div>' +
      '  <div class="iris-pn-editor-toolbar" role="toolbar" aria-label="Formatting">' +
      '    <button type="button" data-cmd="bold" title="Bold (Ctrl+B)"><b>B</b></button>' +
      '    <button type="button" data-cmd="italic" title="Italic (Ctrl+I)"><i>I</i></button>' +
      '    <button type="button" data-block="H2" title="Heading">H2</button>' +
      '    <button type="button" data-block="H3" title="Subheading">H3</button>' +
      '    <button type="button" data-block="P" title="Normal text" aria-label="Normal text">¶</button>' +
      '    <button type="button" data-cmd="insertUnorderedList" title="Bullet list">• List</button>' +
      '    <button type="button" data-cmd="insertOrderedList" title="Numbered list">1. List</button>' +
      '    <button type="button" data-act="link" title="Add a link">🔗 Link</button>' +
      '    <span class="iris-pn-editor-toolbar-sep"></span>' +
      '    <button type="button" data-act="images" class="iris-pn-editor-toggle" title="Add or fix image descriptions (alt text)">🖼 Image descriptions</button>' +
      '    <button type="button" data-act="toggle-source" class="iris-pn-editor-toggle" title="Switch between the visual editor and raw HTML">&lt;/&gt; HTML</button>' +
      '    <span class="iris-pn-editor-spacer"></span>' +
      '    <button type="button" data-act="revert" class="iris-pn-btn-secondary">Revert to auto</button>' +
      '    <button type="button" data-act="save" class="iris-pn-btn-primary">Save</button>' +
      '    <button type="button" data-act="publish" class="iris-pn-btn-publish" title="Save your edits and publish. Students in the course will see this accessible version.">✓ Publish</button>' +
      '  </div>' +
      '  <div class="iris-pn-editor-body">' +
      '    <div class="iris-pn-editor-visual" contenteditable="true" role="textbox" aria-multiline="true" aria-label="Document content. Type and format here." spellcheck="true"></div>' +
      '    <aside class="iris-pn-editor-alt" hidden aria-label="Image descriptions"></aside>' +
      '    <div class="iris-pn-editor-sourcewrap" hidden>' +
      '      <textarea class="iris-pn-editor-source" placeholder="Loading…" spellcheck="false"></textarea>' +
      '      <iframe class="iris-pn-editor-preview" title="Live preview"></iframe>' +
      '    </div>' +
      '  </div>' +
      '  <div class="iris-pn-editor-status"></div>' +
      '</div>';
    document.body.appendChild(overlay);

    var card = overlay.querySelector(".iris-pn-editor-card");
    var visual = card.querySelector(".iris-pn-editor-visual");
    var altPanel = card.querySelector(".iris-pn-editor-alt");
    var sourceWrap = card.querySelector(".iris-pn-editor-sourcewrap");
    var textarea = card.querySelector(".iris-pn-editor-source");
    var preview = card.querySelector(".iris-pn-editor-preview");
    var status = card.querySelector(".iris-pn-editor-status");
    var stateEl = card.querySelector("#iris-pn-editor-state");
    var sourceMode = false;   // false = visual (contenteditable), true = raw HTML
    var altOpen = false;

    function setStatus(msg, isErr) {
      status.textContent = msg;
      status.className = "iris-pn-editor-status" + (isErr ? " is-error" : "");
    }
    function close() { overlay.remove(); }
    card.querySelector(".iris-pn-editor-close").addEventListener("click", close);

    // The HTML we persist. In visual mode it's the contenteditable body
    // (minus our transient bookkeeping attributes); in source mode the
    // textarea is authoritative.
    function getHtml() {
      if (sourceMode) return textarea.value;
      var clone = visual.cloneNode(true);
      clone.querySelectorAll("[data-iris-img]").forEach(function (el) {
        el.removeAttribute("data-iris-img");
      });
      return clone.innerHTML;
    }
    function setHtml(html) {
      visual.innerHTML = html || "";
      textarea.value = html || "";
    }

    function refreshPreview() {
      var doc = preview.contentDocument;
      if (!doc) return;
      doc.open();
      doc.write(
        '<!doctype html><html><head><meta charset="utf-8">' +
        '<script async src="https://cdn.jsdelivr.net/npm/mathjax@3/es5/tex-mml-chtml.js"></script>' +
        '<style>body{font-family:Georgia,serif;max-width:42rem;margin:1.5rem auto;padding:0 1rem;line-height:1.6;}' +
        'img{max-width:100%;}table{border-collapse:collapse;width:100%;}th,td{border:1px solid #ccc;padding:0.4rem;}</style>' +
        '</head><body>' + textarea.value + '</body></html>'
      );
      doc.close();
    }

    // Switch between the visual editor and the raw-HTML pane (which keeps the
    // live MathJax preview for power users editing math/tables).
    function setSourceMode(on) {
      if (on === sourceMode) return;
      sourceMode = on;
      var btn = card.querySelector('[data-act="toggle-source"]');
      if (sourceMode) {
        textarea.value = getHtml();    // carry over the visual edits
        refreshPreview();
        visual.hidden = true; altPanel.hidden = true; sourceWrap.hidden = false;
        if (btn) { btn.classList.add("is-active"); btn.textContent = "✓ Visual editor"; }
      } else {
        visual.innerHTML = textarea.value;   // adopt raw edits back
        sourceWrap.hidden = true; visual.hidden = false;
        if (btn) { btn.classList.remove("is-active"); btn.innerHTML = "&lt;/&gt; HTML"; }
        if (altOpen) { buildAltPanel(); altPanel.hidden = false; }
      }
    }

    function toggleAlt() {
      // Alt editing is tied to the live visual DOM, so leave source mode first.
      if (sourceMode) setSourceMode(false);
      altOpen = !altOpen;
      var btn = card.querySelector('[data-act="images"]');
      if (altOpen) { buildAltPanel(); altPanel.hidden = false; if (btn) btn.classList.add("is-active"); }
      else { altPanel.hidden = true; if (btn) btn.classList.remove("is-active"); }
    }

    // Build the alt-text side panel from the images currently in the document.
    // Each row edits the matching <img>'s alt attribute live; empty alts are
    // flagged so faculty can see at a glance what still needs a description.
    function buildAltPanel() {
      var imgs = visual.querySelectorAll("img");
      if (!imgs.length) {
        altPanel.innerHTML = '<div class="iris-pn-alt-head"><h3>Image descriptions</h3>' +
          '<p>This document has no images.</p></div>';
        return;
      }
      var parts = ['<div class="iris-pn-alt-head"><h3>Image descriptions (alt text)</h3>' +
        '<p>Describe each image so screen-reader users get the same information. ' +
        'If an image is purely decorative, mark it decorative so screen readers skip it.</p></div>' +
        '<ul class="iris-pn-alt-list">'];
      Array.prototype.forEach.call(imgs, function (img, i) {
        img.setAttribute("data-iris-img", String(i));
        // A decorative image has role="presentation" and an empty alt, which
        // tells assistive technology to skip it.
        var deco = img.getAttribute("role") === "presentation" ||
                   img.getAttribute("aria-hidden") === "true";
        var alt = img.getAttribute("alt") || "";
        var missing = !deco && !alt.trim();
        var src = img.getAttribute("src") || "";
        parts.push(
          '<li class="iris-pn-alt-item' + (missing ? ' is-missing' : '') +
          (deco ? ' is-decorative' : '') + '">' +
          '<img class="iris-pn-alt-thumb" src="' + esc(src) + '" alt="" loading="lazy" />' +
          '<div class="iris-pn-alt-fields">' +
          '<label for="iris-pn-alt-' + i + '">Image ' + (i + 1) +
          (missing ? ' <span class="iris-pn-alt-flag">needs description</span>' : '') +
          (deco ? ' <span class="iris-pn-alt-deco-tag">decorative</span>' : '') + '</label>' +
          '<textarea id="iris-pn-alt-' + i + '" class="iris-pn-alt-input" data-img="' + i +
          '" rows="2" placeholder="Describe this image…"' + (deco ? ' disabled' : '') + '>' +
          esc(alt) + '</textarea>' +
          '<label class="iris-pn-alt-deco"><input type="checkbox" class="iris-pn-alt-deco-box" data-img="' +
          i + '"' + (deco ? ' checked' : '') + '> This image is decorative (skip for screen readers)</label>' +
          '</div></li>'
        );
      });
      parts.push('</ul>');
      altPanel.innerHTML = parts.join("");

      function imgFor(idx) { return visual.querySelector('img[data-iris-img="' + idx + '"]'); }

      altPanel.querySelectorAll(".iris-pn-alt-input").forEach(function (inp) {
        inp.addEventListener("input", function () {
          var target = imgFor(inp.getAttribute("data-img"));
          if (!target) return;
          target.setAttribute("alt", inp.value);
          var li = inp.closest(".iris-pn-alt-item");
          if (li && !li.classList.contains("is-decorative")) {
            li.classList.toggle("is-missing", !inp.value.trim());
            var flag = li.querySelector(".iris-pn-alt-flag");
            if (!inp.value.trim() && !flag) {
              var lbl = li.querySelector("label[for]");
              if (lbl) lbl.insertAdjacentHTML("beforeend", ' <span class="iris-pn-alt-flag">needs description</span>');
            } else if (inp.value.trim() && flag) {
              flag.remove();
            }
          }
          setStatus("Unsaved changes. Select Save or Publish.");
        });
      });

      altPanel.querySelectorAll(".iris-pn-alt-deco-box").forEach(function (box) {
        box.addEventListener("change", function () {
          var target = imgFor(box.getAttribute("data-img"));
          var li = box.closest(".iris-pn-alt-item");
          var inp = li ? li.querySelector(".iris-pn-alt-input") : null;
          var lbl = li ? li.querySelector("label[for]") : null;
          if (!target || !li) return;
          if (box.checked) {
            // Mark decorative: empty alt + presentation role, skip warnings.
            target.setAttribute("alt", "");
            target.setAttribute("role", "presentation");
            if (inp) { inp.value = ""; inp.disabled = true; }
            li.classList.remove("is-missing");
            li.classList.add("is-decorative");
            var f = li.querySelector(".iris-pn-alt-flag");
            if (f) f.remove();
            if (lbl && !li.querySelector(".iris-pn-alt-deco-tag")) {
              lbl.insertAdjacentHTML("beforeend", ' <span class="iris-pn-alt-deco-tag">decorative</span>');
            }
          } else {
            // No longer decorative: it needs a real description again.
            target.removeAttribute("role");
            if (inp) { inp.disabled = false; inp.focus(); }
            li.classList.remove("is-decorative");
            var t = li.querySelector(".iris-pn-alt-deco-tag");
            if (t) t.remove();
            li.classList.add("is-missing");
            if (lbl && !li.querySelector(".iris-pn-alt-flag")) {
              lbl.insertAdjacentHTML("beforeend", ' <span class="iris-pn-alt-flag">needs description</span>');
            }
          }
          setStatus("Unsaved changes. Select Save or Publish.");
        });
      });
    }

    // Toolbar. data-cmd → execCommand inline; data-block → formatBlock;
    // data-act → editor actions.
    var debouncePreview = null;
    textarea.addEventListener("input", function () {
      clearTimeout(debouncePreview);
      debouncePreview = setTimeout(refreshPreview, 300);
    });
    visual.addEventListener("input", function () {
      setStatus("Unsaved changes. Select Save or Publish.");
    });

    card.querySelector(".iris-pn-editor-toolbar").addEventListener("click", function (e) {
      var b = e.target.closest("button");
      if (!b) return;
      var cmd = b.getAttribute("data-cmd");
      var block = b.getAttribute("data-block");
      var act = b.getAttribute("data-act");
      if (cmd) {
        visual.focus();
        try { document.execCommand(cmd, false, null); } catch (_) {}
        return;
      }
      if (block) {
        visual.focus();
        try { document.execCommand("formatBlock", false, block); } catch (_) {}
        return;
      }
      if (act === "link") {
        var url = window.prompt("Link address (URL):", "https://");
        if (url) { visual.focus(); try { document.execCommand("createLink", false, url); } catch (_) {} }
        return;
      }
      if (act === "images") return toggleAlt();
      if (act === "toggle-source") return setSourceMode(!sourceMode);
      if (act === "save") return save();
      if (act === "revert") return revert();
      if (act === "publish") return publishFromEditor();
    });

    async function save() {
      setStatus("Saving…");
      try {
        var r = await fetch(ORIGIN + "/canvas/panorama/edit/" + encodeURIComponent(jobId), {
          method: "PUT",
          credentials: "include",
          headers: csrfHeaders(),
          body: JSON.stringify({ html: getHtml() })
        });
        if (!r.ok) throw new Error("HTTP " + r.status);
        var data = await r.json();
        setStatus(["Saved. Every format now uses your edit."].concat(data.warnings || []).join(" "));
        stateEl.textContent = data.edited ? " (edited)" : "";
      } catch (e) { setStatus("Save failed: " + e.message, true); }
    }
    async function revert() {
      if (!confirm("Discard your edits and revert to the auto-generated HTML?")) return;
      setStatus("Reverting…");
      try {
        await fetch(ORIGIN + "/canvas/panorama/edit/" + encodeURIComponent(jobId), {
          method: "DELETE", credentials: "include", headers: csrfHeaders()
        });
        await loadInitial();
        setStatus("Reverted.");
        stateEl.textContent = "";
      } catch (e) { setStatus("Revert failed: " + e.message, true); }
    }
    async function publishFromEditor() {
      setStatus("Saving and publishing…");
      try {
        // Save the current edits first, so the published version includes them.
        var sv = await fetch(ORIGIN + "/canvas/panorama/edit/" + encodeURIComponent(jobId), {
          method: "PUT", credentials: "include", headers: csrfHeaders(),
          body: JSON.stringify({ html: getHtml() })
        });
        if (!sv.ok) throw new Error("save HTTP " + sv.status);
        var sd = await sv.json();
        stateEl.textContent = sd.edited ? " (edited)" : "";
        // Then publish, which shows the accessible version to students and
        // publishes the Canvas Page.
        var pb = await fetch(ORIGIN + "/canvas/panorama/approve/" + encodeURIComponent(jobId), {
          method: "POST", credentials: "include", headers: csrfHeaders(),
          body: JSON.stringify({ comment: null })
        });
        var published = await pb.json().catch(function () { return {}; });
        if (!pb.ok) {
          var detail = published && published.detail;
          if (detail && typeof detail === "object") detail = detail.message || JSON.stringify(detail);
          throw new Error(detail || ("HTTP " + pb.status));
        }
        setStatus(["Published. Students can now open this accessible version."].concat(published.warnings || []).join(" "));
      } catch (e) { setStatus("Publish failed: " + (e && e.message ? e.message : e), true); }
    }

    async function loadInitial() {
      setStatus("Loading…");
      try {
        var r = await fetch(ORIGIN + "/canvas/panorama/edit/" + encodeURIComponent(jobId),
                            { credentials: "include" });
        var data = await r.json();
        setHtml(data.html || "");
        stateEl.textContent = data.edited ? " (edited)" : "";
        if (sourceMode) refreshPreview();
        if (altOpen) buildAltPanel();
        setStatus(data.edited ? "Loaded your saved edit." : "Loaded auto-generated HTML.");
      } catch (e) {
        setStatus("Could not load HTML: " + e.message, true);
      }
    }

    loadInitial();
  }

  function esc(s) {
    return String(s || "").replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[c];
    });
  }

  function injectStyles() {
    if (document.getElementById("iris-pn-styles")) return;
    var s = document.createElement("style");
    s.id = "iris-pn-styles";
    s.textContent = [
      ".iris-pn-wrap{display:inline-flex;align-items:center;font-family:system-ui,-apple-system,Segoe UI,sans-serif;}",
      ".iris-pn-html-link{margin-left:0.6rem;font-size:0.875rem;font-weight:600;text-decoration:underline;white-space:nowrap;}",
      ".iris-pn-sr{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap;border:0;}",
      // Older Files page: the dial sits at the right edge of the name cell
      // so it doesn't push the next column.
      ".iris-pn-wrap.iris-pn-cell{position:absolute !important;top:50% !important;right:0.5rem !important;transform:translateY(-50%) !important;margin:0 !important;z-index:5 !important;pointer-events:none !important;display:inline-block !important;width:auto !important;}",
      ".iris-pn-wrap.iris-pn-cell .iris-pn-dial{pointer-events:auto;}",
      // New Files page: the dial floats in the gap between Status and Actions,
      // level with the row's other icons, so it doesn't move the row's menu.
      ".iris-pn-wrap.iris-pn-actions{position:absolute !important;top:50% !important;left:0.5rem !important;transform:translate(-50%, -50%) !important;display:inline-flex !important;align-items:center !important;justify-content:center !important;margin:0 !important;z-index:5 !important;pointer-events:none !important;}",
      ".iris-pn-wrap.iris-pn-actions .iris-pn-dial{pointer-events:auto;}",
      ".iris-pn-dial{background:transparent;border:0;padding:0;margin:0;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;line-height:1;border-radius:50%;transition:transform 120ms,box-shadow 120ms;vertical-align:middle;}",
      ".iris-pn-dial:hover{transform:scale(1.08);box-shadow:0 0 0 4px rgba(0,0,0,0.05);}",
      ".iris-pn-dial:focus{outline:none;}",
      // A solid ring, 3:1 or more against any row (WCAG 2.1 SC 1.4.11).
      ".iris-pn-dial:focus-visible{box-shadow:0 0 0 2px #fff,0 0 0 4px #0a5fb5;}",
      // Canvas's own type (Lato) so the menu reads as part of the page; one
      // accent, an iris violet, for the actions and focus; status colors only
      // where they carry status. Every text color is at least 4.5:1 on its
      // background, and the tones pair a word with the color.
      ".iris-pn-modal{--pn-ink:#1c2733;--pn-slate:#4b5a6a;--pn-rule:#d9dfe5;--pn-wash:#f4f6f8;--pn-iris:#4c3fa0;--pn-iris-dark:#3b3082;--pn-iris-wash:#efedf9;--pn-good:#1b6e45;--pn-good-wash:#e6f2ec;--pn-caution:#8a5200;--pn-caution-wash:#fdf1dc;--pn-problem:#b42318;--pn-problem-wash:#fcebe9;" +
        "position:fixed;inset:0;background:rgba(28,39,51,0.55);display:flex;align-items:center;justify-content:center;padding:1rem;box-sizing:border-box;z-index:99999;" +
        "font:400 0.875rem/1.5 'Lato Extended',Lato,'Helvetica Neue',Helvetica,Arial,sans-serif;color:var(--pn-ink);}",
      ".iris-pn-modal *,.iris-pn-modal *::before,.iris-pn-modal *::after{box-sizing:border-box;}",
      ".iris-pn-modal-card{background:#fff;width:min(46rem,100%);max-height:calc(100vh - 2rem);border-radius:10px;box-shadow:0 20px 56px rgba(28,39,51,0.3);display:flex;flex-direction:column;overflow:hidden;}",
      // The header and footer set their whole box: they sit in Canvas's
      // page, whose own CSS can reach them.
      ".iris-pn-modal-header{flex:0 0 auto;position:static;display:flex;align-items:flex-start;justify-content:space-between;gap:1rem;height:auto;min-height:0;margin:0;padding:1.25rem 1.5rem 1rem;background:#fff;border:0;border-bottom:1px solid var(--pn-rule);box-shadow:none;}",
      ".iris-pn-modal-titles{min-width:0;}",
      ".iris-pn-modal-titles h2{margin:0;font-size:1.125rem;line-height:1.35;font-weight:700;color:var(--pn-ink);overflow-wrap:anywhere;}",
      ".iris-pn-modal-titles p{margin:0.15rem 0 0;color:var(--pn-slate);font-size:0.8125rem;}",
      ".iris-pn-edited{display:inline-block;margin-left:0.5rem;padding:0 0.45rem;border-radius:4px;background:var(--pn-iris-wash);color:var(--pn-iris);font-size:0.75rem;font-weight:700;}",
      ".iris-pn-modal-close{flex:0 0 auto;display:inline-flex;align-items:center;justify-content:center;width:2.25rem;height:2.25rem;margin:-0.35rem -0.5rem 0 0;border:0;border-radius:6px;background:transparent;color:var(--pn-slate);cursor:pointer;}",
      ".iris-pn-modal-close:hover{background:var(--pn-wash);color:var(--pn-ink);}",
      ".iris-pn-modal :focus-visible{outline:2px solid var(--pn-iris);outline-offset:2px;}",
      ".iris-pn-modal-body{flex:1 1 auto;min-height:0;overflow:auto;}",
      ".iris-pn-modal a.iris-pn-format,.iris-pn-modal a.iris-pn-format:hover,.iris-pn-modal a.iris-pn-action:hover,.iris-pn-modal a.iris-pn-student-primary:hover{text-decoration:none;}",
      ".iris-pn-section-title{margin:0 0 0.4rem;font-size:0.9375rem;line-height:1.3;font-weight:700;color:var(--pn-ink);}",
      ".iris-pn-notice{display:flex;align-items:center;gap:1rem;padding:0.85rem 1.5rem;background:var(--pn-caution-wash);border-bottom:1px solid var(--pn-rule);}",
      ".iris-pn-notice p{margin:0;flex:1;color:var(--pn-ink);}",
      ".iris-pn-approval-bar{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.75rem 1rem;padding:0.85rem 1.5rem;background:var(--pn-wash);border-bottom:1px solid var(--pn-rule);}",
      ".iris-pn-approval-left{display:flex;align-items:baseline;gap:0.6rem;flex:1 1 18rem;min-width:0;}",
      ".iris-pn-approval-msg{color:var(--pn-slate);}",
      ".iris-pn-approval-actions{display:flex;flex-wrap:wrap;gap:0.5rem;}",
      ".iris-pn-status-badge{flex:0 0 auto;display:inline-flex;align-items:center;gap:0.4rem;font-weight:700;color:var(--pn-ink);}",
      ".iris-pn-status-badge::before{content:'';width:0.6rem;height:0.6rem;border-radius:50%;background:currentColor;}",
      ".iris-pn-tone--good{color:var(--pn-good);}",
      ".iris-pn-tone--caution{color:var(--pn-caution);}",
      ".iris-pn-tone--problem{color:var(--pn-problem);}",
      ".iris-pn-tone--muted{color:var(--pn-slate);}",
      ".iris-pn-pii-bar{flex-direction:column;align-items:stretch;}",
      ".iris-pn-pii-controls{display:flex;flex-direction:column;gap:0.4rem;}",
      ".iris-pn-pii-label{font-weight:700;font-size:0.8125rem;}",
      ".iris-pn-pii-justification{width:100%;font:inherit;padding:0.45rem 0.55rem;border:1px solid #8a96a3;border-radius:6px;resize:vertical;}",
      // Buttons. Specific enough to stand apart from the editor's
      // !important button rules, which share the old class names.
      ".iris-pn-modal .iris-pn-action{display:inline-flex;align-items:center;justify-content:center;min-height:2.25rem;padding:0.4rem 0.9rem;border:1px solid #8a96a3;border-radius:6px;background:#fff;color:var(--pn-ink);font:inherit;font-weight:700;text-decoration:none;cursor:pointer;white-space:nowrap;}",
      ".iris-pn-modal .iris-pn-action:hover{background:var(--pn-wash);border-color:var(--pn-slate);}",
      ".iris-pn-modal .iris-pn-action--primary{background:var(--pn-iris);border-color:var(--pn-iris);color:#fff;}",
      ".iris-pn-modal .iris-pn-action--primary:hover{background:var(--pn-iris-dark);border-color:var(--pn-iris-dark);}",
      ".iris-pn-modal .iris-pn-action:disabled{opacity:0.6;cursor:wait;}",
      ".iris-pn-checks{border-bottom:1px solid var(--pn-rule);}",
      ".iris-pn-check{padding:1.1rem 1.5rem 1.25rem;}",
      ".iris-pn-check-verdict{margin:0 0 0.35rem;font-size:1rem;font-weight:700;line-height:1.35;}",
      ".iris-pn-check-verdict.is-good{color:var(--pn-good);}",
      ".iris-pn-check-verdict.is-caution{color:var(--pn-caution);}",
      ".iris-pn-check-verdict.is-problem{color:var(--pn-problem);}",
      ".iris-pn-check-verdict.is-muted{color:var(--pn-slate);}",
      ".iris-pn-check-items{list-style:none;margin:0 0 0.6rem;padding:0;display:flex;flex-direction:column;gap:0.3rem;}",
      ".iris-pn-sev{display:inline-block;min-width:3.6rem;margin-right:0.25rem;padding:0 0.35rem;border-radius:4px;font-size:0.75rem;font-weight:700;text-align:center;}",
      ".iris-pn-sev--error{background:var(--pn-problem-wash);color:var(--pn-problem);}",
      ".iris-pn-sev--warning{background:var(--pn-caution-wash);color:var(--pn-caution);}",
      ".iris-pn-sev--info{background:var(--pn-iris-wash);color:var(--pn-iris);}",
      ".iris-pn-check-note{margin:0 0 0.75rem;color:var(--pn-slate);font-size:0.8125rem;}",
      ".iris-pn-check-actions{display:flex;flex-wrap:wrap;gap:0.5rem;}",
      ".iris-pn-formats{padding:1.1rem 1.5rem 1.25rem;}",
      ".iris-pn-modal-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0.75rem 1.5rem;}",
      ".iris-pn-fmt-group-label{margin:0 0 0.25rem;font-size:0.8125rem;font-weight:700;color:var(--pn-slate);}",
      ".iris-pn-fmt-list{list-style:none;margin:0;padding:0;}",
      ".iris-pn-format{display:grid;grid-template-columns:1fr auto;gap:0 0.75rem;margin:0 -0.6rem;padding:0.5rem 0.6rem;border-radius:6px;color:var(--pn-ink);text-decoration:none;}",
      ".iris-pn-format:hover{background:var(--pn-iris-wash);}",
      ".iris-pn-format-name{font-weight:700;color:var(--pn-iris);text-decoration:underline;text-decoration-thickness:1px;text-underline-offset:0.18em;}",
      ".iris-pn-format-type{color:var(--pn-slate);font-size:0.75rem;align-self:center;white-space:nowrap;}",
      ".iris-pn-format-desc{grid-column:1 / -1;color:var(--pn-slate);font-size:0.8125rem;}",
      ".iris-pn-format.is-busy{cursor:progress;}",
      ".iris-pn-fmt-status{grid-column:1 / -1;margin:0;min-height:1.25em;font-weight:700;color:var(--pn-ink);}",
      ".iris-pn-fmt-status:empty{display:none;}",
      ".iris-pn-student-cta{padding:1.25rem 1.5rem 0.25rem;}",
      ".iris-pn-student-primary{display:flex;align-items:baseline;justify-content:space-between;gap:1rem;padding:0.85rem 1.1rem;border-radius:8px;background:var(--pn-iris);color:#fff;text-decoration:none;}",
      ".iris-pn-student-primary:hover{background:var(--pn-iris-dark);}",
      ".iris-pn-student-primary-text{font-size:1rem;font-weight:700;}",
      ".iris-pn-student-primary-hint{font-size:0.8125rem;opacity:0.9;}",
      ".iris-pn-student-note{margin:0.5rem 0 0;color:var(--pn-slate);font-size:0.8125rem;}",
      ".iris-pn-modal-footer{flex:0 0 auto;position:static;height:auto;margin:0;padding:0.75rem 1.5rem;border:0;border-top:1px solid var(--pn-rule);background:var(--pn-wash);}",
      ".iris-pn-footer-text{margin:0;color:var(--pn-slate);font-size:0.8125rem;}",
      ".iris-pn-footer-text a{color:var(--pn-iris);}",
      "@media (max-width:40rem){.iris-pn-modal-grid{grid-template-columns:1fr;}.iris-pn-modal{padding:0.5rem;}.iris-pn-modal-card{max-height:calc(100vh - 1rem);}}",
      "@media (prefers-reduced-motion:reduce){.iris-pn-modal *{transition:none !important;}}",
      // A converting document's hourglass turns three times when its dial is
      // drawn (4.5 s, inside WCAG 2.2.2's five seconds), then rests. With
      // reduced motion asked for, it never moves.
      "@keyframes iris-pn-turn{0%,55%{transform:rotate(0deg);}100%{transform:rotate(180deg);}}",
      ".iris-pn-busy .iris-pn-glyph{transform-box:fill-box;transform-origin:center;animation:iris-pn-turn 1.5s ease-in-out 3;}",
      "@media (prefers-reduced-motion:reduce){.iris-pn-busy .iris-pn-glyph{animation:none;}}",
      ".iris-pn-editor{position:fixed;inset:0;background:rgba(15,20,30,0.6);display:flex;align-items:center;justify-content:center;z-index:100000;font:14px system-ui,sans-serif;}",
      ".iris-pn-editor-card{background:#fff;width:min(72rem,95vw);height:min(86vh,52rem);border-radius:10px;display:flex;flex-direction:column;box-shadow:0 30px 80px rgba(0,0,0,0.3);overflow:hidden;}",
      ".iris-pn-editor-card .iris-pn-editor-head{display:flex;align-items:flex-start;justify-content:space-between;padding:1rem 1.25rem 0.5rem;border-bottom:1px solid #ececec;flex-wrap:wrap;}",
      ".iris-pn-editor-card .iris-pn-editor-head h2{margin:0;font-size:1.05rem;}",
      ".iris-pn-editor-card .iris-pn-editor-head p{margin:0.15rem 0 0;color:#666;font-size:0.85rem;}",
      ".iris-pn-editor-titles{display:flex;flex-direction:column;gap:0.1rem;min-width:0;flex:1;}",
      ".iris-pn-editor-close{background:none;border:0;font-size:1.5rem;cursor:pointer;color:#666;line-height:1;padding:0;margin-left:1rem;}",
      ".iris-pn-editor-toolbar{display:flex;align-items:center;gap:0.35rem;padding:0.55rem 1.25rem;border-bottom:1px solid #ececec;background:#fafafa;}",
      ".iris-pn-editor-toolbar button{background:#fff;border:1px solid #d6d8db;padding:0.35rem 0.6rem;border-radius:5px;cursor:pointer;font-weight:600;color:#1d1d1d;}",
      ".iris-pn-editor-toolbar button:hover{background:#f0f0f0;}",
      ".iris-pn-editor-toolbar-sep{flex:0 0 auto;width:1px;height:1.4rem;background:#d6d8db;margin:0 0.5rem;}",
      ".iris-pn-editor-spacer{flex:1;}",
      ".iris-pn-btn-primary{background:#0a5fb5 !important;color:#fff !important;border-color:#0a5fb5 !important;}",
      ".iris-pn-btn-primary:hover{background:#084a91 !important;}",
      ".iris-pn-btn-secondary{color:#a00 !important;}",
      ".iris-pn-btn-publish{background:#2e7d32 !important;color:#fff !important;border-color:#2e7d32 !important;}",
      ".iris-pn-btn-publish:hover{background:#256527 !important;}",
      ".iris-pn-editor-toggle.is-active{background:#e3edf7 !important;border-color:#0a5fb5 !important;color:#0a5fb5 !important;}",
      // Body is a flex row: the visual editor flexes to fill, the alt panel is
      // a fixed right rail when open, and the source/preview pane (a 2-col
      // grid) replaces the visual editor when "HTML" is toggled.
      ".iris-pn-editor-body{display:flex;flex:1;min-height:0;}",
      ".iris-pn-editor-visual{flex:1;min-width:0;overflow:auto;padding:1.5rem 1.75rem;background:#fff;color:#1d1d1d;font-family:Georgia,'Times New Roman',serif;font-size:1rem;line-height:1.65;outline:none;}",
      ".iris-pn-editor-visual:focus{box-shadow:inset 0 0 0 2px rgba(10,95,181,0.18);}",
      ".iris-pn-editor-visual h1,.iris-pn-editor-visual h2,.iris-pn-editor-visual h3{font-family:system-ui,-apple-system,Segoe UI,sans-serif;line-height:1.25;margin:1.1em 0 0.4em;}",
      ".iris-pn-editor-visual p{margin:0 0 0.8em;}",
      ".iris-pn-editor-visual img{max-width:100%;height:auto;}",
      ".iris-pn-editor-visual table{border-collapse:collapse;width:100%;}",
      ".iris-pn-editor-visual th,.iris-pn-editor-visual td{border:1px solid #ccc;padding:0.4rem;}",
      // Outline images that still have no alt text, unless they are marked
      // decorative (role=presentation).
      ".iris-pn-editor-visual img:not([alt]):not([role='presentation']),.iris-pn-editor-visual img[alt='']:not([role='presentation']){outline:2px dashed #cc7a00;outline-offset:2px;}",
      ".iris-pn-editor-alt{flex:0 0 21rem;overflow:auto;border-left:1px solid #ececec;background:#fafafa;padding:1rem 1.1rem;}",
      ".iris-pn-alt-head h3{margin:0 0 0.25rem;font-size:0.95rem;}",
      ".iris-pn-alt-head p{margin:0 0 0.85rem;font-size:0.8rem;color:#5b6573;line-height:1.45;}",
      ".iris-pn-alt-list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:0.7rem;}",
      ".iris-pn-alt-item{display:flex;gap:0.6rem;padding:0.55rem;border:1px solid #e6e6e6;border-radius:7px;background:#fff;}",
      ".iris-pn-alt-item.is-missing{border-color:#cc7a00;background:#fff8ee;}",
      ".iris-pn-alt-thumb{flex:0 0 3rem;width:3rem;height:3rem;object-fit:cover;border-radius:4px;background:#eee;border:1px solid #e0e0e0;}",
      ".iris-pn-alt-fields{flex:1;min-width:0;display:flex;flex-direction:column;gap:0.3rem;}",
      ".iris-pn-alt-fields label{font-size:0.78rem;font-weight:600;color:#1d1d1d;}",
      ".iris-pn-alt-flag{color:#cc7a00;font-weight:700;text-transform:uppercase;font-size:0.66rem;letter-spacing:0.02em;}",
      ".iris-pn-alt-input{width:100%;box-sizing:border-box;border:1px solid #d6d8db;border-radius:5px;padding:0.4rem;font:inherit;font-size:0.82rem;resize:vertical;}",
      ".iris-pn-alt-input:focus{outline:none;border-color:#0a5fb5;box-shadow:0 0 0 1px #0a5fb5;}",
      ".iris-pn-alt-input:disabled{background:#f0f0f0;color:#9aa0a6;cursor:not-allowed;}",
      ".iris-pn-alt-item.is-decorative{border-color:#c9d3df;background:#f4f7fb;}",
      ".iris-pn-alt-deco-tag{color:#5b6573;font-weight:700;text-transform:uppercase;font-size:0.66rem;letter-spacing:0.02em;}",
      ".iris-pn-alt-deco{display:flex;align-items:center;gap:0.35rem;font-size:0.75rem;color:#5b6573;font-weight:500;cursor:pointer;}",
      ".iris-pn-alt-deco input{margin:0;flex:0 0 auto;}",
      ".iris-pn-editor-sourcewrap{flex:1;display:grid;grid-template-columns:1fr 1fr;min-height:0;}",
      // The class-level display rules above override the plain ``hidden``
      // attribute's display:none, which left all three panes visible at once.
      // This higher-specificity rule restores hiding for the toggled panes.
      ".iris-pn-editor-visual[hidden],.iris-pn-editor-alt[hidden],.iris-pn-editor-sourcewrap[hidden]{display:none !important;}",
      ".iris-pn-editor-source{box-sizing:border-box;width:100%;height:100%;border:0;padding:1rem 1.25rem;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:0.85rem;line-height:1.55;letter-spacing:0.01em;tab-size:2;white-space:pre-wrap;resize:none;background:#f8f9fa;color:#1d1d1d;outline:none;border-right:1px solid #ececec;}",
      ".iris-pn-editor-preview{box-sizing:border-box;width:100%;height:100%;border:0;}",
      ".iris-pn-editor-status{padding:0.55rem 1.25rem;border-top:1px solid #ececec;background:#fafafa;color:#444;font-size:0.83rem;}",
      ".iris-pn-editor-status.is-error{color:#b00020;background:#fff0f0;}",
      ".iris-pn-btn-primary{background:#2e7d32;color:#fff;border:none;padding:0.4rem 0.9rem;border-radius:5px;font-weight:600;cursor:pointer;font:inherit;}",
      ".iris-pn-btn-primary:hover{background:#256527;}",
      ".iris-pn-btn-primary:disabled{background:#9ec5a0;cursor:wait;}",
      ".iris-pn-btn-secondary{background:#fff;color:#1a2233;border:1px solid #c8cfd9;padding:0.4rem 0.9rem;border-radius:5px;cursor:pointer;font:inherit;}",
      ".iris-pn-btn-secondary:hover{background:#f4f7fb;border-color:#a4b0c1;}"
    ].join("\n");
    document.head.appendChild(s);
  }

  function _renderAuthBanner() {
    var o = STATE.oauth;
    if (!o || o.authorized) return "";
    if (!o.is_instructor && STATE.userRole !== "Instructor") return "";
    // With no session here (none yet today, or a browser that keeps this
    // tool's cookie out of Canvas pages) the overlay can't tell whether this
    // instructor connected Iris or accepted its disclaimer, so it asks for
    // neither: it says how to sign in.
    if (!o.has_session) {
      return '<section id="iris-pn-auth-banner" class="iris-pn-notice" role="status">' +
             '  <p>To publish or edit from Files, open Equalify Iris in the course navigation first. That signs you in here for the next 8 hours.</p>' +
             '</section>';
    }
    return '<section id="iris-pn-auth-banner" class="iris-pn-notice" role="status">' +
           '  <p>Connect Iris to your Canvas account so it can read your course files and publish accessible pages. New uploads aren’t converted until you do.</p>' +
           '  <button class="iris-pn-action iris-pn-action--primary iris-pn-auth-btn" type="button">Authorize Iris</button>' +
           '</section>';
  }

  function _renderConsentBanner() {
    var c = STATE.consent || { agreed: false, reason: "unknown" };
    if (c.agreed) return "";
    // Only when the server says this instructor hasn't accepted the current
    // version. Without a session it can't say (see _renderAuthBanner).
    if (c.reason !== "never_consented" && c.reason !== "version_changed") return "";
    // Students never see this; only instructors start conversions.
    if (STATE.userRole !== "Instructor") return "";
    var msg = c.reason === "version_changed"
      ? "The Iris disclaimer has changed. Accept it again to keep converting documents."
      : "Accept the Iris disclaimer before Iris converts documents in your courses.";
    return '<section id="iris-pn-consent-banner" class="iris-pn-notice" role="status">' +
           '  <p>' + esc(msg) + '</p>' +
           '  <a class="iris-pn-action iris-pn-action--primary" href="' + ORIGIN + '/canvas/consent" target="_blank" rel="noopener">Read and accept</a>' +
           '</section>';
  }

  function _consentAgreedText(c) {
    var when = fmtConsentDate(c.agreed_at);
    return 'You accepted the Iris disclaimer' + (when ? ' on ' + esc(when) : '') + '. ' +
           '<a href="' + ORIGIN + '/canvas/consent" target="_blank" rel="noopener">Read it again</a>';
  }

  // The footer line: instructors always know whether Iris may process
  // their documents. Informational, not nagging.
  function _renderConsentFooter() {
    var c = STATE.consent || { agreed: false, reason: "unknown" };
    var text = c.agreed
      ? _consentAgreedText(c)
      : 'Iris converts documents only after you accept its disclaimer. ' +
        '<a href="' + ORIGIN + '/canvas/consent" target="_blank" rel="noopener">Read the disclaimer</a>';
    return '<p class="iris-pn-footer-text">' + text + '</p>';
  }

  // A job's Canvas page as an address that opens: a bare slug such as
  // "my-page" becomes .../courses/<id>/pages/my-page.
  function _canvasPageHref(payload) {
    var u = (payload.canvas_page_url || "").trim();
    if (!u) return "";
    if (/^https?:\/\//i.test(u)) return u;          // already a full URL
    var slug = u.replace(/^\/+/, "");
    if (slug.indexOf("pages/") === 0) slug = slug.slice(6);
    var course = encodeURIComponent(STATE.courseId || "");
    return location.origin + "/courses/" + course + "/pages/" + slug;
  }

  // Where the document stands, and what the instructor can do about it.
  // A status word with its tone, one sentence, and the actions. The
  // buttons carry ``data-action`` (see _wireApprovalActions).
  var _STATUS = {
    published:         { word: "Published",       tone: "good",    msg: "Students can open the accessible version and every format below." },
    awaiting_review:   { word: "Draft",           tone: "caution", msg: "Students can’t see it until you publish." },
    rejected:          { word: "Rejected",        tone: "problem", msg: "Hidden from students." },
    page_failed:       { word: "Draft",           tone: "caution", msg: "The Canvas page couldn’t be created. Authorize Iris again, then publish." },
    processing:        { word: "Converting",      tone: "muted",   msg: "Iris is converting this file. Check back in a few minutes." },
    failed:            { word: "Needs attention", tone: "problem", msg: "The conversion didn’t finish." },
    denied:            { word: "Not sent",        tone: "problem", msg: "An instructor chose not to send this document to Iris after the privacy check. Try again on the Equalify Iris page to decide again." }
  };

  function _statusChip(word, tone) {
    return '<span class="iris-pn-status-badge iris-pn-tone--' + tone + '">' + esc(word) + '</span>';
  }

  // "3 Social Security numbers on page 2 and a list of 24 email addresses
  // on pages 1, 2": what the privacy check found, never the values.
  function _privacyFound(payload) {
    var found = (payload.privacy && payload.privacy.findings) || [];
    var parts = found.map(function (f) {
      var pages = f.pages || [];
      var where = pages.length ? " on " + (pages.length === 1 ? "page " : "pages ") + pages.slice(0, 10).join(", ") : "";
      return (f.label || f.kind) + (f.count > 1 ? " (" + f.count + ")" : "") + where;
    });
    if (!parts.length) return "personal information";
    if (parts.length === 1) return parts[0];
    return parts.slice(0, -1).join(", ") + " and " + parts[parts.length - 1];
  }

  function _renderApprovalBar(payload) {
    if (!payload.job_id) return "";
    var status = payload.job_status || "awaiting_review";
    var isInstructor = STATE.userRole === "Instructor";

    // Held by the privacy check: nothing has been sent to Iris yet.
    if (status === "awaiting_approval") {
      if (!isInstructor) {
        return '<section class="iris-pn-approval-bar" data-status="awaiting_approval">' +
               '  <div class="iris-pn-approval-left">' + _statusChip("Privacy check", "caution") +
               '    <span class="iris-pn-approval-msg">Your instructor is reviewing this document.</span>' +
               '  </div>' +
               '</section>';
      }
      return '<section class="iris-pn-approval-bar iris-pn-pii-bar" data-status="awaiting_approval">' +
             '  <div class="iris-pn-approval-left">' + _statusChip("Privacy check", "caution") +
             '    <span class="iris-pn-approval-msg">This document was not sent to Iris because the privacy check found ' +
                 esc(_privacyFound(payload)) + '. Approve to send it, or deny to keep it from Iris. Your decision and reason are logged.</span>' +
             '  </div>' +
             '  <div class="iris-pn-pii-controls">' +
             '    <label class="iris-pn-pii-label" for="iris-pn-pii-why">Reason for your decision</label>' +
             '    <textarea id="iris-pn-pii-why" class="iris-pn-pii-justification" rows="2" maxlength="1000"></textarea>' +
             '    <div class="iris-pn-approval-actions">' +
             '      <button class="iris-pn-action iris-pn-action--primary" type="button" data-action="pii_approve">Approve and send to Iris</button>' +
             '      <button class="iris-pn-action" type="button" data-action="pii_deny">Deny</button>' +
             '    </div>' +
             '  </div>' +
             '</section>';
    }

    var s = _STATUS[status] || _STATUS.awaiting_review;
    var msg = s.msg;
    if ((status === "failed" || status === "denied") && payload.error) msg = String(payload.error);
    var buttons = "";
    if (isInstructor) {
      if (status === "awaiting_review" || status === "rejected" || status === "page_failed") {
        buttons = '<button class="iris-pn-action iris-pn-action--primary iris-pn-approve-btn" type="button" data-action="approve">Publish</button>' +
                  (status === "awaiting_review" ? '<button class="iris-pn-action iris-pn-reject-btn" type="button" data-action="reject">Reject</button>' : '');
      } else if (status === "published") {
        // Unpublish hides the formats and the Canvas page.
        buttons = '<button class="iris-pn-action iris-pn-unpublish-btn" type="button" data-action="unpublish">Unpublish</button>';
      }
    }
    return '<section class="iris-pn-approval-bar" data-status="' + esc(status) + '">' +
           '  <div class="iris-pn-approval-left">' + _statusChip(s.word, s.tone) +
           '    <span class="iris-pn-approval-msg">' + esc(msg) + '</span>' +
           '  </div>' +
           '  <div class="iris-pn-approval-actions">' + buttons + '</div>' +
           '</section>';
  }

  // Focus and keyboard handling so the modals meet WCAG 2.1 AA:
  //  - 2.1.2 No Keyboard Trap (Escape always closes)
  //  - 2.4.3 Focus Order (Tab cycles through interactive elements
  //    inside the modal; Shift+Tab cycles backwards)
  //  - 2.4.7 Focus Visible (we don't suppress default focus rings)
  //  - 4.1.2 Name/Role/Value (modal has role+aria-modal+aria-label)
  function _wcagify_modal(overlay, modal, previouslyFocused) {
    if (modal.getAttribute("role") !== "dialog") {
      modal.setAttribute("role", "dialog");
    }
    modal.setAttribute("aria-modal", "true");
    if (!modal.getAttribute("aria-label") && !modal.getAttribute("aria-labelledby")) {
      modal.setAttribute("aria-label", "Alternative Formats Menu");
    }

    function focusableNodes() {
      return Array.prototype.slice.call(modal.querySelectorAll(
        'a[href], button:not([disabled]), input:not([disabled]), '
        + 'textarea:not([disabled]), select:not([disabled]), '
        + '[tabindex]:not([tabindex="-1"])'
      ));
    }
    var nodes = focusableNodes();
    if (nodes.length) {
      try { nodes[0].focus(); } catch (_) { }
    }

    function onKey(e) {
      if (e.key === "Escape") {
        e.preventDefault();
        teardown();
        return;
      }
      if (e.key !== "Tab") return;
      var current = document.activeElement;
      var f = focusableNodes();
      if (!f.length) return;
      var first = f[0], last = f[f.length - 1];
      if (e.shiftKey && current === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && current === last) {
        e.preventDefault();
        first.focus();
      }
    }

    function teardown() {
      try { overlay.removeEventListener("keydown", onKey, true); } catch (_) {}
      try { if (overlay.parentNode) overlay.parentNode.removeChild(overlay); } catch (_) {}
      // Restore focus to whatever the user was on before opening.
      try {
        if (previouslyFocused && previouslyFocused.focus) {
          previouslyFocused.focus();
        }
      } catch (_) { /* element may have been removed */ }
    }

    overlay.addEventListener("keydown", onKey, true);

    // Wire the close button + backdrop click into the same teardown.
    var closer = modal.querySelector(".iris-pn-modal-close");
    if (closer) {
      closer.addEventListener("click", function (e) { e.preventDefault(); teardown(); });
    }
    overlay.addEventListener("click", function (e) {
      if (e.target === overlay) teardown();
    });
  }

  // Replace the approval bar's buttons with what the action did, and any
  // warning the server sent back (a Canvas page it could not publish, say).
  function _showApprovalSuccess(bar, action, payload, warnings) {
    _restatusDials(payload && payload.job_id, action);
    var done = {
      approve:   ["Published", "good", "Students can open the accessible version now. An HTML copy appears next to the PDF in Files within a minute."],
      reject:    ["Rejected", "problem", "Hidden from students."],
      unpublish: ["Draft", "caution", "Unpublished: hidden from students, with its Canvas page and HTML file. Publish again at any time."]
    }[action] || ["Draft", "caution", "Saved."];
    var pubActions = bar.querySelector(".iris-pn-approval-actions");
    if (pubActions) pubActions.remove();
    var pubLeft = bar.querySelector(".iris-pn-approval-left");
    if (pubLeft) {
      var note = (warnings && warnings.length) ? " " + warnings.join(" ") : "";
      pubLeft.innerHTML = _statusChip(done[0], done[1]) +
        '<span class="iris-pn-approval-msg">' + esc(done[2] + note) + '</span>';
      pubLeft.setAttribute("role", "status");
      // The button that was pressed is gone; the result takes focus, so a
      // screen reader reads it and the keyboard stays in the dialog.
      pubLeft.setAttribute("tabindex", "-1");
      try { pubLeft.focus(); } catch (_) { }
    }
  }

  function _wireApprovalActions(modal, payload, refreshCallback) {
    var bar = modal.querySelector(".iris-pn-approval-bar");
    if (!bar) return;
    bar.addEventListener("click", async function (e) {
      var btn = e.target.closest("button[data-action]");
      if (!btn) return;
      e.preventDefault();
      var action = btn.dataset.action;

      // The privacy decision: its own endpoint, with a reason.
      if (action === "pii_approve" || action === "pii_deny") {
        var decision = action === "pii_approve" ? "approved" : "denied";
        var ta = bar.querySelector(".iris-pn-pii-justification");
        var justification = ((ta && ta.value) || "").trim();
        if (justification.length < 10) {
          if (ta) ta.focus();
          window.alert("Enter a reason of at least 10 characters. It is kept in the audit log with your decision.");
          return;
        }
        if (decision === "denied" && !window.confirm(
              "Deny? Nothing is sent to Iris and no accessible version is made.")) return;
        btn.disabled = true; btn.textContent = "Working…";
        try {
          var pr = await fetch(
            ORIGIN + "/canvas/panorama/pii-decision/" + encodeURIComponent(payload.job_id),
            {
              method: "POST",
              credentials: "include",
              headers: csrfHeaders(),
              body: JSON.stringify({ decision: decision, justification: justification })
            }
          );
          if (pr.status === 409) {
            // Decided already, in another tab or by someone else.
            var c409 = bar.querySelector(".iris-pn-pii-controls");
            if (c409) c409.remove();
            var l409 = bar.querySelector(".iris-pn-approval-left");
            if (l409) {
              l409.innerHTML = _statusChip("Done", "good") +
                '<span class="iris-pn-approval-msg">This document is no longer waiting for a privacy decision. Close and reopen this menu to see where it stands.</span>';
            }
            return;
          }
          if (!pr.ok) {
            var pt = await pr.text();
            throw new Error("HTTP " + pr.status + ": " + pt.slice(0, 200));
          }
          // Say what happened here: the menu's payload is from before the
          // decision.
          var controls = bar.querySelector(".iris-pn-pii-controls");
          if (controls) controls.remove();
          var left = bar.querySelector(".iris-pn-approval-left");
          if (left) {
            left.innerHTML =
              (decision === "approved" ? _statusChip("Approved", "good") : _statusChip("Denied", "problem")) +
              '<span class="iris-pn-approval-msg">' +
              (decision === "approved"
                ? "Approved. The document is on its way to Iris; the accessible version appears in a few minutes."
                : "Denied. Nothing was sent to Iris.") +
              '</span>';
          }
        } catch (err) {
          btn.disabled = false;
          btn.textContent = decision === "approved" ? "Approve and send to Iris" : "Deny";
          window.alert("Privacy decision failed: " + err.message);
        }
        return;
      }

      var endpoint = { approve: "approve", reject: "reject", unpublish: "unpublish" }[action];
      if (!endpoint) return;
      var prompt = action === "reject" ? "Reject this accessible version? Students won\u2019t see it."
                 : action === "unpublish" ? "Unpublish this accessible version? Students won\u2019t see it, its Canvas page or its HTML file. You can publish it again at any time."
                 : null;
      if (prompt && !window.confirm(prompt)) return;
      btn.disabled = true; btn.textContent = "Working…";
      try {
        var r = await fetch(
          ORIGIN + "/canvas/panorama/" + endpoint + "/" + encodeURIComponent(payload.job_id),
          {
            method: "POST",
            credentials: "include",
            headers: csrfHeaders(),
            body: JSON.stringify({ comment: null })
          }
        );
        if (!r.ok) {
          var txt = await r.text();
          throw new Error("HTTP " + r.status + ": " + txt.slice(0, 200));
        }
        var result = await r.json().catch(function () { return {}; });
        _showApprovalSuccess(bar, action, payload, result.warnings);
      } catch (err) {
        btn.disabled = false;
        btn.textContent = action === "approve" ? "Publish" : action === "reject" ? "Reject" : "Unpublish";
        window.alert("Action failed: " + (err && err.message ? err.message : err));
      }
    });
  }

  // Canvas is a single-page app: a click in the course navigation swaps the
  // main panel without a reload. The page is scanned once at
  // DOMContentLoaded and again after each burst of DOM changes.

  async function decorateAllPdfs() {
    if (!STATE.courseId) return;

    // Three Canvas surfaces, three lookup keys:
    // - Files rows, by the file name in the row (``loadScoresByFilename``);
    // - module items, also by file name;
    // - links in pages, discussions and the like, by the file id in their
    //   ``/files/<id>`` href (``fetchScoresByFileId``).
    // The lookups run in parallel, and one failing doesn't stop the others.
    var rows = findFileRows();
    var moduleItems = findModuleFiles();
    var anchors = findFileLinkAnchors();
    // Accessible-version links (the tool endpoint) inside a published Canvas
    // Page. These are keyed by job id and show the OUTPUT (WCAG) score.
    var accLinks = findAccessibleLinks();

    // Claim everything found before waiting on the network, so a scan that
    // starts meanwhile doesn't add a second dial. What ends up without a dial
    // is released at the end, for a later scan to try.
    var claimed = []
      .concat(rows.map(function (e) { return e.row; }))
      .concat(moduleItems.map(function (e) { return e.item; }))
      .concat(anchors.map(function (e) { return e.anchor; }))
      .concat(accLinks.map(function (e) { return e.anchor; }));
    claimed.forEach(function (el) { el.dataset.irisDecorated = "pending"; });
    try {
      await _decorateFound(rows, moduleItems, anchors, accLinks);
    } finally {
      claimed.forEach(function (el) {
        if (el.dataset.irisDecorated === "pending") delete el.dataset.irisDecorated;
      });
    }
  }

  async function _decorateFound(rows, moduleItems, anchors, accLinks) {

    var byNamePromise = (rows.length || moduleItems.length)
      ? loadScoresByFilename()
      : Promise.resolve({});
    var byIdPromise = anchors.length
      ? fetchScoresByFileId(anchors.map(function (a) { return a.fileId; }))
      : Promise.resolve({});
    var byJobPromise = accLinks.length
      ? fetchScoresByJobId(accLinks.map(function (a) { return a.jobId; }))
      : Promise.resolve({});

    var byName = await byNamePromise;
    var byId = await byIdPromise;
    var byJob = await byJobPromise;

    // Walk up from ``node`` looking for an ancestor that can host an
    // absolute-positioned child. <tr> is unreliable across browsers
    // (most engines treat ``position:relative`` on it as static under the
    // default ``border-collapse:collapse``), so we prefer real cell
    // elements: <td>, <th>, ARIA ``role="cell"`` divs, and Canvas's own
    // ``[data-testid*="cell"]`` divs. Stops at ``stopAt`` (typically the
    // row element) so we never escape upwards into the whole table.
    function findPositioningCell(node, stopAt) {
      var cur = node;
      while (cur && cur !== document.body) {
        if (stopAt && cur === stopAt) break;
        var tag = cur.tagName;
        if (tag === "TD" || tag === "TH") return cur;
        var role = cur.getAttribute && cur.getAttribute("role");
        if (role === "cell" || role === "gridcell") return cur;
        var testid = cur.dataset && cur.dataset.testid;
        if (testid && /cell/i.test(testid)) return cur;
        cur = cur.parentElement;
      }
      return stopAt || null;
    }

    function attachAfter(target, payload, filename, opts) {
      if (!opts && !shouldDecorate(payload)) return;
      var btn = makeDial(payload, filename, opts);
      if (target.parentNode) {
        target.parentNode.insertBefore(btn, target.nextSibling);
      }
    }

    rows.forEach(function (entry) {
      var payload = byName[entry.filename];
      // No payload: Iris has not taken this file, so there is nothing to
      // show. It takes a new upload within about a minute, and the file's
      // dial then shows a turning hourglass while it converts. Files that
      // were in the course before are not converted, and a marker that
      // never changes would only mislead. Instructors' rows are still marked
      // decorated, so the next scan doesn't ask again.
      if (!payload && STATE.userRole === "Instructor") {
        entry.row.dataset.irisDecorated = "1";
        return;
      }
      if (!payload) return;
      entry.row.dataset.irisDecorated = "1";
      if (isPublished(payload) && entry.filenameSpan) {
        var nameLink = entry.filenameSpan.closest("a");
        var link = makeHtmlLink(payload, entry.filename);
        if (nameLink && nameLink.parentNode) nameLink.parentNode.insertBefore(link, nameLink.nextSibling);
        else entry.filenameSpan.parentNode.insertBefore(link, entry.filenameSpan.nextSibling);
      }
      if (!shouldDecorate(payload)) return;
      var btn = makeDial(payload, entry.filename);
      var wrap = document.createElement("span");
      wrap.appendChild(btn);
      // Put the dial in the actions column, next to the row's menu, so it
      // stays clear of anything another tool adds to the name cell (UDOIT's
      // "Manage Alternates" menu, for one). Pages without an actions column,
      // like the older Files page, use the name cell.
      var actionsCell = entry.row.querySelector('[data-testid="table-cell-actions"]');
      if (actionsCell) {
        wrap.className = "iris-pn-wrap iris-pn-actions";
        try {
          // Position the dial absolutely so the cell's own flex layout, and
          // the menu in it, stay as Canvas drew them. Adding to the flex
          // layout pushed the menu off center on file rows.
          if (getComputedStyle(actionsCell).position === "static") {
            actionsCell.style.position = "relative";
          }
          actionsCell.style.overflow = "visible";
        } catch (e) { }
        actionsCell.appendChild(wrap);
        return;
      }
      var cell = findPositioningCell(entry.filenameSpan || entry.row, entry.row);
      if (!cell) return;
      wrap.className = "iris-pn-wrap iris-pn-cell";
      try {
        if (getComputedStyle(cell).position === "static") {
          cell.style.position = "relative";
        }
      } catch (e) { }
      cell.appendChild(wrap);
    });

    moduleItems.forEach(function (entry) {
      var payload = byName[entry.filename];
      if (!payload) return;
      entry.item.dataset.irisDecorated = "1";
      var anchor = entry.item.querySelector("a") || entry.item.querySelector("span") || entry.item;
      if (isPublished(payload) && anchor.parentNode) {
        anchor.parentNode.insertBefore(makeHtmlLink(payload, entry.filename), anchor.nextSibling);
      }
      attachAfter(anchor, payload, entry.filename);
    });

    anchors.forEach(function (entry) {
      var payload = byId[entry.fileId];
      if (!shouldDecorate(payload)) return;
      entry.anchor.dataset.irisDecorated = "1";
      var filename = cleanFilename(entry.anchor.textContent || "Document");
      if (isPublished(payload) && entry.anchor.parentNode) {
        entry.anchor.parentNode.insertBefore(makeHtmlLink(payload, filename), entry.anchor.nextSibling);
      }
      var cell = findPositioningCell(entry.anchor);
      if (cell) {
        var btn = makeDial(payload, filename);
        var wrap = document.createElement("span");
        wrap.className = "iris-pn-wrap iris-pn-cell";
        wrap.appendChild(btn);
        try {
          if (getComputedStyle(cell).position === "static") {
            cell.style.position = "relative";
          }
        } catch (e) { }
        cell.appendChild(wrap);
        return;
      }
      // Pages / Discussions / arbitrary anchor contexts: no table column to
      // anchor against, fall back to inline-after.
      attachAfter(entry.anchor, payload, filename);
    });

    // Accessible-version links: always decorate (the link IS the accessible
    // output) with the WCAG "after" dial, for faculty and students alike.
    accLinks.forEach(function (entry) {
      var payload = byJob[entry.jobId];
      if (!payload) return;
      entry.anchor.dataset.irisDecorated = "1";
      var filename = cleanFilename(entry.anchor.textContent || "Document");
      attachAfter(entry.anchor, payload, filename, { accessible: true });
    });
  }

  function scheduleScan() {
    if (scheduleScan._pending) return;
    scheduleScan._pending = true;
    // Coalesce burst mutations into a single scan ~250ms later, and never
    // run two at once: a change during a scan asks for one more after it.
    setTimeout(function () {
      scheduleScan._pending = false;
      if (scheduleScan._running) { scheduleScan._again = true; return; }
      scheduleScan._running = true;
      decorateAllPdfs().catch(function (e) {
        console.warn("Iris overlay scan failed:", e);
      }).then(function () {
        scheduleScan._running = false;
        if (scheduleScan._again) { scheduleScan._again = false; scheduleScan(); }
      });
    }, 250);
  }

  function init() {
    if (init._started) return;
    init._started = true;
    try { injectStyles(); } catch (e) { console.warn("Iris overlay: injectStyles failed", e); }
    try { getEnv(); } catch (e) { console.warn("Iris overlay: getEnv failed", e); }
    // Instructors' tools need a CSRF token, their Canvas connection and their
    // disclaimer status, all fetched in the background (the first scan only
    // reads). Students only ever read, so they ask for none of it.
    if (STATE.userRole === "Instructor") {
      loadCsrfToken().catch(function (e) {
        console.warn("Iris overlay: CSRF fetch failed", e);
      });
      _installOAuthMessageListener();
      loadOAuthStatus().catch(function (e) {
        console.warn("Iris overlay: OAuth status fetch failed", e);
      });
      loadConsentStatus().catch(function (e) {
        console.warn("Iris overlay: consent status fetch failed", e);
      });
    }
    scheduleScan();
    try {
      var obs = new MutationObserver(scheduleScan);
      obs.observe(document.body, { childList: true, subtree: true });
    } catch (e) {
      console.warn("Iris overlay: MutationObserver unavailable", e);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
