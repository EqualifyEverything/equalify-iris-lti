# Conversion services

The connector converts documents through an interface,
`connector.conversion.ConversionService`. Equalify Iris is the only service
behind it. The second is planned to be the **Accessible PDF Workbench API**
from UMich ITS-ET ("Workbench" below). There is no Workbench code yet: this
page records how the two APIs compare and what adding it will take.

The comparison is from the two OpenAPI documents, Equalify Iris API 1.4.0 and
Accessible PDF Workbench API 1.0.0. Nothing here has been tried against a
running Workbench.

## The interface

| Module in `connector/conversion/` | What it has |
|---|---|
| `base.py` | `ConversionService`, the types it returns, and `ConversionError` |
| `factory.py` | `get_conversion_service()`, where every caller gets its service: the current campus's own Iris, or the shared one |
| `iris/client.py` | `IrisClient`: the HTTP calls, one method per endpoint |
| `iris/service.py` | `IrisService`: what Iris's answers mean, in the interface's terms |

- **A part's reference is opaque.** `submit` returns it, and the connector
  stores it as the part's `session_id` and hands it back. For Iris it is the
  session id.
- **Stored statuses are the service's own words**, such as
  `ready_for_review`. The connector acts on `ConversionStatus`. It writes
  only `pending` and `failed` itself.
- **`statuses` takes all of a job's parts**, so a service that can answer for
  several at once needs one call.
- **Errors are asked what they mean** (`is_transient`, `is_auth_failure`,
  `is_lost`), not which code they carry.

## Endpoints

The connector uses nine Iris endpoints.

| Interface | Iris | Workbench | Difference |
|---|---|---|---|
| `health` | `GET /v1/health` | `GET /api/health` | Workbench can be up but not ready: 503, with `ready: false` and a reason for each component. Its answer has no service name to recognize it by. |
| `check_credentials`, `allows_anonymous` | `GET /v1/me` | `GET /api/config` | No `/me`, but `/api/config` needs the key. |
| `capabilities` | `GET /v1/limits` | `GET /api/config` | `max_pages` can be `null`, for no limit. It also limits file size and image count. |
| `submit` | `POST /v1/sessions`, field `images`, 201 | `POST /api/conversions`, field `files`, 202 | Workbench makes a *batch* with one *run* per PDF. It also takes `output_format` (default `both`) and `model`. |
| `statuses` | `GET /v1/sessions/{id}` | `GET /api/runs/{id}` | A batch can also be read at once, with `GET /api/conversions/{id}`. |
| `fetch_html` | `GET /v1/sessions/{id}/output` | `GET /api/runs/{id}` to find the HTML artifact, then `GET /api/artifacts/{id}/source` | Two calls. The HTML arrives inside JSON, up to 32 MiB. |
| `usage` | `GET /v1/sessions/{id}/diagnostics` | `metrics` in `GET /api/runs/{id}` | The contents of `metrics` are not documented. |
| `accept` | `POST /v1/sessions/{id}/close` | none | Return False. |
| `tagged_pdf` | `POST /v1/sessions/{id}/pdf`, base64 in JSON | `GET /api/artifacts/{id}/download` | Workbench makes it during conversion, when `output_format` is `both`. |

Workbench also reports accessibility findings (`GET /api/runs/{id}/accessibility`,
409 until ready). Iris has no such endpoint: it writes its problems as
comments in the HTML, which `canvas/iris_output.py` reads.

### Authentication

Both take `Authorization: Bearer <token>`. An Iris can be open to anyone;
Workbench always needs its key, except for `/api/health`. The key must not be
sent with a cookie. A key sees only its own records, but everyone using the
connector shares one key, so the connector's own course checks still matter.

### Statuses

| `ConversionStatus` | Iris | Workbench run |
|---|---|---|
| `QUEUED` | `queued` | `queued` |
| `RUNNING` | `running` | `running`, `cancelling` |
| `READY` | `ready_for_review`, `closed` | `completed` |
| `FAILED` | `failed` | `failed` |
| `CANCELLED` | | `cancelled` |

### Errors

Both send `{"error": {"code", "message", "details"}}`.

| Meaning | Iris | Workbench |
|---|---|---|
| Lost | 404 `session_not_found`, 410 `session_expired` | 404 `not_found`, 410 `artifact_expired` or `artifact_unavailable` |
| Try later | 429, 502, 503, 504 | 503, and 507 when its storage is full. No 429 is documented. |
| Refused the PDF | 400, 413, 422 | 413, 422, with the cause in `details.files` |

## What adding Workbench will take

1. Settings for its address and key, and for which service new documents use.
2. A client and a service in `connector/conversion/workbench/`.
3. **The service each job used, stored on the job.** Jobs don't record it
   now. Those without it are Iris's. `get_conversion_service` then takes that
   name, so a job finishes where it started.
4. **Reading its HTML.** `canvas/iris_output.py` expects Iris's: a `<main>`,
   problems in comments, and image placeholders that name their page
   (`page-3-chart.png`), which is how figures are found in the source PDF.
5. **The disclaimer.** `_where_documents_go` and `consent_version` describe
   Iris. Sending documents somewhere else needs new wording, and everyone's
   acceptance again.
6. Messages to instructors that say "Iris", in `canvas/iris_jobs.py`.
7. A way to choose the service for each campus, if other campuses keep Iris.

The stored `iris_*` fields and Redis keys can keep their names.

## Questions for ITS-ET

1. Does the HTML mark where each page starts?
2. Are images included in the HTML, or only described?
3. What are the values of an artifact's `kind`?
4. What is in a run's `metrics`? Tokens, or cost?
5. Are there rate limits?
6. When `/api/health` answers 503, is the body the health answer or an error?
   The description says the first and the schema the second.
7. Where are documents sent and how long are they kept? Generated files
   expire after 30 days by default, but the original PDF is kept.
