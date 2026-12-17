# Equalify Iris for Canvas

A Canvas LTI 1.3 tool that turns the PDFs in a course into accessible Canvas
Pages. [Equalify Iris](https://github.com/EqualifyEverything/equalify-iris)
does the conversion; this connector finds the PDFs, sends them to Iris, and
brings the results back into Canvas for an instructor to review and publish.

## What it does

- **Finds PDFs to convert.** An instructor picks PDFs from a list of every PDF
  in the course, or copies one into the course's "Iris - Convert to
  Accessible" folder. New uploads can convert on their own, and a whole course
  can be turned on at once.
- **Checks for personal information first.** Before anything leaves the
  server, each PDF is checked for Social Security numbers, card numbers,
  dates of birth, student ID numbers and roster-like lists. A PDF that looks
  like it holds student records waits for an instructor's decision.
- **Converts with Iris.** Iris reads each page and writes accessible HTML:
  headings, lists, real tables, alt text for pictures and MathML for math.
  Long PDFs go in parts and come back as one document.
- **Lets the instructor review.** The converted document arrives as a draft
  Canvas Page next to the original PDF. The instructor reads Iris's notes,
  edits if needed, and publishes. Nothing reaches students before that.
- **Publishes where students look.** Publishing makes the Canvas Page
  public and saves an HTML copy beside the PDF in Files. With a line in the
  Canvas theme, an "Accessible HTML" link appears next to the PDF in Files,
  modules and pages.
- **Offers other formats.** From the dial beside a converted PDF, students
  can read the document as accessible HTML or in a read-aloud view, or
  download it as a tagged PDF or an ePub.
- **Keeps costs in view.** A monthly cap per course, and an admin page in
  Canvas's Admin menu with usage across courses and settings that change
  without a restart.
- **Serves other campuses too, if you want.** One connector can run Equalify
  Iris for several institutions, each from its own Canvas: a campus joins by
  invite with Canvas's Dynamic Registration and keeps its own data, settings
  and administrators.

When a document does not convert, the instructor can try again or replace
the PDF with a better one from the same screen.

## How it fits together

```
Canvas ──LTI launch, REST API──▶ connector ──HTTP──▶ Iris
  ▲          (FastAPI + Redis)       │                 (PDF to HTML)
  └──── draft Page, HTML file ◀──────┘
```

The connector is one container plus Redis. Two background workers run in
it: the watcher finds PDFs to convert, and the bridge follows Iris's work
and writes the results to Canvas. Canvas Cloud's REST API takes only user
tokens, so each instructor authorizes the tool once, and the connector acts
in Canvas as that instructor. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
has the details.

## Choose an Iris

The connector converts with the public Iris unless you give it another:

- **The public Iris at UIC** (`https://iris.equalify.uic.edu`), the default.
  Nothing to install and no token. It is open: anyone who can reach it can
  read what it converted, so treat what you send it as public. The
  disclaimer tells instructors so, and the privacy check holds any document
  with personal information until an instructor decides.
- **Your own Iris**, to keep documents private. Run it on a private network
  with an API token set, and give the connector the same token. See the
  [Iris documentation](https://github.com/EqualifyEverything/equalify-iris/tree/main/docs).

Both are set in `.env`; [docs/DEPLOY.md](docs/DEPLOY.md#2-choose-your-iris)
explains the choice.

## Quick start

You need Docker with Compose, a public HTTPS address for the connector, and
admin rights in Canvas.

```bash
git clone https://github.com/EqualifyEverything/equalify-iris-lti.git
cd equalify-iris-lti
cp .env.example .env                 # set LTI_PUBLIC_URL; the public Iris is the default
bash scripts/generate_lti_keys.sh    # then: sudo chown 10001:10001 keys/lti_private.pem
docker compose run --rm connector python -m connector.tools.generate_keys
                                     # paste the two lines it prints into .env
docker compose up -d --build
```

Then set up Canvas ([docs/CANVAS_SETUP.md](docs/CANVAS_SETUP.md)), put the
ids Canvas gives you into `.env`, and check the result:

```bash
docker compose up -d
docker compose run --rm connector python scripts/preflight.py
```

## What to set for your Canvas

Nothing in the code names a school. What ties a connector to one Canvas is
in `.env`, in Canvas itself and in the theme file:

| Where | What | Where it comes from |
|---|---|---|
| `.env` | `LTI_PUBLIC_URL`, the connector's public HTTPS address | your server |
| `.env` | `CANVAS_API_URL`, your Canvas, such as `https://yourschool.instructure.com` | your Canvas |
| `.env` | `LTI_CLIENT_ID` and `LTI_DEPLOYMENT_ID` | the LTI key and the app's install ([CANVAS_SETUP.md](docs/CANVAS_SETUP.md)) |
| `.env` | `CANVAS_OAUTH_CLIENT_ID` and `CANVAS_OAUTH_CLIENT_SECRET` | the API key ([CANVAS_SETUP.md](docs/CANVAS_SETUP.md#3-the-api-key)) |
| `.env` | `TOKEN_ENCRYPTION_KEY` and `CSRF_SECRET_KEY` | `python -m connector.tools.generate_keys` |
| `.env`, optional | `IRIS_API_BASE_URL` and `IRIS_API_TOKEN` | your own Iris, if you run one; as they are, the public Iris |
| `.env`, optional | `TOOL_ADMINS`, `CAMPUS_NAME`, and `LTI_ADMIN_CLIENT_ID` with `LTI_ADMIN_DEPLOYMENT_ID` | your Canvas user IDs, your institution's name, the admin key |
| `.env`, some schools | `LTI_ISSUER`, `LTI_AUTH_LOGIN_URL` and `LTI_JWKS_URL` for a Canvas you host yourself; `CANVAS_ALLOWED_ORIGINS` and `CONSENT_EXTRA_FRAME_ANCESTORS` when people also reach Canvas at another address | [CANVAS_SETUP.md](docs/CANVAS_SETUP.md#4-finish-env) |
| `keys/` | the LTI key pair, readable by user 10001 | `scripts/generate_lti_keys.sh` ([DEPLOY.md](docs/DEPLOY.md#3-make-the-keys)) |
| Your reverse proxy | HTTPS, passing `X-Forwarded-Proto` | [DEPLOY.md](docs/DEPLOY.md#6-put-https-in-front) |
| Canvas | an LTI key, the app's install and where it is available, an API key with the listed scopes | [CANVAS_SETUP.md](docs/CANVAS_SETUP.md) |
| Canvas theme | `CONNECTOR` in `canvas-theme/equalify-iris.js`; Canvas Support turns on custom branding first | [canvas-theme/](canvas-theme/README.md) |

Canvas Cloud needs none of the "some schools" settings, and launches from
your Canvas beta and test copies are accepted as they are.

## Documentation

- [docs/DEPLOY.md](docs/DEPLOY.md): running the connector, step by step.
- [docs/CANVAS_SETUP.md](docs/CANVAS_SETUP.md): the Canvas side, following
  Instructure's own guides.
- [docs/CAMPUSES.md](docs/CAMPUSES.md): serving other campuses from the same
  connector.
- [canvas-theme/](canvas-theme/README.md): the theme JavaScript that adds
  the links beside converted PDFs, ready to upload.
- [docs/OPERATIONS.md](docs/OPERATIONS.md): secrets, backups, the admin
  page and the command-line tools.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how the parts work and
  what is stored.
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md): problems and how to
  tell them apart.
- [SECURITY.md](SECURITY.md): reporting a security problem privately.
- [CHANGELOG.md](CHANGELOG.md)

## Development

```bash
uv sync --extra dev
uv run pytest
uv run ruff check connector scripts tests
uv run mypy connector
```

The tests need no network, Canvas or Iris: Redis is `fakeredis`, and Canvas
and Iris are mocked. For a local run with reload, use
`docker compose -f docker-compose.yml -f docker-compose.dev.yml up`;
`docker-compose.tunnel.yml` adds a temporary public address through a
Cloudflare quick tunnel.

## Credits and license

Documents are converted by
[Equalify Iris](https://github.com/EqualifyEverything/equalify-iris), the
Equalify project's.

Licensed under the GNU Affero General Public License, version 3 or later.
See [LICENSE](LICENSE) and [NOTICE](NOTICE).
