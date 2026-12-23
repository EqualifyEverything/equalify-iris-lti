# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- Iris is reached through an interface (`connector/conversion/`) that another
  conversion service can implement. Conversions, stored data and settings are
  unchanged; some startup and preflight messages are reworded. See
  [docs/CONVERSION_SERVICES.md](docs/CONVERSION_SERVICES.md).

## [0.2.0] - 2026-12-17

### Added

- **Other campuses** (`MULTI_CAMPUS`). One connector can serve several
  campuses, each from its own Canvas, with the campus that `.env` describes
  as the home campus. The operator (`SERVICE_OPERATORS`) invites a campus
  from the home campus's admin page; its Canvas administrator registers the
  tool with Canvas's Dynamic Registration (`/lti/register/<invite>`) and
  enters the campus's Canvas API key. Each campus has its own data, settings,
  course caps, administrators and change log, and converts with the shared
  Iris unless the operator gives it one of its own. The operator can pause a
  campus and cap what it spends in a month. See
  [docs/CAMPUSES.md](docs/CAMPUSES.md).
- `CAMPUS_NAME`, shown on the admin pages and, for other campuses, as the
  campus that runs the service.
- [canvas-theme/](canvas-theme/README.md): the theme JavaScript that loads
  the overlay, as a file ready to upload, with the Theme Editor steps.
- [SECURITY.md](SECURITY.md): how to report a vulnerability privately, and
  what the policy covers.

### Changed

- Every Redis key of a campus's data is built for the campus a request or a
  worker pass works for, and code without one fails instead of guessing. The
  home campus's keys are where they were, so its data needs no migration.
- Settings saved on the admin page apply to that campus alone, from the
  next request or worker pass, instead of to the whole process.
- A session is refused when it arrives from another Canvas than its
  campus's.
- `IRIS_ESTIMATED_COST_PER_PAGE_CENTS` is set in `.env` only; the admin page
  no longer changes it, since it is what every campus's caps count.
- The Canvas authorization stops with a plain explanation when the campus
  has no API key yet.
- The invite's steps register the tool from **Install a New App** in Canvas
  Apps. Canvas leaves a registration started from Developer Keys pending,
  out of Canvas Apps.
- A registration whose token does not name its Canvas is refused.
- Where two campuses trust one Canvas, such as the home campus and a campus
  registered from its Canvas beta, the overlay there reads the campus
  registered from that Canvas.
- The dial's keyboard focus ring is solid, at 3:1 contrast or more (WCAG 2.1
  SC 1.4.11), and so is the alt text field's.
- `uv.lock` takes soupsieve 4.1.5, which Beautiful Soup uses, for the fix to
  CVE-2026-126190. The connector uses no CSS selectors.
- The code lives at
  [EqualifyEverything/equalify-iris-lti](https://github.com/EqualifyEverything/equalify-iris-lti),
  and the setup steps clone it from there.
- Dependabot uses its default labels, which it creates itself, so a new
  copy of the repository needs no labels set up first. Its pull request
  titles read `build(deps): ...` and `ci(deps): ...`, and both workflows use
  actions/checkout v7.
- The public Iris at UIC is the default throughout. The connector uses it
  when `IRIS_API_BASE_URL` is not set (it used to try
  `http://localhost:8080`), the docs and the admin page offer an Iris of
  your own as the way to keep documents private, and the startup log notes
  the public Iris as information instead of a warning.

## [0.1.0] - 2026-12-14

The first numbered release. It replaces this connector's earlier code,
which was in use with Canvas Cloud. The Redis data is compatible, and
[docs/DEPLOY.md](docs/DEPLOY.md#coming-from-an-earlier-version) lists the
four things to do when moving over.

### Added

- **A choice of Iris at setup**: the public Iris at UIC, with no token, for
  trying the tool, or your own Iris with a token for real courses. The
  disclaimer, the startup log and `preflight.py` all say which one is in use.
- **A privacy check before conversion.** Each PDF is checked for Social
  Security numbers, card numbers, dates of birth, student ID numbers and
  roster-like lists (scanned pages through Tesseract OCR) before anything
  goes to Iris. A hit holds the document for an instructor's decision.
- **Every PDF in the course on the tool's page**, including those not
  converted yet, with **Convert selected**.
- **Replace file** for a document that did not convert, or that an
  instructor kept from Iris after the privacy check: the new PDF takes the
  old one's place in Files and converts.
- **An HTML file in Files on publish**: `<title> (accessible).html` beside
  the PDF, with the pictures inline. Students can open it exactly when they
  can open the PDF: it sits in the PDF's folder and takes on the PDF's own
  settings (unpublished, hidden, available from or until a date), checked
  again every ten minutes. It is locked when the document is unpublished
  and rewritten when a published document is edited.
- **An "Accessible HTML" link** beside each published PDF in Files, modules
  and pages, from the theme script.
- **The admin page**: documents by state, courses, pages converted and
  spending this month, the settings that can change without a restart, and
  who can open it, with a log of who changed what. Root account
  administrators open it from **Admin** > **Equalify Iris**, a link from an
  optional second LTI key (`/lti/admin-config.json`). Anyone else can be
  added on the page, Canvas administrator or not, by login ID (the username
  they sign in to Canvas with, such as a NetID) or by Canvas user ID; they
  open it from the tool's page in a course.
- **A tagged PDF for edited documents**, rendered from the edited HTML,
  since Iris tags only from its own.
- An instructor with a stored Canvas token takes over a course that has no
  owner, so a course whose first instructor left keeps converting.

### Changed

- The image installs exactly what `uv.lock` lists and runs as user 10001,
  not root.
- `TOKEN_ENCRYPTION_KEY` and `CSRF_SECRET_KEY` are required in production.
  CSRF tokens are signed with `CSRF_SECRET_KEY`; the earlier code read a
  setting that did not exist and signed with a fixed key.
- Trusted origins for requests and frames come from `CANVAS_API_URL`, or
  from `CANVAS_ALLOWED_ORIGINS` when set. The pattern setting is gone.
- `CANVAS_API_URL` is used as set, so a Canvas on its own domain works, and
  a changed value takes effect at the next launch.
- The LTI key asks for no LTI Advantage scopes; the tool uses none. The API
  key's endpoint list is complete and in [docs/CANVAS_SETUP.md](docs/CANVAS_SETUP.md).
- Canvas reads are retried on 429, 5xx and network errors.
- The audit log is trimmed in one atomic step, so an entry written during a
  trim is never lost.
- OAuth and LTI state values are read and deleted in one step, so each can
  be used only once.
- Rejecting a document no longer deletes its Canvas Page; it stays a draft.
- `LTI_PILOT_FROM_CANVAS` is now `CANVAS_CHECK_AVAILABILITY`.
- "View page" on the tool's page opens the Canvas page in a new tab.

### Removed

- Translation, audio, Braille, archival OCR, veraPDF checks and Word and
  PowerPoint conversion, with the settings and keys they needed.
- Reflow Core support and its migration tools.
- The WCAG publication gate, which no setting could turn on.
- Request-edits, bulk approval and the unlinked course dashboard page.
- `LTI_PILOT_COURSES`. Where the tool works is set in Canvas, with the app's
  availability and exceptions.
- LTI service tokens for Canvas API calls, which Canvas Cloud refuses, and
  with them `LTI_AUTH_TOKEN_URL`. Instructor tokens come from the API key
  only; a course with no instructor token waits for one.
- Platform revocation, which nothing could set. Turn the key or the app off
  in Canvas instead.
- Endpoints no page used: the approvals CSV export, revoking a disclaimer
  acceptance, deleting a job, and the review list's pending queue (the
  course page lists every document). `erase_user` covers erasure requests.
- The metrics endpoint, the API-key settings, the multi-tenant watcher flag,
  and code nothing called.
