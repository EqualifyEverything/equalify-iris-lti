# Deploying

The connector runs as two containers from `docker-compose.yml`: the
connector itself and the Redis it keeps its state in. This page goes from a
fresh host to a running connector; [CANVAS_SETUP.md](CANVAS_SETUP.md) covers
the Canvas side.

You need:

- A Linux host with Docker Engine and the Compose plugin.
- A public HTTPS address for the connector, such as
  `https://iris-canvas.example.edu`, and a reverse proxy on the host that
  serves it. Canvas and your users' browsers reach the connector there.
- Outbound HTTPS from the host to your Canvas and to Iris.
- An Iris: the public one is the default (step 2).

## 1. Get the code

```bash
git clone https://github.com/EqualifyEverything/equalify-iris-lti.git
cd equalify-iris-lti
cp .env.example .env
```

`.env` holds every setting, and its comments say what each one does.

The `umich-main` branch publishes its container to GHCR with the tag
`umich-latest`. Manual releases from its Docker workflow use tags such as
`umich-2026.1.0`, separate from the main branch's image tags. Select
`umich-main` when running that workflow manually.

## 2. Choose your Iris

Section 1 of `.env` sets which Iris converts the documents.

**The default: the public Iris at UIC.** `.env.example` sets it, and the
connector uses it when `IRIS_API_BASE_URL` is not set:

```
IRIS_API_BASE_URL=https://iris.equalify.uic.edu
IRIS_API_TOKEN=
```

There is nothing to install and no token. Anyone who can reach it can read
what it converted, so treat what you send it as public. The disclaimer tells
instructors so, and the privacy check holds any document with personal
information until an instructor decides; keep it on. The connector notes
which Iris it uses at every start.

**Or your own Iris, to keep documents private.** Set Iris up with its
[documentation](https://github.com/EqualifyEverything/equalify-iris/tree/main/docs),
give it an API token, and keep it off the public internet. The connector
only needs to reach it over HTTP. Then:

```
IRIS_API_BASE_URL=http://iris:8080
IRIS_API_TOKEN=<the token Iris has>
```

If Iris runs in Docker on the same host, join the connector to Iris's
network in a `docker-compose.override.yml`, and use Iris's service name in
`IRIS_API_BASE_URL`:

```yaml
services:
  connector:
    networks: [default, iris]
networks:
  iris:
    external: true
    name: <the network Iris runs on>
```

You can move between them at any time. Documents already converted stay
where they are, and instructors accept the disclaimer again, since it names
where documents go.

## 3. Make the keys

The LTI key pair, which the connector signs LTI messages with:

```bash
bash scripts/generate_lti_keys.sh
sudo chown 10001:10001 keys/lti_private.pem
```

The connector runs as user 10001, and only the private key's owner can read
it, so the second line matters. `docker-compose.yml` mounts `./keys`
read-only.

The two secrets, which encrypt the instructors' Canvas tokens and sign the
CSRF tokens:

```bash
docker compose run --rm connector python -m connector.tools.generate_keys
```

Paste the two lines it prints into `.env`. The connector refuses to start in
production without them. Changing `TOKEN_ENCRYPTION_KEY` later means every
instructor authorizes Canvas again.

## 4. Fill in the rest of `.env`

- `LTI_PUBLIC_URL`: the connector's public address, with no trailing
  slash.
- `CANVAS_API_URL`: your Canvas address, such as
  `https://yourschool.instructure.com`.
- `TOOL_ADMINS` (optional): Canvas user IDs of people who may open the
  admin page besides root account administrators. More can be added on the
  page itself, by login ID or Canvas user ID.

The client ids and the deployment id come from Canvas in the next steps.

## 5. Start it

```bash
docker compose up -d --build
curl -fsS http://127.0.0.1:8000/health
```

The connector listens on `127.0.0.1:8000` only; the reverse proxy is its
way in. `docker compose logs connector` shows the start, including a line
naming the Iris it reached and that Iris's limits.

## 6. Put HTTPS in front

The reverse proxy must pass the original scheme in `X-Forwarded-Proto` so
the links the connector builds start with `https`. It must also accept
uploads up to 100 MB, the largest PDF an instructor can send with
**Replace file**.

With [Caddy](https://caddyserver.com), which gets the certificate and sets
the header itself:

```
iris-canvas.example.edu {
    reverse_proxy 127.0.0.1:8000
}
```

With nginx, inside the `server` block that holds your certificate:

```nginx
client_max_body_size 100m;

location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 120s;
}
```

Then `https://iris-canvas.example.edu/lti/config.json` should answer from
anywhere.

To try the tool before you have a public name, `docker-compose.tunnel.yml`
gives the connector a temporary address through a Cloudflare quick tunnel;
the file's comments show how.

## 7. Set up Canvas

Follow [CANVAS_SETUP.md](CANVAS_SETUP.md). It ends with the ids for `.env`;
then apply them and check the whole configuration:

```bash
docker compose up -d
docker compose run --rm connector python scripts/preflight.py
```

`preflight.py` checks the keys, the Canvas settings, the allowed origins and
the instructors' API key, and asks Iris whether it answers. It names each
problem it finds.

## Updating

```bash
git pull
docker compose up -d --build
```

Redis keeps everything in the `redis-data` volume, and tagged PDFs are
kept in `connector-data`, so an update loses nothing. Read
[CHANGELOG.md](../CHANGELOG.md) first for anything that needs a step of
its own.

## Coming from an earlier version

Code from before 0.1.0 used the same Redis keys and record format, so point
this connector at the same Redis and it carries on. Four things differ:

- The container runs as user 10001, not root. Give it the private key
  (`sudo chown 10001:10001 keys/lti_private.pem`) and the data volume
  (`docker compose run --rm --user root connector chown -R 10001:10001 /app/data`).
- `TOKEN_ENCRYPTION_KEY` and `CSRF_SECRET_KEY` are required in production.
  Keep the `TOKEN_ENCRYPTION_KEY` you had, or the stored Canvas tokens
  can't be read.
- The API key's endpoint list is in [CANVAS_SETUP.md](CANVAS_SETUP.md#3-the-api-key).
  If your key enforces scopes and lacks some of them, add them; instructors
  whose tokens predate the change authorize again.
- The LTI key's configuration changed (the course link opens in a new tab,
  no LTI Advantage scopes, custom fields for the user's login ID and whether
  they are a root account administrator). Under **Developer Keys**, edit the key, choose **Paste
  JSON**, paste what `https://<connector>/lti/config.json` shows, and save.

## Scaling

Run one connector. Every copy would run its own two workers, and two
watchers would race to convert the same files. One copy handles many
courses; the work that takes time happens in Iris.
