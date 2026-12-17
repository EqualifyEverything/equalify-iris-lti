# Operations

Keeping a deployed connector healthy: what it stores, where documents go,
backups, the admin page and the command-line tools.

## Secrets

| Setting | What it protects | Changing it |
|---|---|---|
| `TOKEN_ENCRYPTION_KEY` | The instructors' Canvas tokens in Redis | Stored tokens become unreadable; every instructor authorizes Canvas again. |
| `CSRF_SECRET_KEY` | The CSRF tokens on every change made from a page | Open pages fetch new tokens; nothing else notices. |
| `keys/lti_private.pem` | The tool's LTI signature | Canvas reads the public key from `/lti/jwks`, so a new pair works at once. |
| `CANVAS_OAUTH_CLIENT_SECRET` | The API key's secret | Make a new one in Canvas, then restart. |
| `IRIS_API_TOKEN` | Your own Iris | Change it in Iris and here together. |

Another campus's API key and Iris token are kept in Redis, encrypted with
`TOKEN_ENCRYPTION_KEY` like the instructors' tokens; changing that key makes
them unreadable too, and each campus enters its API key again.

`python -m connector.tools.generate_keys` prints new values for the first
two. Keep `.env` and the private key readable only by the account that runs
Docker (`chmod 600 .env`).

## What is stored

Redis holds everything the connector knows. A campus's data is under its
own prefix: the home campus's right under `eq-pdf:`, as below, and another
campus's under `eq-pdf:c:<slug>:`, with the same names after it.

| Keys | What |
|---|---|
| `eq-pdf:canvas:job:<id>` | Each document's state: status, Canvas file and page, Iris sessions, costs |
| `eq-pdf:canvas:iris-body:<id>` | The converted document |
| `eq-pdf:canvas:edited:<id>` | An instructor's edited version |
| `eq-pdf:canvas:course:<id>:...` | Per course: the files already handled or picked for conversion, each file's Canvas page, the opt-in, aliases |
| `eq-pdf:lti:platform:<id>` | Each Canvas install that has launched the tool |
| `eq-pdf:lti:user-token:<platform>:<user>` | Instructors' Canvas tokens, encrypted |
| `eq-pdf:canvas:consent:<user>` | Who accepted which version of the disclaimer |
| `eq-pdf:canvas:approval:audit` | The audit log: every approve, reject, unpublish, replace and privacy decision |
| `eq-pdf:admin:settings` | Settings changed on the campus's admin page, and their history |
| `eq-pdf:admin:people` | The people added on the campus's admin page |
| `eq-pdf:canvas:spend:...` | Spending per course and per campus, by month |

Shared by every campus:

| Keys | What |
|---|---|
| `eq-pdf:canvas:session:<id>`, `eq-pdf:canvas:state:<nonce>` | Sessions and launches in progress, each naming its campus |
| `eq-pdf:svc:campus:<slug>`, `eq-pdf:svc:campuses` | The campuses (the home campus's record holds only what the operator set) |
| `eq-pdf:svc:invite:<token>` | Open invites, until they expire |

The `connector-data` volume keeps the tagged PDFs Iris made, so students
get them without waiting.

Old records are removed on a schedule: jobs after `CANVAS_JOB_RETENTION_DAYS`
(90 by default) and audit entries after `CANVAS_AUDIT_RETENTION_DAYS` (365).
Published documents are kept as long as they are published.

## Where documents go

| Who | What they see | When |
|---|---|---|
| The connector | The PDF, to check it for personal information | Every document |
| Iris | The PDF, cut into parts, and the pages it renders from them | Every document that passes the privacy check or is approved by an instructor |
| Iris's AI provider | The page images and the text Iris sends with them | Every conversion |
| Canvas | The converted document as a Canvas Page, its pictures and the HTML copy | When the document converts, and when it is published |

Iris keeps each session until its `storage.session_retention_days` runs
out. With the public Iris, that is UIC's setting; with your own, set it.
Choose your Iris and its AI provider with your institution's privacy rules
in mind, and make sure the disclaimer instructors accept says the same.

Nothing goes to Iris on behalf of someone who has not accepted the current
disclaimer. Background conversion in a course acts as the course owner (the
first instructor to authorize Canvas there) and waits until that instructor
has accepted it.

## Backups

Redis runs with its append-only file on, so it survives restarts. For
copies off the host, `scripts/backup-redis.sh` snapshots it into
`./backups` and, with `BACKUP_S3_BUCKET` set, uploads the copy with the AWS
CLI. Run it from cron:

```
0 */6 * * * cd /opt/equalify-iris-canvas && bash scripts/backup-redis.sh
```

A backup is a Redis snapshot (an RDB file). Redis loads its append-only
file in preference to a snapshot, so a restore loads the snapshot with the
append-only file off, then turns it back on, which writes a new one from the
restored data:

1. `docker compose stop connector redis`
2. In the `redis-data` volume, replace `dump.rdb` with the backup and move
   the `appendonlydir` folder out of the way.
3. `docker compose run -d --name redis-restore redis redis-server --appendonly no`
4. `docker exec redis-restore redis-cli CONFIG SET appendonly yes`, then
   wait until `docker logs redis-restore` reports the append-only rewrite
   finished.
5. `docker rm -f redis-restore`, then `docker compose up -d`.

## The admin page

`/canvas/admin`, one campus at a time: the campus of the session that opens
it. Root account administrators in that campus's Canvas open it (from
**Admin** > **Equalify Iris**), and so do the people added on the page by
login ID or Canvas user ID, and on the home campus the people listed in
`TOOL_ADMINS` (from **Iris administration** on the tool's page in a course).
It shows documents by state, courses, pages converted and spending this
month, and it changes these settings without a restart: automatic
conversion, the course opt-in rule, the page limit, the privacy check, and
the course spending caps. It also adds and removes the people who can open
it, and on a campus that joined by invite, sets its Canvas API key.
Each change is logged with who made it. A setting changed there overrides
`.env` for that campus until it is reset on the page.

With `MULTI_CAMPUS` on, the people in `SERVICE_OPERATORS` (or `TOOL_ADMINS`)
also see **Campuses** on the home campus's page: every campus, its invites,
and what the operator can change ([CAMPUSES.md](CAMPUSES.md)).

## Command-line tools

Run them inside the container:

```bash
docker compose exec connector python -m connector.tools.<name> --help
```

| Tool | What it does |
|---|---|
| `generate_keys` | Prints new `TOKEN_ENCRYPTION_KEY` and `CSRF_SECRET_KEY` values. |
| `retry_failed_jobs` | Sends documents that did not convert back to Iris, after an Iris-side problem is fixed. `--dry-run` lists them first; `--course-id` and `--since` narrow it. |
| `erase_user --user-id <LTI sub>` | Removes one person's data for an erasure request: tokens, sessions, consent, their documents. Audit entries are pseudonymized. Dry run unless `--commit`. It lists the Iris sessions to delete on the Iris side. |

Both work on the home campus unless `--campus <slug>` names another.

Each tool writes an `operator_action` line to the audit logger
(`connector.canvas.audit`) with the system user and host that ran it.

## Rate limits

Every change made from a page is limited per user, per minute:

| Action | Limit |
|---|---|
| Approve, reject or unpublish (overlay or review page) | 30 |
| Try again | 30 |
| Convert selected | 20 |
| Course opt-in | 20 |
| Admin settings, API key | 20 |
| Operator changes (campuses, invites) | 30 |
| Privacy decision | 10 |
| Replace file | 10 |
| Save an edit | 60 |

Going over answers 429 for the rest of the minute.

## Health and logs

- `GET /health` answers once the app is up; the container's health check
  uses it.
- Logs are JSON lines in production (`LOG_FORMAT=text` for plain text).
  At each start the connector logs which Iris it reached and that Iris's
  limits, and a critical line for anything risky: an Iris of your own with
  no token, or no trusted Canvas origins.
- `docker compose logs -f connector` follows them.
