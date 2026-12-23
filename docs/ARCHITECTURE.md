# Architecture

```
            ┌──────────────── Canvas ────────────────┐
            │ course navigation    Files, modules,   │
            │ (LTI launch)         pages + theme JS  │
            └───┬───────────────────────▲────────────┘
     launch,    │                       │  REST API, as the instructor:
     OAuth      │                       │  list files, write pages,
                ▼                       │  upload HTML and figures
        ┌───────────────── connector ───┴────────────┐
        │ FastAPI app: LTI, review pages, overlay API│
        │ watcher: finds PDFs to convert             │
        │ bridge: follows Iris, writes to Canvas     │
        └───┬────────────────────────────┬───────────┘
            │ Redis: jobs, tokens,       │ HTTP /v1
            │ consent, audit log         ▼
            ▼                          Iris (PDF to accessible HTML)
```

The connector is a client of Iris over HTTP and imports nothing from it.
Iris has no idea of Canvas, courses or people; the connector holds all of
that.

One connector can serve several campuses, each with its own Canvas
([CAMPUSES.md](CAMPUSES.md)). Everything below happens for one campus at a
time.

## Campuses

**The campus a request works for** (`connector/campus/`). The home campus is
the one `.env` describes. With `MULTI_CAMPUS` on, other campuses join by
invite and Canvas's Dynamic Registration (`lti/registration.py`), and their
records are kept in Redis (`campus/store.py`): their LTI keys, the Canvas
they registered from, their API key and Iris token (encrypted), their status
and their cap.

Every request starts with no campus (`CampusMiddleware` in `main.py`) and
picks one:

| Request | Campus |
|---|---|
| LTI login and launch | the campus one of whose keys is the `client_id` |
| Course pages, admin page, Canvas authorization | the session's (`lti.session.open_session`) |
| The overlay's course-wide reads (`/canvas/panorama/score`, `scored_files`) | the Canvas the request came from (its `Origin`); when two campuses trust it, the one registered from it |
| A document's own links (`/canvas/panorama/alt/<job_id>/...`) | the job id: `<slug>.<uuid>` outside the home campus |
| The editor button's picker | the launch that opened it |
| Watcher and bridge | each active campus in turn |

The choice lives in a context variable (`campus/scope.py`). Every Redis key of
a campus's data is built from it when it is used (`canvas.tenant.ck`), so
code that runs without a campus raises instead of reaching another campus's
data. The settings a campus's admins change on its admin page live with its
data and apply to it alone (`campus.scope.setting`).

## The parts

**LTI** (`connector/lti/`). The OIDC login and launch, the tool
configuration at `/lti/config.json`, the JWKS at `/lti/jwks`, Dynamic
Registration at `/lti/register`, and deep linking for the editor button. A
launch checks the signed id token against the campus's Canvas JWKS, its
issuer and its key's deployments, and ties it to the browser that started
it: a state cookie, or Canvas's platform storage when the browser blocks
that cookie inside Canvas's frame. A successful launch creates an 8-hour
session for that campus.

**Canvas authorization** (`canvas/user_oauth.py`, `api/canvas_oauth.py`).
Canvas Cloud's REST API takes only user tokens, so each instructor
authorizes the tool once with the campus's API key. Tokens are encrypted in Redis
and refreshed as they run out; a refresh repeats the scope list, which
Canvas otherwise narrows.

**Watcher** (`workers/canvas_watcher.py`). Every minute it looks at each
course the tool has been launched in and, where the course owner has
accepted the current disclaimer and Canvas makes the app available, finds
PDFs to convert: new uploads, files in the drop folder, files an instructor
picked, or the whole course once it is turned on. A file whose exact bytes
were converted before is linked to the earlier result instead of being
converted again.

**Preparing a document** (`canvas/iris_jobs.py`). The PDF is checked for
personal information (`canvas/privacy_check.py`); a hit holds it for an
instructor's decision. The estimated cost is reserved against the course's
monthly cap (`canvas/spend_cap.py`). Long PDFs are cut into parts no
longer than Iris's page limit (`canvas/iris_documents.py`), and each part
is sent as an Iris session.

**Conversion service** (`conversion/`). The workers reach Iris through an
interface, so another service can be added beside it. See
[CONVERSION_SERVICES.md](CONVERSION_SERVICES.md).

**Bridge** (`workers/bridge_worker.py`). It polls Iris for each part. When
every part is ready it joins the parts' HTML in page order
(`canvas/iris_output.py`), sanitizes it, lifts the pictures Iris described
out of the source PDF (`canvas/pdf_figures.py`) and uploads them to the
course's "Iris Generated Images" folder, and writes a draft Canvas Page.
Iris's notes (pages it could not read, issues left open) go on the review
screen. A job Iris shows no activity on for an hour is failed; the bridge
keeps checking and picks it up again if Iris answers.

**Publishing** (`canvas/publishing.py`). Approving publishes the page,
writes `<title> (accessible).html` beside the PDF in Files with the
pictures inline, and starts the tagged PDF in the background. The HTML file
takes on the PDF's availability (unpublished, hidden, dates), and the bridge
checks the PDF again every ten minutes and follows any change. Unpublishing
or rejecting takes the page down and locks the HTML file. An edit saved
while the document is published updates both.

**Review pages and overlay** (`api/canvas_review.py`, `api/canvas_panorama.py`,
`web/canvas_review/`). The tool's page lists every PDF in the course and
where it stands, with selection, **Try again** and **Replace file**. The
review page shows the PDF and the converted document side by side. The
overlay (`panorama.js`, loaded by the theme) adds the dial and the
"Accessible HTML" link in Files, modules and pages, and the editor.

**Admin** (`canvas/admin.py`, `api/canvas_admin.py`). For one campus: usage
across its courses, the settings that can change without a restart, its
Canvas API key (a registered campus enters its own), and who can open the
page: root account administrators, and people added by login ID or Canvas
user ID. Its link in Canvas's Admin menu comes from a second LTI key
(`/lti/admin-config.json`, or the admin tool's registration) with no course
links; that launch carries no course and starts a session that opens this
page only. For the operator, the home campus's page also lists every campus
and its invites (`api/campuses.py`).

## The document and its formats

Everything a student or instructor sees comes from one stored document,
the joined and sanitized HTML (`canvas/content.py`), or the instructor's
edited version of it. Iris writes math as MathML and marks print pages.

| Format | Made by |
|---|---|
| Canvas Page, HTML | The document, with its pictures |
| Plain text | The document with MathML read out as LaTeX |
| Markdown | `markdownify`, math as `$...$` |
| ePub | `ebooklib` |
| Tagged PDF | Iris's tagged copy of the original PDF (`canvas/iris_tagged_pdf.py`), parts joined by `canvas/pdf_merge.py`. An edited document, or one Iris can't tag, gets a PDF/UA-1 file rendered from the HTML with WeasyPrint instead, math drawn by `canvas/math_render.py`. |
| Read-aloud view | A reading page that uses the browser's speech |

The score on the dial comes from automated checks of the converted
document (`canvas/wcag_checks.py`).

## Security

A change made from a page has to pass, in order:

1. The LTI session cookie (`iris_lti_session`), from a launch. The launch
   from **Admin** > **Equalify Iris** has a cookie of its own
   (`iris_lti_admin`, sent only to `/canvas/admin`), so it never replaces a
   course session.
2. A CSRF token (`X-CSRF-Token`), an HMAC of the session id with
   `CSRF_SECRET_KEY`.
3. The request's origin: one of the campus's Canvas addresses (for the
   home campus, worked out from `CANVAS_API_URL`, or the list in
   `CANVAS_ALLOWED_ORIGINS`), or the connector's own (`connector/origins.py`).
   A session sent from another campus's Canvas is refused outright.
4. A rate limit per user and action.
5. On the course pages, a staff role in the course (teacher, TA, designer,
   or a Canvas admin) and the job belonging to the session's course; on the
   admin page, a root account administrator or someone added there.

The tool's pages may be framed only by the campus's Canvas. HTML from Iris or from
an editor is sanitized against an allowlist before it is stored or served.
Drafts open only for staff of the course. Students see a document only once
it is published.

## Redis keys

All keys start with `eq-pdf:` (or `eq-pdf:t:<tenant>:` with
`CANVAS_TENANT`). The home campus's data sits right under that prefix,
another campus's under `c:<slug>:`, and what the deployment shares
(sessions, launch state, the campuses and invites) under its own names.
[OPERATIONS.md](OPERATIONS.md#what-is-stored) lists them.
A few names come from the connector's history and stay for compatibility
with existing data: the job id field is `reflow_job_id`, and the key
prefix is `eq-pdf`.

## Tests

`tests/unit` covers single modules; `tests/integration` runs the FastAPI
app against `fakeredis`, with Canvas and Iris replaced by fakes
(`tests/integration/iris_fakes.py`) and `respx`. Nothing needs the network.
