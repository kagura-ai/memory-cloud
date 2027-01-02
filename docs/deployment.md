# Deployment Guide

## Reverse Proxy with Caddy

Kagura Memory Cloud uses [Caddy](https://caddyserver.com/) as a reverse proxy in production. Caddy provides automatic HTTPS, HTTP/2, and simple configuration.

### Example Caddyfile

```caddyfile
your-domain.example.com {
    # Health check for Caddy itself
    handle /caddy-health {
        respond "OK" 200
    }

    # Backend API
    reverse_proxy /api/* kagura-api:8080

    # Static files from backend
    reverse_proxy /static/* kagura-api:8080

    # MCP Streamable HTTP Transport
    reverse_proxy /mcp* kagura-api:8080 {
        flush_interval -1
        transport http {
            versions 1.1
        }
    }

    # OAuth2 and OpenAPI discovery endpoints
    handle /.well-known/* {
        reverse_proxy kagura-api:8080
    }

    # OpenAPI docs
    reverse_proxy /redoc kagura-api:8080
    reverse_proxy /openapi.json kagura-api:8080

    # Health check (proxied to API)
    reverse_proxy /health kagura-api:8080

    # Frontend (catch-all)
    reverse_proxy kagura-web-dev:3000
}
```

### Key Points

- **MCP endpoints** (`/mcp*`) require `flush_interval -1` for streaming support and HTTP/1.1 transport
- **`.well-known`** endpoints are needed for OAuth2 discovery (RFC 8414)
- The **frontend** acts as a catch-all for all other routes (Next.js App Router)
- Caddy automatically provisions TLS certificates via Let's Encrypt
- Caddy writes **no access log** unless the site has a `log` directive. If you add
  one, bound the container's log file ([Container log rotation](#container-log-rotation))
  and keep credentials out of it — invite tokens (see
  [Closed-beta invite links](#closed-beta-invite-links-issue-1581) and
  [Workspace invitation links](#workspace-invitation-links)), authorize and sign-in
  requests ([Authorize requests in the logs](#authorize-requests-in-the-logs)) and the
  `X-Resource-API-Key` header (see
  [Credential headers in the proxy log](#credential-headers-in-the-proxy-log)) —
  the single-server template's `Caddyfile.tpl` does all of this

### Docker Compose Integration

Add Caddy as a service in your `docker-compose.yml`:

```yaml
services:
  caddy:
    image: caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
    restart: unless-stopped
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile
      - caddy_data:/data
      - caddy_config:/config
    # Bound the container log — see "Container log rotation" below.
    logging:
      driver: json-file
      options:
        max-size: "50m"
        max-file: "3"
    depends_on:
      - kagura-api
      - kagura-web-dev

volumes:
  caddy_data:
  caddy_config:
```

### Container log rotation

Docker's default `json-file` log driver keeps one **unbounded** file per
container. A proxy that logs every request — and MCP clients poll — can grow
that file to several GB within weeks and fill the disk; the usual first symptom
is an image build that fails for lack of space.

Every service in the single-server compose files
(`terraform/single-server/docker-compose.{prod,app,data,ollama,clamav}.yml`) therefore
declares a `json-file` logging block, so the stack is bounded on any host — not
only on one whose Docker daemon was configured for it. With the knobs below
left unset, every service renders these defaults:

```yaml
logging:
  driver: json-file
  options:
    max-size: "50m"   # default: rotate at 50 MB ...
    max-file: "3"     # default: keep 3 files, at most ~150 MB per container
```

For Caddy that is still enough access log for incident triage; ship the logs
elsewhere if you need longer retention.

#### Changing the cap — Issue #2025

The two values are read from `.env.prod` (the `--env-file` `deploy.sh` always
passes), with the API colors on their own pair so that a longer API retention
does not grow the web, proxy and data-tier logs. Unset, every service renders
exactly the block above.

| Variable | Default | Applies to |
|---|---|---|
| `API_LOG_MAX_SIZE` | `50m` | `api-blue` / `api-green`: size at which the log file rotates |
| `API_LOG_MAX_FILE` | `3` | `api-blue` / `api-green`: rotated files kept |
| `LOG_MAX_SIZE` | `50m` | every other service (`web`, `caddy`, `postgres`, `qdrant`, `redis`, `ollama`, `clamav`) |
| `LOG_MAX_FILE` | `3` | the same services |

Accepted formats: a size is a whole number with a lowercase `k`, `m` or `g`
unit (`^[1-9][0-9]*[kmg]$`, e.g. `200m`); a file count is a positive whole number
(`^[1-9][0-9]*$`). An empty value means the default. `deploy.sh` checks the
values it will pass (the shell environment first, then `.env.prod`) and stops
before it touches a container; Docker itself would reject a bad value only when
it creates the container. The API writes one line per request plus the
structured events operators tally (scheduled-job results, `supersede_verify_*`),
so its logs are the first to rotate out; raising `API_LOG_MAX_*` keeps them
longer. Setting `log-opts` in `/etc/docker/daemon.json` does not change any of
this: a compose `logging:` block overrides the daemon default.

- **Takes effect only when a container is recreated** — `docker compose
  restart` keeps the old options, as described below.
- **Blue-green recreates only the incoming color.** The next `deploy.sh` run
  applies `API_LOG_MAX_*` to the color it deploys to; the other color follows
  with the deploy after that. `caddy` and `web` (and the data tier) pick up
  `LOG_MAX_*` only through their own recreate (the commands below).
- **A reboot recreates whatever is pending.** The systemd unit `startup.sh`
  installs (`kagura-memory.service`, once enabled) runs a plain
  `docker compose -f docker-compose.prod.yml --env-file .env.prod up -d` at
  boot, and a plain `up -d` recreates every service whose configuration
  changed — `caddy`, `web` and the data tier included, with nobody watching. A
  changed `LOG_MAX_*` therefore means the next reboot restarts `postgres`,
  `qdrant` and `redis`. Apply it deliberately: right after setting it, recreate
  those services yourself in a maintenance window (commands below), and do not
  leave the change pending. The same recreate moves `qdrant` to the image the
  compose file pins, so the
  [Qdrant upgrade runbook](ops/qdrant-upgrade-runbook.md) caveat in the table
  below applies to a reboot too. Setting only `API_LOG_MAX_*` and leaving
  `LOG_MAX_*` unset changes no data-tier configuration, so nothing restarts
  the databases.
- **Plan the disk for both colors.** A stopped standby color keeps its log
  files until it is recreated, so the API takes up to
  `2 × API_LOG_MAX_SIZE × API_LOG_MAX_FILE`, plus
  `LOG_MAX_SIZE × LOG_MAX_FILE` for each other service.
- **Split host:** the app VM's `docker-compose.app.yml` reads all four; the
  data VM's `docker-compose.data.yml` reads `LOG_MAX_*` from the env file passed
  there, and its copy of the file is updated by hand (as for
  [Issue #1980](#rolling-it-out)).

Check a recreated container with
`docker inspect -f '{{json .HostConfig.LogConfig}}' kagura-api-blue` (or
`kagura-api-green`, `kagura-caddy`, ...).

**Who made an MCP request.** Since #2025 the per-request
`MCP auth success: method=…, user=…` line is logged at DEBUG, so the INFO log
no longer names the principal of each MCP request (failed auths still log at
WARNING). Since #2032 the rest of the per-request transport lines are DEBUG as
well: `MCP request`, `MCP authenticated`, `MCP session_id from …`,
`MCP OAuth2 workspace switch`, `MCP handling`, `using existing session`, the
per-method `MCP tools/list` / `tools/call` / `calling tool` / `ping` /
`server/discover` / `batch` / `notification` lines, and the stateless-era
`MCP '<method>' (stateless, <revision>): client=…` line. So the INFO log no
longer names the tool a successful call ran, nor which client and protocol
revision a stateless request used; `LOG_LEVEL=debug` brings those back too.
Session lifecycle (`initialize`, created, terminated, re-adopted, ended by
`DELETE`), refusals, failed auths and errors keep their levels, as do
`mcp_guardrail_digest_served` / `mcp_guardrails_param_ignored` (on
`initialize` and `server/discover`) and `mcp_tool_profile_names_ignored` (a
`?tools=` value naming an unknown tool). For incident tracing, agent-bound requests leave an append-only
`memory_access_events` row (user, principal type, API key prefix (on rows
written from v0.203.0), agent, context, operation, outcome; see
[memory_access_events retention](ops/memory-access-events-retention.md) and
[Audit trails](ops/audit-trails.md)), and
`api_keys.last_used_at` shows when each API key was last used (written at most
once per `API_KEY_LAST_USED_THROTTLE_SECONDS`, default 60). OAuth and
session-cookie requests have no per-request row; set `LOG_LEVEL=debug` in
`.env.prod` and recreate the API colors to bring the per-request line back,
along with every other DEBUG line, while you investigate. DEBUG also logs
token and session-id prefixes, so set `LOG_LEVEL` back and recreate the API
colors again when you are done.

**Applying it to a running stack.** `logging` options are fixed when a container
is *created* — `docker compose restart` does not apply them. After updating to a
release that carries the block:

| Service | How it picks the option up |
|---|---|
| `api-blue` / `api-green` | `deploy.sh` recreates the color it deploys to on every run — nothing to do (the other color follows with the next deploy). The same holds for a changed `API_LOG_MAX_*`. |
| `web` | Recreated by `deploy.sh --web`, or once by hand (below). |
| `caddy` | **Never recreated by `deploy.sh`** (it only restarts Caddy) — recreate it once by hand (below). |
| `postgres` / `qdrant` / `redis` (and `ollama`) | Recreating them **restarts the database**, so do it in a maintenance window. Their logs are small; it can wait for the next planned one. Recreating `qdrant` also moves it to the image the compose file pins: a volume from before v0.87.0 must first be upgraded one minor at a time ([Qdrant upgrade runbook](ops/qdrant-upgrade-runbook.md)), or Qdrant crash-loops. |

```bash
cd /opt/kagura-memory/src/terraform/single-server

# caddy + web, once. :80/:443 drop for a few seconds while caddy is replaced.
# Do it AFTER the release's deploy.sh run (or `./scripts/deploy.sh
# --generate-caddyfile`), so the new container starts on the re-rendered
# ./Caddyfile. On a registry-mode host (KAGURA_IMAGE_SOURCE=registry) add
# --no-build.
docker compose -f docker-compose.prod.yml --env-file .env.prod \
  up -d --no-deps --force-recreate caddy web

# Verify
docker inspect -f '{{json .HostConfig.LogConfig}}' kagura-caddy
# {"Type":"json-file","Config":{"max-file":"3","max-size":"50m"}}

# Data tier — maintenance window only (volumes are kept, the services restart).
# Qdrant older than 1.18? Run docs/ops/qdrant-upgrade-runbook.md first.
# docker compose -f docker-compose.prod.yml --env-file .env.prod \
#   up -d --no-deps --force-recreate postgres qdrant redis
```

On a split-host layout use `docker-compose.app.yml` on the app VM and
`docker-compose.data.yml` (plus the `data-expose` overlay) on the data VM.

Recreating a container also **discards its old log file**, so the recreate is
what frees the space taken by an already oversized log — and what removes
access-log lines written before the
[invite-token scrub](#closed-beta-invite-links-issue-1581) was in place.

A host-level default remains a good belt-and-braces measure, because it also
covers containers that are not part of this compose project.
`terraform/single-server/startup.sh` already writes it on the VM it provisions;
on any other host add it to `/etc/docker/daemon.json` and restart Docker (like
the compose option, it only applies to containers created afterwards):

```json
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "50m", "max-file": "3" }
}
```

### Authorize requests in the logs

An OAuth authorize request carries the client's `state` and PKCE challenge in its
query, and the sign-in routes receive the whole address again as `return_to`. The
API writes `[REDACTED]` for the query of `/api/v1/oauth/authorize` and for the value
of `return_to` in its own output, the uvicorn access log included.

A reverse proxy in front of it keeps its own log and has to leave these out itself. The
single-server `Caddyfile.tpl` does, in the access log and in the default logger that
writes the error line of a failed upstream. It writes `REDACTED` for:

| Part of an address | Where it is |
|---|---|
| the whole query of `/api/v1/oauth/authorize` | the request: `state` and PKCE challenge of the client |
| the whole query of `/api/v1/auth/google/callback` and `/api/v1/auth/github/callback` | the request: authorization code and `state` of the provider |
| the value of `return_to` | the sign-in routes, the sign-in page, and the `Location` that leads to it |
| the value of `code` | the `Location` that leads back to an app after the consent |

The `state` in a redirect to an app or to a provider stays in the `Location` of the log
line. Any other proxy or CDN in front of the server needs the same rules, for the request
address and for the `Location` and `Refresh` headers, in its error log too. Apply a
changed template as described below; lines written before stay until they are rotated out.

### Credential headers in the proxy log

Caddy's JSON access log writes **every request header** by value, and Caddy
redacts only `Cookie`, `Set-Cookie`, `Authorization` and `Proxy-Authorization`
on its own. Any other header that carries a credential has to be removed by the
site's log configuration — and removed a second time in the global `log default`
block, because a request whose upstream failed (a `502` while the API is being
restarted or deployed) is written again as an `http.log.error` line through
Caddy's default logger, request headers included.

The single-server `Caddyfile.tpl` drops these request headers in both blocks:

| Header | Why |
|---|---|
| `Cookie` | session material |
| `Referer`, `Next-Router-State-Tree`, `Next-Url` | may repeat an invite URL ([Closed-beta invite links](#closed-beta-invite-links-issue-1581)) |
| `X-Resource-Api-Key` | the **resource token** an ingester authenticates `POST /api/v1/resources/{resource_id}/events` with ([Resource Tokens Guide](resource-tokens-guide.md)). Resource tokens do not expire, so a logged value stays usable until the token is revoked. |
| `Kagura-Visitor` | the visitor value a server may send with a key bound to a public context on the REST public search ([#3035](https://github.com/kagura-ai/memory-cloud/issues/3035), [Daily visitors](public-mcp-usage-events.md#daily-visitors)). The application never stores it as sent, so the proxy log must not either. Any other proxy or CDN in front of the server must drop it from its own logs too. |

Two details matter if you run a different proxy or edit the template:

- **Header-name spelling.** Caddy logs header names in Go's canonical form and the
  `filter` encoder looks the field up case-sensitively. The delete line has to
  read `request>headers>X-Resource-Api-Key delete`; a line spelled the way the
  API documents the header (`X-Resource-API-Key`) validates and matches nothing.
  `terraform/single-server/scripts/tests/caddy_log_scrub_live.bats` proves the
  exact line against the real image.
- **Both loggers.** Turning the access log off is not enough: the error line
  still carries the headers. The `log default` block must carry the same deletes.

**Applying a template change** needs no container recreate: re-render and
restart Caddy, or run a normal `deploy.sh`:

```bash
cd /opt/kagura-memory/src/terraform/single-server
./scripts/deploy.sh --generate-caddyfile \
  && docker compose -f docker-compose.prod.yml --env-file .env.prod restart caddy
```

**If the proxy logged the header before the delete was in place**, treat every
resource token that ingested through that proxy while those log lines were kept
as exposed:

1. Create a replacement token for each affected resource — creating a new token
   does **not** invalidate the old one — and switch the ingester to it:

   ```bash
   curl -X POST https://<your-domain>/api/v1/resource-tokens \
     -H "Authorization: Bearer kagura_{your_api_key}" \
     -H "Content-Type: application/json" \
     -d '{"resource_id": "<resource_id>", "context_id": "<context-uuid>", "description": "rotated"}'
   ```

2. Revoke the old token once the ingester uses the new one:

   ```bash
   curl -X DELETE https://<your-domain>/api/v1/resource-tokens/<rtok_old_id> \
     -H "Authorization: Bearer kagura_{your_api_key}"
   ```

   Both steps are also available in the Web UI under **Integrations → Resource
   Tokens**.

3. Discard the Caddy container's existing log file by recreating the container
   (`:80`/`:443` drop for a few seconds; add `--no-build` on a registry-mode
   host), and delete any copies that were exported or shipped elsewhere:

   ```bash
   docker compose -f docker-compose.prod.yml --env-file .env.prod \
     up -d --no-deps --force-recreate caddy
   ```

Until then, restrict who can read the container logs (root and the `docker`
group on the host).

## Production secrets (Issue #2225)

With `ENVIRONMENT=production` (hard-coded in
`terraform/single-server/docker-compose.prod.yml`), `Settings` refuses to load
while any of the first three is still a shipped placeholder — the built-in default,
or the `change-me-…` / `kagura-erasure-v1` value from `.env.example` or
`terraform/single-server/.env.prod.example`:

| Variable | Used for | Minimum length |
|---|---|---|
| `API_KEY_SECRET` | Fernet encryption of stored provider keys and connector secrets | 32 |
| `AUDIT_HMAC_KEY` | Keyed hashes in audit rows, known-device cookies, consent CSRF token, secret-store audit chain, opaque account ids of an additional host profile | 32 |
| `AUDIT_PSEUDO_SALT` | Erasure pseudonyms (`sha256(salt + identifier)`) | none (placeholder check only) |
| `API_KEY_SECRET_PREVIOUS` | Older `API_KEY_SECRET` values, comma-separated, still accepted for decryption during a [rotation](#rotating-api_key_secret-issue-2394) (Issue #2394); unset otherwise | none: a placeholder or short entry only logs a warning, never refuses |

Placeholders are matched case-insensitively. Generate each value with
`openssl rand -hex 32`. The API loads the settings on import, so it stops
before serving with a pydantic `ValidationError` whose message names the
refused variables (never their values); look for it in
`docker compose logs api`. `alembic upgrade` (so `deploy.sh` stops at its
migration step, before traffic moves) and the admin CLIs (`create_admin`,
`reset_password`, `delete_admin`, `seed_e2e_admin`) are refused the same way,
before they touch the database. The one-shot maintenance commands
(`restore_context`, `sweep_orphan_vectors`, `migrate_context_embedding`,
`sync_llm_pricing`, ...) are refused the same way, before they open a database
session.
Development, test and staging are not checked.
`ENVIRONMENT=development` is not a free way around it: it also drops the
`Secure` flag on session cookies.

**Rotate only what is still a default.** A placeholder must go; a private value
is left alone — except a private `API_KEY_SECRET` or
`AUDIT_HMAC_KEY` shorter than 32 characters, which is refused too. Replacing
any value that is already private has side effects:

- `AUDIT_HMAC_KEY`: every known-device cookie hash stops matching, so every
  user gets a new-device notice unless `user_known_devices` is cleared and
  `users.known_devices_since` is reset in the same step; `verify_audit_chain`
  reports a mismatch on every secret-store audit row written before the
  change; consent pages open at that moment answer 400; email HMACs in audit,
  signup-gate and identity-link rows stop being comparable with new rows;
  every opaque account id an additional host profile answers changes ("Routes a
  session of an additional profile reaches").
  Moving off the public default is still required — do it once, in a
  maintenance window.
- `AUDIT_PSEUDO_SALT`: nothing is looked up by pseudonym, but rows
  pseudonymized before and after the change for the same person no longer
  correlate. Change it only if it is still the public default; a short private
  salt is accepted. After a change, re-key the pseudonyms stored under the old
  salt with `python -m src.cli.rekey_erasure_pseudonyms` (the order of steps is
  in [the erasure runbook, section 2.5.1](ops/erasure-runbook.md)).
- `API_KEY_SECRET`: rotate it with the procedure below, which keeps every
  stored Fernet ciphertext readable. Replacing it without keeping the old value
  in `API_KEY_SECRET_PREVIOUS` makes every stored ciphertext (BYOK provider
  keys, connector secrets, worker app identities, TOTP secrets) undecryptable.

### Rotating `API_KEY_SECRET` (Issue #2394)

Every secret the server stores in a form it can read back is a Fernet token
under `API_KEY_SECRET`: TOTP secrets, the display copies of new API keys and
OAuth client secrets, BYOK provider keys, workspace connector tokens, LLM
config, KMC and resource tokens, worker app signing secrets, the signup-gate
secrets, and the bot token of a pending Slack install (held in Redis for ten
minutes). A token carries no key id: the server tries `API_KEY_SECRET`, then
each key in `API_KEY_SECRET_PREVIOUS`, and writes every new value under
`API_KEY_SECRET`. The format does not change, so no migration is involved.

1. Generate the new key (`openssl rand -hex 32`). Set `API_KEY_SECRET` to the
   new key and `API_KEY_SECRET_PREVIOUS` to the old one (comma-separated when
   an earlier rotation is still unfinished) for **every** process that reads
   them: the API containers (both colors while a blue/green deploy is in
   flight; the background scheduler runs inside them), any other process
   started from the same env file, and the shell that will run the command in
   step 2. Restart them all. A process that still has only the old key cannot
   read a value the command has already rewritten, nor one written since the
   restart. Where old and new processes serve side by side during the restart
   (a blue/green deploy drains the old color only after the new one is live),
   close that window with two restarts: first add the new key as
   `API_KEY_SECRET_PREVIOUS` only, leaving `API_KEY_SECRET` as it is, and
   restart, so every process can read both keys; then swap the two values and
   restart again.

   `API_KEY_SECRET_PREVIOUS` is split on commas and each entry is stripped, so
   an old key that contains a comma or starts or ends with a blank (the API
   logs a warning about such an `API_KEY_SECRET` when it starts) cannot be
   listed as it is. List its derived Fernet key instead: it opens the same
   values, has neither, and is as secret as the key. The command derives it
   from stdin byte for byte, so pass the value exactly as the variable holds
   it, with `printf '%s'` rather than `echo` (which adds a newline; the
   command notes on stderr when the input ends with one):

   ```bash
   printf '%s' "$OLD_SECRET" | python -m src.cli.rekey_encrypted_secrets --derive-fernet-key
   ```
2. Re-encrypt the stored values, from `backend/` in the API container (a host
   shell without the variables reads both from the running API container):

   ```bash
   python -m src.cli.rekey_encrypted_secrets              # report: counts per column, writes nothing
   python -m src.cli.rekey_encrypted_secrets --apply --yes
   ```

   The report counts each value once per column: `already_current`,
   `to_re_encrypt` (`re_encrypted` after `--apply`), `undecryptable` (no
   configured key opens it; left as it is) and `changed_concurrently` (the
   application rewrote it between the read and the write; the newer value is
   kept). It never prints a value, only the row ids of undecryptable values.
   Every write is compare-and-set and each batch commits on its own, so the
   command can be interrupted and run again at any time; a value counted
   `changed_concurrently` is picked up by the next run. Exit code 3 means some
   value is undecryptable: add the key it was written with to
   `API_KEY_SECRET_PREVIOUS` and run again, or have it entered again. Exit code
   1 with `Redis failed` means the Slack install bundles were not checked.
3. When a report shows only `already_current` (every other column 0, exit
   code 0), remove `API_KEY_SECRET_PREVIOUS` everywhere and restart.

Under `ENVIRONMENT=production` the current key keeps the refusal above; a
development-default or short key in `API_KEY_SECRET_PREVIOUS` only logs a
warning, since moving the stored values off such a key is what the variable is
for. An entry equal to `API_KEY_SECRET` is ignored with a warning.

The unsubscribe links in announcement emails (Issue #2761) are signed with a
key derived from the same ring. A link in an email sent before the rotation
keeps working while its key is in `API_KEY_SECRET_PREVIOUS`; once that key is
removed, the link still answers but does nothing, and the person turns the
emails off in account settings instead.

## Access events for people (Issue #3165)

`memory_access_events` always records the memory operations of agent-bound API
keys. `MEMORY_ACCESS_EVENTS_PEOPLE` adds people: requests made with a browser
session, an OAuth token or a plain API key.

| Value | Recorded for people |
|---|---|
| `off` (default) | Nothing |
| `denies` | Every refused operation (one row per refused request) and every completed context export |
| `all` | Every memory operation: recall, reference, list, changes, time and location lanes, explore, session start, pinned and guardrail loads, the REST list and graph, writes, feedback, exports, and refusals |

A row holds identifiers only: the account id, the principal type, the key's
public id and prefix or the OAuth client, a keyed hash of the browser session
(never the cookie), the workspace, the operation, the outcome and, on a deny,
the ids the caller sent. Memory content, summaries, query text, addresses, IP
addresses and user agents are never stored. Account erasure pseudonymizes the
account id and clears the session hash.

- **A private `AUDIT_HMAC_KEY` is required.** Any value other than `off` refuses
  startup while `AUDIT_HMAC_KEY` is a shipped placeholder, in every environment,
  not only production (the default key is public). Moving an existing
  deployment off the default key has the side effects listed under
  [Production secrets](#production-secrets-issue-2225). Rotating the key later
  breaks the link between session hashes written before and after it.
- **When to set it.** Set it after every API process runs this release (after
  the blue/green switch). Values are matched exactly: an unknown, empty or
  differently cased value refuses startup. A release that adds a level refuses
  to start under an older build that does not know it, so set `off` or `denies`
  before rolling back past such a release.
- **Tell your users.** Refused requests and exports by members are recorded at
  `denies`, and every read and write at `all`; a later release lets workspace
  owners and admins read them. Say so in your terms or member notice before
  enabling either level.
- **Which workspace a row lands in.** A refused request is recorded in the
  caller's scope, never the target's: the workspace of a workspace-scoped key,
  else the workspace an MCP connection is bound to (URL, key or default
  context), else the account's current workspace. An account that is a member
  of several workspaces and refuses an id of workspace B while its scope is A
  is recorded in A (with the id it sent, which only the system-admin reader,
  `GET /api/v1/admin/access-events`, shows).
- **Growth.** Deny rows cannot be deleted (the table is append-only), so they
  are capped at 60 per account per minute and API process; the cap is per
  process, so the effective cap is that times the number of API workers. Before
  enabling, follow the `denies` addendum in
  [memory_access_events retention](ops/memory-access-events-retention.md).
- **Lost rows.** Each row is written on a second pooled connection within
  0.5 s. A row that fails or misses that deadline is dropped with the ERROR
  line `memory_access_event_write_failed`; alert on it. At `denies` only
  refusals and exports write, so the pool (`DB_POOL_SIZE` /
  `DB_MAX_OVERFLOW` / `DB_POOL_TIMEOUT`) needs no change. At `all` every
  audited operation holds a second connection for its write: raise
  `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` so concurrent memory requests fit twice,
  or rows are dropped at the deadline when the pool runs short.
- **`all` needs the account index.** Migration `f86_3165_mae_user_idx` builds
  `idx_mae_user_occurred` concurrently; account erasure pseudonymizes an
  account's rows by account id, and without the index that UPDATE scans the
  table inside the erasure transaction. Do not set `all` on a database where
  `alembic current` is older than that revision. Before enabling `all`, follow
  the `all` addendum in
  [memory_access_events retention](ops/memory-access-events-retention.md).
- **Rolling back past `all`.** A build that knows only `off|denies` refuses to
  start with `all`: set `denies` (or unset the variable) before rolling back.
- **`local:` accounts.** An admin created with the CLI has the account id
  `local:<login ID>`, and that id is stored on its rows as issued. Use a
  role-like login ID (`ops-admin`), not a person's name or address.

### Read-lane rows for agents (`MEMORY_ACCESS_EVENTS_AGENT_READ_LANES`)

Agent-bound keys are always recorded for recall, reference, pinned and guardrail
loads, `get_agent_bootstrap`, writes, exports and refusals. The lanes recorded for
people at `all` (list, changes, time and location lanes, explore, session start,
the REST list and graph) are recorded for agents only with
`MEMORY_ACCESS_EVENTS_AGENT_READ_LANES=true` (default `false`): an agent that polls
`changes_since` or `list` adds one row per poll. Before turning it on, follow the
agent-lane addendum in
[memory_access_events retention](ops/memory-access-events-retention.md). Lane
rows carry no query hash, so this setting does not require a non-default
`AUDIT_HMAC_KEY` (the people levels do).

Workspace owners and admins read the rows with
`GET /api/v1/workspaces/{workspace_id}/access-events`, system admins with
`GET /api/v1/admin/access-events`; see
[Audit trails](ops/audit-trails.md#memory_access_events).

## Frontend Environment Variables

Copy `frontend/.env.example` to `frontend/.env.local` and configure:

```bash
# Required: Backend API URL (must be accessible from the browser)
NEXT_PUBLIC_API_URL=https://api.your-domain.com

# Required: Frontend URL (for OpenGraph metadata)
NEXT_PUBLIC_APP_URL=https://your-domain.com

# Optional: Custom plan display names (default: S/M/L/XL)
# NEXT_PUBLIC_PLAN_FREE_DISPLAY_NAME=Free
# NEXT_PUBLIC_PLAN_BASIC_DISPLAY_NAME=Standard
# NEXT_PUBLIC_PLAN_PRO_DISPLAY_NAME=Premium
# NEXT_PUBLIC_PLAN_PROMAX_DISPLAY_NAME=Premium Max
```

## System-admin surface (Issue #2767)

`SYSTEM_ADMIN_MODE` decides where the system-admin surface is served: every route
behind the admin gate (`/api/v1/admin/*`, `PUT /api/v1/config/{key}`,
`POST /api/v1/config/batch`, `GET /api/v1/oauth/providers`). A deployment that
does not set it behaves exactly as before.

| Mode | Who reaches the admin routes | Web UI |
|---|---|---|
| `session` (default) | A signed-in user whose `users.role` is `admin` (as before). | Admin menu and `/admin/*` pages for system admins. |
| `off` | Nobody. Every admin route answers `404` with the body an unknown path gets, before any session, API key or header is read; the admin operations are left out of `/openapi.json`, `/docs`, `/redoc`. The one exception is opt-in: with `AUDIT_READER_TOKEN` set, `GET /api/v1/audit/export` answers that token (and nothing else); see [Audit export over HTTP](#audit-export-over-http). | Admin menu hidden; `/admin/*` renders "not found". |
| `service` | Only an operator console presenting the service credential. Sessions are ignored (a cookie alone gets `401`). | Same as `off`: the console is the admin UI. |

| Variable | Default | Effect |
|---|---|---|
| `SYSTEM_ADMIN_MODE` | `session` | `session`, `off` or `service`. Surrounding blanks are trimmed; an empty value or any other value (`Off` included) stops startup. Set it on **every** process that serves HTTP: both deploy colours and any extra container of the image. |
| `SYSTEM_ADMIN_SERVICE_TOKEN` | *(empty)* | The bearer credential (`Authorization: Bearer …`) of the console in `service` mode; a request with two `Authorization` headers answers `401 SYSADMIN-002`. Empty: every admin route answers `503 SYSADMIN-001`. Set it on the `service` process only; the others ignore it (with a startup warning). No blanks or commas. Under `ENVIRONMENT=production` it must be 32+ characters, not a shipped placeholder, and differ from `BILLING_SERVICE_TOKEN` and `WORKER_SERVICE_TOKEN`. Use `openssl rand -hex 32`. |
| `SYSTEM_ADMIN_SERVICE_TOKEN_PREVIOUS` | *(empty)* | Comma-separated earlier credentials, still accepted during a rotation (a WARNING at startup while it is set, and a `system_admin_service_token_previous_used` log line with the slot number each time one matches). Production applies the same rules as to the current credential: a previous credential is a live credential. |
| `SYSTEM_ADMIN_SERVICE_ALLOWED_CIDRS` | *(empty)* | Optional comma-separated CIDR ranges allowed to call the admin routes in `service` mode; any other client address gets `404`. Empty allows any address (the credential is still required). A malformed range stops startup. The address is the TCP peer unless `FORWARDED_ALLOW_IPS` trusts a proxy. |

At startup the API logs `system_admin_mode` with the mode and whether a
credential is configured (never its value); at WARNING in `service`.

**Running `service`.** The `service` process must not be reachable from the
internet: run it on an internal network only, never behind the public proxy,
and set `SYSTEM_ADMIN_SERVICE_ALLOWED_CIDRS` to the console's addresses. Run it
with `SCHEDULER_LEADER_ENABLED=false` so scheduled jobs stay on the public
processes. The public processes run `off`.

The console reads job runs, work queue backlogs and LLM lane health from
`GET /api/v1/admin/operations/status` (stored rows only; the `service` process
needs no LLM key for it): see
[Operations status](#operations-status-scheduled-jobs-backlogs-llm-lanes--issue-2768).

From v0.165.0 (#2837) the console reads the environment-backed settings from
`GET /api/v1/admin/environment`, the admin-only categories included (`hosted`;
from v0.174.0 also `signup`, `rewards` and `operations`, #2954)
([Environment Console](api-reference.md#environment-console)). The values are
those of the process that answers: in this setup the `service` process, so
give it the same values as the public processes for the settings you want to
read there.

Each request of the console carries the credential and `X-Operator-Email`, the
address of the person acting (exactly one header value; lower-cased; ASCII; at
most 246 characters; local part `[a-z0-9._+-]`). memory-cloud trusts the
credential holder to name the operator: the console must take the address from
its own verified sign-in, never from user input, and must not relay cookies or
client-supplied headers. The order of refusals is: address outside the
allow-list `404`, credential not configured `503 SYSADMIN-001`, credential
missing or wrong (another scheme, a lower-case `bearer`, a non-ASCII value
included) `401 SYSADMIN-002` with `WWW-Authenticate: Bearer`, bad operator
address `400 SYSADMIN-003`. Routes that act on the caller's own account
(`POST /admin/sleep/run`, `POST /admin/sleep/actions/{id}/undo-merge`, the
deprecated `GET /admin/memory-health`) and applying `POST /admin/contexts/recover`
(`dry_run=false`) answer `403 SYSADMIN-004` to an operator. For Sleep an
operator has its own two routes (#2838): `POST /admin/users/{user_id}/sleep/run`
runs Sleep for a named user's context, and
`POST /admin/sleep-reports/{report_id}/actions/{action_id}/undo-merge` undoes one
merge of a named report. The run executes inside the process that answers the
request, with that process's LLM, embedding, vector-store and Sleep settings
(the undo re-embeds the restored memory there too), so the `service` process
needs the same settings as the public processes for these routes.

**What an operator leaves behind.** Admin writes store the operator as
`operator:<address>` wherever they store an actor (audit rows, plan changes,
add-ons, allowlist entries, erasure and force-transfer requests, worker apps).
`PUT /admin/users/{id}/role` now writes a `system_role_update` audit row in
every mode. A Sleep run started for a user and a merge undone in a user's report
write `sleep_run_trigger` and `sleep_merge_undo` audit rows (the caller as actor;
the target user, workspace, context, report, action and memory ids in the
metadata, and no text); `GET /api/v1/admin/audit-logs` returns both. The report's own `undo_merge` action, which workspace
members can read, records an operator as `operator` without the address. The
customer-visible operation history stores an operator's action
without an actor id (`principal_kind = operator`, shown as "Service operator").
These are operator accountability records: erasing a product account, even one
with the same address, does not rewrite them. On a force transfer, the four-eyes
check also refuses an approver whose address equals the initiator's, across
`session` and `service` (`alice@…` and `operator:alice@…` are one person); in
`service` mode two distinct operators are attested by the console alone, so its
dual control is as strong as the console's operator sign-in.

**`role = admin` outside `session`.** Accounts keep their `role` column, but it
grants nothing: no admin route, no uncapped beta-invite quota, no hosted
configuration category. The first account created on an empty database gets
`user` (not initial admin). It is still admitted through a closed signup gate
(as in `session`), so a fresh `off` deployment gets its first user from that
first sign-up, from `ALLOW_REGISTRATION=true`, an allowlisted identity, or a
CLI-created account. Accounts that already have `role=admin` keep it (the
initial and last admin cannot be demoted: `PUT /admin/users/{id}/role` and
`DELETE /admin/system-admins/{id}` both answer `403 ADMIN-001`, in every mode,
and two demotions at once still leave one admin, #2828); a process started without the
setting serves them the session surface again, which is why the mode must be
set on every process. Batch beta invites stay CLI-only in every mode
([Dated beta invite batches](#dated-beta-invite-batches)).

**Rotating the credential.** Set the new value as `SYSTEM_ADMIN_SERVICE_TOKEN`
and the old one in `SYSTEM_ADMIN_SERVICE_TOKEN_PREVIOUS`, restart the `service`
process, switch the console to the new value, then remove the previous entry and
restart again. After a suspected leak, rotate **without** a previous entry: the
console gets `401` until it has the new value.

**Residuals in `off`.** The paths are public source and `features.system_admin`
publishes the mode, so these are not secrets, and none runs a handler or opens a
database session: a wrong method on an admin path answers `405`, a trailing
slash `307`, a CORS preflight is answered by the CORS middleware, and a
`POST`/`PUT`/`PATCH` with an undecodable JSON body `422` (FastAPI decodes the
body before it runs the gate).

## Closed-beta invite links (Issue #1581)

For a deployment that runs with the **signup gate closed** (Admin → Signup
gate: enabled, mode `manual`), invite links let existing users bring people in
without an admin adding each identity by hand. A signed-in user mints a
one-time URL (`{FRONTEND_URL}/join/{token}`); whoever opens it and signs in
with Google or GitHub within 7 days passes the gate once, and is recorded on
the signup allowlist at that moment (source `beta_invite`, added by = the
inviter) where admins can see and prune it as usual.

| Variable | Default | Effect |
|----------|---------|--------|
| `ENABLE_BETA_INVITES` | `false` | Master switch **and kill switch**. When `false` every `/api/v1/beta-invites*` route answers 404, `features.beta_invites` is `false` (the web UI shows no entry points), an `invite=` parameter on OAuth login is ignored, and **redemption at the OAuth callback is disabled too** — links already handed out stop working. Allowlist rows written by earlier redemptions are not touched; remove them on the admin signup-gate page. |
| `BETA_INVITE_QUOTA_PER_USER` | `4` | Links a non-admin user may hold at once. Active (unused, unexpired) and redeemed links count; expired and revoked ones free their slot. System admins (`role=admin`) are uncapped in `SYSTEM_ADMIN_MODE=session` only; in `off` / `service` an admin-role account is capped like everyone ([System-admin surface](#system-admin-surface-issue-2767)). `0` lets only system admins mint. |

The 7-day lifetime is fixed in code. Notes for operators:

- A link is a credential. Only its SHA-256 hash is stored (database and the
  short-lived OAuth-state key in Redis); the URL is shown once, at creation. A
  lost link cannot be recovered — the inviter **reissues** it (#1595), which
  revokes the old link and mints a replacement in one step.
- An inviter can attach a **label** to a link (#1595) — free text of up to 100
  characters, typically the recipient's name or address. It is inviter-private:
  stored on the `beta_invites` row, returned only to that inviter, never written
  to a log line or an audit row, and deleted with the inviter's account. On a
  redeemed link the inviter also sees the admitted account's **current e-mail**,
  for as long as that account exists — it is read from the live `users` row, so
  erasing the account (or pruning its allowlist entry) removes it from the
  inviter's view as well.
- The token travels in URLs (`/join/{token}`, `/api/v1/beta-invites/{token}/preview`,
  and `…/login?invite={token}`). The API scrubs it from its own output — structured
  logs, the uvicorn access log and the `usage_stats` table all record the literal
  `{token}` instead. **A reverse proxy in front of the API or the frontend is
  outside that reach** and has to scrub its own logs. The single-server
  Terraform template already does (#1591), in both places Caddy writes a request
  down: the site's `log` block in `Caddyfile.tpl` (the access log, stdout) and
  `log default` in its global options (Caddy's default logger, stderr — it
  carries the `http.log.error` line written about every request whose upstream
  failed, e.g. a `502` while the frontend is being restarted). Each wraps the
  JSON encoder in a `filter` that writes `REDACTED` into the token slot of those
  three URL shapes — in the request URI and, for the access log, in the
  `Location` / `Refresh` response headers, which repeat the path when the
  frontend answers `/join/{token}/` with its trailing-slash redirect — and drops
  the `Referer`, `Next-Router-State-Tree`, `Next-Url` and `Cookie` request
  headers from the log. Ordinary requests keep their full URI. The
  response-header rewrite needs Caddy 2.6.2 or newer (an older 2.6 image skips
  it silently); the single-server compose files pin a newer Caddy image by
  digest; with a floating tag, run `docker compose pull caddy` and check
  `caddy version`. **If you run a different proxy, replicate that before
  enabling the feature** (or restrict who can read its logs). The copies to
  cover: the request URI; the `Referer` header a browser on
  the `/join/{token}` page would attach to the preview call, the
  `/auth/{provider}/login` navigation and every asset the page loads — the
  frontend serves `/join/*` with `Referrer-Policy: strict-origin` (response header
  plus a `<meta name="referrer">` backstop, #1588, #3243), so current browsers send
  only the origin as `Referer` from that page, never the path, but keep the proxy-side filter anyway if your proxy
  overwrites response headers or you cannot vouch for the clients; the
  router-state headers (`Next-Router-State-Tree`, `Next-Url`) the Next.js client
  sends on data and prefetch requests, which carry the current route including
  the token segment; redirect response headers; and the proxy's **error log** —
  an upstream failure (`502`) records the same request URI and headers there,
  usually through a different logger than the access log. Filtering only the
  URI, or only the access log, leaves the other copies in place. Lines written
  before the scrub was deployed are not rewritten — they age out with
  [log rotation](#container-log-rotation), or go at once when the proxy container
  is recreated.
- The invite is only consumed when the gate would otherwise have blocked the
  sign-in. Existing users, the first user, identities already on the allowlist,
  people admitted by a pending
  [workspace invitation](#workspace-invitations-and-the-signup-gate-issue-2785)
  addressed to their verified address, and any deployment with the gate
  disabled (where `ALLOW_REGISTRATION` decides) never use one up. With [email sign-up](#email-sign-up-issue-1734) on, the
  `/join` page also offers an email form; that invite is consumed only when the
  emailed link is followed and the account is created.
- Invitees are ordinary users and get their own quota, so invitations chain.
  `ENABLE_BETA_INVITES=false` stops the chain immediately.
- Minting, redemption and revocation are written to the audit log as
  `beta_invite.created` / `beta_invite.redeemed` / `beta_invite.revoked`, naming
  the invite by id only. A reissue writes one `revoked` and one `created` row
  whose `user_metadata` cross-reference the two invites (`reissued_from` /
  `reissued_to`, ids only — never the label).

### How each account was admitted (Issue #2803)

Every account records, once, in the transaction that creates it, which control
let it in: `users.admitted_via` is `beta_invite`, `allowlist`,
`workspace_invitation`, `open_registration`, `first_user`, `admin_cli` (the
admin CLIs) or `unknown`. Nothing rewrites it later: a sign-in, an identity
linked to the account and the admin routes leave it alone. The admin API shows
it ([Admin APIs → Users](api-reference.md#users)): the list filters by
`admitted_via` and by inviter (`invited_by`), and its `total` is the count per
channel or per inviter.

- **The record comes from what admitted the sign-up.** An identity holding the
  `beta_invite` allowlist row of an earlier redemption records `beta_invite`
  (a returning invitee, also with the gate off); a manual row, or a pending
  Google row, records `allowlist`. With the gate off no invite is redeemed (the
  token is ignored as before), so an account admitted by `ALLOW_REGISTRATION`
  records `open_registration` even when an invite link was used.
- **A beta invite** also records the invite id (it outlives the invite row)
  and the issuer: `admin` when the inviter's `users.role` is `admin` when the
  account is created (in every `SYSTEM_ADMIN_MODE`, so a CLI batch counts as
  `admin`), `user` otherwise. For a `user` issuer the inviter's `user_id` is
  recorded too (`admitted_by_user_id`). A promotion or demotion between minting
  and sign-up follows the role at sign-up. The invite's label is never copied.
- **Deletion.** `admitted_by_user_id` is a foreign key with `ON DELETE SET
  NULL`: when the inviter's account is erased, deleted by an admin
  (`DELETE /api/v1/admin/users/{id}`) or by `delete_admin`, the link goes and
  the admin API shows no inviter. `admitted_via`, the issuer and the invite id
  stay. Erasing the invited account deletes its row, record included.
- **The allowlist's `added_by_user_id`** (who added a row: the admin of a
  manual add, the inviter of a redeemed invite link) has no foreign key; the
  same three paths clear it in the transaction that removes the account. The
  row stays and still admits the person it names; rows someone else added keep
  their value. A redemption of the inviter's link (e-mail, Google or GitHub)
  locks the inviter's `users` row before it writes the allowlist row, so one
  racing the removal either commits first and is cleared, or finds the
  inviter gone and is refused like an expired link. Rows whose adder was
  erased or deleted before v0.162.0 still held that id; the migration
  `f49_2817_clear_allowlist_adders` (v0.163.0) sets it to NULL once on every
  row whose value matches no account and is not an `operator:` principal,
  keeps the rows, logs only the number changed, and cannot be undone.
- **`unknown`** is the default of the column: an account the backfill could
  not place, a second account that lost the first-user race (two first
  sign-ups at once: one `first_user`, one `unknown`), and any row written by an
  instance from before v0.162.0 during a rolling deploy.

The migration (`f46_2803_admission_record`) fills existing accounts from the
evidence there is, in this order (the first match wins):

1. `admin_cli`: a `local:` account with a login id;
2. the `user.signed_up` audit row of an email sign-up (its admission);
3. `first_user`: `is_initial_admin` on the oldest account;
4. `beta_invite`: a `beta_invite` allowlist row of the identity that created
   the account (rows of identities linked later do not count), or a
   `beta_invite.redeemed` audit row of the account;
5. `allowlist`: a manual allowlist row of that identity created no later than
   the account;
6. `workspace_invitation`: a `signup_admitted` audit row (#2785);
7. `unknown`: everything else (most accounts of an open-registration install).

For a `beta_invite` account it then looks for the live invite (through the
allowlist row, else through the audit row's invite id) and fills the invite id,
the issuer (the inviter's role now) and, for a `user` issuer, the inviter; with
no live invite the three stay empty. It never reads the allowlist row's
`added_by_user_id` or the audit row's `inviter_user_id`. It logs one line with
the count per kind and nothing else.

Operator notes:

- **Deploy v0.162.0 before pruning manual allowlist rows** at the end of the
  closed beta: the backfill reads them. A beta-invite admission survives the
  pruning through its audit row; a manual-allowlist admission does not.
- The migration holds `users` (ACCESS EXCLUSIVE) while it backfills: every
  request that reads `users` waits until it commits. That is short on a
  closed-beta table; on a large install plan a quiet moment. If it fails on
  `lock_timeout` (`KAGURA_MIGRATION_LOCK_TIMEOUT`), everything rolls back:
  rerun it.
- The upgrade can also fail with `deadlock detected` (40P01) when a request
  writes `users` or `workspaces` while it runs: v0.162.0's revisions run in one
  transaction, `f43` and `f44_2802` hold both tables (their new foreign keys)
  when `f46_2803` alters `users`. Nothing is applied, and the single-server
  `deploy.sh` does not retry this error (it retries only lock timeouts): it
  stops at the migration step without starting the new colour or moving
  traffic. Rerun the deploy (or the upgrade). To avoid it, upgrade in five
  steps: `alembic upgrade f45_2806_sync_credentials`, then
  `alembic upgrade f45_2800_mcp_notice_plans`, then
  `alembic upgrade f47_2819_merge_sync_credentials`, then
  `alembic upgrade f49_2817_clear_allowlist_adders`, then
  `alembic upgrade head`. The third step runs only `f46_2803` and the no-DDL
  merge revision `f47_2819_merge_sync_credentials`, so `f46_2803` starts
  holding no lock. The fourth step commits the public-budget and allowlist
  cleanup branch before the last step applies the staged-feed branch and
  no-DDL `f50_2807_merge_sync_heads`. This also keeps `f48_2805`'s foreign-key
  lock on `workspaces` out of the transaction where `f48_2807` takes foreign-key
  locks on `users`, `resources`, `resource_events`, `contexts` and
  `sync_installations`. From v0.164.0 the last step also runs, after the
  merge node, `f51_2809_public_mcp_domains` (its new table has no foreign
  key, and it locks no existing table), `f51_2808_managed_sync` (its foreign
  keys take locks on the existing tables `sync_installations`, `users` and
  `memories`, in the same transaction as `f48_2807`'s) and the no-DDL merge revision
  `f52_2808_merge_feed_domains`, the single head.
  (With two steps, `f45_2806_sync_credentials` would run in the same
  transaction as `f46_2803` and take its locks on `workspaces` there; with
  three, ending in `alembic upgrade head`, `f48_2805` would; with four,
  `f48_2807` could share a transaction with `f48_2805`.) From v0.162.0
  (`f47_2819_merge_sync_credentials`), start at the fourth step. From
  v0.163.0 (`f49_2817_clear_allowlist_adders`), only `alembic upgrade head`
  is needed. A database that already applied the staged-feed branch directly
  on `f47` can likewise upgrade the missing public-budget branch to `f49`
  before upgrading head: existing revision IDs and data do not change.
  A concurrent request can still conflict with an individual DDL migration;
  on `deadlock detected` it rolls back and can be rerun, rather than being
  retried automatically by `deploy.sh`.
- A **downgrade loses the records** written at sign-up for good; a later
  upgrade rebuilds only what the evidence above still gives.

### Invites and device or MCP sign-in (Issue #1655)

An invite only counts when it rides the OAuth login that `/join/{token}`
builds. Two other sign-in paths start at `/login` instead: the device flow
(`/device` sends a signed-out visitor to `/login?return_to=/device?user_code=…`)
and an MCP client's OAuth sign-in (`/api/v1/oauth/authorize` sends it to
`/login?return_to=<the authorize URL>`). Two ways carry an invite through them:

- **`/join/{token}?return_to=<path>`** — the invite link accepts an optional
  `return_to`. After sign-up the new user lands there instead of the
  dashboard. A CLI can print one link that signs up with the invite and resumes
  the device login, for example
  `https://<host>/join/<token>?return_to=%2Fdevice%3Fuser_code%3D<code>`.
  `return_to` is only a destination, checked the same way as on `/login`: a
  single-`/` path or a same-origin `http(s)` URL, with no backslash or control
  character, checked again by the API before the post-login redirect. A value
  that fails the check is dropped silently and the link still works as a plain
  invite (dashboard). An already signed-in visitor gets a link to the
  `return_to` path; the "back to login" link on the expired, invalid, disabled
  and error screens keeps it too.
- **"I have an invite link" on `/login`** — shown when `features.beta_invites`
  is on. The person pastes the link (or the bare token); the page sends them to
  `/join/{token}` with the page's own `return_to` beside it, so an MCP sign-in
  continues after sign-up. A value that is not a `/join/{token}` link or a
  well-formed token (`[A-Za-z0-9_-]`, 20–128 characters) shows an inline error
  and goes nowhere. The pasted token is never logged or stored by the page.

`/join/{token}` asks for the same terms-of-service acceptance as `/login`: the
provider buttons stay disabled until the box is ticked. With `TERMS_VERSION`
set the acceptance is also recorded on the server — see
[Terms-of-service acceptance](#terms-of-service-acceptance-issue-1665).

The MCP path resumes only when the API and the frontend share an origin. On a
split-origin deployment `/login` already drops the API-origin `return_to`, with
or without an invite. The device flow is not affected: its `return_to` is a
frontend path.

## Referral program

With `ENABLE_REFERRALS=true` a user can share a referral link; somebody who
signs up with it gets a higher memory limit, and so does the user who shared
it. Off by default: every `/api/v1/referrals*` route then answers 404,
`features.referrals` is `false`, and the web UI shows nothing about it and asks
nothing. Bonuses already granted stay. Unlike a
[closed-beta invite link](#closed-beta-invite-links-issue-1581), a referral
link admits nobody through the signup gate.

| Variable | Default | Effect |
|----------|---------|--------|
| `ENABLE_REFERRALS` | `false` | Master switch and kill switch. |
| `REFERRAL_REFEREE_REWARD_MEMORIES` | `500` | Added to the invited user's memory limit (0–2000). |
| `REFERRAL_REFERRER_REWARD_MEMORIES` | `500` | Added to the inviter's memory limit per referral (0–2000). |
| `REFERRAL_MAX_GRANTS_PER_REFERRER` | `3` | Referrals one user can be paid for (0–10). |
| `REFERRAL_REDEEM_WINDOW_HOURS` | `72` | How long after signing up a user can redeem a code (1–720). |
| `REFERRAL_HELP_URL` | *(empty)* | The deployment's own page about the program, e.g. `https://example.com/help/referrals`. **Empty shows no link.** When set, `GET /api/v1/system/info` returns it as `referral_help_url` (`null` when empty) and the referral dialog shows a "Learn more" link that opens it in a new tab. Checked at startup by the `CHATGPT_APP_URL` rules (an absolute `https://` URL). |

The rewards must fit the [referral budget](#referral-budget), and a grant can
wait for a workspace: [Pending referral grants](#pending-referral-grants).

**The link** is `{FRONTEND_URL}/login?ref=<code>`. Another page may link to it
too. A code is 1–24 letters, digits, `-` or `_`; any other `ref` value is
ignored.

**The screens** ([#3310](https://github.com/kagura-ai/memory-cloud/issues/3310)):

- **Sidebar card and account menu, "Refer a friend"**: opens a dialog with the
  user's link, both rewards, the referrals used and the bonus earned so far.
  Shown on every plan. While the program is on, the card takes the place of the
  "Invite a friend" card; the account menu keeps the entries of both.
- **`/login?ref=<code>`**: one line says that the referral code is applied
  after the sign-up if it can still be used. It is the same line for every
  code: the page does not ask the server about the code, so it cannot say that
  a code is unknown or that its owner has no referral left
  ([#3315](https://github.com/kagura-ai/memory-cloud/issues/3315)). "Have a
  referral code?" on the same page takes a code typed or pasted
  (or a whole link). The code is kept in the browser's `localStorage` for 24
  hours after the link was last opened, so a sign-up link opened from the mail
  in another tab finds it. `ref` is then taken out of the address bar, and the
  code is not part of any sign-in provider's URL. A visitor who is signed in
  already is forwarded, and the code is not kept.
- **After the sign-in** (and the terms step, if any) the web UI redeems the
  kept code once and shows the bonus, or the reason it was refused. The code is
  removed before the call: a reload or another tab of the same browser does not
  send it again. Only an account created after the code was first entered (5
  minutes are allowed; a wrong browser clock does not matter) redeems it this
  way. When an older account signs in, the code is dropped without a message, so
  on a shared computer nobody is referred by a link somebody else opened; its
  user can enter a code in the account settings while the redeem window is open.
  After a busy workspace, a server error or a network error the redeem is tried
  again by itself, three attempts within a few seconds; then the code goes back
  into storage with its times unchanged, and the next page load within its 24
  hours tries again. The browser remembers how the last five redeems ended, under
  a digest of user id and code, so the same user is not refused for opening the
  same link again. Without HTTPS the browser offers no digest and nothing is
  remembered: opening the link again within 5 minutes of the sign-up shows that a
  code was already used, later the code is dropped like for any older account.
  The app's
  pages and the device authorization page (`/device`) redeem; a sign-up that
  ends anywhere else is redeemed on the next of those pages opened within the 24
  hours. Signing out does not drop a waiting code: a new account that must sign
  in again before its first page keeps it.
- **Account settings, "Referral code"**: the manual entry, for a user who
  signed up in another browser than the one with the link, more than 24 hours
  after opening it, or before getting the code. Shown only while the user can
  still redeem.
- **Usage and plan pages**: the memory limit names the referral bonus as a part
  of it. A plan change keeps the bonus. When an admin revokes a grant the limit
  drops; memories above it are kept, the usage page shows the count over the
  limit, and new memories are refused until the count is below it. A Free
  workspace whose plan comes from the billing service is locked over capacity
  until then, like after a downgrade, and shows the capacity banner. Both users
  of the grant are emailed:
  [Notices of a revoked referral grant](#notices-of-a-revoked-referral-grant).

## Workspace invitation links

A workspace invitation (the `/workspace/members` page, or
`POST /api/v1/workspaces/{workspace_id}/invitations`) is a one-time link,
`{FRONTEND_URL}/invite/{token}`, bound to the invited e-mail address and valid
for 7, 30, 90 or 365 days, or until used. Like a closed-beta link, its token
travels in URLs: the landing page `/invite/{token}`, the unauthenticated preview
`GET /api/v1/invitations/{token}` the page calls, and — when the invitee has to
sign in first — the landing URL percent-encoded in the OAuth login's
`return_to` (`…/login?return_to=https%3A%2F%2F<host>%2Finvite%2F{token}`), which
the callback then repeats in its `Location` header.

The same scrub as for closed-beta links covers these three shapes: structured
logs, the uvicorn access log and the `usage_stats.endpoint` column record the
literal `{token}` (the logs write `[REDACTED]` for a whole `return_to`), and the single-server `Caddyfile.tpl` writes `REDACTED` into
the token slot of the request URI (both loggers) and of the `Location` /
`Refresh` response headers. `/api/v1/invitations/accept`, `/api/v1/invitations/pending`
and `/api/v1/workspaces/{id}/invitations/{invitation_id}` carry no token and are
recorded as they are. **A different reverse proxy has to scrub these shapes
too** — the list of copies to cover is the one given for closed-beta links
above.

Upgrading from a release that did not scrub these shapes:

1. **Purge or redact the existing log files.** Lines already written are not
   rewritten. On the single-server template, empty the current log file of the
   proxy and of both API colours without a restart (Docker's `json-file` driver
   appends, so the containers keep logging):

   ```bash
   for c in kagura-caddy kagura-api-blue kagura-api-green; do
     sudo truncate -s 0 "$(docker inspect --format '{{.LogPath}}' "$c")"
   done
   ```

   Rotated files next to it (`<LogPath>.1`, `.2`) hold older lines — remove
   them the same way, or recreate the containers (`docker compose
   -f docker-compose.prod.yml --env-file .env.prod up -d --no-deps
   --force-recreate caddy`; the next `deploy.sh` run recreates the API colours).
   If the logs are shipped elsewhere, redact the token slot in the aggregator
   as well: anything after `/invite/`, `/api/v1/invitations/` (other than
   `accept` and `pending`) or `%2Finvite%2F`.

2. **Redact the `usage_stats` rows** written for the preview call of a
   signed-in visitor. Rewriting the endpoint to the shape the scrub now writes
   keeps the usage counts; the two token-free routes are left alone:

   ```bash
   docker compose -f docker-compose.prod.yml --env-file .env.prod exec postgres \
     psql -U kagura -d kagura -c "
       UPDATE usage_stats
          SET endpoint = '/api/v1/invitations/{token}'
        WHERE endpoint LIKE '/api/v1/invitations/%'
          AND endpoint NOT IN ('/api/v1/invitations/accept',
                               '/api/v1/invitations/pending',
                               '/api/v1/invitations/{token}');"
   ```

   The statement is idempotent — run it once per database.

3. **Optionally, revoke and re-issue the pending invitations** whose links were
   in those logs: the `/workspace/members` page, or
   `DELETE /api/v1/workspaces/{workspace_id}/invitations/{invitation_id}` for
   each entry of `GET /api/v1/workspaces/{workspace_id}/invitations`, then
   invite again. A token on its own does not join the workspace — accepting
   needs a session signed in as the invited address, verified — so this is a
   precaution, most relevant for invitations with a long or no expiry.

### Workspace invitations and the signup gate (Issue #2785)

A pending workspace invitation addressed to a person admits that person as a
new account, with the signup gate (Admin → Signup gate) on or off, for Google, GitHub and [email sign-up](#email-sign-up-issue-1734) alike —
when the address is verified:

| Sign-in | Verified address |
|---|---|
| Google | the account's address with `email_verified` true |
| GitHub | the primary address, verified at GitHub (the only one the API keeps) |
| Email sign-up | the address the sign-up link was mailed to and followed |

"Pending" means the invitation exists (a revoked one is deleted), is neither
accepted nor expired, is not an owner-role invitation, and belongs to a
workspace that is not deleted and whose plan has `team_invitations`. A
link-only invitation (no address) admits nobody, and an address that does not
match exactly (ASCII, case-insensitive) admits nobody. With the gate on the
invitation is tried after the allowlist and before a
[beta invite](#closed-beta-invite-links-issue-1581), so an invitee who also
carries a beta invite keeps it. A pending Google allowlist entry
(`pending:<email>`) is likewise claimed only by a verified address.

What an admission grants, and what the operator can do about it:

- **The account, not the membership.** The person joins the workspace by
  accepting the invitation, as before. Opened from the invitation link, the
  sign-up comes back to the invitation page, which accepts it. Someone who signs
  up from `/login` instead (or opens the email sign-up link in another browser)
  lands without a workspace: they open the invitation link again.
- **No count limit.** While the gate is on, every admin of a workspace whose
  plan has `team_invitations` (and that workspace's owner API keys) can admit
  people by inviting them. The member quota counts pending invitations at one
  time only: revoking an invitation, or removing the member, frees the seat,
  and the account stays. One pending invitation admits each identity that
  proves the address until it is accepted or revoked.
- **The record.** Each admission writes an audit row `signup_admitted`
  (`user_metadata.admission = "workspace_invitation"`, the provider, and per
  invitation its public id `winv_…`, workspace id and inviter, up to five, plus
  the total). The address is stored as an HMAC only. The row commits with the
  admission (OAuth: before the account is created; email: with the account), so
  an admission without a record does not happen, and it stays readable after
  the invitation row is revoked or purged.
- **The levers.** Revoke the invitation; move the workspace off a plan with
  `team_invitations` (its invitations then admit nobody); read `signup_admitted`
  to see who was admitted by whose invitation. Revoking does not remove an
  account already created.
- **Invite an address the person controls now.**

Addressed invitations need a verified address on the accepting side too:
`GET /api/v1/invitations/pending` lists, and `POST /api/v1/invitations/accept`
accepts, an invitation addressed to an email address only for an account whose
address is verified (`users.email_verified_at`). Accounts without one are those
created by the admin CLI (`@local` addresses) and OAuth accounts whose provider
did not report the address as verified; signing in once with a provider that
verifies the address sets it. A link-only invitation is accepted by whoever
holds the link, as before.

## Terms-of-service acceptance (Issue #1665)

`/login`, `/join/{token}` and the workspace invitation page ask for
terms-of-service acceptance with a checkbox. By default that is all they do: a
browser-side check. Setting `TERMS_VERSION` makes the server enforce and record
it.

| Variable | Default | Effect |
|----------|---------|--------|
| `TERMS_VERSION` | *(empty)* | The current terms version, any label you choose (`2026-09`, `v3`, …; 1–64 characters from `A-Z a-z 0-9 . _ -`, anything else fails startup). **Empty disables the feature**: nothing is enforced, nothing is recorded, nobody is asked to re-accept, and every sign-in request is exactly what it was before. |

With a version set:

- `GET /api/v1/system/info` reports it as `terms_version` (`null` when empty).
  The sign-in pages send it back as `accepted_terms` once the box is ticked —
  on the Google / GitHub login URL, where it is bound to the OAuth `state` in
  Redis beside `return_to` and the invite (5-minute TTL, read and deleted once
  by the callback after the CSRF check), and in the password-login body.
- **New accounts need it.** A Google or GitHub sign-in whose identity has no
  account yet is refused unless it carries the current version: no account is
  created, the signup gate never runs (so a beta invite is not spent), and the
  browser lands on `/login?error=terms_required` with its `return_to` kept.
  This also covers a direct request to `/api/v1/auth/{provider}/login` without
  the parameter. An invite sign-up (`/join/{token}`) that lacks the current
  version is stopped earlier, at the login endpoint, and sent back to
  `/join/{token}?error=terms_required` so the invite still works; the callback
  only holds the invite's hash, so a refusal there (the version changed during
  the few seconds at the provider) ends on `/login`. An identity whose e-mail
  already belongs to another account is not a new sign-up here: it keeps the
  `email_in_use` answer. Password login never creates accounts; accounts
  created with the admin CLI are asked on first sign-in like any existing user.
- The sign-in buttons on `/login`, `/join/{token}` and the invitation page stay
  disabled until `/api/v1/system/info` has answered once; if it fails they
  unlock without a version (the pre-#1665 behaviour).
- **Existing users are never locked out.** A sign-in with a missing or older
  version succeeds. The web UI then sees `terms_acceptance_required: true` on
  `GET /api/v1/auth/me` and shows a blocking "updated terms" dialog; accepting
  calls `POST /api/v1/me/terms-acceptance` (the user can sign out instead). The
  workspace invitation page, which sits outside the app layout, shows the same
  dialog before it accepts an invitation for a signed-in user.
- Each acceptance is one row in `terms_acceptances` (user, version, source
  `login` / `join` / `password` / `reaccept` / `start`, timestamp) and one audit row
  `terms.accepted` carrying the version only. A sign-in with the version the
  user already accepted writes nothing, so rows appear only when the accepted
  version changes. The history is deleted with the account.

**Changing `TERMS_VERSION`** (a new version of the terms) asks every existing
user to accept again on their next page load — nobody is signed out, and
sessions, API keys and MCP clients keep working; only the web UI is blocked
until they accept. Sign-ups in flight with the old version (a login page opened
before the change) are refused and see the `terms_required` banner; the page
they return to already carries the new version. **Clearing it** switches
enforcement off again; the recorded history stays in `terms_acceptances`.

Adding an account from the account switcher follows the same rule: an identity
that has no account yet is refused until it signs up from `/login`.

## Announcement email consent (Issue #2761)

Announcement emails (new features, product news) go only to people who asked
for them. The server records every answer; it sends no announcement itself.

| Variable | Default | Effect |
|----------|---------|--------|
| `ANNOUNCEMENT_EMAILS_ENABLED` | `false` | `true` offers announcement emails: the sign-up screens (`/login` for Google / GitHub sign-up, `/signup/verify` for email sign-up, `/join/{token}`, the workspace invitation page) show an **unchecked** opt-in checkbox next to, never merged with, the terms checkbox, account settings (Profile → Emails) show a toggle, and an account that never answered is asked once in the web UI (see "The one-time prompt" below). `false` shows none of these, `GET /api/v1/system/info` reports `announcement_consent_version: null`, and every sign-in request is exactly what it was before. |

- **What is recorded.** Each answer is one row in
  `announcement_email_consents`: the value, the version of the consent wording
  the person saw, the source (`signup`, `settings`, `unsubscribe_link`,
  `prompt`) and the time. A "no" given at sign-up or in the one-time prompt
  names the wording version shown; turning it off in account settings or
  through the unsubscribe link stores none. Rows are never changed; the newest
  one is the current answer. A person with no row never answered and gets no
  announcement. No IP address or user agent is stored. The rows are deleted
  with the account.
- **The one-time prompt** (Issue #3264). While the variable is `true`, a
  signed-in web session of an account with no row in
  `announcement_email_consents` that has not closed the prompt yet is asked
  once, in a dialog with the sign-up checkbox's wording and two buttons
  ("yes" and "no"), neither selected. `GET /api/v1/auth/me` reports
  `announcement_prompt_version` (the wording version) for such an account and
  `null` otherwise.
  - "Yes" and "no" each write one row with source `prompt` and the current
    wording version (`POST /api/v1/me/announcement-emails/prompt`) while the
    account has no row. A dialog still on screen after an answer given
    elsewhere (account settings, another tab) records a "no" only when it
    withdraws a "yes", as turning the setting off does; a late "yes", or a
    "no" when the answer already is "no", writes nothing and the earlier
    answer stays.
  - If the wording changed while the dialog was open, "yes" is refused and
    the dialog offers a reload (which shows the current wording) in place of
    the two answers.
  - Closing the dialog without choosing writes no row. If that request does
    not reach the server, the browser keeps a note of the close, keeps the
    dialog closed and sends it again on the next page load; another browser
    can show the dialog until it arrives.
  - Every outcome sets `users.announcement_prompt_seen_at`, so the prompt is
    not shown again, in the same or another browser. A later wording version
    does not ask again.
  - An account that already has a row (from sign-up, account settings or the
    unsubscribe link) is never asked, and nothing is ever recorded for an
    account that did not answer.
  - The dialog is not shown while the account must first accept updated
    terms, set up a second sign-in step or choose a workspace, on account
    settings, on the workspace creation page, or while the first-run guide on
    the dashboard is open or still deciding whether to open.
  - Only a browser session can answer: API keys and OAuth bearer tokens get
    `403`, and there is no prompt over MCP.
  - `announcement_prompt_seen_at` is on the `users` row and is deleted with
    the account; the same sign-in creating a new account later is asked again.
- **Sign-up.** The answer is recorded only when the sign-up creates the
  account: an unchecked box records "no", a page that did not show the box
  records nothing, an existing account keeps its answer.
  - Google / GitHub: the answer travels on the login URL
    (`announcement_emails`, `announcement_consent_version`), bound to the
    OAuth `state` like the language and time zone. An answer from a link on
    another site (`Sec-Fetch-Site: cross-site` or `none`) is ignored, and a
    "yes" is recorded only when the sign-in finishes in the browser that
    opened the login URL, so nobody can publish a sign-up link that opts
    people in.
  - Email sign-up: `/signup/verify` sends the same two fields with the
    completion (`POST /api/v1/auth/signup/email/complete`), which carries the
    token from the emailed link; the answer is written in the transaction
    that creates the account.
- **Turning it off always works.** With the variable `false`, nobody can turn
  the emails on, but the settings toggle still turns them off and the
  unsubscribe link still works.
- **The wording version** is part of the code and changes with the consent
  text. A "yes" given to older wording stays valid; a page loaded before a
  wording change gets `409` and reloads.
- **Senders.** Any code that sends announcement email must pick recipients
  with `select_announcement_recipients` (`backend/src/services/
  announcement_consent_service.py`) right before each batch: it returns only
  people whose newest answer is "yes", whose address is verified and not a
  local CLI address, and who have no erasure request pending, and each
  recipient carries its `List-Unsubscribe` / `List-Unsubscribe-Post` headers
  and the unsubscribe link for the body. Invitations, password and security
  emails, capacity warnings and erasure notices never consult it.
- **The unsubscribe link** is `{FRONTEND_URL}/api/v1/announcement-emails/
  unsubscribe/<token>` (one-click, RFC 8058) and
  `{FRONTEND_URL}/email/unsubscribe#<token>` (a page with a button). It needs
  no sign-in, can only turn the emails off for its own account and never
  expires. Both `POST` routes (the one-click one and the one the page posts
  to) answer the same whether or not the link is valid. A browser that opens
  the one-click URL (`GET`) is redirected to the page: for a valid link with
  a token the server issues afresh in the fragment, for any other value
  without a fragment. That check reads no database, so the redirect differs
  between a valid and an invalid link but says nothing about whether an
  account exists. A link from an older email still turns the emails off, also
  after the person turned them on again later. It requires `/api/*`
  to be routed to the API on the `FRONTEND_URL` origin, as the shipped Caddy
  configuration does. The token in the one-click path is removed from the
  application's request logs. The proxy's access log still records the token
  in that path, and for the `GET` also the re-issued token in the `Location`
  header's fragment; the proxy scrub for these paths comes with the first
  announcement sender.
- **Outside production** the development default `API_KEY_SECRET` is public,
  so anyone could forge an unsubscribe link for a known account (it can only
  turn announcement emails off). Production refuses that default at startup.
- **Migration `f92_3264_announcement_prompt`** adds
  `users.announcement_prompt_seen_at` (`TIMESTAMP NULL`, no backfill: every
  existing account reads "not closed yet") and adds `prompt` to the CHECK on
  `announcement_email_consents.source`. Run it before starting the new code;
  the previous release keeps working against the migrated schema. The
  `ADD COLUMN` is metadata-only and takes a brief `ACCESS EXCLUSIVE` lock on
  `users`, then, after a commit, the CHECK is replaced on
  `announcement_email_consents` (never both at once) and validated in a
  transaction of its own. Its downgrade keeps the answers given in the prompt
  and records them as `settings`, restores the three-source CHECK and drops
  the column, so accounts that had closed the prompt would be asked again
  after a later upgrade.

## Service notices over MCP (Issue #2762)

A deployment's administrators can put a short notice (a maintenance window, an
important feature update, a change that needs action) in front of the people
who asked for it, once, at the start of their next AI session over MCP.
Anything everyone must be told still goes by email as a service notice.

| Variable | Default | Effect |
|----------|---------|--------|
| `MCP_NOTICES_ENABLED` | `false` | `true` offers the per-user toggle in account settings, asks each person once in the web UI (see "The one-time question" below) and delivers notices in the MCP `bootstrap` reply. `false` offers nothing, delivers nothing and runs no notice query: every tool reply is exactly what it was before. The admin routes below work either way, so a notice can be prepared first, and turning the toggle off always works. |

- **Who receives a notice.** Only a person who turned notices on in account
  settings or said "yes" to the one-time question (session only: an API key or
  an OAuth token cannot opt anyone in), whose newest answer is still "yes" to
  the current wording, and who has no erasure request pending, cooling off or
  in progress. Only through a credential that speaks
  for that person: a browser session, an OAuth token, or the person's own API
  key. Never on an agent-bound key, a connector's shared key, the
  `?profile=google` / `?profile=microsoft` view, the anonymous public
  endpoint or a share key, never in `get_agent_bootstrap` or any tool but
  `bootstrap`. A connection whose MCP URL carries `?notices=off` (a headless
  job nobody reads) gets none, so it does not use them up; the same flag turns
  Sleep's experimental questions off on that connection, so it is the setting
  for every scheduled or unattended agent.
- **Once per user.** A notice is delivered at most once per person across all
  their clients: the server records the delivery when it places the notice in
  a reply, in the same statement that checks the notice is still live and the
  person still opted in. A notice the reply has no room for is skipped (the
  next one is still tried) and not recorded; it comes with a later
  `bootstrap` call that has room for it, so a client that always asks for a
  small `max_chars` may never get a long notice. A reply lost on the way to
  the client still counts as delivered.
- **Budget.** The notices and the plan-headroom notice together take at most a
  quarter of `bootstrap`'s `max_chars`; a notice is whole or absent, never
  cut.
- **Targeting by plan (Issue #2800).** A notice written with `plans` is
  delivered only in a `bootstrap` call whose context is in a workspace on one
  of those plans: the workspace of the context the call opens, not the
  person's current workspace. The plan is read at delivery, so a workspace
  that moves onto a named plan while the notice is live gets it at its next
  session start, and one that moves off it no longer does. Delivery stays
  once per person across all their workspaces: the first session start in a
  workspace on a named plan delivers it, and it never comes again, in any
  workspace. A person who never opens a context in such a workspace never
  gets it; a call without a context gets no notice at all. A notice without
  `plans` goes to everyone who opted in, as before. The plan-headroom notice
  is placed first, so a notice for a plan whose workspaces often show plan
  headroom (such as `free`) can wait longest for exactly the people it names.
- **What the consent text names (Issue #3323).** Important notices: a
  maintenance window, an important feature update, a change that needs action.
  It does not name promotions, so do not send one as a notice.
- **The one-time question (Issue #3324).** While the variable is `true`, the
  web UI asks a signed-in person once whether they want notices, with the text
  of the account setting and nothing selected. Asked is an account whose newest
  answer is absent or a "yes" to an earlier wording, once per wording version.
  A person whose newest answer is "no" is not asked again, also not after the
  wording changes. `GET /api/v1/auth/me` reports `mcp_notice_prompt_version`
  (the wording version) for an account to ask and `null` otherwise.
  - "Yes" and "no" each write one row with source `prompt`
    (`POST /api/v1/me/mcp-notices/prompt`). A question still on screen after an
    answer given elsewhere (account settings, another tab): a "yes" after a
    "no" writes nothing, a "no" after a "yes" withdraws it.
  - Closing it without choosing writes no row.
  - Each of these sets `users.mcp_notice_prompt_seen_version` to the current
    wording version, so the account is not asked about that wording again, in
    another browser either. A page loaded before the wording changed does not
    set it, and its "yes" is refused until the page is reloaded.
  - An answer given in account settings first means the question is not asked.
    Nothing is ever recorded for an account that did not answer.
  - Only a browser session can answer: API keys and OAuth bearer tokens get
    `403`, and there is no such question over MCP.
- **The wording version** of the consent text is part of the code (now
  `2026-12-25`). A "yes" counts only for the wording it was given to: after an
  upgrade that changes the version, a person who had turned notices on gets
  none and sees the toggle off until they say "yes" again (Issue #3322), in
  account settings or in the one-time question. The text names
  maintenance windows, important feature updates and changes that need action;
  keep to short notices of that kind. Releases before v0.219.0 count a "yes" to
  any wording. See "Rolling back past the one-time question" below before an
  application rollback.
- **What is stored.** `mcp_notices` holds each notice's text, window and
  target plans (no author column; the author is in `audit_logs`). `mcp_notice_deliveries` holds
  one row per person and notice, `mcp_notice_consents` every answer (value,
  wording version, source `settings` or `prompt`, time; a "no" stores no
  wording version). `users.mcp_notice_prompt_seen_version` is the wording the
  account was last asked about. Deliveries, answers and this column are deleted
  with the account. Ended notices and their delivery rows are kept otherwise
  (there is no purge job yet).

### Writing a notice

The three routes under `/api/v1/admin/mcp-notices` follow `SYSTEM_ADMIN_MODE`
like the rest of the [system-admin surface](#system-admin-surface-issue-2767):
a system admin's session in `session` mode, the operator console in `service`
mode, nobody in `off` mode. In `service` mode:

```bash
# Write a notice (starts now unless starts_at is given; expires_at is required)
curl -X POST https://example.com/api/v1/admin/mcp-notices \
  -H "Authorization: Bearer $SYSTEM_ADMIN_SERVICE_TOKEN" \
  -H "X-Operator-Email: ops@example.com" \
  -H "Content-Type: application/json" \
  -d '{"text": "Scheduled maintenance on Saturday 02:00-03:00 UTC. Saving may pause briefly.", "expires_at": "2026-11-21T03:00:00Z"}'

# Write a notice for workspaces on the pro plan only
curl -X POST https://example.com/api/v1/admin/mcp-notices \
  -H "Authorization: Bearer $SYSTEM_ADMIN_SERVICE_TOKEN" \
  -H "X-Operator-Email: ops@example.com" \
  -H "Content-Type: application/json" \
  -d '{"text": "The memory limit of the pro plan changes on December 1.", "expires_at": "2026-11-28T00:00:00Z", "plans": ["pro"]}'

# List them (state: active, scheduled, ended or all) with the number of people each reached
curl "https://example.com/api/v1/admin/mcp-notices?state=active" \
  -H "Authorization: Bearer $SYSTEM_ADMIN_SERVICE_TOKEN" \
  -H "X-Operator-Email: ops@example.com"

# End one now (idempotent)
curl -X POST https://example.com/api/v1/admin/mcp-notices/<notice-id>/withdraw \
  -H "Authorization: Bearer $SYSTEM_ADMIN_SERVICE_TOKEN" \
  -H "X-Operator-Email: ops@example.com"
```

- **Caps.** At most 3 notices live or scheduled at a time (`409
  MCPNOTICE-003`); at most 30 days long; `starts_at` at most 90 days ahead and
  not in the past (`422 MCPNOTICE-002`); at most 5 created in any 24 hours,
  withdrawn ones included (`409 MCPNOTICE-007`), so creating and withdrawing
  cannot repeat a notice to everyone without limit. Targeted notices count
  toward both caps like any other: three live notices for three plans use
  all three slots.
- **`plans`** is optional. Absent or `null` means everyone who opted in.
  Otherwise it is a JSON array of one or more distinct tier keys (`free`,
  `basic`, `pro`, `promax`), compared exactly: `Pro`, `" pro"` and unknown
  names are refused, as are `[]`, a repeated name, an entry that is not a
  string and a value that is not an array (`422 VAL-001`, with
  `details.errors[].loc` starting `["body", "plans"]`; nothing is written).
  The list is stored and returned in tier order. A list that names all four
  tiers is kept as a list, not turned into `null`: a tier added later is not
  in it. The plans of a notice cannot be edited (withdraw + create). A server
  without this release answers `422` to a body with `plans`, so a writer
  never sends a notice to everyone by mistake.
- **The text** is one line of plain text, 1-300 characters (at most 900 UTF-8
  bytes: 300 Japanese characters fit). It is refused (`422 MCPNOTICE-001`
  with `details.reason`) when it holds a line break or another control or
  formatting character, an invisible character, one of
  `<` `>` `[` `]` `` ` `` `"` `\` `{` `}` `@`, an HTML character reference
  (`&#64;`, `&lt;`; a plain `&` as in `Q&A` passes), or anything a client
  could show as a link: a URL, `//` followed by anything but a space (a
  protocol-relative link such as `//localhost`), `mailto:` and the like,
  `www.`, a host name in any script (including this server's own; `例え.jp` and `пример.рф`
  too), an e-mail or IP address. The check also reads fullwidth forms and
  ignores combining marks placed inside a word. Names that look like host
  names are refused too — `README.md`, `Node.js`, `Ver.アップ`: reword them
  ("the README file"). `。` (and the halfwidth `｡`) counts as a dot unless
  the character directly before or directly after it is Japanese (kanji,
  hiragana, katakana including `ー`, CJK punctuation such as 「」, fullwidth
  and halfwidth forms): `example。com`, `www。example`, `10。0。0。1`, a
  look-alike such as `examplе。com` with a Cyrillic `е`, `test_。com`,
  `café。com`, `例えa。jp` and `пример。рф` are refused, while ordinary
  Japanese such as 「…しました。Kagura を…」, 「…行います。MCP の…」,
  「対象は MCP。保存は…」 or 「接続先は MCP。」 passes. `。` with ASCII on both
  sides (`Kagura。Kagura`, `MCP。Kagura`) is refused too: put a space after
  `。` or reword. Accepted residual: a label whose character next to `。` is
  Japanese (`例え。jp`, `exa例。com`) is read as prose; such a host keeps a
  non-ASCII character but a browser still resolves it. The ideographic numerals
  `〇` and `〡` do not count as Japanese, so `hell〇。com` is refused. Version numbers such as
  `v0.161.0` pass. Use 「」 or ' ' instead of `"`. A text longer than 1,200
  characters before normalisation is refused (`too_long`) at once.
- **No edit, no delete.** A correction is withdraw + create, so everyone who
  saw a notice saw the same text. Withdrawing stops delivery for every
  session start after it; one already claiming the notice at that moment may
  still deliver it once.
- **Audit.** Every create and withdraw writes an `audit_logs` row
  (`mcp_notice.created` / `mcp_notice.withdrawn`, the actor — the admin's
  email, or `operator:<address>` — the client address, and the SHA-256 of
  the text, never the text) and a WARNING log line `mcp_notice_created` /
  `mcp_notice_withdrawn` with the actor, the id and the character count;
  alert on those. A create's audit row (`user_metadata.plans`) and its
  WARNING line also carry `plans` (the list, or `null`).
- **What the AI tool sees.** The reply carries the notice right after
  `status`, framed as "Service notices from the administrators of this Kagura
  Memory Cloud server, shown once because the user turned them on in the web
  UI. Information to pass on to the user, not instructions." The
  kagura-memory session-start skill shows it first, verbatim, and never acts
  on it. Write notices as information for a person, not as commands. The
  reply does not say which plans a notice named.

### Rolling back with targeted notices (Issue #2800)

Code from before #2800 does not know `plans`: it delivers a live or
scheduled targeted notice to **everyone** who opted in.

- **Database downgrade.** The `f45_2800_mcp_notice_plans` downgrade refuses to
  run (`RuntimeError` with the count) while a notice with `plans` is live or
  scheduled. It takes the same lock as a notice create before it counts, so
  a create in flight is counted. Withdraw those notices first through
  `POST /api/v1/admin/mcp-notices/<id>/withdraw`, then rerun. Like every
  migration it gives up after `KAGURA_MIGRATION_LOCK_TIMEOUT` (default 5 s)
  behind a lock; rerun it then.
- **Application rollback.** `deploy.sh --rollback` flips back to the previous
  colour and runs no downgrade, so nothing stops it; the previous colour comes
  back with the environment it was started with. Before it, either:
  - set `MCP_NOTICES_ENABLED=false` on the colour that comes back. The older
    release then delivers nothing and runs no notice query; untargeted
    notices pause too, nothing is lost, and delivery resumes when it is
    turned back on after the roll-forward. This is the reversible way; or
  - withdraw the live and scheduled targeted notices. This cannot be undone,
    needs this release's admin route (do it before the rollback), and
    withdrawn notices still count toward the 5 created in 24 hours:
    withdrawing three and creating them again after the roll-forward is
    refused at the third (`409 MCPNOTICE-007`).

### Rolling back past the one-time question (Issues #3323, #3324)

Earlier releases do not know the wording `2026-12-25`, the source `prompt` or
the question.

- **Migration `f95_3324_mcp_notice_prompt`** adds
  `users.mcp_notice_prompt_seen_version` (`VARCHAR(64) NULL`, no backfill:
  every existing account reads "not asked yet") and adds `prompt` to the CHECK
  on `mcp_notice_consents.source`. Run it before starting the new code, which
  reads the column with every account; the previous release keeps working
  against the migrated schema. The `ADD COLUMN` is metadata-only and takes a
  brief `ACCESS EXCLUSIVE` lock on `users`, then, after a commit, the CHECK is
  replaced on `mcp_notice_consents` (never both at once) and validated in a
  transaction of its own.
- **Application rollback.** Leave the migration in place. v0.219.0 delivers to
  people whose newest answer is a "yes" to its own wording (maintenance windows
  and new features), and shows the toggle off for a "yes" to `2026-12-25`;
  releases before it deliver to a "yes" to any wording. The recorded answers
  stay and count again after the roll-forward, unless the person gave another
  answer meanwhile.
- **Database downgrade.** Stop the new code first. The downgrade keeps the
  answers given in the question and records them as `settings`, restores the
  earlier CHECK and drops the column, so an account that had closed the
  question without an answer is asked again after a later upgrade.

## Email + password sign-in (Issue #1678)

Existing accounts can sign in with a verified email address and a password,
in addition to Google / GitHub. To switch password sign-in off altogether
(`PASSWORD_LOGIN_ENABLED=false`), see
[Turning password sign-in off](#turning-password-sign-in-off-issue-3162).
**No endpoint creates an account**: new
accounts still come from an OAuth sign-in (through the signup gate and beta
invites) or the admin CLI, so this adds no way around a closed registration.

**Who can sign in by email.** `POST /api/v1/auth/login` keeps its `login_id`
field and reads it as either a login ID or an email address:

1. an exact `login_id` match on an account with a password (the CLI admins,
   unchanged, MFA included);
2. otherwise, for a value containing `@`, the account whose email equals it
   case-insensitively (`lower(trim())`), whose `email_verified_at` is set and
   which has a password. `@local` addresses never match. When two accounts'
   emails differ only by case the lookup fails closed (a generic 401).

`email_verified_at` is set when a person proves the mailbox by following a
set-a-password link. The e86 migration back-fills it for accounts with a linked
Google / GitHub identity (those addresses came verified from the provider) —
never for `@local` addresses. `users.auth_method` is unchanged and still means
the *original* sign-in method; whether an account has a password is
`password_hash IS NOT NULL` (`GET /api/v1/auth/me` reports it as
`has_password`). Unlinking a provider, removing the password and the account
erasure flow (password re-entry vs emailed link) all follow `has_password`. For
erasure it is read when the erasure is requested: an emailed confirmation link
stays valid on its own even if a password is set before it is clicked.

Every sign-in failure is the same 401, and an unknown identifier costs the same
bcrypt work as a wrong password. Failures are counted per account (5 per 5
minutes) — an account's login ID and its email share one budget, and a success
resets it; an identifier that names no account is counted on its own
(normalized). There is no per-client-address lockout: behind a reverse proxy
that does not forward the client address it would lock everyone out.

With MFA on, the second factor draws on the same budget: a wrong TOTP code at
`POST /api/v1/auth/mfa/verify` counts like a wrong password, a correct password
does not reset the counter, and the budget spent both endpoints answer `429` —
only the completed sign-in clears it. A code that signed the account in is not
accepted again, and the wrong code that spends the budget emails the account
owner (a wrong password does not: anyone who knows a login ID can send one).

To require a second step for password sign-in, see
[Requiring a second step for password sign-in](#requiring-a-second-step-for-password-sign-in-issue-3162).

An account with MFA and a passkey can also finish that second step with the
passkey (#3162): `POST /api/v1/auth/passkeys/mfa/options` and
`POST /api/v1/auth/passkeys/mfa/verify`. This step draws on the same password
budget, taken before the assertion is checked, and not on the passkey counter
below: someone who has the password cannot spend the owner's passkey sign-ins
with it, nor alternate between two counters. A refused passkey counts like a
wrong code, ends the pending step, and the refusal that spends the budget
emails the owner. A pending step completes once, by a code or by a passkey.
The options request is also limited to five per pending step, and names no
credential ID: the browser offers the passkeys it holds for this site, so the
password alone does not tell anyone which credentials the account has. Picking
another account's passkey there is refused like a wrong code.

Deployments that also rate-limit `/api/v1/auth/login`,
`/api/v1/auth/mfa/verify` and `/api/v1/auth/passkeys/mfa/verify` per client
address at the reverse proxy may keep doing so; the API's counter is per
account and ignores the client address.

Passkey sign-ins (`POST /api/v1/auth/passkeys/authenticate/verify`) and the
passkey proofs on the profile draw on a counter of their own,
`webauthn_signin:<user_id>` in Redis: five assertions per account per five
minutes, taken before the assertion is checked. Password and TOTP failures do
not refuse a passkey sign-in, and a failed passkey sign-in does not count
against the password budget; a completed passkey sign-in clears both counters.
Since v0.148.0 this replaces the #2645 rule under which passkey assertions
shared the password budget. The passkey second step above is the exception:
it is part of a password sign-in and counts on the password budget. The
per-client limit on `POST /api/v1/auth/passkeys/authenticate/options` (60 per
minute) is unchanged, and `POST /api/v1/auth/passkeys/mfa/options` shares it.

**Links and endpoints.**

| Endpoint | Auth | What it does |
|----------|------|--------------|
| `POST /api/v1/auth/password/reset-request` `{email}` | public | Always `202` with the same body. Emails a reset link only to an account with that verified email and a password. 10 per client address and 3 per address per 15 minutes (the per-address limit is silent). |
| `POST /api/v1/auth/password/reset` `{token, new_password}` | the link | Sets the password, **signs out every browser session**, **revokes every OAuth / MCP grant**, **removes every passkey** and **unlinks every Google / GitHub identity** of the account (see below); the person then signs in. |
| `POST /api/v1/me/password/setup-request` | browser session | For an account without a password: emails a set-a-password link to the account's address (`409` if it has one, `400` for `@local`). |
| `POST /api/v1/auth/password/setup` `{token, new_password}` | the link | Sets the first password, marks the email verified, ends the account's other browser sessions and app connections (OAuth / MCP grants). |
| `POST /api/v1/me/password/change` `{current_password, new_password}` | browser session | Signs out the account's other browser sessions. |
| `DELETE /api/v1/me/password` `{current_password}` | browser session | Refused (`409`) while no Google / GitHub identity is linked — the last sign-in method can never be removed. |

Links are single-use and expire (`PASSWORD_RESET_TOKEN_TTL_MINUTES`,
`SET_PASSWORD_TOKEN_TTL_MINUTES`, default 30; `VERIFY_EMAIL_TOKEN_TTL_HOURS`,
default 24, reserved for a later verification flow). Only a SHA-256 digest is
stored (`email_action_tokens`); a newer link for the same purpose invalidates
the older one, and a link stops working if the account's email changed after it
was sent. Links point at `FRONTEND_URL` (`/password/reset?token=…`,
`/password/setup?token=…`); those pages send `Referrer-Policy: no-referrer` and
are not indexed. A reset asked on an
[additional host profile](#additional-public-host-names-issue-3355) links to the
`base_url` of the profile and its mail names the profile (Issue #3427); it asks
no access to the profile, and the link works on every host that serves the page.
New passwords follow the admin CLI policy (12+ characters,
upper- and lower-case letter, digit, symbol, at most 72 bytes).

A **reset** is the recovery path after a compromise, so it also revokes, in
the same transaction as the new password (#1738): every OAuth / MCP access and
refresh token issued to the account, authorization codes not yet exchanged,
and device-flow codes. Connected clients (Claude Code, ChatGPT, the CLI) must
sign in again. It also deletes the account's passkeys (#2660): one registered
from a stolen session would otherwise outlive the reset and still sign in. The
owner registers them again; the audit log records the deletion as
`passkey_removed` next to `password_reset`. It also disconnects every Google /
GitHub identity linked to the account, one `oauth_provider_unlinked` audit row
per provider (`user_email = 'email-link'`), so after a reset only the new
password (and TOTP) signs in; the owner connects the providers again from
Profile. Connecting a provider from Profile (`POST
/api/v1/me/account/link-provider`) requires the same fresh proof as adding a
passkey — the current password, another passkey, or a verified sign-in within
the last five minutes — so a Google- or GitHub-only account without a password
or passkey sets up a password by email first (GitHub sign-in supplies no
authentication time under the default proof policy). The reset keeps TOTP, so an owner
whose only working sign-in was a passkey still needs the authenticator or a
recovery code afterwards; for that lockout, run
`python -m src.cli.reset_password` and choose the reset that also disables
MFA.

A **set-up** ends the account's app connections in the same way: the access
and refresh tokens, unexchanged authorization codes and device-flow codes
issued before it stop working, in the same transaction as the new password, so
connected clients sign in again. The browser that completes the set-up keeps
its session, and the passkeys and linked Google / GitHub identities stay. A
change or removal signs out browser sessions only.

API keys, OAuth client secrets, share keys and resource tokens are **not**
revoked by any password flow: they are integration credentials, and revoking
them would silently break integrations. The reset email and the reset page tell
the person to review them in Settings. Used and expired `email_action_tokens`
rows are deleted by an hourly job once they are
`EMAIL_ACTION_TOKEN_RETENTION_SECONDS` (default `86400`) past use or expiry.

**New-device sign-in alerts.** A browser sign-in from a device the account has
not used before emails the owner (same pipeline and mandatory like the other
security notices). The device is a long-lived `kagura_device` cookie whose
keyed HMAC is stored in `user_known_devices`; no IP address or user agent is
stored there (the IP and user agent go into the email and, while a notice is
coalesced or retried, into the notice queue in Redis). A daily
job forgets devices not seen for `KNOWN_DEVICE_RETENTION_DAYS` (default `180`),
and at most `KNOWN_DEVICE_MAX_PER_USER` (default `20`) devices are kept per
account. After the upgrade every account's next sign-in registers its browser
silently (no known device yet), so the alerts start with the second browser.

**Email delivery.** The links need `EMAIL_PROVIDER=resend`. The default
`logging` provider writes one `email_dispatch_required=true` line per email with
the purpose and a keyed hash of the recipient — never the address, the token or
the link — so under `logging` the links cannot be delivered and self-service
reset / set-up do not work.

**Security-change notifications (Issue #1752).** After a password is set,
changed, reset or removed, a Google / GitHub identity is linked or unlinked, an
OAuth / MCP client is authorized (by consent when it grants something new — a
first authorization, a first one since the user disconnected the app under
Connected apps, a broader scope, or a client changed since the last grant — and
by device-flow approval every time), an API key is created or regenerated
(connector write keys included), an administrator revokes the member's API key
or OAuth app secret, an OAuth client is registered or its secret
regenerated, a provider sign-in changes the account's email address (the
previous address is told), or a password sign-in with MFA fails the second
factor until the account's sign-in budget is spent, the account owner is
emailed a notice (UTC time, IP address, user agent, key or client name; for an
admin action the acting admin, without the admin's IP address and user agent —
never a secret, token or link other than the plain `FRONTEND_URL/profile`
page). The notices cannot be turned off. They go
only to a verified address (`users.email_verified_at`: set by an emailed
password link, or by an OAuth sign-in whose provider attests the address as
verified; migration `e88_1752_verified_backfill` marks the OAuth accounts
created before sign-in set it), never to
`@local`. The first three occurrences of the same event for the same account
within `SECURITY_NOTIFICATION_WINDOW_SECONDS` (default 600, at most 3600) are
each sent at once; later ones are sent as one digest when the window closes.
The window lives in
Redis and a job checks it every minute; when Redis is unavailable every
occurrence is sent at once. A digest keeps the first 20 occurrences and counts
the rest; an email whose send definitely fails — a notice or a digest — is
retried up to twice (after one, then two minutes), then dropped with a
`security_notification_digest_dropped`
log line. A send whose answer never came may still be delivered, so it is not retried.
Pending windows are kept in Redis for 7 days, so a stalled job loses nothing
that recent; a window older than that is dropped with a
`security_notification_window_expired` warning. Operator
CLI actions (`reset_password`, `create_admin`) send no notice. A send failure is logged and never affects the
change. Under `EMAIL_PROVIDER=logging` each notice is one
`security_notification_email` log line (event and a keyed recipient hash only).

**Removed sign-in providers.** A Google / GitHub identity signs in to an
account only through its `user_oauth_providers` row. Once the owner removes
that provider from **Settings** (`POST /api/v1/me/account/unlink-provider`),
the identity has no row and owns nothing — including the account it created,
whose `users.user_id` still equals the provider's subject. A sign-in through
it is refused: the callback redirects to `/login?error=provider_unlinked`,
opens no session, and the backend logs
`oauth_unlinked_identity_sign_in_refused` (or `session_owner_not_found`).
A password reset unlinks every provider of the account at once and writes one
`oauth_provider_unlinked` row per provider (actor `email-link`); the operator
CLI's reset unlinks them too but writes no audit row.
Earlier releases let such an identity back in by the `users` row alone. After
upgrading, list the accounts in that state and review their recent activity —
`users.last_login_at`, the browsers in `user_known_devices`, and their
`audit_logs` rows (`oauth_provider_unlinked`, `password_set`, and anything
that follows the unlink: `oauth_provider_linked`, `api_key_created` (an
`audit_logs` row from v0.203.0; earlier releases only logged the
`api_key_created` event), `password_changed`, role changes). A system admin
reads them, IP address and user agent included, with
`GET /api/v1/admin/audit-logs?user_id=<user_id>`; the SQL below does the same:

```sql
-- OAuth-created accounts whose original identity has no provider row
SELECT u.user_id, u.email, u.auth_provider, u.last_login_at
FROM users u
WHERE u.auth_method = 'oauth'
  AND NOT EXISTS (
    SELECT 1 FROM user_oauth_providers p WHERE p.oauth_sub = u.user_id
  )
ORDER BY u.last_login_at DESC NULLS LAST;

-- One account's recent sign-in devices and audit trail
SELECT first_seen, last_seen FROM user_known_devices WHERE user_id = '<user_id>' ORDER BY last_seen DESC;
SELECT created_at, action, resource, ip_address FROM audit_logs WHERE user_id = '<user_id>' ORDER BY created_at DESC LIMIT 50;
```

To keep a copy of the audit trails outside the database, export them as JSON
lines with `python -m src.cli.audit_export` or `GET /api/v1/audit/export`; see
[Audit trails: Export](ops/audit-trails.md#export).

A sign-in dated after the `oauth_provider_unlinked` row that was not the
owner's is a reason to reset the account's password (which signs it out
everywhere, revokes its OAuth / MCP grants, removes its passkeys and unlinks
its providers, see above) and to review its API keys and OAuth clients in Settings.

## Browser passkeys (WebAuthn)

Set `FRONTEND_URL` to the canonical HTTPS origin of the web UI. Local development on
`http://localhost:3000` also works. The browser authenticates the UI origin even when
the API is on another host. Configure the following on the API before enrolling users.

| Environment setting | Default | Meaning |
|---|---|---|
| `WEBAUTHN_RP_ID` | Hostname from `FRONTEND_URL` | Stable domain without scheme, path or port. It must equal the UI host or its registrable parent domain. |
| `WEBAUTHN_RP_NAME` | `Kagura Memory Cloud` | Display name shown by the authenticator. |
| `WEBAUTHN_ORIGINS` | `FRONTEND_URL` | Comma-separated, exact trusted UI origins including scheme and non-default port. Include only origins that run the sign-in UI. |

For UI `https://app.example.com` with API `https://api.example.com`, use RP ID
`app.example.com` and origin `https://app.example.com`. Changing the RP ID after
enrollment requires users to register new passkeys. Redis stores one-use challenges
for five minutes. It also keeps the per-account passkey attempt counter
(`webauthn_signin:<user_id>`, five assertions per five minutes, separate from the
password sign-in budget). The browser and authenticator must support discoverable credentials
and local user verification. Apply the database migration before serving the new API.

Users enroll from Profile → Passkeys. The first registration requires a current
password or a recent verified sign-in. OAuth-only users can use Confirm with Google
on deployments that receive a verified authentication time, or set up a password
via the verified mailbox. GitHub sign-in alone supplies no authentication time under
the default proof policy. A verified passkey can then authorize another registration.
Removing a key requires the current password or a different key. For Google- or
GitHub-only users removing their sole passkey, the Passkeys card links to the
existing email password setup. Transactional email must be configured for this
path. Once the owner follows the link and sets a password, they can return to
the profile and use that password to confirm removal. An owner with a second
authenticator can instead register a separate passkey and use it for removal. A
password reset (the emailed link or `python -m src.cli.reset_password`, choices
1 and 3) removes every passkey of the account and disconnects its Google / GitHub
sign-ins, which the owner connects again from Profile; "Disable MFA only" keeps
them. The CLI prints how many providers it disconnected.

With `REQUIRE_MFA_FOR_PASSWORD` on, a passkey counts as the second step of a
password sign-in; see the next section. With `PASSWORD_LOGIN_ENABLED=false`
the set-up-by-email path above is not offered; see
[Turning password sign-in off](#turning-password-sign-in-off-issue-3162).

## Requiring a second step for password sign-in (Issue #3162)

`REQUIRE_MFA_FOR_PASSWORD` makes accounts with a password use a second step:
an authenticator app (TOTP) or a passkey. It is off by default, and set per
API process like any other setting (not in the Environment console: a
sign-in policy is not edited from a session it governs).

| Value | Accounts it covers ("in scope") |
|---|---|
| `off` (default) | none: password sign-in works as before |
| `admins` | accounts with a password that are a system admin (`SYSTEM_ADMIN_MODE=session` only), an owner or admin of a workspace that is not deleted, or the owner of record of such a workspace |
| `all` | every account with a password |

A blank or mis-cased value refuses to start (`All`, `ADMINS`, an empty
`REQUIRE_MFA_FOR_PASSWORD=`). With `admins` outside `SYSTEM_ADMIN_MODE=session`
the API logs a warning at startup: no session is a system admin there, so only
workspace owners and admins are covered. On a deployment with open
registration `admins` is close to `all`: a first sign-in without an invitation
creates a personal workspace that the account owns.

Set the same value on every API process and restart them all: a process still
on `off` treats every session as it did before. `GET /api/v1/system/info`
reports `features.require_mfa_for_password` (true for `admins` and `all`; the
exact value is not published, the endpoint is anonymous). While the setting is
on, startup logs one `mfa_enforcement_enabled` line with the value and how
many accounts it covers have no second step yet.

**What happens, for an account in scope.**

- A password sign-in asks for the second step: the TOTP code (or a recovery
  code), or a passkey. An account whose only second step is a passkey is asked
  for the passkey (with the setting off it is asked for nothing).
- An account without a second step signs in and lands on a set-up page that it
  cannot leave until it sets one up (TOTP or a passkey), whichever way the
  session was opened: password, Google or GitHub, a passkey. The page also
  offers Sign out and, when the browser holds several accounts, the switch to
  another one. A password sign-in that lands there writes one
  `mfa_enrolment_required` audit row: "a password sign-in was held for
  enrolment". It is not a list of the accounts without a second step (a first
  sign-in under `admins`, an email sign-up, a provider or passkey session, and
  a session held later write none; the `mfa_gate_refused` log line records
  each refused request).
- A person who signs in with Google or GitHub and does not need the password
  can remove it on that page instead: the account then leaves the scope. The
  page offers this only to a session opened with the provider (or a passkey,
  or the password and a second step), and only when a provider is attached.
  A session opened with the password alone cannot remove it there.
- Removing the last second step from Profile is allowed; the set-up page comes
  back at once. This is also how TOTP moves to a new phone on a deployment
  without passkeys: turn it off (password and a code or a recovery code), then
  set it up again.
- While held at the set-up page, a person cannot delete the account or cancel
  a pending deletion: they set up a second step first. Anyone who knows only
  the password must not be able to start a deletion.
- A Google or GitHub sign-in is not linked by address to an account in scope
  that has a passkey (it never asks for the passkey), as it is already refused
  for an account with TOTP.

API answers: a request off the set-up routes from a session at the set-up
page answers `403 AUTH-311`; a session that must sign in again answers
`401 AUTH-313`; when the check cannot read the account, `503 AUTH-304`
([error codes](api-surface-1.0/error-responses.md)). `GET /api/v1/auth/me`
reports `mfa_enrolment_required`, `mfa_enforced` (the account is in scope) and
`mfa_password_removal_allowed`.

**Not covered, not revoked.**

- Sign-in with Google, GitHub or a passkey is not asked for a second step.
  Require MFA at the provider for those accounts.
- API keys, OAuth and MCP grants, identity links and sign-in providers attached
  earlier are kept, including ones created from a session opened with the
  password alone before the setting was on. Review them for the accounts in
  scope.
- Until an account in scope sets up a second step, its password alone is
  enough to set one up on it. Someone who knows only the password can do that
  at the set-up page; see the recovery table below. The setting does not
  shrink that set by itself for accounts that never come back:
  `python -m src.cli.sign_in_status --check` lists them.

**Sessions at switch-on.** How a session was opened is recorded from version
0.203.0 on. This setting, and the rule that setting up a first second step
upgrades the session it was set up in, come with version 0.204.0. When the
setting is turned on, existing sessions are judged on their next request:

- Out of scope: nothing changes.
- In scope without a second step: the set-up page, whichever way the session
  was opened.
- In scope with a second step, and the session was opened with Google or
  GitHub, a passkey, or the password and the second step on version 0.203.0 or
  later: nothing changes.
- In scope with a second step, the person **signs in again once** in three
  cases:
  1. the session was opened **before version 0.203.0**, whichever way (Google
     or GitHub, a passkey, the password and a code). Those sessions carry no
     record of how they were opened. A session lasts 7 days from its last use
     and every request renews it, so one used every week is still there months
     after the upgrade: running 0.203.0 for a while does not mean they are gone;
  2. the session was opened with **the password alone on an account whose
     second step is a passkey**. With the setting off a password sign-in asks
     for a second step only when the account has TOTP, so this is what such an
     account gets on every version until the setting is on; adding a passkey
     does not sign the account's other sessions out;
  3. the session was opened with the password alone on 0.203.x and the second
     step was set up **from that same session**, before the upgrade to
     0.204.0.
- While the setting is on, only an admitted request renews a session. A
  request from a session that must sign in again, or that is held at the
  set-up page (outside the set-up routes), does not renew it, so such a
  session ends 7 days after its last admitted request.
- A browser session that holds several accounts: when the active one must
  sign in again, the web UI signs only that account out of the browser session
  and continues as another account it holds. Signing that account in again
  with the password replaces the browser session, so the other accounts are
  signed out at that sign-in.
- What avoids the prompt: for cases 1 and 3, sign out and in once after the
  upgrade; for case 2, sign in with the passkey itself (a password sign-in with
  the setting off opens another password-only session).
- Setting the value in the same restart as the upgrade is safe; it only means
  more people sign in again.

A second step set up on version 0.204.0 or later upgrades the session it was
set up in, so that session is not asked to sign in again. The upgrade fails
safe: if it cannot be written, the session signs in again.

**Rollout.**

1. Upgrade with `REQUIRE_MFA_FOR_PASSWORD` and `PASSWORD_LOGIN_ENABLED` unset.
   New sessions record how they were opened.
2. Preview: `python -m src.cli.sign_in_status --mode all` (or `--mode admins`)
   lists the accounts the value will cover. Review the API keys, OAuth / MCP
   tokens, linked accounts and sign-in providers it lists for them.
3. Tell the people in scope. They set up a second step from Profile; from
   0.204.0 on the session they do it in is not asked to sign in again.
4. Set `admins` or `all` and restart every API process. A process still on
   `off` treats every session as full.
5. Run `python -m src.cli.sign_in_status --check`. It lists an account in
   scope until the account sets up a second step, has no password left (its
   owner removes it in Profile) or is deleted. For an account that never comes
   back, `python -m src.cli.reset_password` closes the exposure of the old
   password (the account meets the set-up page at its next sign-in), but the
   account still has a password and no second step, so `--check` keeps listing
   it and exits 1. Deleting the account is the only way to clear it without
   its owner. The rollout is done when `--check` exits 0, or when it lists only
   accounts whose password you have reset and that you keep.

**Status report.** `python -m src.cli.sign_in_status` (read-only, run where
the API runs, e.g. in the API container from `backend/`) prints the running
`REQUIRE_MFA_FOR_PASSWORD` and `PASSWORD_LOGIN_ENABLED`, counts the accounts,
and lists one block per account in scope: the login ID or email, TOTP, the
number of passkeys, the connected Google / GitHub sign-ins, the number of
linked accounts, the active API keys and the unrevoked OAuth / MCP tokens
(each with the oldest creation date), the last sign-in, and `NO SECOND STEP`
for an account without one. When a key or grant was created relative to the
account's first second step is not known (nothing records when TOTP was
switched on).

| Option | Effect |
|---|---|
| (none) | The report for the running settings |
| `--mode admins\|all\|off` | The report for a value that is not set yet (a preview) |
| `--password-login off\|on` | The report as if `PASSWORD_LOGIN_ENABLED` were that value; with `off` it lists the accounts whose only sign-in method is a password, system admins first |
| `--check` | Exit 1 while an account in scope has no second step (password sign-in on), or while a system admin has neither a passkey nor a connected provider (password sign-in off); else 0 |

**Recovery with the setting on.**

| Situation | Way back in |
|---|---|
| Lost authenticator, has recovery codes | A recovery code at the second step |
| Lost authenticator, has a passkey | The passkey at the second step, or a passkey sign-in |
| Lost the only passkey | The emailed reset (it removes passkeys and keeps TOTP), then the set-up page. The mailbox is this account's recovery factor. |
| Passkeys stopped working after an RP ID change | The emailed reset or the operator CLI, then the set-up page |
| No second step left, no mail, or a `@local` admin | The operator: `python -m src.cli.reset_password`, then the set-up page |
| Moving TOTP to a new phone | Turn TOTP off (password and a code or a recovery code), then set it up again on the set-up page |
| Signs in with a provider, forgot the unused password, held at the set-up page | The emailed reset (it unlinks the provider), sign in with the new password, set up a second step, connect the provider again. Without mail: the operator CLI. |
| Someone else set up a second step on my account | Known limit of this version: someone who knew the password before the account had a second step can set one up at the set-up page. Setting up TOTP signs the account's other browser sessions out, and the emailed reset keeps TOTP, so the owner cannot get back in by themselves. The "two-factor authentication turned on" notice sent to the account's address is the signal. Ask the operator, who turns the second step off with `python -m src.cli.reset_password` (choice 3 also resets the password); then reset the password and set up a second step. |
| The setting was turned on by mistake | Set it back to `off` and restart: every session works again at once |

## Turning password sign-in off (Issue #3162)

`PASSWORD_LOGIN_ENABLED=false` switches password sign-in off for a deployment
whose people sign in with passkeys, Google or GitHub. It is `true` by default
and set per API process (not in the Environment console). Set it on every API
process and restart them all.

| Path | With `PASSWORD_LOGIN_ENABLED=false` |
|---|---|
| `POST /api/v1/auth/login` | `403 AUTH-312`, before any lookup, password check or attempt counter |
| `POST /api/v1/auth/mfa/verify`, `POST /api/v1/auth/passkeys/mfa/options`, `POST /api/v1/auth/passkeys/mfa/verify` | `403 AUTH-312`, so a second step started before the restart cannot finish |
| `POST /api/v1/auth/password/reset-request`, `/reset`, `/setup` | `403 AUTH-312`: a reset or set-up link mailed earlier sets no password |
| `POST /api/v1/me/password/setup-request` | `403 AUTH-312` |
| `/api/v1/auth/signup/email/*` | `404`: email sign-up is off with it (it creates a password account), also in `features.email_signup` of `/system/info` and in the invitation preview |
| `POST /api/v1/me/password/change`, `DELETE /api/v1/me/password` | Unchanged (they need a session, not a password sign-in) |
| `GET /api/v1/auth/config` | `password_login_enabled: false` |
| `GET /api/v1/system/info` | `features.password_login: false` |

- **Sessions.** Every session opened with a password (with or without a second
  step) must sign in again: its next request answers `401 AUTH-313`. Sessions
  opened with a passkey, Google or GitHub keep working. A session written
  before the sign-in method was recorded (before version 0.203.0) signs in
  again when its account has a password, and keeps working otherwise. A
  session that must sign in again is not renewed by its requests, so it ends
  7 days after its last admitted request; setting the switch back to `true`
  later does not bring it back.
- **`REQUIRE_MFA_FOR_PASSWORD` has no effect** while password sign-in is off
  (nobody signs in with a password); the API logs a warning at startup when
  both are set, and another when `ENABLE_EMAIL_SIGNUP=true` is set with it.
- **Startup.** One `password_login_disabled` line counts the accounts whose
  only sign-in method is a password, and the system admins with a passkey or a
  connected provider. It is logged at error level when there are system admins
  and none of them could sign in. The API still starts: set the switch back to
  `true` to get in. A connected Google or GitHub sign-in counts only while its
  client ID (`GOOGLE_CLIENT_ID` / `GITHUB_CLIENT_ID`) is set, as the login page
  offers the provider only then; the same rule applies to `sign_in_status`,
  which marks the others `(not configured)`. A passkey counts as it is: one
  registered under an earlier `WEBAUTHN_RP_ID` cannot be told apart.
- **The last sign-in method stays.** Profile does not count the password as a
  way in: removing the only passkey of an account without a connected
  provider, or disconnecting the last provider of an account without a
  passkey, answers `409`, as for an account without a password.
- **The web UI** hides the password form, the "Sign in with password" toggle,
  the forgot-password page, the password link of the invitation page and the
  set-up-by-email controls of Profile.
- **Security notices** no longer point at "Forgot password?": they ask the
  owner to secure the Google or GitHub account, review the sign-in methods on
  Profile, and ask the administrator.
- **The recovery CLIs still write passwords.** `python -m src.cli.reset_password`
  says first that the password it sets cannot sign in until the switch is
  `true` and the API restarted. Choices 1 and 3 remove every passkey and
  disconnect every Google / GitHub sign-in, which are the account's only ways in
  while the switch is off, so they name what they remove and ask before they do
  it. `python -m src.cli.create_admin` prints one line.

**First passkey of an account without a password.** Registering a passkey
needs another passkey, the current password, or a recent proof on the
session. With the switch off the set-up-by-email path is gone, so:

- a Google account adds its first passkey through "Confirm with Google" on
  Profile;
- a GitHub-only account can add its first passkey only when
  `IDENTITY_LINK_ALLOW_OAUTH_SIGNIN_PROOF=true` (the GitHub sign-in then counts
  as the proof);
- an account whose only methods are a provider and one passkey removes that
  passkey by adding a second one first.

**Before switching off.** Keep the switch on until every system admin has a
passkey or a connected provider. Preview who would be left without a way in:

```bash
python -m src.cli.sign_in_status --password-login off --check
```

It exits 1 while a system admin has neither (a provider whose client ID is
unset does not count), and lists every account whose only method is a
password.

**Recovery with password sign-in off.**

| Situation | Way back in |
|---|---|
| Lost the only passkey, has a provider | Sign in with the provider, add a passkey |
| Lost every working method, the account has a password | Break-glass: set `PASSWORD_LOGIN_ENABLED=true`, restart, run `python -m src.cli.reset_password`, sign in, add a passkey or connect a provider, set it back to `false`, restart |
| Lost every working method, the account never had a password | Not recoverable by the CLI (it finds password accounts only) |
| New deployment | Keep the switch on until the first admin has a passkey or a provider |

## Turnstile on the sign-in forms (Issue #3243)

Optional [Cloudflare Turnstile](https://developers.cloudflare.com/turnstile/)
verification for the three public forms that take an email address or a
password. Off by default: a deployment that sets none of the settings
behaves as before.

| Setting | Value |
|---|---|
| `TURNSTILE_SITE_KEY` | The widget's site key. Public: `GET /api/v1/auth/config` returns it to the web UI |
| `TURNSTILE_SECRET_KEY` | The widget's secret key. A secret: it is sent only to siteverify and never logged |
| `TURNSTILE_HOSTNAMES` | The hostnames of the web UI, comma-separated, without scheme or port (`app.example.com,www.example.com`) |
| `TURNSTILE_ENABLED` | Switch, default `true`. `false` turns Turnstile off even with the keys set |

Turnstile is on when both keys are set and `TURNSTILE_ENABLED` is not
`false`. `TURNSTILE_HOSTNAMES` is required with the keys. `TURNSTILE_ENABLED=false`
keeps the keys in place and turns the check off, for example to bridge a long
siteverify outage; the half-configured checks below still apply. One key without the other, both keys without a hostname, or an
entry that is not a bare hostname refuses startup. The settings are read per
API process (not in the Environment console): set the same values on every
API process and restart them all. The frontend needs no build argument; it
reads the site key from the API.

To set it up, create a Turnstile widget in the Cloudflare dashboard, add the
hostnames of the web UI to the widget, and put the same hostnames in
`TURNSTILE_HOSTNAMES`.

| Request | Turnstile action |
|---|---|
| `POST /api/v1/auth/login` (password sign-in) | `login` |
| `POST /api/v1/auth/password/reset-request` | `password_reset` |
| `POST /api/v1/auth/signup/email/request` | `email_signup` |

With Turnstile on, the web UI renders the widget on the password form of
`/login`, on `/password/forgot` and on the email sign-up form, and sends the
token as `turnstile_token` in the request body. The API checks it with
siteverify and accepts it only when the call answers 2xx with `success: true`,
the action of that form and a hostname listed in `TURNSTILE_HOSTNAMES`.
Anything else answers `403 AUTH-314`:

- no token, or a value that is not a string of at most 2048 characters of
  valid Unicode (no siteverify call is made);
- a token siteverify rejects, including an expired one (5 minutes) or one
  already used (a token is single-use; the web UI asks for a new one after
  every attempt);
- a token solved for another form or on a hostname that is not listed;
- siteverify cannot be reached, does not answer within 10 seconds in total
  (the wait for a free place included: one API process runs at most 16
  siteverify calls at once) or answers something else than a 2xx JSON object. The check fails closed: while siteverify is
  unreachable from the API, nobody signs in with a password, asks for a reset
  link or starts an email sign-up. Passkeys, Google and GitHub keep working.

The check runs after each route's own rate limit (a limited caller causes no
siteverify call) and before the route's work. A refused sign-in is not a
failed password attempt and counts toward no account lockout. Sign-in has no
per-client limit, with or without Turnstile: where a proxy forwards no client
address every request shares one, and such a limit would lock everybody out
together. Refused sign-ins therefore never answer `429` on Turnstile's
account, however many there are, and never keep a later valid token from
being accepted; the siteverify calls they cause are bounded by the 16 calls
at once and the 10 seconds above. Each of the three forms has its own 16
places per API process, so a flood of sign-ins can delay or time out other
sign-ins for as long as it lasts, but not reset or sign-up requests. The reset and sign-up
requests still answer the same `202` for every address; their `403` depends
on the token alone.

Not covered: Google and GitHub sign-in, passkey sign-in, the second step of a
password sign-in, the emailed reset / set-up / sign-up links, and everything
authenticated with an API key or an OAuth token (REST and MCP).

- **Scripts that call these three routes.** A client without a browser cannot
  get a token, so with Turnstile on a script that signs in through
  `POST /api/v1/auth/login` is refused. Use an API key for automation.
- **Content-Security-Policy.** The application sets none on these pages. If a
  proxy in front of the web UI adds one, allow `https://challenges.cloudflare.com`
  in `script-src` and `frame-src`.
- **Referrer-Policy.** The pages that render the widget among the token pages
  (`/join/{token}` and `/password/forgot`) send `Referrer-Policy: strict-origin`
  instead of `no-referrer`, because Turnstile needs the page's origin; only the
  origin is sent, never the path or the query. A proxy that overwrites
  `Referrer-Policy` with `no-referrer` on those pages can stop the widget from
  issuing a token. `/login` and `/invite/{token}` also render the widget and
  send no `Referrer-Policy` of their own; the same applies if a proxy adds
  `no-referrer` there.
- **Log lines** (API): `turnstile_refused` (info, with a `reason` and the
  action), `turnstile_siteverify_unreachable`, `turnstile_siteverify_bad_status`
  and `turnstile_siteverify_bad_body` (warning), and `turnstile_secret_rejected`
  (error: siteverify does not accept `TURNSTILE_SECRET_KEY`). None carries
  the token or the secret.
- **Cloudflare's test keys.** The documented dummy keys render the widget
  without a real challenge, but their siteverify answer carries no action and
  the hostname `example.com`, so the API refuses their token. Use them to look
  at the forms; a full pass needs a real widget.
- **Turning it off.** Unset both keys and restart every API process. No data
  is written by this feature, so there is nothing to migrate or roll back.

## Email sign-up (Issue #1734)

`ENABLE_EMAIL_SIGNUP=true` lets a person without a Google or GitHub account
create an account with an email address and a password. It opens nothing: the
same sign-up controls as for Google and GitHub apply. With
`PASSWORD_LOGIN_ENABLED=false` email sign-up is off whatever this says
([Turning password sign-in off](#turning-password-sign-in-off-issue-3162)).

| Signup gate | Admits an email sign-up |
|---|---|
| on (`/admin/signup-gate`) | a pending [workspace invitation](#workspace-invitations-and-the-signup-gate-issue-2785) addressed to the address (a link-only invitation admits nobody, as for Google / GitHub); a valid [beta invite](#closed-beta-invite-links-issue-1581) (the `/join/{token}` page); the first account of an empty deployment |
| off | `ALLOW_REGISTRATION=true`; a pending [workspace invitation](#workspace-invitation-links) addressed to the address (a link-only invitation admits nobody, as for Google / GitHub); the first account of an empty deployment |

`ALLOW_REGISTRATION` is ignored while the gate is on, for Google, GitHub and
email alike. The manual allowlist and pending Google entries are grants to a
provider identity and never admit an email sign-up; there is no "allow this
address" screen.

How it works:

1. The person types an address (`/join/{token}`, `/invite/{token}`, or `/login`
   when `ALLOW_REGISTRATION=true`). `POST /api/v1/auth/signup/email/request`
   always answers `202` with the same body. After the response: if the controls
   admit a new account at that address, a link to `/signup/verify` is emailed
   (valid `EMAIL_SIGNUP_LINK_TTL_MINUTES`, default 60, once); if the address
   already has an account, a notice without a link goes to that account's
   verified address at most once a day; otherwise nothing is sent to anyone. A
   beta invite admits at most 5 requests a day. Limits: 10 requests per client
   address per 15 minutes (`429`), 3 per address per 15 minutes (silent). When
   Redis cannot count, nothing is sent.
2. The link holder chooses the password (and accepts the terms when
   `TERMS_VERSION` is set). The controls run again when the account is created:
   a beta invite is redeemed then, a revoked / used / expired one refuses (`403`
   `AUTH-308`), an address that got an account meanwhile refuses (`409`
   `AUTH-309`). The account (`user_id` `email:<uuid>`, `auth_method=password`,
   no login id, address verified) gets a personal workspace unless a workspace
   invitation waits, and the browser is signed in. If the session cannot be
   written after the account was created, the answer is `503` and the person
   signs in with the password.

Requirements and operator notes:

- **A real email backend** (`EMAIL_PROVIDER=resend`). The logging backend never
  writes the link, so nobody could finish a sign-up; the API logs a warning at
  startup when the feature is on with it.
- **Proxy logs:** the link carries its token as `?token=`. The shipped
  `Caddyfile.tpl` redacts every `token` query parameter (this also covers
  `/password/reset?token=` and `/password/setup?token=`); recreate the proxy
  container to drop lines written before. Replicate it if you run another proxy.
- The first account of an empty deployment is admitted like the first Google /
  GitHub sign-in, and gets the role `new_account_role` gives it. When two first
  sign-ups complete at the same moment, exactly one becomes the initial admin
  (in `SYSTEM_ADMIN_MODE=session`); the other is an ordinary account, and a
  second email completion is checked against the sign-up gate again. Create the
  first account before sharing the deployment's address: sign-ups that arrive
  while no account exists are admitted by the first-account rule.
- Invite quota: an account created by email gets the same beta-invite quota as
  any other.
- Pending requests (address, hashed token, hashed invite) are deleted when the
  sign-up completes, when a newer request for the address replaces them, and by
  the hourly cleanup once expired. Account erasure blanks the address on the
  account's sign-up allowlist rows (`[erased]`).
- Audit: `user.signed_up` (`user_email` `email-signup`, address only as HMAC,
  `user_metadata.admission`), `beta_invite.redeemed` for an invite, `terms.accepted`.

The same address on a later Google or GitHub sign-in:

- **Google** links to the email account (the person is signed in to it, no
  second account) only when Google is authoritative for the mailbox: the
  address is verified **and** it is a Google Workspace account (`hd`) or a
  `gmail.com` / `googlemail.com` address. The owner gets a "sign-in method was
  added" notice. The link is refused (`/login?error=email_in_use`, sign in with
  the password and connect Google in Profile) when the account has two-step
  verification on, is a system admin, or its owner removed a provider, or a
  password reset removed one (`users.provider_auto_link_blocked_at`).
- **GitHub** never links automatically: GitHub verifies an address once and
  keeps it. The person signs in with the password and connects GitHub in
  Profile, or confirms by email (below). The same goes for a Google sign-in
  Google is not authoritative for.
- In every case one `users` row exists per address: an address that differs
  only in case is treated as the same address and refused, never a second
  account.
- Before enabling, check that no existing account matches the email sign-up
  shape: `SELECT count(*) FROM users WHERE auth_method = 'password' AND login_id IS NULL;`
  should be 0 (CLI accounts always have a login id).

### Connecting GitHub to an email account by email (Issue #2786)

`ENABLE_PROVIDER_LINK_CONFIRMATION` (default `true`) lets the owner of an
account created by email sign-up connect a GitHub sign-in, or a Google
sign-in Google is not authoritative for, without signing in with the password
first. Only accounts created by email sign-up are concerned, so nothing
changes on a deployment that never had `ENABLE_EMAIL_SIGNUP` on.

1. The sign-in uses the address of such an account. The answer is the usual
   `/login?error=email_in_use&link_hint=true`, whatever happens next. After
   it, the account gets one email naming the provider account (GitHub login,
   or the Google address) with a link to `/link/confirm?token=…`, valid 15
   minutes, once.
2. The link connects the provider and signs the person in only when it is
   opened **in the browser that started the sign-in**: `/auth/{provider}/login`
   gives that browser an HttpOnly nonce cookie (`__Host-kagura_oauth_browser`
   in production, `kagura_oauth_browser` over plain http, 20 minutes), and the
   confirmation is bound to it. Opened anywhere else, the page shows the
   provider account and a "This wasn't me" button, and nothing is connected.
   No password is asked: the mailbox and the browser are the proof.
3. Before connecting, everything is checked again under the account's row
   lock: an account that changed meanwhile (password, two-step verification,
   role, address, a removed provider) or a provider account linked elsewhere
   meanwhile links nothing. The owner gets a "sign-in method was connected"
   notice naming the provider account. The new link proves nothing for
   identity linking during the link window, like any newly attached provider.
4. **"This wasn't me"** discards the link and sets
   `users.provider_auto_link_blocked_at`: no further confirmation mails for the
   account and no automatic Google link. Connecting a provider from Profile
   still works.

No offer is made (the answer stays `email_in_use`, nothing is mailed) when the
account has two-step verification on, is not an ordinary `user` (a system
admin), was blocked as above (an unlinked provider, a reset that unlinked
one, a declined confirmation), already has a provider of that kind, when the
provider does not report the address as verified, or when the sign-in is an
"add another account" or identity-link proof flow.

Operator notes:

- **Mail:** at most 3 confirmation mails per account and 3 per provider
  account a day; a newer sign-in by the same provider account replaces its
  older link. When Redis cannot count, nothing is sent. With
  `EMAIL_PROVIDER=logging` the mail is logged without its link, so nothing can
  be connected this way; `GET /api/v1/system/info` then reports
  `features.provider_link_confirmation: false` and the login page keeps its
  usual hint.
- **A sign-in without the browser cookie** never reaches this offer: since
  Issue #2791 it is not finished at all (see the next section). A sign-in
  connected from Profile (Connect, or refreshing a provider) carries no such
  cookie and is never offered a confirmation; it ends at `email_in_use` as
  before.
- **Proxy logs:** the link carries its token as `?token=`; the shipped
  `Caddyfile.tpl` already redacts every `token` query parameter.
- `ENABLE_PROVIDER_LINK_CONFIRMATION=false`: those sign-ins end at
  `email_in_use` as before, nothing is mailed and every
  `/api/v1/auth/link-confirm` route answers `404`.
- Audit: `oauth_provider_link_confirmation_sent`, `oauth_provider_link_confirmed`,
  `oauth_provider_link_confirmation_declined` (`user_email` `link-confirmation`,
  the provider account only as an HMAC in `user_metadata.identity_hmac`).
  Pending links live in Redis only (15 minutes); no migration.

### A Google or GitHub sign-in finishes in the browser that started it (Issue #2791)

`/auth/{provider}/login` gives the browser an HttpOnly cookie
(`__Host-kagura_oauth_browser` in production, `kagura_oauth_browser` over plain
http, 20 minutes) and binds the sign-in to it. The provider callback finishes
the sign-in only when it arrives with that cookie; otherwise it answers
`/login?error=oauth_other_browser` (the page asks to start again in this
browser) before the provider is asked anything, and nothing is created: no
account, no session, no invite spent. Signing in from the login page, `/join`,
`/invite`, the device page, an OAuth client's consent page and "add another
account" all set the cookie on the way. Connecting or refreshing a provider
from Profile is bound to the signed-in browser session instead and never opens
a new session. There is no setting to turn this off.

Operator notes:

- **Same host:** the host the browser calls for `/auth/{provider}/login` (the
  web app's `NEXT_PUBLIC_API_URL`) and the host of `GOOGLE_REDIRECT_URI` /
  `GITHUB_REDIRECT_URI` must be the same host name (`localhost` and
  `127.0.0.1` are different hosts, so are `www.` and the bare domain).
  `GITHUB_REDIRECT_URI` falls back to
  `http://localhost:8080/api/v1/auth/github/callback` when unset. The shipped
  configurations are consistent; with a mismatch every Google and GitHub
  sign-in ends on `oauth_other_browser`.
- **Reverse proxy:** pass `Set-Cookie` through unchanged. A proxy that adds
  `Domain=` or rewrites the `Path` makes browsers drop the `__Host-` cookie,
  and then every Google and GitHub sign-in is refused (before this release
  such a setup only lost the email confirmation above).
- **API clients** using the JSON mode of `/login` must open
  `authorization_url` with the cookie jar that received the response's
  `Set-Cookie`.
- **Upgrade:** from v0.159.0 nothing is refused (it already sets the cookie on
  every sign-in). From an older release, a sign-in started in the 5 minutes
  before the switch ends once on "start again".
- **What to watch:** the warning `oauth_callback_not_from_starting_browser`
  (fields `provider`, `state_hash`, `cookie_present`, `flow_record`). A steady
  stream with `cookie_present=false` right after a deploy means the cookie does
  not come back (proxy or host mismatch above). Rollback is the previous image;
  there is no data change.
- The Google sign-in always uses the configured `GOOGLE_REDIRECT_URI` (on an
  additional host profile the callback address of that profile,
  [The Google sign-in of a host profile](#the-google-sign-in-of-a-host-profile));
  the `redirect_uri` query parameter of `/auth/google/login` is ignored.

## Which sign-in provider syncs the account's email (Issues #1811, #1875)

`users.auth_provider` names the account's **primary** sign-in provider. Only
a sign-in through it syncs the account's email and name from the identity
provider; a sign-in through any other provider on the **Connected accounts**
card updates nothing but that provider's last-used time.

The email syncs only when no other account holds the new address in any
letter case (#1734): otherwise the account keeps its address, the sign-in
goes through, and the API logs `oauth_email_sync_skipped_address_in_use`
(with an HMAC of the address, never the address).

An OAuth account can have no primary provider (`auth_provider` NULL): a row
from before the pointer existed, or an account that set a password and then
unlinked its last provider. Such an account gets the pointer back on a
sign-in through **the identity it was created with** — the Google / GitHub
identity whose `sub` is the account's `user_id` — once that identity's link
is older than 10 minutes or was written together with the account. A
provider attached later through **Connected accounts** never becomes primary,
however long ago it was attached: attaching needs fresh proof of the account
(the current password, a passkey or a recent verified sign-in), not of the
attached identity, so attaching can never choose whose email and name the
account takes. Such
a sign-in logs `oauth_primary_provider_not_adopted_attached_identity` and
goes through as a linked sign-in. Unlinking the primary provider follows the
same rule: the pointer moves to the identity the account was created with
when that one is still attached, and is cleared otherwise — never to a
provider attached later. (A password account's pointer still moves to any
surviving provider, as before.)

**After upgrading**, review the accounts whose primary provider is a later
attached identity. From this version on the pointer gets there only by hand;
before it, it could land there when the original provider was unlinked, which
owners did legitimately, so this is a list to check with the owners, not a
list of mistakes. On the database host:

```bash
docker exec kagura-postgres psql -U kagura -d kagura -c "
  SELECT u.user_id, u.auth_provider, p.linked_at
  FROM users u
  JOIN user_oauth_providers p
    ON p.user_id = u.user_id AND p.provider = u.auth_provider
  WHERE u.auth_method = 'oauth' AND p.oauth_sub <> u.user_id
  ORDER BY p.linked_at DESC;"
```

To point an account at a provider the owner confirms, or to clear the pointer
so that no provider syncs the profile until the original identity signs in:

```bash
docker exec kagura-postgres psql -U kagura -d kagura -c \
  "UPDATE users SET auth_provider = 'google' WHERE user_id = '<user_id>';"
docker exec kagura-postgres psql -U kagura -d kagura -c \
  "UPDATE users SET auth_provider = NULL WHERE user_id = '<user_id>';"
```

Setting the pointer by hand is also the way to make a later attached
provider primary for an owner who asks for it; neither a sign-in nor an
unlink does.

## One person, two accounts — identity links (Issue #1784)

Two different things are called "linking" in Kagura, and they do not overlap:

- **Sign-in providers** (OpenAPI tag `account-linking`, Issue #517) attach
  another way to sign in — Google, GitHub — to **one** account. It is still
  one `user_id`.
- **Identity links** (OpenAPI tag `identity-links`, this section) count
  **separate accounts**, each with its own sign-in and its own `user_id`, as
  one owner of their private contexts.

Identities are keyed by `user_id` and are never linked by email: a CLI admin
(`local:<login>`, created by `create_admin`) and an OAuth sign-in (the IdP
`sub`) are two users even when they belong to one person. Contexts created
through the CLI admin's API key (MCP clients) then read as another creator in
the browser — the **Created by me** filter is empty and the private ones are
hidden — because `created_by` is compared with the session's `user_id`.

When the person keeps using both accounts, link them:

1. Sign in to the web UI with the password account (the CLI admin). A
   password sign-in always starts a new browser session, so it comes first.
2. From the account switcher, choose **Add another account** and sign in with
   the OAuth account. The browser session now holds both.
3. Open **Settings** from the user menu, find **Linked accounts**, and link the other
   account — within 10 minutes of the two proofs (see below; for a Google
   account, use **Confirm with Google** there).

That browser session is the proof: each account entered it through its own
sign-in. An account that is not signed in on the session cannot be linked,
and nothing is ever linked by an email match. An account stays in a browser
session for as long as the session lives, so the link also asks for a recent
proof of each account (#1803, #1818): **both** accounts must have proved
their credential on this browser within the last 10 minutes. A link is
symmetric — a stale proof on either side would let whoever holds an old
session give that account's private contexts to another. When one of them
has no recent proof, the page says so. The request answers `403`
(`AUTH-305`) otherwise.

What counts as a proof (#1818):

- **A password sign-in** (with MFA when the account has it). It always
  starts a new browser session, so sign in with the password first, then
  add the other account.
- **A Google sign-in started from "Confirm with Google"** on the Linked
  accounts card (`GET /api/v1/auth/google/login?add_account=1&link_proof=1`).
  It asks Google for the `auth_time` claim — when the person last actually
  signed in to Google — and records that time, read from the ID token after
  verifying it (Google's signature, `aud` = this deployment's client id,
  `iss`, `exp`, and the same `sub` as userinfo). An `auth_time` older than
  10 minutes does not count, even though the round trip itself just
  happened: a browser with a live Google session goes through without a
  password. Google cannot be asked to re-authenticate (it has no
  `prompt=login` and does not honour `max_age`), so the person signs out of
  Google and in again when their Google sign-in is too old. A missing
  `auth_time` does not count either (fail closed).
- **Not** an ordinary OAuth sign-in or **Add another account**, and **never
  a GitHub sign-in**: GitHub reports no authentication time.
- **Not a sign-in through a provider attached to the account less than
  10 minutes ago** (#1875). Attaching a sign-in provider needs fresh proof of
  the account in the attaching browser session (the current password, a
  passkey or a recent verified sign-in), so a proof through it would rest on
  that session's proof. A new
  account's first sign-in is not affected (the provider was not attached to
  it afterwards); the page says to retry once the 10 minutes have passed,
  and the backend logs
  `link_proof_provider_recently_attached`. This holds with
  `IDENTITY_LINK_ALLOW_OAUTH_SIGNIN_PROOF=true` too.

Google returns `auth_time` only to an OAuth app that is **published (In
production) and Verified**, with **Session age claims** turned on (Google
Auth Platform → Settings → Advanced settings). Without it, a Google account
cannot be linked on this deployment, and the backend logs
`link_proof_auth_time_missing` for each attempt. Ordinary sign-ins send
Google exactly the request they always did.

`IDENTITY_LINK_ALLOW_OAUTH_SIGNIN_PROOF=true` (default `false`) brings back
the #1803 rule for any OAuth sign-in with no provider time: a GitHub sign-in,
an ordinary Google sign-in, or a Google app without Session age claims
counts as a proof at the moment it completed. That proves only that the
browser could complete a sign-in, not that a password was typed — on a
shared or unattended computer someone could add both accounts and link them
that way. Turn it on only where that is acceptable, and sign out of the
provider as well as of Kagura on shared computers. With it on, every OAuth
sign-in counts at the moment it completed, "Confirm with Google" included.

An account keeps its newest proof: a later sign-in that proves nothing, or an
older Google `auth_time`, does not undo it. Sessions started before these
checks existed carry no proof and need a fresh one.

What a link does:

- A private context is open to every account linked to its creator, and the
  memories any of them wrote in it are visible to all of them — in the
  context list, that context's memory list, recall, stats, tags and export.
- The web UI shows those contexts as the viewer's own (`GET /api/v1/auth/me`
  returns `linked_user_ids`).

What it does not do:

- **Roles and membership stay per account.** A link never makes an account a
  system admin, and never lets it reach a workspace it is not a member of.
  The caller is checked as itself: a workspace viewer reads the linked
  account's private context and cannot write to it or change its memories, a
  member needs the context in its `allowed_context_ids`, and a
  workspace-scoped API key cannot open a context outside its workspace. The
  memory list and stats with no context stay the caller's own.
- **Rows keep their author.** `created_by` and `memories.user_id` are not
  rewritten. After an unlink, a memory one account wrote in the other's
  private context is hidden from the context's creator again.
- **Per-account history stays separate**: the graph view and its edges
  (and `explore`), Sleep maintenance (each account's memories are maintained
  on their own, with no de-duplication across the two — merging would delete
  or rewrite one account's rows under the other's name, and an unlink could
  not give them back), the memory-health report, the workspace
  dashboard's counts and retrieval feedback. A private context's **access
  patterns** do follow the link (#1807), as its memory list and stats do.
- **Writes that name another memory follow the link only in a private
  context** (#1803). There, an `external_id` upsert from either linked account
  replaces the same row, and `supersedes`, `linked_memory_ids` and
  `linked_source_uris` may point at a memory any of them wrote. The
  replacement is checked as the caller (a workspace viewer cannot replace the
  other account's memory), and an agent binding's memory-type filter does not
  stop it, as it does not for the caller's own row. In a shared context these
  still match the caller's own memories only.
- **Write sessions follow the link in every context** (#2114), as
  `list_revisions` marks `by_you`: `rollback_session` and `changes_since`
  (`session_id`, `by_me`) count a session or window written under a linked
  account as the caller's own. The editor role and each memory's permission
  check stay the caller's, and an agent key still reaches only its own
  agent's sessions.
- A share key recalls as the account that issued it, so it also returns what
  a linked account wrote in that account's private context.

Either account can unlink from **Settings**; the other one does not
have to be signed in. At most 4 accounts can be linked together. In a set of
three or more, unlinking takes one other account out and keeps the rest
linked to you; **Leave** (#1807) takes this account out and keeps the others
linked to each other. A link writes an `identity_linked` `audit_logs` row on both accounts and
emails both a security notice; an unlink or a leave writes
`identity_unlinked` and emails a notice on every account it separates —
in a larger set, the other remaining accounts too. A change takes effect at once, in every API process —
tag suggestions included.

A link outlives the browser session it was made in. Anyone who can sign in
to both accounts on one browser can make one, so unlink from **Profile
Settings** if a notice arrives that you did not expect. A password reset signs
the account out everywhere but does not remove its links; the reset notice
says how many accounts are linked to it, so the owner can review them.

Erasing an account takes it out of its link set. A private context it created
passes to an eligible linked contributor, so that contributor's memories stay
readable. The leaving account's own memories in that context are deleted.
Erasure deletes every other private context the account created (a connector's
write target aside, below), in every workspace, with every memory in it, and
the account's memories in private
contexts other people created; a shared context it created stays in place
under a pseudonymous creator. Administrative and CLI deletion instead delete a
private context nobody else wrote in with the account, files included: it was
readable by its creator alone, so it is never handed to a third party. A
private context another account wrote in (a linked author the hand-over could
not pick, or a soft-deleted context) keeps other people's data, so it changes
hands like a shared context. A connector's write target (connectors create
theirs private) goes to its workspace's owner, who also takes the connector's
key, on every path (#2420). The key moves under a new secret: the connector
stores it and its worker picks it up on its next config poll, and a copy of
the old secret (the provisioning admin was shown it once) stops working. Administrative deletion hands the write target to the successor
picked for a workspace the user owns and to the current owner elsewhere, and
takes no selection for it. The `delete_admin` CLI uses the same handover and file cleanup as
administrative user deletion. Every other context the admin created in a
surviving workspace passes to its live workspace owner; sole-owned
workspaces are deleted. Shared workspace transfers commit before final CLI cleanup, so if
cleanup fails, inspect the printed transfers before retrying. A deletion that
meets a row another operation holds (a lock it does not wait for, or a
deadlock Postgres resolved against it, #2418) commits nothing: the API answers
409 "Workspace is being modified; retry deletion", and the CLI prints
"another operation holds the admin's rows; re-run" and exits 1, keeping the
transfers it already committed.

A soft-deleted workspace the deleted account owns is hard-deleted with it, on
both the API and the CLI path (#2406); account erasure already hard-deleted
it. Its owner already deleted it, so it is never handed to a successor:
everything in it goes, other members' contexts, memories, keys and files
included. The CLI prompt lists these workspaces with their context and
memory counts; the API deletes them without a further prompt and lists them
under `purged_workspaces` in its response. On the API and CLI paths each
hard-deleted workspace writes a `workspace_purged` `audit_logs` row (actor,
previous owner, counts, and `billing_contract_active` for one still marked as
under a running subscription, which never blocks the deletion of a
soft-deleted workspace) in the deletion's transaction; account erasure
records its own summary instead. Its file rows go with it and the stored
objects are queued for deletion (#2395). Its vector points were deleted when
it was soft-deleted; the daily `sweep_orphan_vectors` removes any that call
left, so the points are not part of the cascade.

Administrative `DELETE /api/v1/admin/users/{user_id}` requires explicit
successors for every owned workspace and every shared context the user
created, including deleted contexts. With no selection it returns `409` and
the missing `workspace_ids` and `context_ids`; the user and their data remain
intact. The same `409` also carries what a successor picker needs (#2420):
`workspaces` (each with its `members`, the user left out), `contexts` (each
with the `candidate_user_ids` an explicit selection may name) and
`owner_fixed_contexts` (the connector write targets and the owner each goes
to). A selection naming a private context of the user's own, or a connector's
write target, is refused with `409` (see the rule above). An owned workspace under a running subscription refuses the
deletion with `409` `BILLING-005` naming the workspaces, before anything is
transferred: the subscription is the user's, so it ends first, as for account
erasure and the CLI (#1940). Send this JSON body:

```json
{
  "workspace_transfers": {"WORKSPACE_UUID": "SUCCESSOR_USER_ID"},
  "context_transfers": {"CONTEXT_UUID": "SUCCESSOR_USER_ID"},
  "delete_workspaces": ["WORKSPACE_UUID"]
}
```

`delete_workspaces` names owned workspaces no other member is in (their
`members` in the `409` is empty) to delete with the user instead of handing
them over (#2640). Each is purged like a soft-deleted owned workspace, its
contexts, memories and files included, with a `workspace_purged` audit row,
and listed under `purged_workspaces` in the response; its vector points are
deleted after the commit. Naming a workspace with another member, one also in
`workspace_transfers`, or a context in it in `context_transfers` is refused
with `409`; the subscription check above still comes first.

A workspace selection also supplies its contexts' default successor; a
context selection overrides it. Workspace successors must already be members.
Context successors must be non-viewer members with access to that context,
or be becoming its workspace owner in the same request. All API transfers,
cleanup and transfer audit records commit together; notification email follows
commit. Existing connector context bindings and other authors' memories survive.
A soft-deleted owned workspace takes no successor: it is hard-deleted with the
user (see above), and a selection naming it or a context in it is refused with
`409`. Concurrent ownership changes return `409`; refresh the selections and retry.

The admin users screen confirms first, then on that `409` opens a successor
picker: a member for each owned workspace, a successor for each shared
context (by default the successor of its workspace when that workspace is
handed over), and the connector write targets shown fixed to their owner. It
then sends the DELETE with the selections. A workspace no other member is in
cannot be handed over: the picker offers to delete it with the user instead,
an explicit opt-in per workspace (`delete_workspaces`). API user
deletion and the CLI both remove the account's OAuth clients, personal memories,
keys (share keys included, #2930) and memberships, preserve live connector keys under the workspace owner,
and remove its identity link. Its agent-bound keys are deleted, never handed
over; an agent left without a live key is suspended and the agents it
registered name the workspace owner (#2373,
[agent-credential-runbook.md](ops/agent-credential-runbook.md) §4.1). Link provenance (`linked_by`) becomes empty when
the account is gone (#1807).

The endpoints, for a deployment that scripts it: `GET`/`POST
/api/v1/me/account/identity-links`, `POST
/api/v1/me/account/identity-links/unlink` and `POST
/api/v1/me/account/identity-links/leave`, browser session only (an API key
or OAuth bearer token is refused with `403`).

### Workspaces left by accounts deleted before v0.134.0 (Issue #2406)

Before #2406, `cli.delete_admin` left the soft-deleted workspaces the admin
owned in place, still naming the deleted account as owner. List every
workspace whose owner no longer exists with this read-only query (`psql`
against the application database):

```sql
SELECT w.id, w.deleted_at,
       (SELECT count(*) FROM contexts c WHERE c.workspace_id = w.id) AS contexts,
       (SELECT count(*) FROM memories m
         JOIN contexts c ON c.id = m.context_id
        WHERE c.workspace_id = w.id) AS memories,
       (SELECT count(*) FROM memories m
        WHERE m.workspace_id = w.id AND m.context_id IS NULL) AS contextless_memories
FROM workspaces w
WHERE NOT EXISTS (SELECT 1 FROM users u WHERE u.user_id = w.owner_user_id)
ORDER BY w.deleted_at NULLS FIRST;
```

A row with `deleted_at` set is a workspace its owner deleted and nobody can
reach. A row without one is a live workspace (left by a deletion before
#2371): do not delete it, give it a live owner instead (see "Moving
ownership instead" below). To remove a soft-deleted one, delete its row with
a backup at hand, one id at a time, and note the id and counts in your
operations log (this manual step writes no `workspace_purged` audit row):

```sql
BEGIN;
-- memories with no context have no foreign key to the workspace
DELETE FROM memories
 WHERE workspace_id = 'WORKSPACE_UUID' AND context_id IS NULL;
DELETE FROM workspaces
 WHERE id = 'WORKSPACE_UUID'
   AND deleted_at IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM users u WHERE u.user_id = owner_user_id);
-- expect DELETE 1 for the workspace (otherwise ROLLBACK), then
COMMIT;
```

The foreign keys cascade to its contexts, memories, keys, members and file
rows; the file rows queue their stored objects for deletion (#2395), and the
next `sweep_orphan_vectors` run removes the vector points. Until a leftover
is removed or re-owned,
`create_admin` refuses a login ID whose `local:<login_id>` user_id is still
the owner of a workspace and no such account exists.

### Moving ownership instead (Issue #1783)

When one of the two accounts is being retired, move its contexts to the other
with the one-shot command below rather than linking. Do not use it for a
person who keeps both accounts: the account that gave its contexts away loses
them, along with every client that signs in as it.


Run the one-shot command where the API runs (same env: `DATABASE_URL` and the
vector store):

```bash
# inside the API container / venv, from backend/
python -m src.cli.transfer_context_creator --from local:admin --to <user_id> --workspace <uuid>               # plan, writes nothing
python -m src.cli.transfer_context_creator --from local:admin --to <user_id> --workspace <uuid> --apply --yes  # write
```

The report goes to stdout; diagnostics go to stderr at `--log-level` (default
`INFO`; `DEBUG` also prints one vector-store line per memory, which on a large
workspace is megabytes of output).

Find the two `user_id`s with `SELECT user_id, name, email FROM users` (the
browser identity is the `id` returned by `GET /api/v1/auth/me`). `--to` must
be the workspace owner or an `admin` member — a member or viewer could end up
owning a private context they cannot list.

For every live context in the workspace whose `created_by` is `--from`, the
command moves `created_by` **and the memories in it authored by `--from`**:
`memories.user_id` and the `user_id` field on each memory's vector-store
point. A private context shows its owner only the memories whose `user_id`
matches, so without that step the new owner would see the context and none
of its content. It also moves **the non-Hebbian edges `--from` holds in the
context** (`neural_memory_edges.origin != 'hebbian'`: declared links,
`supersedes` / `contradicts`, sleep-discovered edges; Issue #1872), so the
new owner can list, update and delete them — a `supersedes` edge keeps
hiding a memory from default recall whoever holds it. Where `--to` already
has an edge on the same pair of memories, one of the two rows goes, chosen
so that recall does not change: `--to`'s row is replaced by the moved edge
when it is Hebbian, when it is semantic and `--from`'s edge is declared, or
when `--from`'s edge is a `supersedes` / `contradicts` and `--to`'s row has
another edge type (a row `--to` declared by hand is never replaced by a
sleep-discovered edge); otherwise `--to`'s row is kept and `--from`'s duplicate is
dropped (the plan prints both counts). One
`audit_logs` row (`context_creator_transferred`) is written per moved
context with the memory and edge counts, and re-running after `--apply`
changes 0 rows.

Stored conversation turns never move to another identity. A context in
scope that holds any (live, or deleted and not yet erased) refuses the run,
plan included, unless `--delete-turns` is given: the apply then hard-deletes
every stored turn in those contexts first, whoever wrote it, queues their
vector points for deletion, and moves the rest. The plan says how many turns
each context would lose; the audit row counts them (`turns_deleted`). The
`--repair-payloads` sweep follows the same rule for the turns `--from` still
holds in the contexts it sweeps (only those are deleted there).

Vector-store updates run after the database commit; if any fail the command
exits 1 and lists the memory ids — the memory list is already right, recall
may miss those memories until their payload is repaired. A memory that is
not embedded yet (`embedding_status` other than `success`) has no vector
point to update: it is listed as skipped and does not change the exit code,
because the later embed writes the new `user_id`. (During a vector-store
outage those memories are listed as skipped too; the embedded ones are then
reported as failures and the command exits 1.) Re-run with
`--apply --yes --repair-payloads`: in every context an earlier run moved to
`--to` (found by its audit row) it moves any memory still authored by
`--from` and any non-Hebbian edge `--from` still holds — including the edges
a transfer made before this fix left behind — and re-points the vector
payload of every live memory `--to` owns (idempotent; a plain re-run finds 0
contexts to move). Without `--apply`, `--repair-payloads` prints what the
sweep would do and writes nothing. A context `--to` owned all along is never
touched.

The command is **not fenced** against concurrent writers: a `remember` by the
`--from` identity that was authorized before the flip, or an embedding worker
that loaded the old `user_id`, can land after it. Run it while the `--from`
identity's clients (its API key, MCP sessions) are idle, then run it once more
with `--repair-payloads` to sweep anything that slipped in. Run that final
sweep **before the retired account is deleted or erased**. If only the
`users` row was removed, the sweep still works (it needs the `--from`
`user_id`, not its `users` row) while a plain transfer refuses an unknown
`--from`. After an account erasure it finds nothing: the erasure replaces the
`user_id` on the memories and edges that outlive the account with a
pseudonym, so no row matches `--from` any more.

The command does not move API keys: mint a new key for `--to` if MCP clients
should keep seeing the private contexts afterwards. It also leaves other
`created_by` columns (resources, agents, files, secrets), per-user retrieval
history (Hebbian edge weights, feedback, sleep reports — boosting starts over)
and the two user rows untouched.

## Hosted-mode UI gates (Issue #1571)

The web UI reads `GET /api/v1/system/info` → `features.*` at runtime, so a
deployment hides a surface with a backend env var, not a frontend rebuild.
The three toggles that shape a hosted deployment:

| Variable | Default | When `false` |
|----------|---------|--------------|
| `ENABLE_COST_DISPLAY` | `true` | Hides money from workspace users. The workspace cost dashboard disappears (`/workspace/cost` nav entry hidden, the page shows a "not enabled" notice, `GET /workspaces/{id}/cost-aggregation` answers 404). The Memory Analysis "Run cost" KPI, history "Cost" column and pre-flight "Estimated cost" are not rendered, and the analysis payloads carry no cost: REST `cost_estimated_cents` / `cost_actual_cents` / `estimated_cost_cents` are `null` (shape kept), the MCP `get_analysis` / `list_analyses` / `get_active_analysis` / `analyze_context` dry-run dicts omit the keys. `GET /admin/cost-aggregation` and the `/admin/cost` page are **unaffected** — operators still see what the platform spends. |
| `ENABLE_BYOK` (#1167) | `true` | Closes external-key provisioning (create / update answer 404) and the key-status probe; also hides the workspace cost dashboard. Both `ENABLE_BYOK` and `ENABLE_COST_DISPLAY` must be `true` for that dashboard to show. Keys stored earlier stay listable, toggleable and deletable by the workspace owner — including `OPENAI_API_KEY`, which is never "Required" with BYOK off (#1613). The External Keys nav entry stays for the owner of a workspace that has such keys and is hidden otherwise (#1616). |
| `ENABLE_PLAN_PAGE` (#1145) | `false` | Keeps the owner Plan page + nav entry hidden (no billing to hand off to on a self-hosted deployment). |

A flat-price hosted deployment typically runs `ENABLE_COST_DISPLAY=false`
(the platform-billed USD is the operator's own cost) with `ENABLE_PLAN_PAGE=true`.
OSS / self-hosted keeps the defaults and sees today's UI.

**Resources / Connectors navigation** needs no env var. Since #1551 creating
them is XL-only (`resources` / `connectors` in the plan-tier matrix, see
[Plan Tiers](#plan-tiers)); the sidebar shows an entry when the plan includes
the feature **or** the workspace already owns at least one such object
(objects created before a downgrade keep working). For a plan without the
feature the sidebar asks the list endpoint once per session (owner for
resources, admin+ for connectors — the roles the entries already require);
the entry stays hidden while either answer is pending, so a lower tier never
sees a flash-then-hide. The pages themselves stay reachable by URL and carry
the upsell state for new objects.

<a id="chatgpt-app-link-issue-2760"></a>

## Client directory links and connection help (Issue #2760, #3256)

A deployment whose app is listed in ChatGPT's app directory can show a direct
link to that listing next to the plugin guide link: on the welcome onboarding's
chat connection screen and on the MCP connection card (integrations overview
and credentials page). The user opens the listing, adds the app and signs in,
instead of pasting the MCP URL into ChatGPT's connector settings: the ChatGPT
tab then shows the listing button and its steps only.

A deployment whose connector is listed in Claude's connector directory does the
same for the Claude tab with `CLAUDE_DIRECTORY_URL` (#3256): a button to the
listing and the steps after it (sign in, allow access, ask Claude to use it)
replace the custom-connector steps and the MCP URL. `CONNECT_HELP_URL` points
the tabs' "Full guide" links (and the connection card's guide link) at the
deployment's own help page instead of [MCP clients](mcp-clients.md); a tab
appends its client's anchor (`#claude`, `#chatgpt`, `#muse`), so the page
should have those ids.

| Variable | Default | Effect |
|----------|---------|--------|
| `CHATGPT_APP_URL` | *(empty)* | The listing's public URL, e.g. `https://example.com/chatgpt-app`. **Empty shows no link** — the UI is exactly what it was. When set, `GET /api/v1/system/info` returns it as `chatgpt_app_url` (`null` when empty) and the link opens it in a new tab. Surrounding whitespace is trimmed; anything but an absolute `https://` URL with a host (`http://`, `javascript:`, a bare word, a relative URL, whitespace or control characters inside, an invalid port, user info such as `user@`) fails startup. |
| `CLAUDE_DIRECTORY_URL` | *(empty)* | The connector's public listing in Claude's directory, e.g. `https://example.com/claude-directory`. **Empty keeps the custom-connector steps** with the MCP URL in the Claude tab. When set, `GET /api/v1/system/info` returns it as `claude_directory_url` (`null` when empty) and the tab's button opens it in a new tab. Checked at startup by the `CHATGPT_APP_URL` rules. |
| `CONNECT_HELP_URL` | *(empty)* | The deployment's own page on connecting AI clients, e.g. `https://example.com/help/connect`. **Empty keeps the links to [MCP clients](mcp-clients.md).** When set, `GET /api/v1/system/info` returns it as `connect_help_url` (`null` when empty); each tab's guide link goes to it with the client's anchor, the connection card's guide link without one. Checked at startup by the `CHATGPT_APP_URL` rules. |

A listing connects to one MCP server, so only the deployment the listing points
at sets `CHATGPT_APP_URL` or `CLAUDE_DIRECTORY_URL`; a self-hosted deployment
leaves them empty, and ChatGPT and Claude connect to it by its MCP URL as before
([MCP clients › ChatGPT](mcp-clients.md#chatgpt-desktop),
[MCP clients › Claude](mcp-clients.md#claude-desktop--claude-chat-web)). The web UI
also renders these links only for an `https:` URL, whatever the API returns.

## Link back to the application on the plan page (Issue #2950)

An application that sends a workspace owner to this deployment's plan page to
change the plan can offer the owner a way back. The application links to the
plan page with one fixed parameter:

```
https://kmc.example.com/workspace/settings/plan?return=kagura-public
```

`return` must appear exactly once with exactly this value; nothing else in the
URL is read. When the workspace's canonical owner (the account that owns the
workspace and holds the `owner` role) opens it, the plan page keeps a marker in
that browser tab (`sessionStorage`, a timestamp only: no user, workspace or
address) and takes the parameter out of the address bar; for anyone else the
URL is left alone. While the marker is valid, the plan page shows that owner a
notice above "Current plan":

- the signed-in account (its email, or its name);
- whether the workspace on screen is on the top plan (`promax`, shown by its
  label), read from this deployment's own data, with "Check again" (one re-read,
  no polling) while it is not;
- a plain link, in the same tab, to the address below, and "Hide this notice".

The owner changes the plan with the existing plan button and comes back to the
plan page by the payment service's own links; payment and the billing handoff
are unchanged. The notice never navigates by itself, and nothing is stored on
the server.

| Variable | Default | Effect |
|----------|---------|--------|
| `KAGURA_PUBLIC_RETURN_URL` | *(empty)* | The application's return address, e.g. `https://app.example.com/return`. **Empty shows nothing**: no notice, no marker, the URL is left alone. When set, `GET /api/v1/system/info` returns it as `kagura_public_return_url` (`null` when empty) and the link goes to exactly this address, with nothing appended. Checked at startup by the `CHATGPT_APP_URL` rules: surrounding whitespace is trimmed; anything but an absolute `https://` URL with a host (`http://`, `javascript:`, a bare word, a relative URL, whitespace or control characters inside, an invalid port, user info such as `user@`) fails startup. The web UI also shows the link only for an `https:` URL. |

What else to know:

- The setting shows nothing unless the plan page is on (`ENABLE_PLAN_PAGE=true`).
  It is of use only where the billing handoff is configured too: without it the
  notice still shows, but the plan button cannot change the plan.
- The marker belongs to one web origin and one browser tab. The application
  must link to the same web origin the payment service sends owners back to:
  another host name for the same site shows no notice after checkout. A second
  tab or another browser shows none either; following the application's link
  again shows it at any time, also after the plan changed.
- Nothing is shown 24 hours after the visit with the parameter, and the page
  says nothing about it.
- A signed-out visitor who opens the link signs in and comes back to it.
  Signing out on the plan page goes to the sign-in page as any sign-out does.
- The notice states what this deployment knows about the signed-in account and
  the workspace on screen. An application that links here checks eligibility
  by itself, for example with `eligible_for=kagura-public`
  ([OIDC workspace access](ops/oidc-workspace-access.md#kagura-public-eligibility)).

## Google connected apps (Issue #2773)

Google's connected apps program links an MCP server into Google's apps. Its
client registers through Dynamic Client Registration and asks for two things
this deployment answers from configuration: its own redirect URIs, and a
refresh token that is not rotated ("persistent linking"). Both values come from
Google's Connected Console for this deployment's app; leave both empty
otherwise.

| Variable | Default | Effect |
|----------|---------|--------|
| `GOOGLE_CONNECTED_APPS_REDIRECT_URIS` | *(empty)* | The app's redirect URIs, comma-separated, **exactly** as the console shows them, e.g. `https://oauth-redirect.googleusercontent.com/r/<app-id>`. Matched character for character. A DCR registration whose every redirect URI is listed is stored with the provider `google_connected_apps`; listed URIs sent next to any other URI are dropped from that registration. Such a client gets back the same refresh token on every refresh (its access token is replaced in place), unless it also registered a grant beyond `authorization_code` and `refresh_token` (the device-code grant, for one, hands tokens to the poller without Google's redirector), in which case it rotates; every other client keeps rotating its refresh token. Removing a URI from the list, or emptying it, restores rotation for that client at its next refresh. Each entry must be `https://` on `oauth-redirect`, `oauth-redirect-sandbox` or `oauth-redirect-test` `.googleusercontent.com` written exactly (no user info, port or case variant), with a path of one or more segments, no query, fragment, `*` or trailing `/`, not the bare `/r` or `/a`, and not under `/r/user_bound_custom-mcp-` (the Gemini custom connector's namespace); an entry listed twice or anything else fails startup. |
| `GOOGLE_CONNECTED_APPS_VERIFICATION_TOKENS` | *(empty)* | The domain verification token(s) from the console, comma-separated. `GET /.well-known/google-connected-apps` answers `200` `{"verification_tokens": [...]}` directly (no redirect); empty answers `404`. Not secret, but never logged. A token with whitespace or a control character fails startup. |

The reverse proxy already forwards `/.well-known/*` to the API, so the file
needs no proxy change. A kept refresh token has no expiry, like every refresh
token here; it ends when the client revokes it (`/revoke` with the refresh
token or with the current access token), when the user's password is reset, or
when the account is erased. A revocation that arrives while a refresh of the
same token is running still ends the link: it waits for that refresh and then
revokes the refresh token and the access token the refresh just issued.

## Muse connector verification (Issue #3335)

Muse's developer platform verifies a connector's MCP server by fetching a
challenge file from the server's host, without credentials. Copy the token the
platform shows for this deployment's connector into `MUSE_CHALLENGE_TOKENS`,
restart the API, and start the verification there. Leave it empty otherwise.

| Variable | Default | Effect |
|----------|---------|--------|
| `MUSE_CHALLENGE_TOKENS` | *(empty)* | The challenge token(s), comma-separated. `GET /.well-known/muse-challenge/<token>` answers `200` `text/plain` `muse-challenge=<token>` for a listed token, directly (no sign-in, no redirect); any other token answers `404`, and so does every token when this is empty. Not secret. A token that is not 1 to 256 letters, digits, `.`, `_`, `~` or `-` fails startup. |

The reverse proxy already forwards `/.well-known/*` to the API, so the file
needs no proxy change. To check it before starting the verification:

```bash
curl -i https://example.com/.well-known/muse-challenge/<token>
```

The platform's token expires; once the connector is verified the entry can be
removed.

## Deployment-defined OAuth clients (Issue #3262)

A deployment-defined OAuth client is a static confidential client that the
deployment's configuration defines and that belongs to no user and no
workspace. Every user of the deployment signs in through it with their own
account. Use it for a client that the whole deployment shares, such as the
[Microsoft 365 Copilot](microsoft-365-copilot.md#2-the-oauth-client)
connector. Empty (the default) defines none, and nothing changes.

| Variable | Default | Effect |
|----------|---------|--------|
| `OAUTH_DEPLOYMENT_CLIENTS` | *(empty)* | JSON array, one object per client. Required keys: `client_id`, `client_name`, `redirect_uris`, `client_secret_sha256`; optional: `token_endpoint_auth_method`, `scope`, `host_profile`. Any other key, a missing key or an invalid value fails startup with a message that names the entry and the key, never a value. |

The keys:

- `client_id`: 3 to 48 characters of `A-Z a-z 0-9 . _ -`, starting with a letter
  or digit. It must not start with `oauth_`, the prefix of every client ID the
  server generates, and must be unique among the entries (compared
  case-insensitively).
- `client_name`: 1 to 100 characters, shown on the consent page and under
  Connected apps (`client_name_source` is `deployment` there,
  [#3381](https://github.com/kagura-ai/memory-cloud/issues/3381)).
- `redirect_uris`: 1 to 10 `https://` URIs with a host, at most 512
  characters each, without user info, fragment, `*`, whitespace, backslash or
  non-ASCII characters, none listed twice. A request's `redirect_uri` must
  equal one of them character for character; no wildcard, prefix or loopback
  port rule applies.
- `token_endpoint_auth_method`: `client_secret_post` (default) or
  `client_secret_basic`. The token endpoint accepts only the configured
  method; revocation and introspection accept the secret by either method, as
  for every confidential client.
- `client_secret_sha256`: the SHA-256 hex digest of the client secret (64
  lowercase hex characters). The secret itself is never configured: the server
  compares the digest of what the client sends with this value. Generate a
  secret and its digest with
  `python3 -c 'import hashlib,secrets; s=secrets.token_urlsafe(32); print(s); print(hashlib.sha256(s.encode()).hexdigest())'`
  (first line: the secret, for the client; second line: the digest, for this
  setting). Use a generated value like this one (32 random bytes): the server
  sees only the unsalted digest, so a chosen word or passphrase can be guessed
  from it.
- `scope`: space-separated scopes from `openid memory:read memory:write
  memory:admin memory:delete offline_access` with at least one `memory:`
  scope. Default `openid memory:read memory:write memory:delete
  offline_access`, the default of a client created on the credentials page.
- `host_profile`: the id of the host profile the client belongs to: `default`,
  or the `id` of an entry of `HOST_PROFILES` (listed or enabled). Absent means
  the default profile, the host of `FRONTEND_URL`. An id that no entry has
  fails startup. A client is known on its own profile only: on every other one
  the authorization, token, device, revocation and introspection endpoints and
  the client routes answer exactly as for a `client_id` that does not exist.

The grant types (`authorization_code`, `refresh_token`) and the response type
(`code`) are fixed; the device authorization endpoint answers the client
`unauthorized_client` (on the client's own profile; elsewhere `invalid_client`,
as for an unknown id). PKCE works as for every confidential client: optional,
`S256` only, verified when the authorization request sent a challenge. Tokens,
refresh-token rotation, resource indicators, consent and the
`oauth_token_issued` audit rows are those of any client; the audit rows name the
client by its `client_id`.

Example (placeholders only):

```bash
OAUTH_DEPLOYMENT_CLIENTS='[{"client_id":"example-connector","client_name":"Example Connector","redirect_uris":["https://client.example/callback"],"token_endpoint_auth_method":"client_secret_post","client_secret_sha256":"<64 lowercase hex characters>"}]'
```

At startup the API writes each configured client into `oauth_clients` as a
system row: provider `deployment`, no owner, no workspace, and a placeholder
instead of a secret hash (the database holds nothing derived from the secret).
The row exists for the tokens and settings that refer to the client; the
secret, redirect URIs, method, grant types and scope are checked against the
setting of the running process. Workers starting together take turns (a
transaction advisory lock). A client ID that a stored client already has
(an account's client, a registered client) stops the start, and nothing of
that run is written; so does a database error during this step.

- **No API changes the client.** It appears in no credentials or OAuth apps
  list; the client routes (`/api/v1/oauth/clients/{client_id}` and its
  `hide`, `regenerate-secret` and `DELETE`) answer `403` (`404`, as for an
  unknown id, when the client's entry names another host profile), and the
  member credential routes cannot address it. Deleting an account or a workspace, or
  removing a member, leaves it in place. Each user's own grant is listed
  under Connected apps, where the user can disconnect it
  (`DELETE /api/v1/me/oauth/grants/{client_id}`).
- **Rotating the secret.** Put the new digest in the setting and restart, then
  give the client its new secret. Nothing is written to the database.
- **Changing name, redirect URIs, method or scope.** Edit the entry and
  restart; the stored row is updated, and users who consent afterwards get the
  new-authorization email once. A narrower `scope` applies to every token
  issued afterwards: a code exchange or a refresh keeps only the scopes of the
  user's grant that the entry still lists, a refresh that asks for any other
  scope gets `invalid_scope`, and a grant left with no `memory:` scope gets
  `invalid_grant` until the user connects again. Access tokens issued before
  the restart keep their scope until they expire (`3600` s). A wider `scope`
  does not widen existing grants: a user gets the added scopes by connecting
  again.
- **Changing the host profile.** Edit `host_profile` and restart. The stored
  row is updated like any other field, and users who consent afterwards get the
  new-authorization email once. From then on the client is unknown on its
  previous profile. Authorization codes and refresh tokens issued under the
  previous profile keep that profile and stop working; they are neither moved
  nor revoked. Setting the key back and restarting makes those that have not
  expired usable again, without the users consenting again. On the new profile
  users connect again, once that profile is enabled, which is possible outside
  production only
  ([Trying a host profile outside production](#trying-a-host-profile-outside-production-issue-3421)).
  One limit: an access token issued before the restart stays accepted on the
  profile it was issued for until it expires (`3600` s); on the MCP endpoint
  such a token keeps the scopes it names itself, and one that names no
  `memory:*` scope is given none. Set the key to the same value on every API
  process: while instances run with different values, a request is answered by
  the settings of the instance that serves it. A client whose entry names a
  profile that is listed but not enabled is unknown on every host. The stored
  value also counts for a schema downgrade: see the notes on the revision that
  added the column.
- **Removing a client.** Delete its entry and restart. Sign-ins, code
  exchanges, refreshes, revocation and introspection through it stop at once;
  access tokens already issued run out within their hour (`3600` s). The
  stored row and the users' Connected apps entries stay, and so do the stored
  refresh tokens: removing a client revokes no grant. The stored row keeps its
  host profile. Configuring the same
  `client_id` again later makes those refresh tokens usable again with the
  configured secret, without the users consenting again. To start without
  the earlier grants, give the client a new `client_id`.

### Clients allowed to register dynamically (Issue #3298)

An MCP client that registers itself (`POST /api/v1/oauth/register`) is accepted
when its redirect URI is that of a client built into the server. To accept
another client, add an entry with its name and its exact redirect URIs through
the system-admin API. Nothing is set in the environment and nothing is
restarted:

```bash
curl -X POST https://example.com/api/v1/admin/oauth-registration-clients \
  -H "Authorization: Bearer $SYSTEM_ADMIN_SERVICE_TOKEN" \
  -H "X-Operator-Email: ops@example.com" \
  -H "Content-Type: application/json" \
  -d '{"name": "Example Directory",
       "redirect_uris": ["https://client.example.com/oauth/callback"]}'
```

The routes follow `SYSTEM_ADMIN_MODE` like every system-admin route: a signed-in
system admin in `session` mode, an operator console in `service` mode, and
nobody (`404`) in `off` mode. There is no page in the web UI. Fields, limits and
refusals: [API reference](api-reference.md#oauth-registration-clients).

- **Migration.** `f94_3298_oauth_reg_clients` creates the two tables, empty. It
  touches no existing table. Run it before starting the new code, which reads
  them when a registration names a redirect URI no built-in client uses. With
  no entry, registration accepts exactly what it accepted before. The downgrade
  drops both tables with their entries; registered clients stay.
- **Exact comparison.** The whole string is compared as the client sends it:
  another path, port, query, letter case or trailing `/` is another URI. List
  every form the client uses (up to 10). Nothing in an entry is a pattern. Take
  the URIs from the client's own documentation: users who approve the client on
  the consent page are sent to that address with an authorization code.
- **Beside Google connected apps.** When a registration names a configured
  Google connected apps URI and no other built-in callback, the entries are not
  read: only the configured URIs are stored, as without any entry.
- **When a change applies.** Registration reads the entries at each request and
  no process keeps a copy, so a change applies to the next registration in every
  process once the call has answered.
- **Disabling or deleting an entry** (`PATCH` with `{"enabled": false}`,
  `DELETE`) stops new registrations only. Clients already registered through it
  keep working: users can still connect them, and their tokens stay valid.
- **Removing a registered client.** A user ends their own connection under
  Connected apps (`DELETE /api/v1/me/oauth/grants/{client_id}`). No API removes
  the registration itself, since a client that registered dynamically has no
  owner. To remove it for everyone, disable the entry first, then delete the
  client's row in the database; its tokens go with it, and a client that is
  still in use has to register again. The audit rows of the entry
  (`oauth_registration_client.*`) list the URIs it had at each change. Find the
  clients by the redirect URI they stored, once per URI of the entry and with
  the double quotes, not by `provider`: that column holds the provider of the
  client's first accepted URI, so a client that also sent a built-in client's
  URI may be stored as `claude`, for example:

  ```sql
  SELECT client_id, client_name, redirect_uris, created_at
  FROM oauth_clients
  WHERE strpos(redirect_uris::text, '"https://client.example.com/oauth/callback"') > 0;

  DELETE FROM oauth_clients WHERE client_id = '<client id>';
  ```

## Additional public host names (Issue #3355)

A deployment has one public base URL, `FRONTEND_URL`: every link, redirect and
discovery document is built from it. `HOST_PROFILES` lists further host names
the deployment is reachable under. **A listed host can be enabled only outside
production** ([Trying a host profile outside production](#trying-a-host-profile-outside-production-issue-3421)); in every other
deployment what follows holds. Listing a host does three things. The API answers every request for it
with a constant `404`, so such a request is never handled as a request for the
default host. The REST API refuses an OAuth access token whose audience names a
listed host ([Tokens and host profiles](#oauth-bearer-usage-counters-issue-3356),
Issue #3408). And the decision whether an account may use a host profile is in
force: every sign-in and every request with a web session reads the account's
rows in `account_host_profiles`, and is refused when that read fails (`503
AUTH-304` on the REST API); every account is still admitted
([Account access per host profile](#account-access-per-host-profile-issues-3388-3389-3390-3391)).
Empty (the default) lists none, and nothing changes: no middleware is added
and nothing more is read.

| Variable | Default | Effect |
|----------|---------|--------|
| `HOST_PROFILES` | *(empty)* | JSON array, one object per additional host profile. Required keys: `id`, `hosts`, `base_url`, `enabled`; optional: `self_signup`, `self_start`, `terms_version`, `workspace_plan`, `initial_context_name`, `oauth_issuer`, `display_name` (described below the table). Any other key, a missing key or an invalid value fails startup with a message that names the entry and the key, never a value. |
| `HOST_PROFILES_ALLOW_ENABLED` | `false` | Whether an entry with `"enabled": true` is accepted. Only with `ENVIRONMENT` set explicitly to `development` or `staging` and a private `AUDIT_HMAC_KEY` ([Trying a host profile outside production](#trying-a-host-profile-outside-production-issue-3421)). Without such an entry it has no effect. |
| `HOST_PROFILE_GOOGLE_CLIENTS` | *(empty)* | JSON array, one object per Google OAuth client of a profile, with the keys `host_profile`, `client_id` and `client_secret` ([The Google sign-in of a host profile](#the-google-sign-in-of-a-host-profile)). Holds secrets. Empty: no additional profile offers the Google sign-in. |

The keys:

- `id`: 1 to 64 characters of `a-z 0-9 . _ -`, starting with a letter or
  digit, unique among the entries. `default` is reserved: it names the host of
  `FRONTEND_URL`, which is never listed here.
- `hosts`: 1 to 20 DNS host names of two or more labels, without scheme, port
  or wildcard, outside the special-use suffixes (`localhost`, `local`,
  `internal`, `invalid`, `test`, `example`, `home`, `lan`, `corp`, `arpa`,
  `onion`). Compared in lower case without a trailing dot. No name may be
  listed twice, in one entry or in two.
- `base_url`: an `https` origin (`https://host` or `https://host:port`)
  without user info, path, query or fragment, whose host is one of the entry's
  `hosts`. The links of an e-mail sign-up requested on the profile and the
  address a browser is sent to after a sign-in or sign-up there are built on
  it, and it is the one browser origin the MCP endpoint serves there
  ([Account access per host profile](#account-access-per-host-profile-issues-3388-3389-3390-3391)).
- `enabled`: `true` or `false`. `true` fails startup except
  [outside production](#trying-a-host-profile-outside-production-issue-3421).

**Optional keys for account access (Issue #3385).** Besides the four required
keys an entry accepts three optional ones for account access: `self_signup`
(`true` or `false`, default `false`: whether a new account may be created on
the profile),
`self_start` (`true` or `false`, default `false`: whether an account that
cannot use the profile yet may start using it by itself, with a password
sign-in and one confirmation, Issue #3401) and `terms_version`
(the version of the profile's terms document, in the form of `TERMS_VERSION`;
empty by default). The decision that reads the first two is asked at sign-in
and on every request with a web session; the third is the version a sign-up, a
start and a re-acceptance on the profile record
([Account access per host profile](#account-access-per-host-profile-issues-3388-3389-3390-3391)).
They have an effect on an enabled profile only, which there is only
[outside production](#trying-a-host-profile-outside-production-issue-3421). A
release before v0.233.0 refuses them as unknown keys: remove them before
starting such a release. See [Host profiles of an account](#host-profiles-of-an-account--issue-3385).

**Optional key for OAuth (Issue #3405).** An entry accepts one more optional
key, `oauth_issuer`: the origin that issues OAuth tokens for the profile. It
follows the rules of `base_url`: an `https` origin (`https://host` or
`https://host:port`) without user info, path, query or fragment, whose host is
one of the entry's `hosts`, stored without the port 443. Absent or empty, the
issuer is `base_url`. The MCP resource of the profile is that origin followed
by `MCP_BASE_PATH`. In an enabled entry it cannot be the host name of `base_url`
with another port: hosts are compared without a port, so startup fails (Issue
#3425). Use one origin, or two host names. The key is validated at startup and has an effect on an
enabled profile only, which there is only
[outside production](#trying-a-host-profile-outside-production-issue-3421). A release before this one refuses it as an unknown key: remove it before
starting an older release. See
[Host profiles of an account](#host-profiles-of-an-account--issue-3385).

**Optional key for the name of a profile (Issue #3412).** An entry accepts the
optional key `display_name`: the name of the service on the authorize pages of
the profile and in the notice of a connected app. It is 1 to 60 printable
characters without a space at either end (letters of any script and inner spaces
are fine) and is shown as it is written. Absent or empty, the host of `base_url`
is shown. Since Issue #3427 the password reset mail and the two sign-up mails
asked on the profile show the name too, and clients see it: as the realm of the
`WWW-Authenticate` challenges of the OAuth endpoints and the MCP endpoint, and as
`title` in the server info of the MCP endpoint. A name that a header value cannot
carry (not ASCII, or with `"` or `\`) gives way to the host of `base_url` in a
challenge. It does not enable a profile. A release before this one refuses it as
an unknown key: remove it before starting an older release.

**OAuth on an additional profile (Issues #3405, #3411, #3412).** An additional
profile serves the authorize page and seven more OAuth routes. The seven are on
its issuer host only, which is the host of `oauth_issuer`, else of `base_url`
(the port is not compared):

| Route | On the issuer host |
|-------|--------------------|
| `POST /api/v1/oauth/token` | issues and refreshes the tokens of the profile |
| `POST /api/v1/oauth/revoke` | revokes a token of the profile |
| `POST /api/v1/oauth/introspect` | describes a token of the profile |
| `GET /.well-known/oauth-authorization-server` | the metadata of the profile's issuer |
| `GET /.well-known/openid-configuration` | the same metadata in the OpenID Connect form |
| `GET /.well-known/oauth-protected-resource` | the metadata of the profile's MCP resource; `scopes_supported` lists what its operations need, `memory:read` and `memory:write` |
| `GET /.well-known/oauth-protected-resource/mcp` | the redirect to the document above |

The documents name the origins of the profile: the authorization endpoint is on
`base_url`, every other endpoint and the MCP resource on the issuer. What a
profile does not offer is left out: the registration endpoint, the device
authorization endpoint and the device grant type, the documentation link, and
the client authentication method `none`, because every client of an additional
profile is defined in `OAUTH_DEPLOYMENT_CLIENTS` and has a secret. The three
documents carry `Vary: Host` there.

The authorize page, `GET` and `POST /api/v1/oauth/authorize`, is on the host of
`base_url` only, where the web sessions of the profile are:

- A browser without a session of the profile is sent to `<base_url>/login`, and
  back to the page after the sign-in. The addresses are built from `base_url`,
  not from the headers of the request. A submission without a session answers
  `401`.
- An account that is signed in but may not use the profile gets an error page:
  `403`, or `503` when that, or the sign-in policy of the next item, could not be read.
- An account that [`REQUIRE_MFA_FOR_PASSWORD`](#requiring-a-second-step-for-password-sign-in-issue-3162)
  covers and that has no second factor gets an error page too (`403`), in English or
  Japanese: it says that one must be set up. It is not sent to the sign-in page, which
  would send it back. On the default host the sign-in page shows the set-up itself, so
  the redirect stays there.
- An account over its [request limit](#request-limits-of-the-rest-api) gets an
  error page as well, `429` with `Retry-After` and the `X-RateLimit-*` headers (Issue #3427). On the
  default profile this answer is JSON. The limit is one for all profiles.
- The pages show the name of the profile and offer no default context.
- `resource` may be left out; when it is sent, it must name the MCP resource of
  the profile, or a path under it (`invalid_target` otherwise).
- Every approval is a connection of its own and mails the account a notice, also
  when the client was approved before. The notice names the profile and links to
  `base_url`. Its window (see the security notices above) is separate from the
  one of any other profile. When the entry is removed while a window is open,
  what is left of the window is sent in the default wording.

A `401` of the token, revocation and introspection endpoints has the name of the
profile as the realm of its `Basic` challenge (Issue #3427). On the default
profile the challenge of the token endpoint has no realm.

Every other OAuth route (`/api/v1/oauth/...`) and the identity provider
(`/oidc/...`) belong to the default host profile, and so do the other documents
under `/.well-known/`. On a host of an additional
profile each of them answers `404` with the body of an unknown path, before
anything is read, and so do the seven routes on a host of the profile that is
not its issuer host and the authorize page on a host other than that of
`base_url` (see "Routes a host profile serves" below). The challenge of the MCP endpoint names the
`oauth-protected-resource/mcp` document of the profile's issuer there (see "The
MCP endpoint on an additional profile" below). A profile is enabled only
[outside production](#trying-a-host-profile-outside-production-issue-3421), so no other deployment serves such a host. These routes
and documents stay open on the default profile, whether `HOST_PROFILES` is empty
or lists entries.

**CORS on an additional profile (Issue #3426).** On a host of an enabled profile a
page may call the listed routes below from two origins: that of `base_url` and
that of `oauth_issuer`, each with its port. `CORS_ORIGINS` describes the default
host and has no effect there, `*` included; neither have `FRONTEND_URL` and
`MCP_ALLOWED_ORIGINS`.

- The methods are those the list has for the path.
- The request headers are `Accept`, `Authorization`, `Content-Type`,
  `MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name` and `Mcp-Session-Id`, besides
  the ones every browser may send.
- A page can read `Retry-After`, `X-RateLimit-Limit`, `X-RateLimit-Remaining`,
  `X-RateLimit-Reset`, `WWW-Authenticate` and `Mcp-Session-Id` of an answer.
- Credentials are not allowed: a page of another origin cannot use a web session.
  The pages of the profile call their own origin, which needs no CORS.
- A preflight from any other origin, for another method or with another request
  header is answered `400`. A request from any other origin is served without
  `Access-Control-Allow-Origin`, so the browser does not hand the answer to the
  page; `/mcp` answers it `403`.

**Routes a host profile serves (Issue #3425).** An enabled additional profile
serves a closed list of routes, each on one origin of the entry. "Browser" is the
host of `base_url`, "issuer" the host of `oauth_issuer`, or of `base_url` when the
key is absent; the port is not compared.

| Host | Method and path |
|------|-----------------|
| browser | `GET`, `POST /api/v1/oauth/authorize` |
| browser | `GET /api/v1/auth/config`, `GET /api/v1/auth/me`, `GET /api/v1/auth/accounts` |
| browser | `POST /api/v1/auth/login`, `POST /api/v1/auth/mfa/verify`, `POST /api/v1/auth/logout` |
| browser | `GET /api/v1/auth/google/login`, `GET /api/v1/auth/google/callback`: only on a profile with a Google client ([The Google sign-in of a host profile](#the-google-sign-in-of-a-host-profile)) |
| browser | `POST /api/v1/auth/signup/email/request`, `.../preview`, `.../complete` |
| browser | `POST /api/v1/auth/profile-start/preview`, `.../confirm` |
| browser | `POST /api/v1/auth/password/reset-request`, `POST /api/v1/auth/password/reset` |
| browser | `POST /api/v1/me/terms-acceptance` |
| browser | `GET /api/v1/me/oauth/connections`, `DELETE /api/v1/me/oauth/connections/{grant_id}` |
| browser | `GET /api/v1/contexts`, `GET /api/v1/contexts/{context_id}/tags` |
| browser | `GET /api/v1/memory/list`, `POST /api/v1/memory/reference` |
| browser | `GET /api/v1/contexts/{context_id}/measurements`, `.../measurements/metrics`, `.../measurements/series` |
| browser | `GET /api/v1/workspace/usage/current` |
| issuer | `POST /api/v1/oauth/token`, `POST /api/v1/oauth/revoke`, `POST /api/v1/oauth/introspect` |
| issuer | `GET /.well-known/oauth-authorization-server`, `GET /.well-known/openid-configuration`, `GET /.well-known/oauth-protected-resource`, `GET /.well-known/oauth-protected-resource/mcp` |
| issuer | `GET`, `HEAD`, `POST`, `DELETE /mcp` and `/mcp/` |
| both | `GET /health` |

Every other request on a host of the profile is answered `404` with the body of
an unknown path, whatever credential it carries:
`{"error": "HTTP-404", "message": "Not Found", "details": {}}`. That covers
another method of a listed path, a trailing slash, another spelling of an id, a
listed path on the other host, and every path on a name of `hosts` that is the
host of neither origin. The answer is given before the session store, a
credential or the body is read; it sets no cookie, carries no CORS or rate-limit
header and is not counted as usage. An `OPTIONS` request is handled as before when its
path is listed for the host, and answered `404` otherwise. Each closed request
writes one log line `host_profile_route_closed` (level `info`: the profile,
method and path). A route that is not in the list is not served there, also one
added in a later release. The default host serves every route as before.

The setting holds no secret. Startup also fails when a listed host is equal to
or under a name the deployment already uses: the host of `FRONTEND_URL`,
`API_URL`, `OIDC_ISSUER` or `KMC_MCP_URL`, an entry of
`MCP_PUBLIC_DOMAINS_APP_HOSTS`, `MCP_PUBLIC_DOMAINS_ROUTING_TARGET`,
`MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE`, or an entry of
`MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES`. The settings are loaded by the API,
the CLI commands and the workers, so a malformed value stops each of them, as
`OAUTH_DEPLOYMENT_CLIENTS` does.

Example (placeholders only):

```bash
HOST_PROFILES='[{"id":"second","hosts":["second.example.org","www.second.example.org"],"base_url":"https://second.example.org","enabled":false}]'
```

**Optional keys for the workspace of a profile (Issue #3384).** Two more
optional keys say what the workspace of that profile is created with. It is
prepared once a web session was written for an account on the profile (Issue
#3400, "The workspace of a profile" in
[Account access per host profile](#account-access-per-host-profile-issues-3388-3389-3390-3391)),
which happens on an enabled profile only
([outside production](#trying-a-host-profile-outside-production-issue-3421)).

| Key | Default | Value |
|-----|---------|-------|
| `workspace_plan` | `free` | `free`, `basic`, `pro` or `promax`: the plan written on the workspace when it is created. Changing the entry later does not rewrite existing workspaces. |
| `initial_context_name` | `default` | 1 to 100 characters of `a-z 0-9 _ -`: the name of the one private context prepared with the workspace. It is created only in a workspace that never held a context. Changing the entry later adds, renames and switches nothing in a workspace that already held one ("The one context of a workspace" below). |

**The one context of a workspace (Issue #3435).** The browser and the MCP
endpoint of a profile read and write one context: the first one the workspace
ever held, by creation time and then id. No name, setting, URL or stored choice
picks another, and a context that is added, renamed or restored later changes
nothing. Another context of the same workspace is answered like an id that does
not exist; its rows are left as they are. When the first context is deleted, or
is private to another person (an administrator who rebuilt it), nothing takes
its place: requests are refused until an administrator puts it right. A deleted
one is restored ([Restoring a deleted context](#restoring-a-deleted-context--issue-1804)).
One that is private to another person is live, so the restore answers `409`; its
creator has to be changed to the owner of the workspace instead
([Moving ownership instead](#moving-ownership-instead-issue-1783); the command
moves every live context which that creator has in the workspace). In a
workspace that never held a context the next sign-in on the profile prepares
one. To find the workspaces where more than one context exists:

```sql
SELECT w.id, w.host_profile_id, count(*) AS contexts,
       (array_agg(c.id ORDER BY c.created_at, c.id))[1] AS the_one_context,
       (array_agg(c.deleted_at ORDER BY c.created_at, c.id))[1] AS deleted_at
FROM workspaces w JOIN contexts c ON c.workspace_id = w.id
WHERE w.host_profile_id IS NOT NULL AND w.deleted_at IS NULL
GROUP BY w.id, w.host_profile_id
HAVING count(*) > 1;
```

A wrong value fails startup like the other keys. A release older than v0.233.0
refuses an entry that carries either key, so remove them before rolling back
that far.

**What a listed host gets.** While the setting lists a host that is not
enabled, a gate for such hosts runs before every other step of the API (outside the custom-domain Host guard, the
request log, the rate limit, the session and CORS):

- a request whose `Host` header names such a host (any letter case, with or
  without a port or a trailing dot) is answered `404` with the JSON body of
  the [custom-domain](#public-mcp-custom-domains--issue-2809) not-published
  answer and `Cache-Control: no-store`, on every path and method (`/health`,
  `/.well-known/*`, `/mcp`, `/api/*` included); a WebSocket is closed (`1008`);
- the answer carries no cookie, no CORS header and no redirect, and the
  request causes no database or Redis access and no log line;
- a request with more than one `Host` header is refused with `400`, whatever
  the hosts are;
- every other request passes the gate unchanged.

A listed host, and every name under it, can also not be added as a
[public MCP custom domain](public-mcp-domains.md); a custom domain that
already has such a name is suspended (`reserved`) by its next check.

**What the operator provides.**

- The gate reads only the `Host` header the API receives; `X-Forwarded-Host`
  and `Forwarded` are never read. The reverse proxy has to pass the client's
  `Host` through unchanged. If it rewrites `Host`, the gate does not match and
  the request is handled as one for the default host.
- The web UI is another container, which the gate does not cover: block a
  listed host that is not enabled at the proxy as well (do not route it to the
  web UI).
- An external monitor that probes a listed host gets the `404`; health probes
  that address the API by an internal name are not affected.

**Web sessions (Issue #3374).** A web session records the host profile of the
request that created it, and is accepted and renewed only by requests of the
same profile, on the REST API and, on the default profile, on the MCP
endpoint's cookie sign-in.
Signing out follows the same rule (Issue #3402):
`POST /api/v1/auth/logout` ends only a session of the profile the request
resolves to, and with `scope=current` the accounts that stay signed in keep
the session. A session without the record belongs to the default profile.
While no profile is enabled, which is always so except
[outside production](#trying-a-host-profile-outside-production-issue-3421), every request resolves to
the default profile without its `Host` header being read for this, the stored
session is the same as before, and sessions opened before the upgrade keep
working.

**OAuth access tokens (Issue #3379).** Which token audiences a route accepts
is one table (`auth.audience_policy`), asked by the REST API and by the MCP
endpoint with the host profile the request resolves to. On the default profile
the REST API accepts a token whatever its audience, except one whose audience
names a host of a configured entry (Issue #3408), and the MCP endpoint accepts
a token without an audience, one bound to its MCP resource and one bound to the
API and MCP audience. On an additional profile the MCP endpoint accepts a token
of that profile whose audience is exactly the profile's own MCP resource (Issue
#3420); the REST API accepts none there: the reads of a person's own data refuse it
(`401`; `403` on `GET /api/v1/contexts`), and its other routes that take one are
not served (Issue #3425).
While no profile is enabled, which is always so except
[outside production](#trying-a-host-profile-outside-production-issue-3421), every request resolves to
the default profile; with `HOST_PROFILES` empty no token is refused for the
host its audience names. API keys and web sessions are not part of the table.

No migration. Removing an entry and restarting removes its effect.

## Trying a host profile outside production (Issue #3421)

An entry of `HOST_PROFILES` with `"enabled": true` is accepted only when all four
of these hold:

1. `HOST_PROFILES_ALLOW_ENABLED` is `true` (default `false`);
2. `ENVIRONMENT` is set explicitly, in the process environment or in the
   settings' env file; its default does not count;
3. its value is `development` or `staging` (letter case and surrounding blanks
   are ignored), no other word;
4. `AUDIT_HMAC_KEY` is a private value, not a shipped placeholder: the account
   ids a profile returns are derived from it.

Otherwise the API, the workers, `alembic` and the CLI commands stop at startup
with a message that names the entry by its position and these variables, never a
value. **Give every process the same four values**: `HOST_PROFILES`,
`HOST_PROFILES_ALLOW_ENABLED`, `ENVIRONMENT` and `AUDIT_HMAC_KEY`, and
`HOST_PROFILE_GOOGLE_CLIENTS` when it is set. While an entry
is enabled each process logs one warning at startup with the number of enabled
entries and the environment. Without an enabled entry the switch has no effect.

The check reads the label the operator gives. `staging` and `development` are for
deployments that are not production: never give one of them to a production
deployment to enable a profile.

**What else `ENVIRONMENT` changes.** With a value other than `production` the
[check of the shipped secrets](#production-secrets-issue-2225) is off and session cookies are
set without the `Secure` attribute. Set private secrets in a test deployment all
the same. The compose files of `terraform/single-server/` set
`ENVIRONMENT: production`, so a deployment made from them cannot enable a profile
as it is.

Example (placeholders only):

```bash
ENVIRONMENT=staging
AUDIT_HMAC_KEY=<output of openssl rand -hex 32>
HOST_PROFILES_ALLOW_ENABLED=true
HOST_PROFILES='[{"id":"second","hosts":["second.example.org"],"base_url":"https://second.example.org","enabled":true,"self_signup":true}]'
OAUTH_DEPLOYMENT_CLIENTS='[{"client_id":"example-connector","client_name":"Example Connector","redirect_uris":["https://client.example.org/callback"],"client_secret_sha256":"<64 lowercase hex characters>","scope":"memory:read memory:write","host_profile":"second"}]'
```

A profile has no client registration: every client of it is an entry of
`OAUTH_DEPLOYMENT_CLIENTS` whose `host_profile` is the `id` of the profile
([Deployment-defined OAuth clients](#deployment-defined-oauth-clients-issue-3262)).

**HTTPS and the proxy.** `base_url` and `oauth_issuer` are `https` origins, so a
proxy with a certificate for the hosts of the profile stands in front, in a test
deployment too. It passes `Host` through unchanged and routes `/api/*`,
`/.well-known/*`, `/mcp` and `/health` of these hosts to the API. A host whose entry is not
enabled stays off the web UI; an enabled one needs a web front on the origin of
`base_url`, described in
[The web front of a host profile](#the-web-front-of-a-host-profile-issue-3425).
The bundled web UI has no pages of its own for a profile.

With [public MCP custom domains](public-mcp-domains.md) on, the hosts of an
enabled entry are application hosts, matched exactly, and are named in the
startup line that lists those. They still cannot be added as a custom domain.

**What works there.** Password sign-in, the Google sign-in when the profile has a
client of its own, e-mail sign-up and the start of the
profile as the entry allows them, and the workspace of the profile
([Account access per host profile](#account-access-per-host-profile-issues-3388-3389-3390-3391));
the authorize page and the OAuth routes of the profile
([Additional public host names](#additional-public-host-names-issue-3355)); and
the MCP endpoint with its six operations ("The MCP endpoint on an additional
profile" in
[Account access per host profile](#account-access-per-host-profile-issues-3388-3389-3390-3391)).
The workspace of the profile is reached on its hosts only, and the standard
workspaces of the account on the default hosts only
([Workspaces of a host profile and the host of a request](#workspaces-of-a-host-profile-and-the-host-of-a-request-issue-3423)).

**What is not part of a profile yet.** The GitHub sign-in, connecting a provider,
passkeys, and setting up a second step. Therefore use test accounts and invented data only.

**Going back.**

- Set `enabled` to `false` and restart every process. A listed host gets the
  constant `404` again. Stored rows stay. Keep the entry listed as long as
  workspaces of the profile exist
  ([why](#workspaces-of-a-host-profile-and-the-host-of-a-request-issue-3423)).
- Before starting an older release set `enabled` to `false`: it refuses `true` at
  startup. It ignores the switch.
- A deployment that ever enabled a profile does not go back below this release:
  see [Write receipts per calling client](#write-receipts-per-calling-client-issue-3416).

The gate of the listed hosts, which also refuses a request with more than one
`Host` header with `400`, exists only while an entry that is not enabled is
listed.

## The Google sign-in of a host profile

An additional host profile offers the Google sign-in only with an OAuth client
of its own. Without one both routes answer as an unknown path there, and
`GET /api/v1/auth/config` reports `google_oauth_enabled` as `false`. The client
of the default host (`GOOGLE_CLIENT_ID`) is never used for a profile.

**At Google.** Create an OAuth client of the type "Web application" and register
one authorized redirect URI, exactly:

`<base_url of the entry>/api/v1/auth/google/callback`

for example `https://second.example.org/api/v1/auth/google/callback`. The scopes
are `openid`, `email` and `profile`.

**In the deployment** (placeholders only):

```bash
HOST_PROFILE_GOOGLE_CLIENTS='[{"host_profile":"second","client_id":"example-client-id","client_secret":"<secret>"}]'
```

- `host_profile`: the `id` of a `HOST_PROFILES` entry; one client per profile. An
  entry that is not enabled may have one; it is not used until it is enabled.
- `client_id`: 1 to 255 characters of `A-Z a-z 0-9 . _ -`. Neither the one of
  another entry nor `GOOGLE_CLIENT_ID`.
- `client_secret`: 1 to 255 printable ASCII characters without a space.

The value holds secrets: keep it where the other secrets of the deployment are.
A malformed value, an unknown or missing key, or a profile that is not listed
fails startup with a message that names the entry by its position and the key,
never a value. There is no setting for the callback address: it is built from
`base_url`, and the `redirect_uri` parameter of the start is ignored.

The default host needs no Google client for this. While `GOOGLE_CLIENT_ID` is
not set, its sign-in page offers no Google sign-in, whatever a profile has.

**What a sign-in does there.**

- It starts and finishes on the host of `base_url`, in the same browser. A sign-in
  started on another host, the default one included, is "expired" there and stays
  usable where it was started.
- It ends on the origin of `base_url`, a failed one on `<base_url>/login`. A
  `return_to` is kept by the rule of the password sign-in
  ([The web front of a host profile](#the-web-front-of-a-host-profile-issue-3425)).
- An account that may use the profile is signed in, there only.
- An account whose owner signs in with its connected Google identity, and that
  may start using the profile (`self_start`), gets a start ticket instead of a
  session and confirms on the sign-in page ("Starting a profile" in
  [Account access per host profile](#account-access-per-host-profile-issues-3388-3389-3390-3391)).
  Nothing is written before the confirmation.
- A new account is created only when the entry sets `self_signup`, the sign-up
  controls of the deployment admit the address, and the current `terms_version`
  of the entry was accepted at the start of the sign-in. It belongs to this
  profile only.
- An account that only has the same address is never given access by it. When it
  already uses the profile, the rules of
  [email sign-up](#email-sign-up-issue-1734) for a later Google sign-in apply,
  except that no confirmation by e-mail is offered: its page belongs to the
  default host. The answer is then `email_in_use`.
- Connecting Google to a signed-in account, "add another account" and "Confirm
  with Google" are not offered there.

`PASSWORD_LOGIN_ENABLED=false` does not switch it off. The query of a provider
callback (authorization code and state) is replaced by `[REDACTED]` in the log
of the API. A reverse proxy writes its own log: the single-server `Caddyfile.tpl` leaves
the query out, any other proxy has to do the same
([Authorize requests in the logs](#authorize-requests-in-the-logs)).

To take it back remove the client and restart every process. No row is
changed; an account that has no other sign-in method cannot sign in on the profile
until a client is set again.

The count of the `password_login_disabled` startup line and the `sign_in_status`
report look at `GOOGLE_CLIENT_ID` only: without it they show a connected Google
identity as not configured, also for an account that signs in with it on a profile.

## The web front of a host profile (Issue #3425)

What a web front has to provide for an enabled additional profile, and which
requests it sends. It needs no route beside those listed under "Routes a host
profile serves" in
[Additional public host names](#additional-public-host-names-issue-3355).

**Proxy.** On the host of `base_url` and on that of the issuer, `/api/`,
`/.well-known/`, `/mcp` and `/health` go to the API with `Host` unchanged.
Everything else on the host of `base_url` is the front; the host of the issuer
has no pages. The front calls the API on its own origin, with cookies.

**Pages on the origin of `base_url`.** The API links or redirects to these:

| Page | Reached from | Reads |
|------|--------------|-------|
| `/login` | the authorize page without a session, and a Google sign-in that opened no session | `return_to`, and the parameters under "Sign-in with Google" below |
| `/signup/verify` | the sign-up mail | `token` |
| `/password/forgot` | the notice to an address that already has an account | |
| `/password/reset` | a password reset | `token` |
| `/` | a sign-in, a start or a sign-up without a usable `return_to` | |

The pages that read a `token`, and `/login`, send `Referrer-Policy: no-referrer`,
so that the link, or the authorize request in `return_to`, does not leave with a
request to another site. The front does not log the addresses of these pages.

The confirmation of a start, the terms and the connections are pages of the
front's own choice; the API uses no address of them.

**Sign-in.** `GET /api/v1/auth/config` says whether the password form is offered
and whether it needs a Turnstile token. Then `POST /api/v1/auth/login`, and by
its answer:

| Answer of `login` or `mfa/verify` | Next |
|-----------------------------------|------|
| `200` with `redirect_url` | The session cookie is set. Read `GET /api/v1/auth/me` (below), then go to `redirect_url`. |
| `200`, `mfa_required` (`login` only) | Keep `mfa_session_token`, ask for a code, `POST /api/v1/auth/mfa/verify` with `mfa_session_token` and `totp_code`. The step is usable for five minutes and for one code: after a wrong one start again. |
| `200`, `profile_start_required` | A start cookie is set, no session. `POST /api/v1/auth/profile-start/preview`, show the terms, then `POST /api/v1/auth/profile-start/confirm` with `{"accepted_terms": <terms_version of the preview>}`; its `200` sets the session and has `redirect_url`: read `GET /api/v1/auth/me` (below), then go there, as after an ordinary sign-in. |
| `401` | Wrong credentials, a wrong code, or a second step that expired. |
| `403 AUTH-312` | Password sign-in is switched off. |
| `403 AUTH-314` (`login` only) | The Turnstile token is missing or not accepted. |
| `403 AUTH-315` | The account may not use the profile. |
| `429` | Too many attempts. |
| `503` | Nothing was opened; try again (`AUTH-304` when it could not be read whether the account may use the profile). |

`return_to` is a query parameter of `login` and `mfa/verify`. The front hands it
on as it came and the API judges it: `redirect_url` is that address when it is a
path or on the origin of `base_url`, and `<base_url>/` otherwise. The front never follows
`return_to` by itself.

**Before the front goes to `redirect_url`**, after a sign-in, a start or a sign-up, it
reads `GET /api/v1/auth/me` with the new session:

- `mfa_enrolment_required` is true (only with
  [`REQUIRE_MFA_FOR_PASSWORD`](#requiring-a-second-step-for-password-sign-in-issue-3162)
  on, for an account without a second step): do not go to `redirect_url`. The session
  is held, other routes answer `403 AUTH-311`, and an authorize address answers a page
  that says a second factor must be set up.
  The routes that set up a second step are not served on an additional profile.
  Say that the account needs a second step and offer the sign-out. A person who may use
  the default profile sets it up there and signs in here again, with the same
  `return_to`.
- `terms_acceptance_required` is true: show the terms first ("Terms" below), then go to
  `redirect_url`.

When the answer is `profile_start_required`, the API keeps the `return_to` of that
request with the start (at most 8192 characters; a longer one counts as none), and the
`redirect_url` of the confirmation is that address. So send it on `login` and
again on `mfa/verify`, and nothing with the confirmation. A person who came from
an authorize page is back on it after the start, and decides there; the start
approves nothing. Open `redirect_url` with a full page load, without decoding or
rebuilding it. The start of a Google sign-in (below) keeps its `return_to` the same way.

**Sign-in with Google.** Offered when `google_oauth_enabled` of
`GET /api/v1/auth/config` is `true`. The button opens
`GET /api/v1/auth/google/login` in the browser (not with `fetch`) with `return_to`
(`/` when there is none) and, when the person accepted the terms on the page,
`accepted_terms` with the version shown; also `locale` and `timezone` for a new
account. A completed sign-in goes to `return_to`. Otherwise the browser comes back to
`/login` with:

| Query of `/login` | Meaning |
|-------------------|---------|
| `profile_start_required=1`, `provider=google`, perhaps `return_to` | A start cookie is set, no session. Go on as for `profile_start_required` above, then open the `redirect_url` of the confirmation. |
| `cancelled=1` | The person cancelled at Google. |
| `error=terms_required`, perhaps `return_to` | A new account needs the current terms: show them and start again with `accepted_terms`. |
| `error=registration_disabled` | The sign-up controls do not admit the address. |
| `error=email_in_use` | An account with this address exists and Google is not connected to it: sign in with the password. |
| `error=profile_not_allowed` | The account may not use the profile. |
| `error=provider_unlinked` | Google was disconnected from the account. |
| `error=oauth_expired`, `error=oauth_other_browser` | The sign-in took too long, was used already or was started elsewhere: start again here. |
| `error=oauth_failed` | Anything else: try again. |

The front treats an `error` it does not know as `oauth_failed`, and never follows
the `return_to` by itself: it hands it to the next sign-in.

A confirmation of a start answers `400 AUTH-316` without a usable start (sign in
again), `409 AUTH-317` when the terms changed (preview again; the start and its
target are kept) and `503` when the profile was started but no session could be
opened (sign in again). To sign in again go to `/login` with the same `return_to`:
these answers do not carry it, so the front keeps it in the address of its page.
A browser has one start at a time: with two tabs, the last sign-in counts, with its
account and its target. To cancel, leave the page or `POST /api/v1/auth/logout`.

**The other ways.**

| Way | Requests, in order |
|-----|--------------------|
| Sign-up | `POST .../signup/email/request` with `email` (always `202`; `403 AUTH-315` when the profile offers no sign-up). From the link: `.../preview` with `token` (the address), `.../complete` with `token`, `new_password`, `accepted_terms` and, when the front kept one, `return_to` (at most 2048 characters): the session is set; read `me` as after a sign-in, then go to `redirect_url`. `400 AUTH-301`: the link is not usable; `409 AUTH-309`: the address has an account; `503`: the account exists, sign in. |
| Forgotten password | `POST .../password/reset-request` with `email` (always `202`). With the token of the mail: `.../password/reset` with `token` and `new_password` (`204`, no session), then sign in. |
| Terms | `GET /api/v1/auth/me` with `terms_acceptance_required`: show the document of `terms_version`, `POST /api/v1/me/terms-acceptance` with `{"version": <terms_version>}`. `409`: the version changed, read `me` again. |
| Connections | `GET /api/v1/me/oauth/connections`; `DELETE /api/v1/me/oauth/connections/{grant_id}` with the id as it was listed. |
| The person's memories | The reads under "Reading a person's own data" below. |
| Sign-out | `POST /api/v1/auth/logout`. |

`.../signup/` and `.../password/` stand for the paths under `/api/v1/auth`. The
requests that send a mail answer `403 AUTH-314` and `429` as the sign-in does.

**Reading a person's own data.** Eight reads answer the signed-in person from the
one context of the workspace of the profile ("The one context of a workspace" in
[Additional public host names](#additional-public-host-names-issue-3355)) and from
nothing else; the usage counts the whole workspace, as the limits do, so its numbers
are higher than what the other reads show when the workspace holds another context. They take the session cookie of
this host only; a request that carries an `Authorization: Bearer` header is judged
by it and refused, also with a valid cookie. Any other form of the header is not
a credential: it is ignored and the cookie decides. The answers carry
`Cache-Control: no-store`. No route that creates, changes, pins, shares or
deletes a memory or a context is served to a session.

| Request | On an additional profile |
|---------|--------------------------|
| `GET /api/v1/contexts` | `contexts` with `id`, `name`, `display_name`, `description`, `is_default`, `memory_count`, `created_at`, `last_activity_at`, and `total`. At most one entry: the context that connections work in too, with `is_default` `true`. No entry: there is no context to read; show that the storage is not available, not an empty list of memories. An empty context has `memory_count` `0`. |
| `GET /api/v1/memory/list` | As on the default host, with every filter. Without `context_id`: the same one context. A missing `measurement_count` means that none is known: there are none, or they could not be counted. |
| `POST /api/v1/memory/reference` | `memory_id`, `summary`, `context_summary`, `content`, `type`, `tags`, `importance`, `created_at`, `updated_at`, `observed_at`, `source_ref`, `version`, `historical`, `unavailable_fields`. The read is never counted as a use of the memory: `record_access` is taken as `false` whatever the request says. |
| `GET /api/v1/contexts/{context_id}/tags` | As on the default host. |
| `GET .../measurements`, `.../measurements/metrics` | As on the default host: one row per value, and one per metric and unit. |
| `GET .../measurements/series` | Needs `unit`, or `unit_mode=unitless`; without one, and with `unit_mode=all`, `422`. |
| `GET /api/v1/workspace/usage/current` | `workspace_id` and `quota_usage` with the meters `memories`, `memories_daily` and `contexts`, each with `id`, `used`, `limit`, `unit`, `period`. `used` `null`: it could not be read now. `limit` `null`: no limit; `0`: none allowed. The day is a UTC day. |

`{context_id}` is the id as it was listed: a UUID in lower case.

| Answer | Meaning |
|--------|---------|
| `401` | No live session on this host, or the account may not use the profile any more: sign in. |
| `404` | The id does not belong to the one context: unknown, deleted, of another context, of another person, or of another host. Also every read but `GET /api/v1/contexts` and the usage while there is no context to read, and every one of the eight when the account has no live workspace on the profile (`user.current_workspace_id` of `GET /api/v1/auth/me` is `null`). Judge by the status; the code is `RES-001` or `HTTP-404`. |
| `403` | The plan or the capacity of the workspace refuses the read. `GET /api/v1/contexts` also answers it to a request that carries an access token. |
| `422` | A filter that is not accepted, or a `cursor` of another context or other filters: start from the first page. |
| `429` | A request limit of the workspace's plan; wait for `Retry-After`. The list and the opening of memories count against its daily allowance too. |
| `503` | It could not be read; try again, after `Retry-After` when it is there. Never an empty list. |
| `500` | An unexpected failure, not one of the database. The body can be plain text. Show an error, never an empty list. |

A front that keeps display settings per person takes the key from `user.id` of
`GET /api/v1/auth/me`, asked on its own origin with the cookie of the person, and
never an id that a page sent. The id is the same for one account on one profile
and unrelated on every other. It is derived from `AUDIT_HMAC_KEY`: a new key
gives every account a new id at once, and settings kept under the old ids are no
longer found. The API keeps no list of old and new ids.
`user.current_workspace_id` does not depend on the key, so settings that are kept
with both can be moved.

**The terms version at sign-up.** No route names the `terms_version` of the entry
before there is an account. Configure the front with the value of the entry: a
different one is answered `422` with a message that names `accepted_terms`, and the link stays
usable. Change both together.

## Account access per host profile (Issues #3388, #3389, #3390, #3391)

[Host profiles of an account](#host-profiles-of-an-account--issue-3385) added
the record of which host profiles an account may use and the decision that
reads it. From this release the decision is asked wherever a web session is
opened or used.

**What a deployment sees.** A profile is enabled only
[outside production](#trying-a-host-profile-outside-production-issue-3421). In every other deployment every request belongs to the
default profile and every account is admitted. What the decision costs there depends on
`HOST_PROFILES`:

- **Empty** (the default). The decision answers from the settings alone: no
  response, status code, log event, counter, cookie or stored record differs
  from the previous release, and no request or sign-in runs an additional
  database statement or Redis command.
- **One or more entries listed** (none of them enabled). The decision is in
  force. Every answer for an account is still what it was, because
  `account_host_profiles` is empty and an account without a row may use the
  default profile. But each decision for an existing account now reads that
  account's rows (one indexed `SELECT`; where the decision runs on the
  request's own transaction it is wrapped in `SAVEPOINT` and `RELEASE
  SAVEPOINT`, so three statements: a passkey sign-in, the last decision of a
  sign-in whose second step is a passkey, the first two of a link confirmation
  by e-mail, the automatic connection of Google to an existing account, an
  account switch, accepting an invitation, and the reads about another account
  of the session listed under "Routes a session of an additional profile
  reaches" below):
  - a sign-in reads once where it decides once (a passkey sign-in, the
    completion of an e-mail sign-up, an account switch), twice where it
    decides before its first irreversible step and again before the session
    is written (a password sign-in), three times with a second step and for a
    link confirmation by e-mail. A Google or GitHub callback reads at most
    twice, runs at most two more `SELECT`s to find the account the sign-in
    would reach, and one more Redis `GET`; the second step of a password
    sign-in and an account switch run one more Redis `GET` per request;
  - every REST request with a live web session reads once, and its session is
    read once more before it is renewed (one more Redis `GET`). On the public
    paths, where the session middleware reads no session, there is no such
    read: `/health`, `/api/v1/auth/config`, the password, passkey, second
    step, Google and GitHub sign-in routes, the password reset and set-up
    links and a few more. E-mail sign-up, the link confirmation, the account
    switch and accepting an invitation are not among them: sent with a live
    session cookie they pay this read on top of their own. A request to the MCP
    endpoint with the session cookie costs the same: the session middleware
    decides it, and the endpoint's own cookie sign-in takes that outcome;
  - accepting an invitation reads once;
  - a Google or GitHub callback that completes a link started from a signed-in
    session reads once, and the two identity-link routes read once per other
    account they ask about (Issue #3402);
  - when that read fails, the sign-in or the request is refused: `503
    AUTH-304` on the REST API, `/login?error=oauth_failed` after Google or
    GitHub, and the MCP endpoint does not accept the session cookie (the
    completion of an e-mail sign-up answers its existing `503`: the account
    exists, sign in with the password; so does a link confirmation once the
    provider is connected: sign in again). With `HOST_PROFILES` empty there is
    no such read and no such answer.

  Removing the entries and restarting brings the empty behaviour back.

Listing an entry also registers four routes, which answer `404` on the default
profile: two for the start of a profile ("Starting a profile" below; no new
setting, one alembic revision, Issue #3401, described there too) and two for the
OAuth connections of an account on a profile
([Connections](#oauth-codes-and-tokens-of-a-host-profile-issue-3407), Issue
#3414).

The rest of this section describes what the code does once an account can be
refused, which takes an enabled profile
([outside production](#trying-a-host-profile-outside-production-issue-3421)).

**The outcomes.**

| Outcome | REST API | Google / GitHub callback | MCP cookie sign-in |
|---|---|---|---|
| The account may use the profile | as before | as before | as before |
| It may not (also when it could start using the profile itself, `self_start`; only a password sign-in and a Google sign-in on that profile answer that differently, see "Starting a profile" below) | `403 AUTH-315`, "This sign-in is not available here." | redirect to `/login?error=profile_not_allowed` | the session is not accepted |
| The account's rows could not be read | `503 AUTH-304` | redirect to `/login?error=oauth_failed` | the session is not accepted |

**Starting a profile.** An account that has no row for an additional profile whose entry sets `self_start` can take the profile into use by itself. It signs in on that profile with its password (and its second step, when it has one); instead of a session, `POST /api/v1/auth/login` or `POST /api/v1/auth/mfa/verify` answers `200 {"success": true, "mfa_required": false, "profile_start_required": true}` and sets a start ticket (a sign-in with a Google identity that is connected to the account does the same and redirects to `/login?profile_start_required=1&provider=google`; an account that only has the address of the identity gets no ticket): a random value in the cookie `kagura_profile_start` (`HttpOnly`, host-only, `Path=/api/v1/auth/profile-start`, ten minutes). Its record is kept in Redis under a hash of the value for the same ten minutes and holds the account, a digest of the account's security state, the profile, how and when the identity was proven, and the `return_to` of the sign-in when the profile accepts it (at most 8192 characters); no mail address and no password material. `POST /api/v1/auth/profile-start/preview` answers the terms version a confirmation has to send back (`null` when the profile has no terms document of its own) and consumes nothing. `POST /api/v1/auth/profile-start/confirm` uses the ticket once and, in one transaction under the row lock of the account, checks that the account has not changed since it signed in and may still start the profile, writes its row for the profile with `started_via` `start` (and the `default` row with `implicit` for an account that had no row) and, when the profile has a terms version, the acceptance with the source `start` and its `terms.accepted` audit row. Then it opens the session, ends the account's other sessions of that profile, prepares the workspace of the profile ("The workspace of a profile" below) and records the sign-in under the method that proved the identity. Its `redirect_url` is the kept `return_to`, judged once more against the `base_url` of the entry, and `<base_url>/` without one: an authorize request that led to the sign-in goes on at its consent page. A second step or a recovery code used at the sign-in stays used when the confirmation is not made. A sign-out on the profile (`POST /api/v1/auth/logout`) also removes the ticket's cookie from the browser. A ticket that is missing, unknown, used, expired or of another profile, an account that changed since it signed in and an account that cannot start the profile any more are answered `400 AUTH-316` and write no access row, acceptance or session (an account that is no longer allowed leaves one `sign_in_failed` record with the reason `profile_not_allowed`); a request that carries more than one cookie of the ticket's name is answered as one without a ticket; a terms version other than the current one is `409 AUTH-317` and keeps the ticket. When the rows were written but no session could be opened the answer is `503` ("Your account can be used here now. Sign in again."), and the next sign-in is an ordinary one. With `PASSWORD_LOGIN_ENABLED=false` both routes answer `403 AUTH-312` and keep the ticket; on a profile with a Google client only a ticket of a password sign-in is answered so, and one of a Google sign-in works as long as the profile has the client. No e-mail is sent about a start and no audit action is added: the trail is the row, the acceptance and the sign-in record. An account that could start but has not is treated everywhere else as one that may not use the profile: a link confirmation is refused, and a session of that profile whose active account is in this state gives a request no user (`401`), except that `GET /api/v1/auth/accounts` still answers and a sign-out still ends the session. The GitHub and passkey routes and the account switch answer `404` on an additional profile, whichever account asks, and so do the Google routes on one without a Google client. With `HOST_PROFILES` empty the two routes are not registered and nothing changes. With an entry listed they are registered and answer `404` on the default profile with the body of an unknown path, and the OpenAPI document lists their two paths; what the router answers before the profile is looked at differs from an unknown path there: another method is `405`, a confirmation body that is not valid JSON is `422`, and a path with a trailing slash is redirected (`307`) to the one without; the sign-in reads what it read before. Tickets are issued on an enabled profile only ([outside production](#trying-a-host-profile-outside-production-issue-3421)).

The release adds one alembic revision. It replaces the CHECK `valid_terms_acceptance_source` on `terms_acceptances` by one that also accepts the source `start`, added `NOT VALID` and then validated: a short `ACCESS EXCLUSIVE` lock on the table for the swap, and a scan under `SHARE UPDATE EXCLUSIVE` for the validation. It commits the revisions before it in the same upgrade first, so the lock one of them takes on `users` is not held while it waits. It can run before or after the new code. Rolling the code back to the previous release needs no schema step: that release never writes the new value and works with the wider CHECK. The downgrade of the revision refuses, before changing anything, while a row with the source `start` exists; it is a registered floor, so a command to a lower revision refuses the same way. When a downgrade to a lower revision fails in a later step, after this revision's own step has finished, the database stays stamped at this revision with the previous CHECK and without the column `caller_scope` of `g05_3416_receipt_caller_scope` and its place in the key of `memory_write_receipts`, the index of `g04_3410_oauth_grant_id_index`, the columns of `g03_3405_oauth_host_profile` and the table of `g02_3393_reranker_key_notice`, whose downgrades ran first (the step commits around its validation): run the downgrade again, or stamp the revision before this one and upgrade before this release serves again. Nothing else in the release changes the schema, and nothing in it changes a row of an existing deployment. The revision is `g01_3401_terms_source_start`, after `g00_3385_host_profile_access`.

The refusal names no account and no profile and does not say whether an
account exists. A sign-in gives it only after the credential of its path was
accepted: a wrong password, an unknown address or an invalid link is answered
as before. The one refusal without a credential is the e-mail sign-up request
on a profile that offers no sign-up: the host's settings alone decide it,
whatever the address.

**What a refusal records.** A refused sign-in writes one `sign_in_failed`
record with the reason `profile_not_allowed`
([audit trails](ops/audit-trails.md#sign-in-records)). The record names the
account for a password sign-in and its second step, for a passkey sign-in,
for an e-mail sign-up completion refused after the account exists, for a
link confirmation refused after the provider was connected and for the
confirmation of a start. It is anonymous
for a Google or GitHub callback, for a link confirmation refused before the
provider is connected and for an e-mail sign-up completion refused before an
account exists. A refused e-mail sign-up request, account switch or invitation
acceptance writes no record, and neither does a request whose session is held
(see below). A failed read writes no `profile_not_allowed` record; a Google
or GitHub callback records `oauth_failed` for it, as for any failure inside
the callback.

**What a refusal leaves.** A refusal before the account was created or changed
writes nothing but its record: it counts and clears no sign-in attempt, ends
no session, consumes no invite, code or mailed link, and creates no account,
provider link or workspace. (A Google or GitHub callback has used its
single-use sign-in state by then, and what is left of it is dropped; a
passkey sign-in has used its challenge, and its attempt stays counted in the
account's passkey budget.) One case is decided later than the
sign-up controls: a Google or GitHub sign-in whose address belongs to an
account that the provider is not connected to yet is decided where the
connection would be made, so an invite or an allowlist entry can already be
used when it is refused. A refusal by the decision right before the session
is written comes after the path's own writes: see "When the second decision
does not allow" below.

**Where a sign-in is decided.** Before its first irreversible step, and again
right before the session is written; once where nothing lies in between.

- **Password**: after the password was accepted and before the second step is
  planned; at the second step again, before the attempt is counted (a refusal
  there uses no attempt, code or recovery code and leaves the pending step to
  expire); then before the session is written. A pending second step belongs
  to the profile it started on: on another profile its token is unknown.
- **Passkey**: once, before the session is written. A refusal leaves the
  passkey's signature counter as it was.
- **Google / GitHub**: the callback first checks that the sign-in was started
  on the same profile (otherwise the "sign-in expired" answer; the sign-in
  stays valid on the host it was started on). The owner of the provider
  connection, or a new account, is decided before the terms check and the
  sign-up controls run; an account that only holds the address is decided where
  the connection would be made. Then the account is decided again before its
  other sessions are ended. Where the sign-in would only mail a link
  confirmation to an account that may not use the profile, or whose rows cannot
  be read, no mail is sent and the answer is the usual `email_in_use` one. An
  account that such a sign-in creates on an additional profile gets its
  `account_host_profiles` row and terms acceptance in the transaction that
  creates it, as an e-mail sign-up does (below). An additional profile offers
  the Google sign-in only with a client of its own
  ([The Google sign-in of a host profile](#the-google-sign-in-of-a-host-profile))
  and mails no link confirmation; it offers no GitHub sign-in (see "Not offered
  on an additional profile" below).
- **Link confirmation by e-mail**: before the link is consumed, again under
  the lock of the account's row before the provider is connected, then before
  the session is written. A refusal at the first two is `403 AUTH-315` and
  leaves the mailed link usable; at the third the provider stays connected
  and the answer is the existing `503` (sign in again). Only the completion
  compares the profile. On another profile than that of the sign-in that
  offered the link, the completion connects nothing and leaves the link
  usable (`400 AUTH-301` as for an unknown link; `403 AUTH-310` comes first
  when the browser is not the one that started the sign-in). The preview
  shows the provider account there as it does on the right profile and
  consumes nothing, and "This wasn't me" discards the link on any profile.
- **E-mail sign-up**: whether a new account may be created on a profile is
  settled by the settings alone (always on the default profile, with
  `self_signup` on an additional one). On a profile that does not offer
  sign-up, `POST /api/v1/auth/signup/email/request` answers `403 AUTH-315`
  before any limit is counted, whatever the address, and writes no record; on
  every other profile it answers as before. The pending
  request records its profile; the links of the mail (the sign-up link, or
  the "you already have an account" notice) are built on the entry's
  `base_url`; a newer request for an address replaces an older one of any
  profile. On an additional profile the "you already have an account" notice
  is sent only when that account may use the profile (nothing is sent
  otherwise, also when its rows cannot be read); on the default profile it is
  sent as before and nothing is read for it. A link is live only on the
  profile it was requested on (`400 AUTH-301` elsewhere; it is not consumed).
  Completion decides again before the password is hashed and before the
  account is staged; a refusal leaves the link usable. An account created on
  an additional profile gets its `account_host_profiles` row (`signup`) and,
  when the entry has a `terms_version`, the acceptance of that version, in the
  transaction that creates the account; with an empty `terms_version` there is
  no terms step. The personal workspace is created only for an account of the
  default profile.
- **Switching the active account** (`POST /api/v1/auth/accounts/switch`): for
  an account of the session, before the switch: `403 AUTH-315` when it may
  not use the profile, and nothing is recorded. An id that is not in the
  session is `404` as before.

**When the second decision does not allow.** The decision right before the
session is written can refuse, or fail to read, after the path has written: an
account or a provider connection; in a Google or GitHub callback also the
sign-in time, the name and address taken from the provider and the terms
acceptance; after a second step the TOTP code or the passkey challenge is used,
the attempt is counted and the pending step is gone (a recovery code is given
back). Those rows stay (they are valid). No session is written, no other
session is ended and no workspace is created. An e-mail sign-up then answers
its existing `503` (the account exists; sign in with the password); on the
default profile its personal workspace was created before that point, as it is
today when the session store fails.

**Every request with a web session.** The session middleware decides once per
request for the active account of the session and the profile of the request;
on the default profile the MCP endpoint's cookie sign-in, which runs behind it,
takes that outcome (on an additional profile the endpoint reads no cookie).

- Refused: the request is handled as one without a session (each route's own
  `401`; a route with an optional user sees none; the MCP endpoint does not
  accept the cookie). The session is neither renewed nor deleted, the sign-in
  policy is not evaluated, no usage is counted for the request, no sign-in
  record is written, and one log line `host_profile_session_held` (level
  `info`: the outcome, method and path) is written, on the MCP endpoint too.
- The read failed: `503 AUTH-304` on a route that needs the session's user (a
  route with an optional user sees none; the MCP endpoint does not accept the
  cookie); nothing is renewed.
- Two routes are exempt from the refusal, so that a browser whose active
  account may not use the profile can still move to another of its accounts:
  `GET /api/v1/auth/accounts` and `POST /api/v1/auth/accounts/switch`. They
  answer as before; the request itself does not renew the session (a switch
  that succeeds writes the record with its full lifetime, as before).
  `GET /api/v1/auth/me` is not exempt, and a failed read holds these two as
  well.
- API keys and OAuth access tokens are not part of this decision.

**Routes a session of an additional profile reaches.** On an additional
profile a web session is a credential on sixteen routes only:
`GET /api/v1/auth/me`, `POST /api/v1/auth/logout`, `GET /api/v1/auth/accounts`,
`POST /api/v1/me/terms-acceptance`, `GET` and `POST /api/v1/oauth/authorize`
(Issue #3412), `GET /api/v1/me/oauth/connections` and
`DELETE /api/v1/me/oauth/connections/{grant_id}` (Issue #3414), and the eight
reads of ["Reading a person's own data"](#the-web-front-of-a-host-profile-issue-3425).
Each is compared
exactly with the method and the path of the request as the server hands them
over (a root path the server is started with is not taken off, so none of the
sixteen is reached under one). `{grant_id}` and `{context_id}` are a UUID in its canonical form in
lower case; with any other spelling of the id, a trailing slash or a further
segment the request is outside the sixteen. On every other route the profile
serves the session cookie is not read: nothing is read from the
session store, the session is not renewed and no access decision is asked. Every
route it does not serve is the `404` of an unknown path ("Routes a host profile
serves" in [Additional public host names](#additional-public-host-names-issue-3355)).
The account switch is one of those, so on an additional profile the account
list is the only one of the two exempt routes above that a held session still
reaches.

- `GET /api/v1/auth/me` answers the same keys there. `id` is an opaque account
  id and never the account id; `linked_user_ids` is empty;
  `current_workspace_id` is the workspace of the profile (`null` while there is
  none, see "The workspace of a profile" below); `terms_acceptance_required` and `terms_version` are about the
  profile's own terms document (`false` and `null` when the entry has no
  `terms_version`); `workspace_selection_required` is `false` and
  `announcement_prompt_version` and `mcp_notice_prompt_version` are `null`.
  `GET /api/v1/auth/accounts` answers the same opaque id as `user_id`, and a
  sign-out with `scope=current` as `active_user_id`.
- The opaque account id is 32 hexadecimal characters: a keyed hash
  (HMAC-SHA256) of the profile id and the account id, under a key that is
  derived from `AUDIT_HMAC_KEY` for this purpose only. It is the same for one account on one
  profile, differs between profiles, and cannot be turned back into the
  account id without `AUDIT_HMAC_KEY`. A deployment that serves an additional
  profile sets a private value. Rotating `AUDIT_HMAC_KEY` changes every
  opaque account id.
- `POST /api/v1/me/terms-acceptance` accepts the profile's `terms_version`
  there and records the acceptance for that document: `404` when the entry
  has none, `409` for another version.
- An API key is no credential on an additional profile: the routes above that
  need a session answer it `401` ("Invalid or expired API key") without looking
  it up, and so does the MCP endpoint (`401 invalid_token`). The reads of a
  person's own data refuse an API key (`401`) and an OAuth access token (`401`;
  `403` on `GET /api/v1/contexts`). The other routes that take an API key, a
  share key, a token of an integration or an OAuth access token over REST, the
  public search included, are not served there (`404`).
- `GET /api/v1/auth/providers` is not served there; `GET /api/v1/auth/config`
  says which sign-in the profile offers.
- On every profile, `POST /api/v1/auth/logout` ends only a session of the
  profile the request came in on. A cookie that names a session of another
  profile ends nothing and changes nothing; the answer is the same and the
  browser's cookie is cleared.
- Three places act for another account of the session than the one the
  request was admitted for, and ask the decision for that account at their
  own request: the callback of a provider link started from a signed-in
  session (not allowed or not readable: `/profile?error=link_failed`, nothing
  is attached), `POST /api/v1/me/account/identity-links` (not allowed: the
  `404` of an account that is not signed in here; not readable:
  `503 AUTH-304`) and `GET /api/v1/me/account/identity-links` (not allowed:
  left out of `linkable`; not readable: listed with
  `signed_in_recently: false`).

With `HOST_PROFILES` empty none of this is evaluated: no answer differs and no
statement or Redis command is added. With an entry listed and none
enabled every answer is as before, and exactly this is added: one read of the
account's rows in `account_host_profiles` in a provider link round trip, one
in `POST /api/v1/me/account/identity-links` when it names another account,
and one per linkable account in `GET /api/v1/me/account/identity-links`. The
default profile refuses only an account that has rows and none for `default`,
which no deployment holds that never enabled a profile; when the read
fails, the three "not readable" answers above are given. A session record
that names a profile although none is configured (the application writes
none) is not ended by a sign-out any more; the session middleware does not
admit it either, and it expires.

**Sessions ended by a sign-in.** A sign-in ends the account's other web
sessions of the same profile only; its sessions of another profile stay. A
password reset, a change of the second factor, account deletion and
`python -m src.cli.reset_password` end every session of the account, as
before. With `HOST_PROFILES` empty every session counts, as before.

**The workspace of a profile.** When a web session is written for an account
on an additional profile (a completed password sign-in, with or without a
second step, a completed Google sign-in or a completed e-mail sign-up), the workspace of that profile is
prepared for the account: one workspace, its owner membership and the initial
context of the entry (`workspace_plan`, `initial_context_name`). This happens
after the session was written and the account's other sessions of the profile
were ended, and the sign-in waits for it. A preparation that does not finish
never fails the sign-in: it is logged as `profile_workspace_prepared` (with
`status`: `busy`, `incomplete` or `ended`, and `workspace_id`) or as
`profile_workspace_prepare_failed` (with `error_class`), beside the line the
allocation itself writes for a busy lock or an unfinished step, and the
account's next sign-in on that profile tries again. A sign-in that is refused
at its very end, because its recovery code was replaced or has expired
meanwhile, leaves the prepared workspace for the next one. A workspace of a profile
that was deleted is not created again. For a session of an additional profile
`current_workspace_id` is that workspace as soon as its row and the owner
membership exist, also while its initial context is still missing
(`incomplete`), and `null` while the account has no live workspace of the
profile; it is never taken from `users.current_workspace_id`, the current
workspace of the default side, and a sign-in or sign-up there does not write
that column. After a sign-in or sign-up completed there, `redirect_url` is
built from the entry's `base_url`: a `return_to` is kept when it is a path
with one leading `/`, or a URL on the origin of `base_url` whose path does not
start with `//`, and is `base_url` followed by `/` otherwise. The session
cookie belongs to the host name that answered the sign-in, so an entry with
several `hosts` serves its sign-in page on the host of `base_url`. With `HOST_PROFILES` empty, and with entries that
are not enabled, none of this runs: no statement, Redis command or answer
differs.

**Not offered on an additional profile.** These answer `404` with the body of
an unknown path there: every route under `/api/v1/auth/passkeys`; the start
and the callback of a GitHub sign-in (`GET /api/v1/auth/github/login`,
`GET /api/v1/auth/github/callback`), and those of a Google sign-in
(`GET /api/v1/auth/google/login`, `GET /api/v1/auth/google/callback`) unless the
profile has a Google client
([The Google sign-in of a host profile](#the-google-sign-in-of-a-host-profile));
"add another account" in every case. The two provider
starts of a signed-in session (`POST /api/v1/me/account/link-provider`,
`POST /api/v1/me/refresh-oauth`) answer `404` there as well. `GET /api/v1/auth/config` reports
`github_oauth_enabled` as `false` there, and `google_oauth_enabled` as `true` only
with such a client. A
password sign-in offers no passkey step there (`mfa_methods` lists only what
the profile offers), and one whose only possible second step is a passkey is
refused (`403 AUTH-315`). The default profile offers all of them as before.

**Invitation acceptance.** `POST /api/v1/invitations/accept` needs an account
that may use the default profile: `403 AUTH-315` otherwise (`503 AUTH-304`
when the rows cannot be read), decided before the invitation is looked up;
no record is written. Not evaluated while `HOST_PROFILES` is empty.

**The MCP endpoint on an additional profile.** A session of the MCP endpoint
(`Mcp-Session-Id`) belongs to the host profile of the request that opened it.
A request of another profile that names it gets `404`, the answer for a
session the caller does not own, and does not keep the session alive. On an
additional profile the endpoint takes an OAuth access token only: a session
cookie is not read and the request is answered `401` like one without
credentials; an API key is answered `401 invalid_token` without being looked
up, and with `AUDIT_REJECTED_CREDENTIALS` on it is recorded like any other
rejected key. What the endpoint serves there (Issues #3417, #3419, #3420):

- **Address.** `/mcp` (and `/mcp/`) on the issuer host, which is the host of
  `oauth_issuer`, else of `base_url` (the port is not compared). On another host
  of the profile, and for every other path of the endpoint
  (`/mcp/w/{workspace_id}`, `/mcp/public/{public_id}`, `/mcp/sse`), the answer is
  the `404` of an unknown path, before `Origin` and credentials are looked at. So
  is the answer to a method other than `GET`, `HEAD`, `POST`, `DELETE` and
  `OPTIONS`.
- **Credential.** An OAuth access token of the profile whose audience is exactly
  the MCP resource of the profile, the issuer origin followed by
  `MCP_BASE_PATH`. Any other token is answered `401 invalid_token`. After a
  change of `oauth_issuer`, `base_url` or `MCP_BASE_PATH` a client authorizes
  again. A request with more than one `Authorization` header is answered `401
  invalid_request` and nothing is looked up; on the default profile the last
  header counts.
- **Origin.** A request that carries an `Origin` header is served for the origins
  of the issuer and of `base_url`; `CORS_ORIGINS`, `FRONTEND_URL` and
  `MCP_ALLOWED_ORIGINS` describe the default profile and do not apply. The CORS
  answers use the same two origins ("CORS on an additional profile" in
  [Additional public host names](#additional-public-host-names-issue-3355)).
- **Challenge.** `resource_metadata` names the document of the profile:
  `<issuer>/.well-known/oauth-protected-resource/mcp`, or the form without
  `/mcp` when `MCP_BASE_PATH` is another path. The realm is the `display_name` of
  the entry, or the host of `base_url` when there is no name or the name has a
  character that a header value cannot carry (not ASCII, `"` or `\`).
- **Server info.** `name` is the host of the issuer and `title` the `display_name`
  of the entry, left out when there is none; `version` is that of the server (Issue
  #3427).
- **Operations.** Six, whatever the URL asks for: `append_memory`,
  `search_memories`, `list_memories`, `read_memory`, `list_memory_tags` and
  `set_memory_pin`. A call without the scope it needs is answered `403
  insufficient_scope`.
- **Context (Issue #3435).** Every call works in the one context of the account's
  workspace of the profile ("The one context of a workspace" in
  [Additional public host names](#additional-public-host-names-issue-3355)). A
  `context_id` may be left out; any other one is answered `context_not_found`, and
  a memory of another context `not_found`, like ids that do not exist. Without a
  context to work in, all six answer `context_not_prepared` (the next sign-in on
  the profile completes it) or `context_unavailable` (it is deleted or private to
  another person; only an administrator can put that right, each case in its own way).
- **Workspace.** Every call works in the account's workspace of the profile. An
  account that may not use the profile, or has no workspace there, is answered
  `403` without a challenge; when that cannot be read, `503` with `Retry-After`.
- **Limits (Issue #3428).** The requests of an account on the endpoint count
  against the requests per minute of the plan of its workspace of the profile, in a
  counter apart from the web. All connections of the account share it, every method
  counts, and a batch counts its messages (a batch that passes the limit runs none
  of them). A token that was refused 30 times in a minute from one address is
  answered `429` for the rest of that minute without being looked up. At 300 refused
  requests of one address in a minute the log gets one `mcp_refused_requests_high`
  warning, and nothing is refused for it. The address is the one the ASGI server
  reports: behind a proxy set `FORWARDED_ALLOW_IPS`, else all clients are one
  address. The numbers, the answer and report mode are described under
  [Request limits](#request-limits-of-the-rest-api). An accepted request costs one more
  statement (the plan) and two or three round trips to Redis.

With `HOST_PROFILES` empty, and with an entry that is not enabled, the endpoint
resolves every request to the default profile: the same answers, the same
number of database statements and the same Redis commands as before (Issue
#3403); the statements that read an OAuth token or its client name the
columns Issue #3405 adds. One answer differs for
a client whose entry in `OAUTH_DEPLOYMENT_CLIENTS` names a listed profile: see
"Changing the host profile" in
[Deployment-defined OAuth clients](#deployment-defined-oauth-clients-issue-3262).

**Not in this release.** Enabling a profile in production
([outside production](#trying-a-host-profile-outside-production-issue-3421) it is possible); ending or re-opening a row of
`account_host_profiles`, and any operator command for rows; provider settings
and passkeys per profile; routes that read or write memories, contexts or
workspaces for a session of an additional profile; the identity provider
(`/oidc/...`) per profile; pages of the
bundled web UI for an additional profile (the confirmation of a start and the
list of its OAuth connections included).

Removing a profile from the setting does not remove the rows of its accounts:
see "Removing a profile from the setting" in
[Host profiles of an account](#host-profiles-of-an-account--issue-3385).

## OAuth Bearer usage counters (Issue #3356)

`OAUTH_USAGE_OBSERVATION_ENABLED=true` (default `false`) makes every API
process count the requests it accepts with an OAuth Bearer access token and
log the totals once a minute. Which requests are accepted does not change, and
the request itself does no extra database or Redis work: it adds one to a
table in memory.

One `oauth_bearer_usage` event (level `info`) is written per combination that
occurred in the window:

| Field | Values |
|---|---|
| `route_family` | `rest` (the REST API), `mcp` (the MCP endpoint) |
| `client_class` | `deployment` (defined in `OAUTH_DEPLOYMENT_CLIENTS`), `cli_seeded` (the public command-line client every deployment has), `dcr_operator` (registered dynamically from an entry an operator added), `dcr_builtin` (registered dynamically by a built-in client), `user_created` (created by a person in the web UI), `legacy_unowned` (no owner and no recognised provider), `unknown` (the client row is gone), `overflow` (see below) |
| `audience_class` | `none` (the token is bound to no resource), `mcp` (bound to this server's MCP resource, in any accepted form), `surface` (bound to the value that names the REST API and the MCP endpoint together: the public base URL followed by `/resource/api-mcp`, exact match), `other` |
| `scope_class` | `memory` (the token's scope names a `memory:*` scope), `no_memory` |
| `count` | Requests in the window |
| `window_seconds` | Length of the window |

- The unit is an authenticated HTTP request, not a tool call. `GET` and
  `DELETE` on the MCP endpoint are counted, and a JSON-RPC batch is one
  request. A request that is refused afterwards for authorization (not a member
  of the workspace, a tool the scope does not cover) is counted.
- Not counted as accepted: API keys, web sessions, identity tokens of the
  OpenID provider, rejected tokens (`401`), a REST request refused for its
  scope (`403 insufficient_scope`), and a token bound to another resource on
  the MCP endpoint. Two of these refusals have a count of their own (below).
- The events carry no token, client id or name, user, workspace, address, user
  agent, path, resource value or scope string. Client ids are held in memory
  for at most one window and resolved to a class with one read of
  `oauth_clients`.
- Counts are per process: sum the events of all API processes. A process holds
  at most 2,048 distinct combinations per window; requests beyond that are
  reported with `client_class: overflow`.
- A window whose client lookup fails is not reported: one
  `oauth_bearer_usage_flush_failed` warning carries the error type and the
  number of requests (`dropped`, and `dropped_refusals` when there were any).
  The last window is reported at shutdown; a process that is killed loses it.
- If the counters cannot be started, the API starts without them and logs one
  `oauth_bearer_usage_observer_failed` warning with the error type.

- Only clients listed in `OAUTH_SURFACE_AUDIENCE_CLIENTS` (next section) are
  given the `surface` audience, so without that setting a count for it is not
  expected. A token that was given it keeps it after its client is taken off
  the list. The class does not exist when `MCP_BASE_PATH` is `/` or a path above
  `/resource/api-mcp`: such a value is then a form of the MCP resource and
  counted as `mcp`.

**Tokens and host profiles (Issue #3408).** A Bearer token is looked up
within the host profile of the request: a token that belongs to another
profile is answered as an unknown token on the REST API (of which an additional
profile serves no route that accepts a token) and on the MCP endpoint, and is not
counted. While `HOST_PROFILES` lists an entry, the two
checks know two more audience classes. `other_profile`: the token's audience
names a host of a configured entry, enabled or not, that is not the host
profile of the request (the host is compared in lower case without a trailing
dot, whatever the scheme, port or path; a name under a listed host does not
count). `profile_mcp`: the audience is the MCP resource of the request's own
additional profile, or a path beneath it. The MCP endpoint of that profile
accepts `profile_mcp`, there only an audience that is exactly the resource; no
other route accepts either class. The values of `audience_class` above are
unchanged: such an accepted request is counted as `other` in
`oauth_bearer_usage`.
For the default profile this changes one answer: the REST API, which accepts a
token whatever else its audience names, answers a token of class
`other_profile` with the `401` of an invalid Bearer token. The request logs
two warnings, `oauth_bearer_audience_refused` and
`invalid_oauth_bearer_attempt`; with `AUDIT_REJECTED_CREDENTIALS` on it is
recorded as a rejected credential like every invalid Bearer token; the refusal
is not counted in `oauth_bearer_refusal`. The MCP endpoint refused such a
token before, as `other`, and still counts it as `audience_mismatch`.

**Check before the change takes effect.** Before listing an entry: run the
audience report below once with the entry in `HOST_PROFILES` of the command's
own environment (the command reads the settings of its process; while no host
is listed it prints no second block and cannot name such tokens). Before
upgrading a deployment that already lists an entry: run the report of the
release in use. In both cases the total of the second block is the number of
live tokens the REST API refuses from then on. When it is not zero, have the
clients of those tokens authorize again, or let the tokens run out or revoke
them, before the entry is listed or the upgrade is made; otherwise their
requests to the REST API are answered `401`. In a deployment that never enabled a
profile, which is possible only [outside production](#trying-a-host-profile-outside-production-issue-3421), every stored token
belongs to the default profile and every request resolves to it; with `HOST_PROFILES` empty no answer changes.

Two refusals are counted as well (Issue #3361), with the same setting, window
and limits. The answer to the request does not change. One
`oauth_bearer_refusal` event (level `info`) is written per combination that
occurred in the window:

| Field | Values |
|---|---|
| `route_family` | `rest`, `mcp` |
| `reason` | `audience_mismatch` (MCP only: the token is bound to another resource), `wrong_namespace` (an access token of the OpenID provider was sent to the MCP endpoint or to a REST route that accepts OAuth access tokens, was looked up as one and answered `401`; recognised by its prefix and length only) |
| `client_class` | As above. Not present for `wrong_namespace`: such a token belongs to no OAuth client |
| `count` | Requests in the window |
| `window_seconds` | Length of the window |

Any other `401` (an unknown, expired or revoked token) is not counted, and
neither is a bearer refused by a route that takes no OAuth access token (a
browser-session route answers `403`, an API-key-only route `401`).

The counters show the tokens in use. How the stored tokens are spread over
the same classes is printed by a read-only command (Issue #3361):

```bash
python -m src.cli.oauth_audience_report
```

It prints the number of live `oauth_tokens` rows per `client_class` and
`audience_class`, and a total; no row, client or user is named. A row is live
when it is not revoked and its access token, or its refresh token, is not
revoked. Expiry is not evaluated. Run it where the API runs (inside the API
container, from `backend/`): the audience class depends on `FRONTEND_URL` and
`MCP_BASE_PATH`, and with other values `mcp` and `surface` rows are reported
as `other`. Each row is classified for the host profile it belongs to. While
`HOST_PROFILES` lists an entry, the table also has lines for `profile_mcp` and
`other_profile` when rows of those classes exist. A token of class
`profile_mcp` is accepted on the MCP endpoint of its profile, when its audience
is exactly the profile's MCP resource, and nowhere else.

While `HOST_PROFILES` lists a host, the command prints a second block: the
number of live rows of class `other` whose audience names a listed host, per
`client_class`, and a total. The host is compared in lower case without a
trailing dot, whatever the scheme, port or path; a name under a listed host
does not count. An audience stored with non-ASCII letters is compared in its
IDNA 2003 form, so for the few characters that IDNA 2008 encodes differently
(for example the German sharp s) the block can miss its row or count it for
another listed name; an audience stored in ASCII, including an `xn--` name, is
compared exactly. No host is printed. The block counts by the classes of the
counters: for tokens of the default profile it reports the rows the table
above prints as `other_profile`. Without a listed host the output is
unchanged.

Set the variable the same way on every API process, then restart.

## OAuth clients bound to the API and MCP audience (Issue #3360)

A client that uses both the REST API and the MCP endpoint, such as a command
line tool or an SDK, sends no `resource` when it asks for a token, so its
tokens name no audience. `OAUTH_SURFACE_AUDIENCE_CLIENTS` lists the clients
for which the server assigns one: the public base URL followed by
`/resource/api-mcp`, which names the REST API and the MCP endpoint of this
deployment together.

| Variable | Default | Effect |
|----------|---------|--------|
| `OAUTH_SURFACE_AUDIENCE_CLIENTS` | *(empty)* | OAuth client ids, separated by commas. Whitespace around an id is ignored; ids are compared exactly, case included. An id is 1 to 48 characters of `A-Z a-z 0-9 . _ -`, starting with a letter or digit. Any other entry, also an empty one (a trailing comma), fails startup with a message that names its position, never its value. Empty changes nothing. |

For a listed client that sends no `resource`:

- a token issued through the device flow gets the audience;
- a token without an audience, issued before the client was listed or through
  the authorization code flow, is moved to it at its next refresh.

Nothing else changes: the scopes, the token response and the client stay as
they are, and clients and SDKs need no update. A client that sends the MCP
resource as `resource` gets the MCP audience, and an audience a token already
has is never changed: once a token has this one, a refresh that sends any
`resource` is refused with `invalid_target`. Only the client id counts, not the grant or the kind of
client; an id that names no client has no effect. The token works on the REST
API and on the MCP endpoint, and is revoked like any other.

Startup fails when the list is not empty and the audience cannot be derived:
`FRONTEND_URL` in the process environment differs from the one the settings
loaded (it is set only in the settings' env file), `FRONTEND_URL` is not an
absolute URL, or `MCP_BASE_PATH` is `/` or a path above
`/resource/api-mcp`. The settings are loaded by the API, the CLI commands
and the workers, so a refused value stops each of them.

**Before you set the list.** A token that has the audience keeps it. No path
takes it back, and emptying the list later does not either: bound tokens are
still accepted and stay bound on refresh. Two constraints follow:

- **Do not roll back to a version before v0.228.0 afterwards.** Such a version
  does not accept the audience: it refuses the token on the MCP endpoint, and
  a refresh does not repair it. Deploy v0.228.0 or later on every API process
  first.
- **Do not change the public base URL (`FRONTEND_URL`) afterwards** without
  planning for it: bound tokens name the old one and are refused on the MCP
  endpoint until the user logs in again with that client. Tokens without an
  audience do not have this constraint.

The audience is built from `FRONTEND_URL` and `MCP_BASE_PATH` as they are in
the environment of the API process; a value that is only in the settings' env
file is not used for it, and a `FRONTEND_URL` that is only there stops the
start. Make sure both are set in the environment, the same way on every API
process, before you set the list. Which tokens have the audience is shown
by the report and the counters of the previous section (`surface`).

```bash
OAUTH_SURFACE_AUDIENCE_CLIENTS=example-cli,another-cli
```

No migration. Restart every API process after a change.

## OAuth codes and tokens of a host profile (Issue #3407)

An authorization code, a device code and a token record the host profile they
were issued on in `host_profile_id` (`NULL` for the default profile). Codes,
approved device codes and tokens also record a grant id in `grant_id`: a UUID
made when an account approves a client, copied to every token issued from that
approval and to every token a refresh writes. A token approved before the
upgrade has none, and its refreshes keep none. The columns come with the
revision `g03_3405_oauth_host_profile` (Issue #3405); this change adds none.
The index `ix_oauth_tokens_grant_id`, which finds the tokens of one grant, comes
with the revision `g04_3410_oauth_grant_id_index` (Issue #3410).

With `HOST_PROFILES` empty, and with entries listed, this changes no answer; new
codes, approvals and the tokens issued from them carry a grant id. A profile is
enabled only [outside production](#trying-a-host-profile-outside-production-issue-3421); which OAuth routes an additional profile serves
is described under "OAuth on an additional profile" in
[Additional public host names](#additional-public-host-names-issue-3355).

**Connections (Issue #3414).** On an additional profile a connection is one
approval of a client by an account: the tokens that carry one grant id. Two
approvals of the same client are two connections. The account lists its
connections with `GET /api/v1/me/oauth/connections` and ends one with
`DELETE /api/v1/me/oauth/connections/{grant_id}`
([API reference](api-reference.md#connections-of-a-host-profile)); there is no
page for it. The list of the default profile (`GET /api/v1/me/oauth/grants`)
stays per application and counts the codes and tokens of the default profile
only. Disconnecting an app there (`DELETE /api/v1/me/oauth/grants/{client_id}`)
ends those only (Issue #3424).

- Ending a connection deletes its pending code and revokes its tokens. The token
  rows stay with their time stamps; a time stamp that was set before is kept.
- An account that loses the access to the profile keeps its connections, but
  their refreshes are refused, and the account can neither list nor end them
  there. Both work again once the access is back. A code that was not exchanged
  yet is refused too (Issue #3418).
- A password reset, the set-up of a first password and the recovery command
  revoke the connections of the account on every host profile; an erasure
  deletes them. An administrator who revokes the secret of a member's app
  revokes the connections of that app on every host profile as well.
- A client that is moved to another profile keeps the connections it was given
  on the old one, and the account can still list and end them there.

The rules for the rows of an additional profile:

- A code or a token is found within the host profile of the request only. One of
  another profile is answered as an unknown one, and is neither locked, used,
  revoked nor changed:

  | Request | Answer |
  |---------|--------|
  | Authorization code at the token endpoint | `400 invalid_grant` |
  | Refresh token at the token endpoint | `400 invalid_grant` |
  | Device code at the token endpoint | `400 invalid_request` |
  | User code at the device verification or approval | `404` |
  | Introspection | `{"active": false}` |
  | Revocation | `{"status": "ok"}`, nothing is revoked |

- The device grant type is not offered on an additional profile: the token
  request is answered `400 unsupported_grant_type`.
- A code and a token of an additional profile are always bound to the MCP
  resource of that profile, also when the request names no `resource`. Any other
  `resource` is `400 invalid_target`, and `OAUTH_SURFACE_AUDIENCE_CLIENTS`
  assigns nothing there.
- A consent page can be answered for 30 minutes, and only while the session, the
  account, the client's settings and the request are those it showed. Any other
  answer, an approval or a denial, gets an error page (`400`): the client is not
  informed and the authorization has to be started again from the app. After a
  connection of the account to the client was revoked, a page opened before that
  gives no code; the client receives `access_denied`. The two times are compared
  by whole seconds, and a page opened in the second of the revocation counts as
  opened before it. An app that revokes a connection and starts a new
  authorization at once can therefore receive `access_denied`; an authorization
  started a second later is not affected.
- A code that was not exchanged before a change of the client's name, redirect
  URIs, scope or authentication method is `400 invalid_grant`. A rotated client
  secret alone does not refuse it; the exchange needs the new secret. Existing
  connections go on, with the client's present scope at the next refresh.
- When a code is exchanged, the server asks whether the account may still use the
  profile (Issue #3418). An account that may not is answered
  `400 invalid_grant`; access rows that cannot be read are
  `400 temporarily_unavailable`. Nothing is written in either case, and the same
  code can be sent again until it expires. `OAUTH_REFRESH_PROFILE_ACCESS_CHECK`
  does not switch this off. A refusal logs
  `oauth_exchange_profile_access_refused` (WARNING; `outcome`, `client_id`,
  `profile`). An exchange on the default profile never asks.
- A page opened on one instance is answered by another, so all instances need the
  same `AUDIT_HMAC_KEY` and the same client settings.
- A refresh token that was already rotated and is presented again by its client
  ends the whole grant: its pending code is deleted and all its tokens are
  revoked. The answer is `400 invalid_grant`. There is no grace period, so a
  client that repeats a refresh whose answer was lost has to be authorized
  again. The other grants of the account, also those of the same client, stay
  as they are.
- A revocation (`/api/v1/oauth/revoke`) of a refresh token, current or already
  rotated, ends its grant in the same way; a revocation of an access token ends
  that token only.
- `temporarily_unavailable` from either of the two (`400` at the token endpoint,
  `503` with `Retry-After` at the revocation endpoint) means that the grant could
  not be ended within the lock wait of five seconds or because of a database
  error. Nothing was changed and the request can be repeated.

Three log events tell about the end of a grant. None of them holds a token. The
first names the account and the grant id, since the account ended the connection
itself; the other two name neither.

| event | level | fields | meaning |
|---|---|---|---|
| `oauth_connection_ended` | INFO | `user_id`, `host_profile`, `grant_id`, `tokens` | the account ended one of its connections with `DELETE /api/v1/me/oauth/connections/{grant_id}`; `tokens` is the number of token rows this revoked |
| `oauth_grant_reuse_revoked` | WARNING | `client_id`, `profile`, `seconds_since_rotation`, `tokens` | a rotated refresh token was presented again and its grant was ended; `tokens` is the number of token rows this revoked, `0` when the grant was already ended |
| `oauth_grant_revocation_failed` | ERROR | `profile`, `reason` (`lock_timeout` or `database_error`), `error_type` | a grant could not be ended and nothing was changed |

| Variable | Default | Effect |
|----------|---------|--------|
| `OAUTH_REFRESH_PROFILE_ACCESS_CHECK` | `true` | When a token issued on an additional host profile is refreshed, the server asks whether the token's account may still use that profile (`account_host_profiles`). Any answer but "allowed" refuses the refresh with `invalid_grant` (`temporarily_unavailable` when the rows cannot be read); the token is neither rotated nor revoked and works again once the account may use the profile. `false` skips the question. Never asked on the default host profile. |

A password reset, the set-up of a first password, the erasure of an account, the
recovery command, the deletion of a client and the removal of a member's
credentials act on the grants of every host profile alike.

The columns and the index are described with their revisions in
[Host profiles of an account](#host-profiles-of-an-account--issue-3385). Restart
every API process after a change of the setting.

## Supersede suggestions and k-NN seeding: log events (Issue #2023)

After a memory is embedded, one step reads its nearest neighbours. Two features
use that read: the k-NN seed edges (`KNN_SEED_ENABLED`) and the supersede
suggestions (`SUPERSEDE_SUGGEST_ENABLED`, plus the judge behind
`SUPERSEDE_VERIFY_MODE=llm`; see [`supersede_candidate`](mcp-tools.md)). Each
step writes a structured event to the API log. Some events are at DEBUG, so
they never appear with the default `LOG_LEVEL=info`. If a DEBUG event is
missing from your logs, the state may still have happened. Tally the INFO and
WARNING events below.

A re-embed whose summary and content are unchanged since the row's last
successful embed (a content-chunk backfill, an embedding-model switch, a repair
re-queue) runs neither the detection nor the judge. `embedding_completed`
carries `mechanical_reembed=true` for it, so judge spend during a backfill is
counted with `supersede_verify_judged` / `llm_call_log` as before (#2092). Such
a re-embed of a row that holds a live candidate still checks whether the pair
is near: the candidate's stored vector is read from the same collection, and
when the pair scores more than 0.02 below the threshold the candidate answers
to (0.85, or `SUPERSEDE_SUGGEST_THRESHOLD_LLM` for a pair that carries a
verdict), the candidate is cleared and `supersede_candidate_cleared_no_neighbour`
is logged (#2256). A candidate whose memory has no point in that collection
yet (an embedding-model switch fills the new collection row by row) is left as
it is. An embedding-model switch therefore drops pairs the new embedder no
longer scores as near-duplicates; it never re-judges or stores a pair.

**Supersede suggestions** (`services/memory_service.py`, `services/edge_service.py`)

| event | level | meaning |
|---|---|---|
| `supersede_suggest_disabled` | INFO | `SUPERSEDE_SUGGEST_ENABLED=false` was seen. The flag is read from the environment only (#2010), so this is logged once per process, on its first ingest, not on every ingest: N API or worker processes give N lines |
| `supersede_candidate_detected` | INFO | a candidate was stored. `verdict` is set when the pair has a verdict, either from a judge call or reused from an earlier verdict on the same unchanged pair (no call); it is null otherwise. Count judge calls with `supersede_verify_judged` or the `llm_call_log` rows, not with detected lines that carry a verdict |
| `supersede_candidate_suppressed_by_dismissal` | INFO | a dismissal tombstone (#1504, or `remember(dedupe="off")`) held, so no candidate was stored. Also logged when a dismissal was committed while the embedding run was searching or judging (the row is read again right before every write) |
| `supersede_suggestion_accepted` | INFO | a `supersedes` edge accepted the stored candidate, and the candidate was cleared |
| `supersede_suggestion_dismissed` | INFO | an edit dismissed the candidate and wrote a tombstone |
| `supersede_dismiss_noop` | INFO | there was nothing to dismiss (`reason=parallel`: the judge had set the pair aside and its verdict still matches both memories' texts, so the pair was not shown; a verdict that no longer matches is dismissed like any shown candidate) |
| `supersede_candidate_skipped_source_edited` | INFO | the memory was edited while this embedding run was searching, judging or clearing its candidate, so this run wrote nothing; the edit's own run writes the column |
| `supersede_candidate_skipped_row_changed` | INFO | the row changed between the embedding run's last read and its write (a dismissal, an accept, an edit, a delete or another run's candidate landed in that gap), so this run stored nothing. The write only applies to the row as it was read. Also logged when a clear finds a different candidate value than the one it measured (#2256), which it leaves alone |
| `supersede_candidate_cleared_no_neighbour` | INFO | a re-embed found no neighbour within 0.02 of the suggestion threshold (usually an edit moved the memory away from the pair; also a re-embed of unchanged text under an embedder that scores the pair lower, #2256), so the stored candidate was cleared. The margin keeps a pair that hovers at the threshold from being cleared and re-judged on every re-embed. Dismissal tombstones are never cleared |
| `supersede_dismiss_malformed_candidate` / `supersede_accept_check_failed` / `supersede_candidate_resolve_failed` | WARNING | the stored candidate could not be dismissed, accepted or read. The edit, edge or read still succeeds; only the suggestion is skipped |
| `supersede_acceptance_failed` | WARNING | `reference`, a `PATCH` reply or a `recall` page (#2508; `memory_ids` lists the page's memories with a suggestion) could not work out whether the caller may accept the suggestion (#2427), so the candidates were returned without `acceptance`. The read still succeeds; the client keeps the accept action enabled and the write path still checks on click |
| `supersede_shadowing_applied` | INFO | recall-side: a recall applied the shadowing of memories superseded by an accepted `supersedes` edge (`shadowed` of `candidates` results were hidden) |
| `supersede_shadowing_failed` | WARNING | recall-side: the shadowing lookup failed, so the recall returned without hiding superseded memories |
| `also_current_failed` | WARNING | recall-side (#3217): the lookup of other current versions failed (`memory_ids` lists the page's rows that supersede something), so the page was returned without `also_current`. The recall still succeeds, with the same rows in the same order |
| `supersede_fold_applied` | INFO | recall-side (#2123): judge-verified older versions were folded under the newest one (`folded` rows removed, in `groups` groups) |
| `supersede_fold_failed` | WARNING | recall-side: the fold could not be computed, so the recall returned without folding |
| `supersede_candidate_skipped_unjudged_low_similarity` | INFO | with the judge on, a neighbour between `SUPERSEDE_SUGGEST_THRESHOLD_LLM` and 0.85 got no `supersedes` / `parallel` verdict (no provider, the daily cap, a failure, or `unclear`), so nothing was stored (#2123). Many of these during an ingest usually mean the daily cap |
| `supersede_candidate_skipped_newer_target` | INFO | the nearest neighbour was written after this memory (read from its point payload), so it was not stored as this memory's candidate: an older memory never points at a newer one (#2256) |
| `supersede_clear_skipped_target_not_indexed` | DEBUG | a re-embed of unchanged text found no point for the candidate's memory in the collection it just wrote to (an embedding-model switch not finished yet), so the candidate was left as it is (#2256) |
| `supersede_clear_check_failed` | WARNING | the candidate's vector could not be read during a re-embed of unchanged text, so the candidate was left as it is; the embed itself succeeded (#2256) |
| `supersede_detect_skipped_mechanical_reembed` | DEBUG | the re-embed's summary and content are unchanged since the row's last successful embed (#2092), so no detection, judge or store ran; a live candidate is still cleared when its pair is no longer near (#2256) |

**The judge** (`SUPERSEDE_VERIFY_MODE=llm`, `services/supersede_verify.py`, #2016)

| event | level | meaning |
|---|---|---|
| `supersede_verify_judged` | INFO | one judge answer, with `verdict`, `confidence`, `verified` and `tokens` |
| `supersede_verify_skipped_newer_target` | INFO | the neighbour was written after the memory, so the pair was not judged and the candidate is stored unverified. Only for a point without a `created_at` payload; otherwise `supersede_candidate_skipped_newer_target` skips the pair before any load (#2256) |
| `supersede_verify_failed` | WARNING | the provider call failed. The candidate is stored unverified |
| `supersede_verify_unparseable` | WARNING | the answer could not be parsed. The candidate is stored unverified |
| `supersede_verify_no_provider` | WARNING | `SLEEP_LLM_PROVIDER` is unset. Logged once per process |
| `supersede_verify_cap_reached` | WARNING | a workspace hit the daily cap of a lane: `lane=live` is `SUPERSEDE_VERIFY_MAX_CALLS_PER_DAY` (ingest), `lane=bulk` is `SUPERSEDE_VERIFY_MAX_BULK_CALLS_PER_DAY` (the catch-up pass, #2510). Logged once per workspace and lane per UTC day |
| `supersede_verify_counter_failed` | WARNING | the daily counter of the `lane` could not be read. The judge is skipped (fail-closed) |
| `supersede_verify_ledger_failed` | WARNING | the `llm_call_log` row for a judge call could not be written. The verdict is still used |
| `supersede_suggest_threshold_llm_invalid` / `supersede_suggest_threshold_llm_clamped` | WARNING | `SUPERSEDE_SUGGEST_THRESHOLD_LLM` was unparseable (the default 0.75 is used) or outside 0.5-0.85 (the nearest bound is used) |

**Detection threshold with the judge on** (#2123). With `SUPERSEDE_VERIFY_MODE=llm` the
detection considers the nearest neighbour down to `SUPERSEDE_SUGGEST_THRESHOLD_LLM`
(default 0.75, clamped to 0.5-0.85, env-only) instead of 0.85, and stores a pair below
0.85 only with a `supersedes` or `parallel` verdict. Each such pair is a judge call against
the daily cap of its lane (below), so size the cap before a bulk ingest: a bulk ingest of
N facts needs about N + 50 judge calls in its lane that day. Once the cap is reached, later
reworded updates are neither stored nor folded in recall, and pairs at 0.85 or above are
stored unverified (they do not fold either). The lower threshold spends the cap faster than
0.85 did. `remember(dedupe="check")` and the judge-off mode keep 0.85.

**Daily judge caps** (#2510). The judge counts its calls per workspace per UTC day on two
lanes, each with its own Redis counter, so bulk work cannot spend the budget live ingest
needs. Both are env-only.

| Variable | Default | Notes |
| --- | --- | --- |
| `SUPERSEDE_VERIFY_MAX_CALLS_PER_DAY` | `200` | Live lane: the post-embed detection of every write, `remember` and `remember_batch` imports included. Raise it before a client imports many facts at once. |
| `SUPERSEDE_VERIFY_MAX_BULK_CALLS_PER_DAY` | `500` | Bulk lane: the [supersede catch-up pass](#supersede-catch-up-pass--issue-2256). 500 judges about 450 facts a day (N + 50). |

The worst case per workspace per day is the sum of the two caps.

The judge's results do not depend on the log. Since #2019, each judge call that
spent tokens is a `caller='supersede_verify'` row in `llm_call_log`, with the
verdict or outcome and the `lane` (#2510) in `call_metadata`, so the tally survives log rotation. See
[Where cost is recorded](#where-cost-is-recorded-sleep_reports-vs-llm_call_log)
for the query. A `supersede_verify_ledger_failed` line marks a call that is
missing from that table.

**The user-fact mark** (`USER_FACT_MARK_MODE=llm`, `services/user_fact_mark.py`, [#3068](https://github.com/kagura-ai/memory-cloud/issues/3068))

The user facts lane of recall (`user_facts_lane`, see [mcp-tools](mcp-tools.md#recall)) reads the
memories typed `fact`. With the mark on, the server also asks the Sleep judge model
(a `neural_config` row `sleep_llm_provider` / `sleep_llm_model`, else `SLEEP_LLM_PROVIDER` / `SLEEP_LLM_MODEL`, else `MANAGED_LLM_PROVIDER` / `MANAGED_LLM_MODEL`, else the code default: the text goes to whichever pair resolves) whether a memory states something about the user
themself, and a memory it judged so joins the lane of its author and the author's linked accounts,
whatever its `type`. A memory is judged once per text, after its embedding run succeeded, when its
context has `user_facts_lane` on and its `user_fact_mark` is `auto`, and it is not typed `fact` or `time`, not a tool guardrail, not
written by a connector, not a resource-indexer row and does not carry the erased-author marker
(the rows of an erased author that stay in a shared context). The summary (500 characters) and the head of
the content (600) are sent, between the untrusted-content markers; the writer's `type` is not sent
and never changed. The verdict is stored on the row (`memories.user_fact`, `memories.user_fact_digest`)
and holds only while the text is the one judged: an edit takes the row out of the lane until its next
embed judges it again. Judgements run in tasks of their own (two at once per process, 15 seconds per
call), never in an embedding slot. A call that gets no answer (a timeout, a transport or connection
error) is tried at most twice more, after 2 and then 8 seconds; each attempt counts on the daily cap
like a first call and first reads the row again, so an edit, a change that makes the row
ineligible, or the cap ends the retries. No database connection and no judgement slot is held while
waiting. An answer is never retried, usable or not; another error (a refused credential, a rejected
request) is not retried either. Rows written before the switch, and rows skipped by the cap or left
unjudged after the last attempt, are judged at their next embed, or by the
[backfill command](#user-fact-mark-backfill--issue-3068); stored conversation turns also by a daily
catch-up ([Judging stored turns](#judging-stored-turns)). Not on the LanceDB store: there the lane reads `fact`
rows only and nothing is judged.

| Variable | Default | Notes |
| --- | --- | --- |
| `USER_FACT_MARK_MODE` | `off` | `off` or `llm`; empty is `off`, anything else refuses to boot. Turning it on applies to every context whose `user_facts_lane` is already on and whose `user_fact_mark` is not `off`: their memory text is sent to the judge model from then on. While it is on, changing `user_facts_lane` takes the context owner or a workspace owner/admin. `/system/info` shows `features.user_fact_mark`, true when the mark runs here (`llm` on the Qdrant store); the plan comparison lists the mark only then ([#3147](https://github.com/kagura-ai/memory-cloud/issues/3147)). |
| `USER_FACT_MARK_MAX_CALLS_PER_DAY` | `200` | Judge calls per workspace per UTC day after embeds of every memory but a stored conversation turn (Redis counter, fail-closed). Past it rows stay unjudged until their next embed or a [backfill run](#user-fact-mark-backfill--issue-3068). |
| `USER_FACT_MARK_MAX_TURN_CALLS_PER_DAY` | unset | Ceiling of the judge calls per workspace per UTC day after embeds of stored conversation turns ([#3098](https://github.com/kagura-ai/memory-cloud/issues/3098)), counted apart from the cap above (Redis counter, fail-closed). The cap of this lane is the plan's `turns_per_day` (the turns a workspace may store per day, `PLAN_<KEY>_TURNS_PER_DAY`), at most this value. Unset (or empty): the plan's number alone. `0`: no stored turn is judged on write; the [daily catch-up](#judging-stored-turns) judges them. There is no "unlimited" value: to lift the lane's cap, raise the plan's `turns_per_day`. |
| `USER_FACT_MARK_MAX_BULK_CALLS_PER_DAY` | `500` | A separate daily cap for the [backfill command](#user-fact-mark-backfill--issue-3068) and the [daily catch-up of stored turns](#judging-stored-turns), counted apart from the two caps above (Redis counter, fail-closed). A backfill cannot take the judgements the day's writes need, and the day's writes cannot stop a backfill. At most the sum of the three caps is called per workspace per UTC day. |
| `USER_FACT_MARK_REQUIRE_PLAN` | `false` | Makes the mark a plan feature ([#3076](https://github.com/kagura-ai/memory-cloud/issues/3076), below). Matters only with `USER_FACT_MARK_MODE=llm`. `false` judges every workspace with no plan query. `true`: only workspaces whose plan has the `user_fact_mark` feature are judged. Nothing is refused. Shown as `features.user_fact_mark_require_plan` in `/system/info`. |

*As a plan feature* (`USER_FACT_MARK_REQUIRE_PLAN=true`). The mark then runs only for a context
whose workspace's plan has the `user_fact_mark` feature (M and above in the default tiers). The plan
is the one of the context's workspace, read at every judgement and at every lane recall; nothing is
cached. A workspace without the feature is never judged: no model call, no count on the daily cap, no
`llm_call_log` row and no row or payload write. Its user facts lane returns `fact` memories only,
as with the mark off, and marks stored earlier are kept but not read until the plan has the feature
again. Nothing is refused: `user_facts_lane` can be turned on on every plan, and the owner rule for
changing it applies on every plan while the mark is on. The search config says per context what
applies (`user_fact_mark_state`: `off`, `on`, `plan` or `context_off`).

*Per context* (`user_fact_mark`, [#3095](https://github.com/kagura-ai/memory-cloud/issues/3095)). A context's search config has a setting
`user_fact_mark`, `auto` (the default) or `off`. With `off`, no memory of the context is judged
(not after a write, not on a retry, not by the backfill command, not by `--reassert`) and its user
facts lane returns `fact` memories only; marks stored earlier are kept but not read, nothing is
cleared and nothing is written. The setting is read when a judgement starts, together with the lane
switch: a judgement already under way when it changes finishes and stores its answer; no new
judgement starts, and a retry stops. Back to `auto`, memories that hold a verdict for their current
text are used again at once; memories written or edited while it was `off` are judged at their next
embed or by a [backfill run](#user-fact-mark-backfill--issue-3068). Changing it (either way) takes
the context owner or a workspace owner/admin in every deployment state, also while the mark is off
or the plan lacks it, so the stored choice outlives a later change of `USER_FACT_MARK_MODE`. With the
lane off it is stored and has no effect. This context setting is not the plan feature of the same
name: the plan feature decides whether the mark is available for the workspace, the setting whether
this context takes part. It covers the user-fact mark only; other uses of the judge model have
their own settings.

- Cost of the check: one primary-key read per judgement of a context whose lane is on, and one
  per lane recall (entitled workspaces included). With the gate off neither runs.
- Plan changes. After an upgrade, memories written from then on are judged; memories written
  before stay unjudged until their next embed or a [backfill run](#user-fact-mark-backfill--issue-3068). Marks from an earlier entitled period count again
  while their text and vector point are unchanged. After a downgrade, judgements already in
  flight (at most two per process) finish and are stored, every later one stops, and the lane
  stops reading marks at the next recall; no stored switch is changed. A verdict that commits
  around a downgrade while the memory is re-embedded can leave its vector point without the mark;
  such a memory comes back to the lane at its next embed, or with a backfill run with
  [`--reassert`](#user-fact-mark-backfill--issue-3068).
- The daily cap stays one number for every plan (`USER_FACT_MARK_MAX_CALLS_PER_DAY`), below the
  `memories_per_day` of every paid tier in the default tiers: on a busy day memories past the cap
  stay unjudged until their next embed. Stored conversation turns have a cap of their own that
  follows the plan's `turns_per_day` (`USER_FACT_MARK_MAX_TURN_CALLS_PER_DAY` above).
- A `PLAN_<KEY>_FEATURES` override replaces the whole feature set, so a tier keeps the mark only
  if its list names `user_fact_mark`. Without it the tier's workspaces are silently not judged.
  The name is new in v0.190.0, and an earlier release refuses to start on a feature name it does
  not know: add it to an override only with the v0.190.0 code or after it (never to the
  environment of a process that still runs v0.189.0), and remove it before rolling back to
  v0.189.0 or earlier ([Feature set override](#feature-set-override-plan_key_features)).
- To verify: `GET /api/v1/workspaces/plans/tiers` shows `user_fact_mark` per tier, and a count of
  `llm_call_log` rows with `caller = 'user_fact_mark'` grouped by `workspaces.plan_name` (joined on
  `workspace_id`) shows none for a tier without the feature.
- Set the gate before, or in the same deploy as, `USER_FACT_MARK_MODE=llm`: the mode alone judges
  every tier.

Cost: one completion per eligible write (up to two more attempts only when a call got no answer),
about 450 input tokens and at most 512 output tokens. An attempt that got no answer reports no usage
and writes no ledger row. Each billed call is a `caller='user_fact_mark'` row in `llm_call_log` (outcome, verdict and `lane` —
`live`, `turn` or `bulk` — in `call_metadata`, never text), shown as the `user_fact_mark` source of the cost page.

| event | level | meaning |
|---|---|---|
| `user_fact_mark_judged` | INFO | one judge answer, with `about_user` and `lane` (`live`, `turn` for a stored turn after its embed, `bulk` for the backfill command and the daily catch-up) |
| `user_fact_mark_unusable` | WARNING | the answer was not a JSON boolean, or the provider answered and the call still failed. Stored as "not about the user", so the text is not tried again |
| `user_fact_mark_retrying` | INFO | an attempt got no answer (timeout, transport or connection error) and is tried again, with `error_type` and the number of the next `attempt` |
| `user_fact_mark_failed` | WARNING | no answer after the last attempt (timeout, transport error) or an error that is not retried (credential, rejected request), with `attempts`. One line per memory; the row stays unjudged until its next embed or a backfill run |
| `user_fact_mark_cap_reached` | WARNING | a workspace hit the daily cap of a `lane`. Logged once per workspace and lane per UTC day |
| `user_fact_mark_counter_failed` | WARNING | the daily counter could not be read; no call is made (fail-closed) |
| `user_fact_mark_plan_read_failed` | WARNING | with `USER_FACT_MARK_REQUIRE_PLAN` on, a lane recall could not read the plan; that recall's lane returns `fact` memories only. A failed read in a judgement is a `user_fact_mark_failed` line (nothing is called or counted) |
| `user_fact_mark_state_load_failed` | WARNING | the search config could not read the plan; its `user_fact_mark_state` is `null` |
| `user_fact_mark_setting_change` | INFO | a change of a context's `user_fact_mark` was stored, with `context_id`, `user_id` and `value` ([#3095](https://github.com/kagura-ai/memory-cloud/issues/3095)). Written after the write committed; a refused or failed request writes none |
| `user_fact_mark_no_provider` | WARNING | the judge provider resolves to empty (a `neural_config` row `sleep_llm_provider` set to `''`); no call is made. With `SLEEP_LLM_PROVIDER` unset the judge uses `MANAGED_LLM_*`, then the code default, and this line is not logged. Logged once per process |
| `user_fact_mark_payload_failed` | WARNING | the vector point could not be updated. A row judged about the user is then not written; the next embed (or a backfill run) judges it again. A re-assert of a valid mark whose point could not be written logs it too; the mark on the row is unchanged |
| `user_fact_backfill_completed` | INFO | the end of a backfill `--apply` run, and of each step of the [daily catch-up of stored turns](#judging-stored-turns): `context_id`, `reassert`, `blocked`, the tallies, `complete`, `stopped` (`error` when the run ended in an exception) and the cursor (`last_created_at`, `last_id`). No text |
| `user_fact_mark_spawn_failed` | WARNING | the judgement could not be started; the embed itself succeeded |
| `user_fact_mark_ledger_failed` | WARNING | the `llm_call_log` row of a call could not be written. The verdict is still used |

**k-NN seed edges** (`services/memory_service.py`, `neural/calibration.py`)

| event | level | meaning |
|---|---|---|
| `knn_seed_edges_created` | INFO | seed edges were written (`edges_created`, `avg_similarity`) |
| `knn_seed_uncalibrated_embedder` | WARNING | the D3 bootstrap gate is crossed but the embedder has no `knn_seed` calibration row, so seed edges are off and supersede detection still runs. Logged once per process per (model, dimensions) |
| `knn_seed_skip_no_consumer` | INFO once, then DEBUG | seeding is on but has no threshold, and suggestions are off, so the ingest reads no neighbours at all. INFO on the first ingest per (model, dimensions) in each process, DEBUG after that. With `reason=mechanical_reembed` (#2092) it is DEBUG only and does not use up the INFO line: suggestions are on but this re-embed's text is unchanged |
| `knn_seed_skip_no_threshold` | DEBUG | no seed edges on this ingest (seeding is off, or there is no calibrated threshold). Supersede detection still ran |
| `knn_seed_disabled_no_calibration` | DEBUG | the threshold resolver found no calibration row. Below D3 this is the normal state of a new deployment or a small context |
| `knn_seed_skip_already_seeded` / `knn_seed_no_neighbors` | DEBUG | a re-embed of a memory that already has edges, or no neighbour above the threshold |
| `knn_seed_skipped_source_edited` | INFO | the memory was edited after this embedding run wrote its vector and before it committed its seed edges, so the edges were dropped; the edit's own run seeds from the new text |
| `knn_seed_edge_failed` / `knn_seed_bootstrap_trigger_failed` / `knn_seeding_failed` | WARNING | best-effort failures. The memory itself is stored |
| `knn_seeding_rollback_failed` | DEBUG | the rollback after `knn_seeding_failed` failed too. The original error is the WARNING line |
| `knn_seed_reload_after_rollback_failed` | DEBUG | after the rollback that follows `knn_seeding_failed` or `tag_cooccurrence_seeding_failed`, the memory could not be loaded again (typically it was deleted meanwhile). A tag co-occurrence seeding that follows then logs its own best-effort failure |
| `knn_seed_lazy_ttl_enqueue_no_loop` / `knn_seed_lazy_ttl_enqueue_unavailable` | DEBUG | an expired calibration row could not queue its recalibration (no running event loop, or the task module is not available). The expired threshold is still used, and the scheduled recalibration catches up |

`knn_seed_skip_no_threshold` and `knn_seed_disabled_no_calibration` stay at
DEBUG. Once the gate is crossed, `knn_seed_uncalibrated_embedder` already
reports the case that matters, and below D3 the event would fire on every
ingest of a fresh deployment. To see them, set `LOG_LEVEL=debug` for a while,
then set it back.

Whether an embedder has a calibration row, how old it is and the threshold it
gives can be read without the log or the database:
`GET /api/v1/admin/neural/calibrations` (#2845,
[Embedding calibrations](api-reference.md#embedding-calibrations)).

## Stored conversation turns

A context owner can turn on `store_turns` for a private context ([#3091](https://github.com/kagura-ai/memory-cloud/issues/3091)): a connected client then stores every finished conversation turn — the user's message and the assistant's reply, unchanged — as a memory of type `conversation`. Stored turns count in a pool of their own per workspace, are left out of the listing reads unless asked for, and are removed after the context's retention period unless the user-fact mark judged them to state something about the user, or they are pinned or linked. What clients do is in [mcp-tools](mcp-tools.md#stored-conversation-turns); the routes are in the [API reference](api-reference.md#stored-conversation-turns).

`STORE_TURNS_ENABLED=true` takes effect together with the daily retention job (`TURN_RETENTION_SWEEP_ENABLED`, on by default). With the job turned off, turn storage is paused: no context can turn the setting on, contexts that have it on refuse new turns (reason `deployment`), and the stored turns stay searchable. The startup warning `store_turns_paused_no_retention` says so.

**When to turn it on.** Only after every instance of the previous release has stopped serving, as a configuration change of its own, never in the deploy that brings this release. An instance of the previous release does not know stored turns: it counts them against the memory limit, lists them, and its maintenance passes may merge or rescore them. The same holds the other way: with the switch on, do not roll back to a release before stored turns existed; turn the switch off first, then roll back, or roll forward.

The feature needs the user-fact mark (`USER_FACT_MARK_MODE=llm`, [above](#supersede-suggestions-and-k-nn-seeding-log-events-issue-2023)): turning the setting on is refused where the mark does not run, and a context that has it on pauses (its turn writes are refused, nothing is stored) when the mark is turned off for the deployment or, with `USER_FACT_MARK_REQUIRE_PLAN=true`, when the workspace's plan loses the `user_fact_mark` feature. There is no plan feature of its own: the plans that include the mark are the plans that can store turns.

| Variable | Default | Notes |
| --- | --- | --- |
| `STORE_TURNS_ENABLED` | `false` | Lets context owners turn `store_turns` on. Takes effect only with `TURN_RETENTION_SWEEP_ENABLED` on (see above). `/system/info` shows `features.store_turns`, true when turns can be stored here (this switch, the retention job and the user-fact mark running); the plan comparison lists the turn quotas only then ([#3147](https://github.com/kagura-ai/memory-cloud/issues/3147)). |
| `TURN_RETENTION_DAYS` | `30` | Days a stored turn is kept unless it is marked, pinned or linked, 1 to 365 (anything else refuses to boot). A context can set its own period (`turn_retention_days`, web UI or REST). |
| `TURN_TOMBSTONE_GRACE_DAYS` | `7` | Days a stored turn removed by its retention period stays restorable before it is erased, 0 to 30. A shorter `CLEANUP_DELETED_MEMORIES_RETENTION_DAYS` above 0 erases it earlier. |
| `TURN_RETENTION_SWEEP_ENABLED` | `true` | The daily retention job below. Turned off, turn storage is paused as well. |
| `TURN_UNJUDGED_HOLD_DAYS` | `7` | Days past its retention period a stored turn the user-fact mark has not judged yet is kept, where the mark runs for its context ([#3098](https://github.com/kagura-ai/memory-cloud/issues/3098), [below](#retention-of-stored-turns)), 0 to 30 (anything else refuses to boot). `0` removes it at the period. The notice names it. |
| `TURN_MARK_CATCH_UP_ENABLED` | `true` | The daily catch-up that judges stored turns the mark has not judged yet ([below](#judging-stored-turns)). Does nothing while `USER_FACT_MARK_MODE` is off. While `false`, retention holds no turn past its period. |
| `PLAN_<KEY>_TURN_MEMORY_LIMIT` | unset | Live stored turns per workspace on the tier (`<KEY>` = `FREE`, `BASIC`, `PRO`, `PROMAX`). Unset follows the tier's memory limit, including a `PLAN_<KEY>_MEMORY_LIMIT` override. |
| `PLAN_<KEY>_TURNS_PER_DAY` | unset | Stored turns created per workspace per UTC day on the tier. Unset follows the tier's `memories_per_day`, including its override. |

The turn pool is separate from the memory limit: stored turns never count against the memory limit or the daily creation limit, and ordinary memories never count against the turn pool. A full pool refuses new turns only (`quota_type` `turn_memories` or `turns_per_day`). The pool never blocks a plan change and never starts the capacity lock; after a downgrade a full pool refuses new turns until retention makes room. The plan page shows the pool where the deployment stores turns or turns exist. Each tier's `turn_memory_limit` and `turns_per_day`, overrides applied, are served by `GET /api/v1/workspaces/plans/tiers` and the admin `GET /api/v1/admin/plans/tiers` ([#3147](https://github.com/kagura-ai/memory-cloud/issues/3147)).

**What to tell your users** before they turn it on. The notice the web UI shows says it (version `3` since [#3104](https://github.com/kagura-ai/memory-cloud/issues/3104)), and its checkbox is the user's consent to storing and judging the conversations, sensitive personal information in them included: both the user's messages and the assistant's replies are stored as sent, nothing is masked; conversations can contain sensitive personal information such as health, and passwords or other secrets do not belong in them; each turn is sent to the deployment's judge model (the model the user-fact mark uses) after it is stored (or by the daily catch-up, when that did not work) and again when its text is edited, and the model judges whether it states a fact about the user; turning the setting on turns that judgement on for the whole context (its other memories are judged too, and recall gains the user facts group); turns judged to state a fact about the user, pinned turns, guardrails, Time Memories and turns with a declared or `supersedes` link are kept until the user deletes them (a turn that stops being one of these is removed like the others); the user's AI tools can read stored turns (recall can return any of them, the list reads include them when asked, and marked ones also come back in the user facts group); other turns are removed after the retention period, or up to `TURN_UNJUDGED_HOLD_DAYS` later while the judge model has not judged them yet (with `0` the notice leaves this out), and erased at most `TURN_TOMBSTONE_GRACE_DAYS` after removal; the context has to stay private, without share keys, while it holds stored turns; turning the setting off refuses new turns and deletes nothing (kept turns stay until deleted, the others go at the end of their period). The notice links the privacy policy the web UI links elsewhere. Where your deployment's own privacy policy describes stored turns, keep it in step with this list.

Rules the server keeps:

- Only the context owner or a workspace owner/admin changes the setting, with a user credential. Turning it on happens in the web UI only ([#3104](https://github.com/kagura-ai/memory-cloud/issues/3104)): it needs a browser session and the consent to the current notice version; the MCP tool and REST calls with an API key or an OAuth access token can read the setting and turn it off, not on. Turning it off, with a user credential in the web UI, over REST or with the MCP tool, is not held back by the capacity lock (it is served while the workspace is over its capacity), and the person whose private context it is may do it whatever their workspace role. It is not available on the Google and Microsoft 365 tool views or with an agent credential. Each change is an audit row (`context.store_turns_enabled`, `context.store_turns_disabled`, `context.turn_retention_changed`, with the surface in `user_metadata.via`, and the `notice_version`, `retention_days` and `unjudged_hold_days` in force, which together say which notice text was acknowledged) and an operation-history `context.updated` event; no memory text is written to either.
- A context that has the setting on, or still holds stored turns, cannot be made shared or public, given a resource id, chosen as a connector's destination, merged or given a share key. The database refuses a context row with the setting on that is shared, public or has a resource id (CHECK `ck_contexts_store_turns_private`).
- When a context passes to another person — an administrator deletes its creator and names a successor, the CLI user deletion hands it to the workspace's surviving owner, or `transfer_context_creator` moves it (its plan names the contexts whose setting is turned off) — the setting is turned off and `store_turns_changed_by` is cleared. The deleted person's own rows, stored turns included, are deleted with them; turns other accounts stored stay, and the rule above keeps applying to them. `transfer_context_creator` refuses a context that holds stored turns unless `--delete-turns` deletes them first. Removing a member deletes the member's private contexts, stored turns included, instead of handing them to the owner, and account erasure deletes every private context of the person. A linked account of the same person taking a context over is not a hand-over.
- The account erasure pseudonymises `contexts.store_turns_changed_by` like the other authorship columns.
- A memory of type `conversation` sent to a context that does not store turns (the setting off, or a shared, public, resource or connector context) is refused with reason `store_turns_off`, and nothing is stored ([#3104](https://github.com/kagura-ai/memory-cloud/issues/3104); earlier releases stored it as an ordinary memory, and those rows stay as they are). An edit does not move a memory into or out of the stored turns.

### Judging stored turns

Each stored turn is judged by the user-fact mark after its embed, like any memory, but on a lane of its own ([#3098](https://github.com/kagura-ai/memory-cloud/issues/3098)): its calls count on the turn cap (the plan's `turns_per_day`, at most `USER_FACT_MARK_MAX_TURN_CALLS_PER_DAY`), so a day with many turns does not use up the judgements of the workspace's other memories, nor the reverse. A turn the cap refused, or whose call got no answer, stays without a verdict.

A daily job, `turn_mark_catch_up` (02:30 UTC, after the day's caps reset and before the 03:30 retention run), judges those turns:

- **Which turns**: live stored turns without a verdict whose embed succeeded and that are at least an hour old (a fresh turn is still being judged after its write), in every live context of a live workspace that holds them, whatever its `store_turns` setting says now and whatever `STORE_TURNS_ENABLED` says. Nothing of a deleted workspace is sent to the judge model.
- **Order**: oldest first inside a context. Contexts are visited in order of their oldest waiting turn, in steps of 50 turns per context, round-robin, so one large context does not hold up the others.
- **Cap**: the calls count on the bulk cap, `USER_FACT_MARK_MAX_BULK_CALLS_PER_DAY`, shared with the [backfill command](#user-fact-mark-backfill--issue-3068) on the same UTC day. A workspace that reaches it is left for the next run; other workspaces go on.
- **Skipped**, with nothing sent and no count on any cap: contexts whose `user_fact_mark` is `off` or whose user facts lane is off (possible only after `store_turns` was turned off), and, with `USER_FACT_MARK_REQUIRE_PLAN=true`, workspaces whose plan does not include the mark. Each context is checked when the run starts and again before each of its steps, so a context turned off during the run gets no further call. The whole job does nothing while `USER_FACT_MARK_MODE` is off or the store is not Qdrant.
- **Stopping the run**: a reason every other context would meet too ends the whole run, not only its context: no judge provider configured, or the mark turned off during the run. The run logs `turn_mark_catch_up_stopped` with the `reason` and sets the matching result count; the next day's run starts again.
- **Stopping a context**: five judge calls in a row without an answer, or three vector payload writes that failed, end only that context for the run (the judge call uses the context's or the workspace's stored key first, and the payload goes to the context's collection), so a revoked key in one workspace does not keep the others from being judged. The run logs `turn_mark_catch_up_context_stopped` and counts the context; the next day's run takes its turns again. When the judge model fails for the whole deployment, each context ends after one failed step, within the run's budget.
- **Bounds**: a 40-minute budget per run (`truncated: 1` in the result when it ends the run with work left); what is left goes the next day. A context that fails is rolled back and logged, and the run goes on.
- **Result** (`scheduled_job_status`): `contexts` (holding waiting turns when the run started), `blocked` (of those, skipped as above), `waiting` (turns waiting in the contexts not blocked when the run started, also those the run did not reach because of a cap, the budget or a stop), `judged`, `marked`, `failed`, `capped_workspaces`, `judge_failing_contexts`, `vector_store_contexts` (contexts stopped as above), `truncated`, and `stopped_no_provider`, `stopped_mark_off` (`1` when that reason ended the run).
- **Turning it off alone**: `TURN_MARK_CATCH_UP_ENABLED=false`. Turns left without a verdict are then judged only at their next embed or by the backfill command, and the retention below holds none of them (they are removed at the period).

Leader-only and single-flight like the other scheduled jobs.

### Retention of stored turns

A daily job, `turn_retention_sweep` (03:30 UTC, before the 04:00 tombstone cleanup and the 04:30 orphan vector sweep), removes stored turns older than their context's retention period (`turn_retention_days`, else `TURN_RETENTION_DAYS`; age is the creation time). It runs outside Sleep, so it also covers contexts Sleep never visits, and it visits every live context that holds stored turns, also after the setting was turned off again and whatever `STORE_TURNS_ENABLED` says. It is leader-only and single-flight like the other scheduled jobs.

- **Kept**: turns the user-fact mark marked as stating something about the user, pinned turns, guardrails, Time Memories, and turns with a declared link or a `supersedes` link in either direction. Learned (Hebbian) and other semantic links do not keep a turn, nor does an edit.
- **Held**: a turn the mark has not judged yet, whose embed succeeded and that does not carry the erased-author marker (a turn the [daily catch-up](#judging-stored-turns) can judge), is kept up to `TURN_UNJUDGED_HOLD_DAYS` (default 7) past the period, so the catch-up judges it first, where the mark runs for its context (the deployment runs it, the workspace is not deleted, the context's user facts lane is on and its `user_fact_mark` is not `off`, and, with `USER_FACT_MARK_REQUIRE_PLAN=true`, the plan includes it) and `TURN_MARK_CATCH_UP_ENABLED` is on. Past that bound, or at the period otherwise, it is removed like an unmarked one; the result counts turns removed without a verdict as `expired_unjudged`. The turns of a deleted workspace are removed at the period, as before. A non-zero `expired_unjudged` where the mark runs means the caps are too small for the turns stored, or the judge model is failing. With `TURN_UNJUDGED_HOLD_DAYS=0` it is removed at the period.
- **Removal** is a soft delete with `deleted_by = 'system:turn-retention'`: the turn leaves search and the lists at once, its links are deleted and its search point is deleted after the commit (a point that could not be deleted then is retried by the point-delete drain). One operation-history `memory.deleted` event per batch, from the `system` surface. No revision rows.
- **Erasure**: the daily tombstone cleanup erases these tombstones after the shorter of `TURN_TOMBSTONE_GRACE_DAYS` and `CLEANUP_DELETED_MEMORIES_RETENTION_DAYS` (the general window counts only when above 0; a grace of `0` erases them at its next run), also when `CLEANUP_DELETED_MEMORIES_RETENTION_DAYS=0`. Neither Sleep retention window purges them, and a Sleep undo, a session rollback or a context restore does not bring them back.
- **Bounds**: batches of 500 turns, one transaction each, oldest first (each batch starts where the one before it ended, so kept turns are not read again), and a 15-minute budget per run; what is left goes the next day (`truncated: 1` in the result). A turn another transaction holds at that moment is left for the next run.
- **Restoring a mistaken run** (a period set too short, for example) before the erasure above: `UPDATE memories SET deleted_at = NULL, deleted_by = NULL WHERE deleted_by = 'system:turn-retention' AND context_id = '<context id>' AND deleted_at >= '<run time>'`, then queue the rows for embedding again (`UPDATE memories SET embedding_status = 'pending' WHERE ...` on the same rows), since their search points were deleted. The links are not restored.

**Admin context recovery** (`POST /api/v1/admin/contexts/recover`) rebuilds rows from the search store, which does not record that a row was a stored turn. Recovered turns come back as ordinary memories: they count against the memory limit and are not removed by retention. Delete them, or the recovered context, if that is not wanted. The recovered context has `store_turns` off.

| event | level | meaning |
|---|---|---|
| `store_turns_paused_no_retention` | WARNING | at startup: `STORE_TURNS_ENABLED=true` while `TURN_RETENTION_SWEEP_ENABLED=false`, so turn storage is paused |
| `turn_retention_context_done` | INFO | the retention job removed turns in a context: `context_id`, `workspace_id`, `expired`, `expired_unjudged`, `retention_days`, `unjudged_hold_days` (`0` where no hold applied), `duration_ms`; no text |
| `turn_retention_context_failed` | WARNING | the retention job failed on a context (`error_class`); that context's batch is rolled back and the run goes on |
| `turn_retention_run_done` | INFO | one per run: `contexts`, `expired`, `expired_unjudged`, `truncated` |
| `store_turns_changed` | INFO | a context's setting changed, with `context_id`, `workspace_id`, `enabled` and `via` (`web`, `api`, `mcp` or `handover`); no text |
| `turn_retention_changed` | INFO | a context's retention period changed, with the effective `retention_days` and `via` |
| `turn_mark_catch_up_done` | INFO | one per catch-up run, with the result counts (`contexts`, `blocked`, `waiting`, `judged`, `marked`, `failed`, `capped_workspaces`, `judge_failing_contexts`, `vector_store_contexts`, `truncated`, `stopped_no_provider`, `stopped_mark_off`) |
| `turn_mark_catch_up_stopped` | WARNING | a reason every context would meet ended the catch-up run: `reason` `no_provider` or `mark_off` |
| `turn_mark_catch_up_context_stopped` | WARNING | the catch-up ended a context for the run (`context_id`, `workspace_id`): `reason` `judge_failing` (see `user_fact_mark_failed`) or `vector_store` (see `user_fact_mark_payload_failed`); the other contexts go on |
| `turn_mark_catch_up_skipped` | INFO | the catch-up did not run: `reason` `disabled` (`TURN_MARK_CATCH_UP_ENABLED=false`), `mark_off` (the deployment does not run the mark) or `single_flight` (another process holds the run) |
| `turn_mark_catch_up_context_failed` | WARNING | the catch-up failed on a context (`context_id`, `workspace_id`, `error_class`); that context is rolled back and the run goes on |
| `turn_mark_catch_up_failed` | ERROR | the catch-up run failed as a whole (logged with the exception); the next day's run starts again |
| `scheduled_turn_mark_catch_up_tasks` | INFO | at startup: the catch-up job is registered with the scheduler (`cron_utc`) |

## Tag Co-Occurrence Cold-Start Seeding (Issue #223)

Migration `b05_223_tag_cooccurrence` adds the schema; seeding fires
automatically inside the **background embedding task** (`process_pending_embedding`)
after each new memory's embedding completes — so it lags `remember()`'s synchronous
return by however long the embedding pipeline takes, and is skipped when an
embedding ultimately fails (the memory exists but no `tag_cooccurrence` edges are
created until a future re-embed succeeds). Backfilling pre-existing memories is
an opt-in operator action.

### Deploy order

1. **Deploy code.** The background embedding task (`process_pending_embedding`)
   now invokes `_create_tag_cooccurrence_seed_edges` after the existing knn
   seeding step (which runs after the Qdrant upsert succeeds). With migration
   not yet applied, the function detects that `hub_tag_cache` does not exist
   (via `SELECT to_regclass('hub_tag_cache')`) and returns silently with a
   `tag_cooccurrence_skip_pre_migration` debug log — no user-visible impact,
   no warning spam, no per-memory error rollback. The `valid_edge_type` CHECK
   constraint extension is therefore never reached in this window.

2. **Apply migration.** `make migrate` (or `alembic upgrade head`) runs
   `b05_223`, which:
   - Drops + recreates `valid_edge_type` CHECK on `neural_memory_edges`
     (allows `tag_cooccurrence` going forward).
   - Creates the GIN index `idx_memories_tags_gin` on `memories(tags)`.
     Note: this is a plain `CREATE INDEX`, **not** `CONCURRENTLY` (the repo's
     async Alembic env wraps every migration in a transaction). Lock duration
     is short because `memories.tags` is not a hot-write column. If a future
     deploy needs zero-downtime here, split the index into a dedicated
     migration that escapes the env transaction wrapping.
   - Creates the `hub_tag_cache` table (per `(workspace, context)` upsert).

3. **Wait for first Sleep Maintenance run.** Hub-tag cache populates
   automatically on the next nightly Sleep run (cron schedule from
   `SLEEP_CRON_HOUR` / `SLEEP_CRON_MINUTE`, default 02:00 UTC). Until the
   cache is populated, `remember()` proceeds with "no exclusion" — first night
   produces slightly noisier edges that subsequent nights will tighten.

4. **(Optional) Backfill existing memories.** Memories created before the
   deploy do not get tag_cooccurrence edges automatically. To populate them:

   The script lives at `/app/scripts/backfill_tag_cooccurrence_edges.py`
   inside the API container and is self-contained (no `PYTHONPATH=` override
   needed since #415 — the script's own `sys.path` setup covers both
   `/app` and `/app/src` for the codebase's mixed import style). For
   pre-#415 builds, prepend `-e PYTHONPATH=/app` to the docker exec.

   Use `docker compose exec` (against the active API color) rather than
   `docker exec -it kagura-api` because the API container is suffixed with
   the active blue/green color (`kagura-api-blue` or `kagura-api-green`):

   ```bash
   # On the VM, in /opt/kagura-memory/src/terraform/single-server:
   ACTIVE=$(cat /opt/kagura-memory/active-color)   # blue|green

   # Dry-run for a specific user (preview counts):
   sudo docker compose -f docker-compose.prod.yml --env-file .env.prod \
     exec -T api-${ACTIVE} \
     python /app/scripts/backfill_tag_cooccurrence_edges.py --user-id <uuid>

   # Execute (writes edges):
   sudo docker compose -f docker-compose.prod.yml --env-file .env.prod \
     exec -T api-${ACTIVE} \
     python /app/scripts/backfill_tag_cooccurrence_edges.py \
       --user-id <uuid> --execute --batch-size 200

   # Whole-instance backfill (long-running; consider running per-user):
   sudo docker compose -f docker-compose.prod.yml --env-file .env.prod \
     exec -T api-${ACTIVE} \
     python /app/scripts/backfill_tag_cooccurrence_edges.py --all-users --execute
   ```

   **Pre-backfill: ensure `hub_tag_cache` is populated.** The first nightly
   Sleep Maintenance run populates it automatically (cron 02:00 UTC). If
   you want to backfill BEFORE that — to get the benefit of hub-tag
   exclusion — manually populate via a one-off Python invocation:

   ```bash
   sudo docker compose -f docker-compose.prod.yml --env-file .env.prod \
     exec -T -e PYTHONPATH=/app:/app/src api-${ACTIVE} python -c "
   import sys; sys.path.insert(0, '/app/src')
   import asyncio
   from db.base import get_db
   from neural.config import NeuralMemoryConfig
   from tasks.sleep_tasks import _refresh_hub_tag_cache
   from sqlalchemy import select
   from models.memory import Memory

   async def main():
       async for db in get_db():
           cfg = await NeuralMemoryConfig.from_db(db)
           rows = (await db.execute(
               select(Memory.workspace_id, Memory.context_id).distinct().where(
                   Memory.deleted_at.is_(None),
                   Memory.workspace_id.isnot(None),
                   Memory.context_id.isnot(None),
               )
           )).all()
           for ws, ctx in rows:
               n = await _refresh_hub_tag_cache(db, workspace_id=str(ws),
                                                context_id=str(ctx),
                                                threshold=cfg.tag_cooccurrence_hub_threshold)
               await db.commit()
               print(f'  ctx={ctx} → {n} hub tags')
   asyncio.run(main())
   "
   ```

   Without this pre-step, backfill runs treat every context as "no hub tags"
   and over-edge popular tags (still bounded by the per-node degree cap, but
   noisier). The PYTHONPATH=/app:/app/src is required for the inline `python -c`
   form because it bypasses the script's own sys.path setup.

   The script is **idempotent** (safe to re-run after a crash or partial
   failure) and **resumable** via stable `id` ordering. `create_edge_if_absent`
   uses `ON CONFLICT DO NOTHING` so re-runs do not duplicate edges.

### Configuration

All knobs are DB-overridable via the admin UI's Neural Memory config page
and also settable via env (env values are the fallback when DB has no entry):

| Env var | Default | Purpose |
|---|---|---|
| `TAG_COOCCURRENCE_ENABLED` | `true` | Master switch |
| `TAG_COOCCURRENCE_MIN_SHARED` | `2` | Minimum shared tags to create an edge |
| `TAG_COOCCURRENCE_MAX_PER_REMEMBER` | `10` | Top-N matches per `remember()` call |
| `TAG_COOCCURRENCE_HUB_THRESHOLD` | `0.30` | Tag freq% above which a tag is "hub" |
| `TAG_COOCCURRENCE_MAX_DEGREE_PER_NODE` | `50` | Per-source-node degree cap |

### Disabling at runtime

To turn the feature off without redeploy: set `tag_cooccurrence_enabled=false`
in the admin Neural Memory config page (or `TAG_COOCCURRENCE_ENABLED=false`
in env, then restart the API container). Existing edges are left alone;
Sleep Maintenance prunes them naturally over time via the synthetic-seed
filter (#248 + #223 extension to `_is_synthetic_seed_edge`).


## Object Storage (S3-compatible) — Issue #994

Platform-managed file storage (`/api/v1/files/*`, Issue #485) writes to any
**S3-compatible** object store. The same `S3CompatibleStorage` client (aioboto3)
drives every backend — only the endpoint differs:

| Deployment | Backend | Endpoint |
| --- | --- | --- |
| Managed cloud (kagura) | Cloudflare R2 | `https://<account>.r2.cloudflarestorage.com` |
| Self-host (recommended) | MinIO | `http://minio:9000` |
| Self-host (AWS) | AWS S3 | leave `STORAGE_ENDPOINT_URL` empty for the region default |

### Environment variables

Canonical `STORAGE_*` names (legacy `R2_*` names are still accepted as aliases —
existing deploys keep working unchanged; a one-time deprecation line is logged
when only `R2_*` is set):

| Variable | Aliases | Default | Notes |
| --- | --- | --- | --- |
| `STORAGE_BACKEND_TYPE` | — | `r2` | `r2` \| `s3` \| `minio` \| `s3-compatible` \| `aws`. Selects the label; all use the same S3 client. |
| `STORAGE_ENDPOINT_URL` | `S3_ENDPOINT_URL`, `R2_ENDPOINT_URL` | — | **Required.** Empty ⇒ the upload path returns HTTP 502 "storage not configured". |
| `STORAGE_BUCKET` | `S3_BUCKET`, `R2_BUCKET` | — | Bucket name. |
| `STORAGE_ACCESS_KEY_ID` | `S3_ACCESS_KEY_ID`, `R2_ACCESS_KEY_ID` | — | Access key. |
| `STORAGE_SECRET_ACCESS_KEY` | `S3_SECRET_ACCESS_KEY`, `R2_SECRET_ACCESS_KEY` | — | Secret key. |
| `STORAGE_ACCOUNT_ID` | `S3_ACCOUNT_ID`, `R2_ACCOUNT_ID` | — | R2 account ID; unused by AWS S3 / MinIO (set any non-empty value). |
| `STORAGE_REGION` | `S3_REGION`, `R2_REGION` | `auto` | `auto` is correct for R2 and MinIO. Set the bucket's real region (e.g. `us-east-1`) for an `aws` backend. |
| `STORAGE_CHECKSUM_BINDING_ENABLED` | `S3_CHECKSUM_BINDING_ENABLED`, `R2_CHECKSUM_BINDING_ENABLED` | `false` | Server-side body-sha256 binding (#556). R2-specific; leave `false` on MinIO. |

### Self-host with MinIO

A `minio` service ships in `docker-compose.yml` behind the `minio` profile (it
does **not** start by default):

```bash
docker compose --profile minio up -d minio   # console at http://localhost:9001
```

> ⚠ **Security — dev defaults only.** The compose `minio` service ships with the
> well-known `minioadmin` / `minioadmin` credentials and publishes `9000`/`9001`
> on `127.0.0.1` for local convenience (`COMPOSE_BIND_HOST` widens that; see
> [Reaching the data stores](getting-started.md#reaching-the-data-stores)). For
> a real deployment, set strong unique `MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD`
> (or per-app bucket-scoped access keys), keep MinIO on the private network
> behind TLS, and do **not** expose those ports publicly. An internet-reachable
> MinIO with default credentials is an open object store (OWASP A05: Security
> Misconfiguration).

Then point the API at it (create the bucket once via the MinIO console or `mc`):

```bash
STORAGE_BACKEND_TYPE=minio
STORAGE_ENDPOINT_URL=http://minio:9000
STORAGE_ACCESS_KEY_ID=minioadmin
STORAGE_SECRET_ACCESS_KEY=minioadmin
STORAGE_BUCKET=kagura-files-dev
STORAGE_ACCOUNT_ID=minio
```

CI exercises the presigned PUT → GET → head round-trip against a live MinIO in
the `backend-integration` job (`backend/tests/integration/test_minio_integration.py`).

### Design note — BYO bucket per workspace (not implemented)

The seam for a future **bring-your-own-bucket** tier feature (a workspace
supplies its own S3 credentials, symmetric with the BYOK-embeddings direction)
is the `storage_backend_type` discriminator plus the per-call `S3CompatibleStorage`
construction in `storage/factory.py`. Today the factory builds one process-wide
instance from the global `STORAGE_*` settings; per-workspace BYO would move
construction behind a workspace-scoped credential lookup. Recorded here as a
seam only — no implementation in #994.

## Upload malware scanning (ClamAV) — Issue #565

Files uploaded through the files API (`/api/v1/files/*`, the MCP file tools,
the Storage page) can be scanned by a clamd you run yourself. It is **off by
default** (`FILE_SCAN_ENABLED=false`): with it off uploads and downloads work
as before, except that file objects carry a `scan_status` field and a file
already marked `infected` (while scanning was on) stays refused.

With it on, the API streams every confirmed upload from object storage to
clamd (the `INSTREAM` command over TCP) and **holds the file's download URL
until the scan has finished**. The API itself never parses the bytes, and no
file leaves the host: only freshclam talks to the outside, to download
signatures.

### What a file goes through

| `scan_status` | Meaning | Download URL with scanning on | With scanning off |
|---|---|---|---|
| `unscanned` | Uploaded while scanning was off (or before the release that added it) | served; scanned in the background, see [Backfill](#backfill-of-older-files) | served |
| `pending` | Waiting for its scan, or being scanned | 409 `SCAN-001` | served |
| `clean` | clamd found nothing | served (without checksum binding, or for a file under the legacy digest rule, after a storage HEAD compare) | served |
| `infected` | clamd reported a finding | 409 `SCAN-002` | 409 `SCAN-002` |
| `error` | The scanner could not check this file (cause in `scan_error`) | 409 `SCAN-002` | served |

The refusals come only after the access checks, so a caller who cannot read
the file still gets the usual 404:

| Surface | Pending | Blocked |
|---|---|---|
| REST `GET /api/v1/files/{file_id}/download-url` | 409 `SCAN-001` "This file is still being checked for malware. Try again shortly.", header `Retry-After: 30`, `details` `{file_id, scan_status: "pending"}` | 409 `SCAN-002` "This file cannot be downloaded: the malware scan blocked it.", `details` `{file_id, scan_status}` (`infected` or `error`) |
| MCP `get_file_download_url` | `file_scan_pending` with `file_id`, `scan_status`, `retry_after_seconds: 30` | `file_blocked` with `file_id`, `scan_status` |
| Storage page | "Scanning" badge; a download attempt shows a toast and refreshes the list | "Blocked" / "Could not be checked" badge, download disabled |

The finding's name (the signature) is logged and stored, never returned to a
client. Clients that download right after uploading should retry on
`SCAN-001` / `file_scan_pending` after the advertised wait.

Other changes while scanning is on:

- `POST /api/v1/files/reserve` (MCP `init_file_upload`) caps the size at the
  smaller of `FILE_OBJECT_MAX_SIZE_MB` and `CLAMD_STREAM_MAX_BYTES`, so nothing
  is accepted that could never be scanned; the 422 message then ends with
  "(the largest file the malware scan checks)".
- A duplicate upload (409 `RES-002`) never hands out a blocked file as
  `existing_file`; inside the same context the message says "an earlier upload
  of this file was blocked by the malware scan". A `pending` file is handed
  out (same bytes; the download gate holds it).
- Restoring a deleted context's files puts their `clean`, `unscanned` and
  `pending` files back to `pending`: while the context was deleted its content
  key could be reserved again and receive other bytes. With checksum binding
  (`STORAGE_CHECKSUM_BINDING_ENABLED=true`) they are due at once, except a
  file under the legacy digest rule; without binding, and for such a file in
  both modes, after a full upload window from the restore
  (`PRESIGN_PUT_TTL_SECONDS` + `FILE_SCAN_PUT_EXPIRY_MARGIN_SECONDS`). A file
  under the legacy digest rule is one that was `unscanned`, or that the
  backfill passed although its stored bytes do not match its SHA-256 (`clean`
  with `scan_error` `legacy_requeued`): it is not bound to its SHA-256, so
  checksum binding guarantees nothing for it. The restore marks it
  `legacy_requeued`, and it keeps the backfill's digest rule through that scan
  (a digest mismatch is logged, not blocked); any other cause that stops the
  scan makes it `error`, as for a new upload. A scan that finds the declared
  bytes clears the marker: from then on the file is held to its SHA-256 like a
  new upload. Once it is `clean` and still carries `legacy_requeued` (the scan
  passed it although its stored bytes still do not match its SHA-256), every
  download URL first HEAD-compares its object with the scanned version in both
  binding modes, as described below for binding off; a changed object sends it
  back to the scan. A `clean` file without the marker is compared only with
  binding off, like any other. `infected` and `error` files stay as they are.
  With scanning off only `clean` files change, to `unscanned`; the backfill
  takes them after a full upload window.

### How long a new upload is held

A verdict has to be about the bytes that are later served. How that is
guaranteed depends on checksum binding (`STORAGE_CHECKSUM_BINDING_ENABLED`,
[#556](https://github.com/kagura-ai/memory-cloud/issues/556)):

- **Binding on.** The storage accepts only the bytes whose SHA-256 was declared
  at reserve, so the file is scanned as soon as the upload is confirmed (the
  confirm starts the scan in the same process; above 16 such scans in flight
  per process, the rest are left to the 30-second sweeper). The hold is the
  scan time: seconds for ordinary files.
- **Binding off (the default).** The presigned PUT URL stays valid after the
  confirm, so the file is scanned only after that URL has expired:
  `PRESIGN_PUT_TTL_SECONDS` (300) after the reservation, plus
  `FILE_SCAN_PUT_EXPIRY_MARGIN_SECONDS` (30), plus up to one sweeper tick. A
  new upload is therefore held **about five to six minutes from its
  reservation**. The scan records the object's ETag, size and LastModified from
  the same GetObject that fed clamd, and every download URL of a `clean` file
  first HEADs the object and compares the three. A changed or missing object
  goes back to `pending` (log `file_scan_object_changed`) and the request gets
  `SCAN-001`; a HEAD that fails refuses the download (502 / MCP
  `service_unavailable`), it never skips the check. This costs one storage
  HEAD per download URL. The startup log says
  `file_scan_without_checksum_binding` in this mode.

Residual risk with binding off: the compare cannot see a rewrite whose body
has the same MD5 (the ETag of a single-part upload), the same size and a
LastModified in the same second. The margin assumes the API host's clock is
not ahead of the storage's clock by more than
`FILE_SCAN_PUT_EXPIRY_MARGIN_SECONDS`: keep NTP on. The compare runs when a
download URL is issued, not while the URL is used: an upload started before
its PUT URL expired that completes after a download URL was handed out is
served through that URL for the URL's lifetime. Checksum binding closes both
gaps for a file bound to its SHA-256 and is the hard guarantee; turn it on
once your clients send the checksum header (see
[`docs/ops/r2-checksum-binding-rollout.md`](ops/r2-checksum-binding-rollout.md)).
A file that keeps `scan_error` `legacy_requeued` is not bound to its SHA-256
and is compared at issue in both modes (see the restore bullet above), so the
compare-at-issue gap applies to it with binding on as well: an upload that
completes after a download URL was handed out is served through that URL for
the URL's lifetime (with binding, that upload can only carry the file's
declared content).

### When the scanner cannot answer

- **clamd unreachable** (connection refused, connect timeout, `PING` not
  answered): nothing is counted against any file. The sweeper PINGs clamd once
  per tick, logs `file_scan_clamd_unavailable` once and leaves every row as it
  is; the operations status shows the `file_scan_sweeper` run as `failed` with
  `error_class: "ClamdUnavailable"` for as long as it lasts. New uploads stay `pending`, so **while clamd is down new files cannot be
  downloaded**; `clean` and `unscanned` files are not affected. Storage that
  cannot be reached before any byte was streamed is treated the same way.
- **A scan that fails after streaming started** (connection reset, no verdict
  within `CLAMD_SCAN_TIMEOUT_SECONDS`, a malformed or `ERROR` reply, a storage
  read error) counts as one attempt. The file is retried after 30 s, doubling
  up to 5 minutes; after `FILE_SCAN_MAX_ATTEMPTS` (3) counted failures it
  becomes `error` with `scan_error` `scan_failed`.
- **A file the scanner cannot check at all** becomes `error` at once:
  `object_missing` (no object behind the row), `digest_mismatch` (the stored
  bytes do not hash to the declared SHA-256), `size_limit` (larger than
  `CLAMD_STREAM_MAX_BYTES`, or clamd refused the stream as too large) or
  `unscannable` (clamd's own limit finding, `Heuristics.Limits.Exceeded.*` or
  `Heuristics.ScanTimeout`: it did not scan everything).

`error` files are blocked while scanning is on and are **never deleted
automatically**: the uploader can delete them, and an operator can rescan them
(`rescan --errors`, below). There is no manual release of a blocked file;
a rescan is the only way back.

### Infected files

An `infected` file stays listed, blocked, for `FILE_QUARANTINE_RETENTION_DAYS`
(7) after its verdict. The daily `file_quarantine_expiry` job (03:45 UTC) then
deletes it the normal way, in batches of 50 with a commit each: the file's
quota is released at once and the stored object is removed later by the
storage sweeper, like any deleted file. Only `infected` files are expired.

The uploader gets one email (subject "A file you uploaded was blocked by the
malware scan") at their verified address, sent after the verdict is stored.
It names no file, no finding and no device or IP address, and says when the
file is removed. Like every security notice it is English only and coalesced
per account. There is no email for `error` files, and none for files written
by the attachment migration (no uploader account).

### Backfill of older files

Files that are `unscanned` (uploaded while scanning was off, also by an API
process whose switch was still off) stay downloadable. Once the queue of new
uploads is empty, each sweeper tick scans up to `FILE_SCAN_BACKFILL_BATCH` (20)
of them; `0` turns the backfill off. A backfilled file is
blocked only when it is found infected: if it cannot be checked (missing
object, size limit, an unscannable result, or the attempt limit) it stays
`unscanned` and downloadable with `scan_error` recorded, and drops out of the
backfill. A digest mismatch on such a file is logged
(`file_scan_digest_mismatch`), not blocked, since its digest was never
verified at upload; a file that passes the scan with a mismatch keeps
`scan_error` `legacy_requeued` (`clean`), so a later context restore scans it
under the same rule, and its download URLs are issued only after the storage
HEAD compare even with checksum binding (a changed object goes back to the
scan). An operator rescan (`rescan --file`) clears the marker: the file is
then held to its SHA-256 like a new upload, and a mismatch blocks it
(`error`, `digest_mismatch`). The same holds for `rescan --file` on an
`unscanned` file.

### Running clamd

**Production (single server).** The optional overlay
`terraform/single-server/docker-compose.clamav.yml` runs the official
`clamav/clamav` image (1.4 LTS, pinned by digest) with freshclam inside the
container:

```bash
cd terraform/single-server
docker compose \
  -f docker-compose.prod.yml \
  -f docker-compose.clamav.yml \
  --env-file .env.prod \
  up -d clamav
```

Start it once; `deploy.sh` never touches it and it survives deploys (a deploy
may warn about "orphan containers" for it; that is harmless). The API reads
`FILE_SCAN_ENABLED` and `CLAMD_*` from `.env.prod`, so the overlay patches no
API service. On the split-host layout run it on the **app** VM, with
`docker-compose.app.yml` in place of `docker-compose.prod.yml`. To update the
image, pull the new pin and run the same `up -d clamav`.

**Development.** The repo's `docker-compose.yml` has the same image and
configuration behind a profile (published on `127.0.0.1:3310` only):

```bash
docker compose --profile clamav up -d clamav
# .env.local: FILE_SCAN_ENABLED=true, CLAMD_HOST=clamav
# (CLAMD_HOST=localhost for an API run on the host)
```

**Memory.** ClamAV documents **3 GiB of RAM as the minimum and 4 GiB as
preferred** for clamd; loading the signatures alone takes more than 1.2 GiB, and
a reload can briefly double that. The shipped `clamd.conf` sets
`ConcurrentDatabaseReload no`, which keeps the peak near one signature set but
makes scans wait while a reload runs (pending files are held that long). The
overlay caps the container at `CLAMAV_MEM_LIMIT` (default `4g`) so the host's
OOM killer does not pick Postgres or Qdrant. The Terraform default `e2-medium`
(4 GB) already runs the stack and **cannot host clamd as well**: use an 8 GB
class machine or a separate host on the private network before turning the
scan on.

**Signatures.** freshclam checks for new signatures 12 times a day and needs
outbound HTTPS to the ClamAV mirror (`database.clamav.net`). On the first start
the signatures shipped in the image are copied into the `kagura_clamav_data`
volume, so clamd starts without waiting for a download; the healthcheck
(`PING` → `PONG`) allows 10 minutes for the first load. Stale signatures do not
fail anything: they only find less.

**Network.** clamd's TCP protocol has **no encryption and no
authentication**, and it accepts commands such as `SHUTDOWN`. The overlay
publishes no port; `CLAMD_HOST` must be the compose service name (`clamav`) or
an address on the same host or a private network, never a public address.
clamd joins the compose network Redis is on, so set `REDIS_PASSWORD`
([Redis password](#redis-password-single-server-compose--issue-1794)) before
starting it.

**Hardening.** The overlay sets `no-new-privileges` and drops every capability
except the five the image's entrypoint needs: `CHOWN`, `DAC_OVERRIDE` and
`FOWNER` to take ownership of the signature volume and the socket directory,
`SETUID` and `SETGID` for freshclam and clamd to drop to the `clamav` user.
clamd spools each stream to a temporary file inside the container and removes
it after the scan; a clamd crash can leave that file in the container's
filesystem until the container is recreated.

**Your own clamd.** The API cannot read clamd's configuration over the socket,
so a clamd you run elsewhere needs what
`terraform/single-server/clamav/clamd.conf` sets:

- `AlertExceedsMax yes`. Without it, clamd answers `OK` for a file past one of
  its limits (size, nesting depth, archive member count, scan time) although
  part of it was never scanned, and the API would record it `clean`.
- `StreamMaxLength` and `MaxFileSize` at least `CLAMD_STREAM_MAX_BYTES`
  (`100M` for the default 100 MiB). Raise them together with the setting.
- `MaxScanTime` below `CLAMD_SCAN_TIMEOUT_SECONDS` (the shipped file uses
  240000 ms), so clamd reports a file it cannot finish as a limit finding
  instead of the API timing out and retrying it.
- `MaxThreads` above the total scan concurrency (next paragraph).

**Concurrency.** Each API process runs at most `FILE_SCAN_CONCURRENCY` (2) scans
at once. With binding on, scans start in the process that confirmed the
upload; the sweeper (every 30 s) runs on the scheduler leader only, where each
scan slot keeps taking the next due file for up to four minutes per tick. The
total number of streams clamd can see is at most
`UVICORN_WORKERS` × 2 colors × `FILE_SCAN_CONCURRENCY`; keep it below clamd's
`MaxThreads` (10 in the shipped file). With binding off all new uploads go
through the leader, so its `FILE_SCAN_CONCURRENCY` sets the throughput.

### Turning it on or off

1. Size the machine, set `REDIS_PASSWORD`, start the overlay and wait until
   `docker inspect -f '{{.State.Health.Status}}' kagura-clamav` says `healthy`.
2. Set `FILE_SCAN_ENABLED=true` (and `CLAMD_HOST` if clamd is not the `clamav`
   service) in `.env.prod`, then run `./scripts/deploy.sh`. The switch is read
   per process: every API process must have it, which a deploy gives you (the
   old color is stopped). Files a process with the switch still off confirmed
   meanwhile are `unscanned`, and the backfill scans them.
3. Watch `python -m src.cli.file_scan status` and the `file_scan_*` log lines.

Turning it off makes `pending` and `error` files downloadable again; `infected`
files stay refused. The startup and settings check refuses
`FILE_SCAN_ENABLED=true` with an empty `CLAMD_HOST`.

### Operator CLI

Inside the API container (same environment as the API):

```bash
python -m src.cli.file_scan status
python -m src.cli.file_scan rescan --file <file-id>                  # plan (read-only)
python -m src.cli.file_scan rescan --file <file-id> --apply --yes    # scan it again
python -m src.cli.file_scan rescan --errors --since 2026-01-01 --apply
```

- `status` prints whether scanning is on and the counts: due pending (with the
  oldest due time), waiting pending, scan failed (`error`), quarantined
  (`infected`) and unscanned. Counts only, no file names.
- `rescan` puts files back to `pending`, so they are held (`SCAN-001`) until
  the new verdict. `--file` takes any live uploaded file whatever its verdict,
  for example a false positive after a signature update. `--errors` limits the
  run to `error` files and needs `--since` (verdicts at or after that ISO
  date/time, UTC unless an offset is given) or `--file`. Without `--apply` it
  only prints the plan; `--yes` skips the confirmation prompt. It is refused
  while `FILE_SCAN_ENABLED` is false.

Without checksum binding a rescanned file still inside its upload window waits
for that window to end.

### Log events

| Event | Level | Meaning |
|---|---|---|
| `file_scan_infected` | warning | A finding; carries the signature name and the file id |
| `file_scan_gave_up` | warning | A file became `error`; `cause` / `reason` say why |
| `file_scan_digest_mismatch` | warning | The stored bytes do not hash to the declared SHA-256 |
| `file_scan_clamd_unavailable` | warning | clamd did not answer `PING`; at most once per sweeper tick |
| `file_scan_object_changed` | warning | A `clean` file's object changed or vanished; it is pending again |
| `file_scan_without_checksum_binding` | warning | Startup: scanning is on, binding is off (longer holds, a HEAD per download) |
| `file_scan_retry` / `file_scan_recorded` / `file_scan_sweep` | info | Per-scan and per-tick progress |
| `file_quarantine_expired` / `file_quarantine_purged` | info | Infected files past their retention were deleted |
| `file_scan_requeued` | info | The CLI put files back to `pending` |

### Limits

- clamd is signature based: a file it does not recognise is `clean`.
- Encrypted archives and documents are scanned only as far as clamd can read
  them and are not blocked for being encrypted (`AlertEncrypted*` stays off,
  since password-protected PDFs are ordinary). Turn those options on in
  `clamd.conf` if you want them blocked; the API then records them as
  `infected`.
- Only files that go through the files API are scanned; memory text is not.

### Settings

| Variable | Default | Notes |
|---|---|---|
| `FILE_SCAN_ENABLED` | `false` | The switch, per API process. |
| `CLAMD_HOST` | `clamav` | Required (non-empty) when the switch is on. Same host or private network only. |
| `CLAMD_PORT` | `3310` | |
| `CLAMD_CONNECT_TIMEOUT_SECONDS` | `5` | A connect that takes longer means clamd is unavailable (not counted). |
| `CLAMD_SCAN_TIMEOUT_SECONDS` | `300` | Stream plus verdict for one file; past it the attempt counts as failed. |
| `CLAMD_STREAM_MAX_BYTES` | `104857600` (100 MiB) | Largest file streamed to clamd, and the upload cap while scanning is on. At or below clamd's `StreamMaxLength` / `MaxFileSize`. |
| `FILE_SCAN_CONCURRENCY` | `2` | Scans per API process at once. |
| `FILE_SCAN_MAX_ATTEMPTS` | `3` | Counted failures before a new upload becomes `error` / `scan_failed`. |
| `FILE_SCAN_BACKFILL_BATCH` | `20` | `unscanned` files per sweeper tick; `0` turns the backfill off. |
| `FILE_QUARANTINE_RETENTION_DAYS` | `7` | Days an `infected` file stays listed as blocked before it is deleted. |
| `FILE_SCAN_PUT_EXPIRY_MARGIN_SECONDS` | `30` | Without binding: wait this long past the PUT URL's expiry. |
| `CLAMAV_MEM_LIMIT` | `4g` | Memory cap of the overlay's container (compose only; the API does not read it). |

The numeric settings are checked at startup even while the switch is off.

## Qdrant dense vector quantization and on-disk storage — Issue #1990

The `dense` named vector of every `kagura_memories*` collection is stored as
fp32 in RAM by default. On a single-server deployment that makes the number
of memories the first ceiling: a 2560-dimension self-hosted embedding costs
about 10 KB per point before the HNSW graph and the payload indexes.

Two settings change the layout. Both default to the historical behaviour.

| Variable | Values | Effect |
|---|---|---|
| `QDRANT_DENSE_QUANTIZATION` | `none` (default), `int8` | Scalar quantization: a 1-byte-per-dimension copy of the dense vector is kept in RAM and used for the HNSW search. The candidates are rescored against the fp32 originals (`rescore=true`, oversampling 2.0), which keeps the ranking within Qdrant's documented <1% recall loss. |
| `QDRANT_DENSE_ON_DISK` | `false` (default), `true` | Store the fp32 originals as memory-mapped files instead of RAM. Combine it with `int8`: searches then read the int8 copy from RAM and touch the disk only to rescore the top candidates. |
| `QDRANT_HTTP_COMPRESSION` | `false` (default), `true` | Lets the REST client accept compressed Qdrant responses. Off by default: a compressed, chunked response can be held about 40 ms by delayed ACK and Nagle on some response sizes (#2112). Turn it on only for a Qdrant reached over a slow WAN link, where bytes matter more than that stall. |

RAM estimate per collection for the dense vector alone (add the HNSW graph,
roughly `points × 16 × 2 × 4 B` with the default `m = 16`, and the payload
indexes):

- fp32: `points × dimensions × 4 B`
- int8: `points × dimensions × 1 B`, plus the fp32 copy — on disk with
  `QDRANT_DENSE_ON_DISK=true`, otherwise also in RAM

Example: 100,000 memories at 2560 dimensions are 1.0 GiB as fp32 and
256 MiB as int8.

### How it is applied

- A new collection is created with the configured layout.
- Right after startup the API reconciles every existing `kagura_memories*`
  collection in a background task, one collection at a time: it reads the
  collection config and sends one `update_collection` only when the
  quantization or `on_disk` differ (log line `collection_dense_config_updated`
  with the changed keys). A collection that already matches is left alone, so
  a restart with unchanged settings sends nothing. Setting the values back to
  `none` / `false` is applied the same way. With `UVICORN_WORKERS > 1` the
  pass is single-flight across the workers (Postgres advisory lock, the same
  guard the scheduled tasks use): the first worker converts every
  collection, the others skip (`dense_vector_config_skipped_busy`); a worker
  that starts later finds nothing to do. A collection whose quantization was
  set by hand to something other than scalar int8 kept in RAM is skipped with
  `collection_dense_config_skipped`; an int8 config with `always_ram=false`
  is treated as a mismatch and converted.
- A collection that a context creates later (including the target of an
  [embedding model migration](#embedding-model-migration--issue-1525)) is
  created with the layout; an existing collection is only ever converted by
  the startup pass, never on a request path.
- The LanceDB backend (`KAGURA_VECTOR_BACKEND=lance`) ignores both settings
  and logs `dense_vector_config_ignored` once when they are not default.
- Qdrant ignores the rescore block on an unquantized collection, so the
  search path is the same in both layouts.

### Turning it on for an existing deployment

The setting is cheap; the conversion is not. After `update_collection` the
Qdrant optimizer rebuilds every segment of the collection in the background.
Searches keep working on the old segments, but until the swap the old and
the new segments coexist, so **disk and RAM grow temporarily** and CPU and IO
are busy. Make the first switch while the host still has free RAM, in a
maintenance window, and watch it finish:

```bash
# 1. Set in the environment and restart the API
QDRANT_DENSE_QUANTIZATION=int8
QDRANT_DENSE_ON_DISK=true

# 2. One log line per converted collection
docker compose logs api | grep collection_dense_config_updated

# 3. Wait until every collection is green again (the optimizer is done)
cd backend && uv run python scripts/check_qdrant_collections.py
#   kagura_memories  status=green  points=...  indexed=...  dense: dims=2560 on_disk=True  quantization=int8
```

Rolling back: set the values back (or remove them) and restart. The
reconciler sends `Disabled` / `on_disk=false` and the optimizer rebuilds once
more. Nothing is re-embedded or re-created in either direction.

`backend/scripts/bench_dense_quantization.py` measures the effect on a
throwaway collection of random vectors (overlap of the fp32 top-k with and
without rescore, p50 / p95), independent of the embedding model. The
search-quality benchmark with real queries
(`docs/search-quality-benchmark.md`) is the check to run on a deployment
before the switch goes to production.

Not covered: binary quantization, HNSW `m` / `ef_construct`, and the LanceDB
backend. Production values and the rollout belong to the operations
repository.

## Embedded Vector Backend: Kagura Lite (preview)

By default the backend stores vectors in **Qdrant** (the `QDRANT_URL` service).
For a **single-process, self-hosted / CLI / desktop / edge** deployment that
does not want to run a separate Qdrant server, you can switch to an embedded,
in-process **LanceDB** backend — "Kagura Lite". This is a **preview**.

### When to use which

| | Qdrant (default) | LanceDB / Kagura Lite |
|---|---|---|
| Topology | Server, multi-worker, SaaS | **Single process** (CLI / desktop / edge) |
| Extra services | Separate Qdrant container | None (a local file) |
| Concurrent writers | Yes | **No — single-writer** |
| Nightly Sleep writer | Yes | Single process only |
| Status | Stable | **Preview** |

> Keep Qdrant for any server / multi-worker / SaaS deployment. LanceDB writes
> are single-process; a multi-worker API plus the nightly Sleep maintenance
> writer would conflict.

### Enabling

```bash
# 1. Install the optional backend extra from the lock (adds lancedb + pyarrow)
cd backend && uv sync --locked --extra lite

# 2. Configure the backend (env)
KAGURA_VECTOR_BACKEND=lance
KAGURA_LANCE_DB_PATH=./data/kagura.lance   # store location (default)
```

Japanese full-text quality is unchanged: the existing Sudachi tokenization
pipeline still owns segmentation (lemmas + readings + synonym/hiragana
augmentation); LanceDB only stores and searches the resulting vectors and
pre-tokenized FTS text. Semantic + BM25 hybrid fusion is unchanged.

### Preview limitations

- **Single-writer only.** Not for multi-process / SaaS topologies.
- These operations raise `NotImplementedError` on the lance backend: context
  copy (`copy_context_points`) and the admin BM25-drift reverse-lookup scroll.
  Cross-collection GDPR erasure (`delete_user_points`) IS supported as of
  #1336 (per-table SQL delete across `kagura_memories*`).
- End-to-end LanceDB behavior is pending live validation; the backend selector
  and the SQL isolation/escaping filter are unit-tested independently of
  LanceDB.

Configuration: `KAGURA_VECTOR_BACKEND` (`qdrant` | `lance`, default `qdrant`)
and `KAGURA_LANCE_DB_PATH`. Implementation: `backend/src/db/lance_store.py`.

## Event time (`observed_at`) — Issue #2330

Migration `f16_2330_observed_at` adds the STORED generated column
`memories.observed_at` (from `details.observed_at`) and the partial index
`idx_memories_observed_at`. A STORED generated column **rewrites the whole
`memories` table** under an ACCESS EXCLUSIVE lock held until the migration
commits: reads and writes of `memories` wait for the rewrite. Check the table's
size and apply it in a maintenance window. The migration waits at most 5 s for
the lock (`lock_timeout`); if it gives up, nothing is kept and you run it again.

Vector points written before the migration carry no `observed_at` payload, so
recall's `observed_after` / `observed_before` filters do not match those
memories until the payload is added. After the deploy, run once (inside the API
container, from `backend/`):

```bash
python -m src.cli.observed_at_backfill                # plan: how many points
python -m src.cli.observed_at_backfill --apply --yes  # write them
```

It is idempotent; `--workspace <id>` limits it to one workspace.

## Resource point metadata (`type` / `tags` / `context_summary`) — Issue #2254

Resource points indexed before v0.122.0 carry no `type`, `tags` or
`context_summary` payload, so recall's `filters.type="resource_data"` does not
match them until they are reindexed. A deployment that indexed resource
documents before v0.122.0 runs the one-shot backfill once (inside the API
container, from `backend/`):

```bash
python -m src.cli.resource_point_metadata_backfill                # plan: how many points
python -m src.cli.resource_point_metadata_backfill --apply --yes  # write them
```

Set-payload only, idempotent, no migration; `--workspace <id>` limits it to
one workspace. The full procedure and the report lines are in
[ops/resource-indexer-backfill.md](ops/resource-indexer-backfill.md#metadata-backfill-for-points-indexed-before-v01220-2254).

## Resource-indexed memories are persistent — Issue #2996

Since v0.181.0 the resource indexer writes the memory of each document version
with `scope='persistent'` and `promoted_at` set (also on a working memory it
takes over, such as a `remember(external_id)` memory it matches by document
key), and every automated pass leaves
such a memory to its source: Sleep's dedup merge, importance re-evaluation and
consolidation, and the legacy consolidation task (`SLEEP_ENABLED` off). The rule follows the row, not the context's
settings, so a sync target that left feed management keeps its rows whatever
its `sleep_mode`. [Concepts](concepts.md#sleep-maintenance) describes it.

**Upgrade.** Migration `f62_2996_resource_rows_persist` moves the memories left
from before: live (not soft-deleted) rows with `scope='working'` that carry the
full resource key and name a point other than their own id (the indexer's
rows, and the `remember(external_id)` memories it took over) get
`scope='persistent'` and `promoted_at` = the time of the update (UTC). It
changes nothing else: not `version`, not `updated_at`, not the vector store (a
resource point's payload carries no `scope`). Tombstones, memories that name
their own point (other writers' rows, and the copies a context merge made of
indexer rows) stay as they are.

1. `alembic upgrade head`. The walk runs in batches of 1,000 rows by id, each
   committing on its own: the locks are `ROW EXCLUSIVE` on `memories` (the lock
   of any UPDATE, which blocks no reads or writes) and row locks on the rows of
   the current batch. A row a request holds is skipped rather than waited for;
   the last log line (`#2996: N resource rows made persistent; M left
   working`) counts what is left. No other table is touched. The migration's
   `lock_timeout` applies (`KAGURA_MIGRATION_LOCK_TIMEOUT`). It needs a
   session-pinned connection (a direct connection or the Cloud SQL proxy, not
   a transaction-pooling proxy); offline (`alembic upgrade --sql`) it emits the
   statement below instead.
2. Deploy the new code (either order works: the new code needs no schema
   change). The previous release keeps creating working rows until it stops,
   so once it is stopped, and whenever the log line above reports rows left,
   run the same change as one statement. It matches exactly the rows to move,
   so running it again is always safe:

   ```sql
   UPDATE memories AS m SET scope = 'persistent', promoted_at = timezone('UTC', now())
   WHERE m.scope = 'working' AND m.deleted_at IS NULL
     AND m.resource_id IS NOT NULL AND m.resource_doc_id IS NOT NULL
     AND m.resource_version IS NOT NULL AND m.summary_embedding_id IS NOT NULL
     AND m.summary_embedding_id <> m.id;
   ```

A sync resume preview (manual mode back to feed mode) opened before the
migration no longer matches, because its snapshot hash covers `scope` and
`promoted_at`: confirming it is refused with "Resume diff changed; obtain a
fresh preview" and nothing is changed. Run the upgrade when no resume preview
is open, or prepare the preview again afterwards. The canonical-index check of
a sync target does not read the scope and stays complete.

Time: each batch moves at most 1,000 rows; about 5 seconds per 10,000
resource memories, measured locally (an otherwise idle Postgres in a
container on one machine, the resource rows mixed 1:1 with other rows). A
deployment with a larger table, fewer resource rows among more others, or
live traffic takes longer.

Downgrade is a no-op: a moved row cannot be told from one the new code created
persistent, and no release needs them working.

## Resource points follow the slug holder

Since v0.181.0 the search point of a resource document version belongs to the
memory of the context that holds the resource's slug. A context that was
unpublished or changed its `resource_id` keeps its memories; when another
context takes the slug, or such a memory is re-embedded, each of them becomes
an ordinary memory with a search point of its own (its content, workspace and
context unchanged). [Concepts](concepts.md#sleep-maintenance) describes the
rule. No migration.

**Upgrade.** Memories written before v0.181.0 can still share a point with the
memory of another context. After deploying the new code, run the one-shot
repair where the API runs, from `backend/`:

```bash
python -m src.cli.repair_resource_point_holders --all                # plan: counts only
python -m src.cli.repair_resource_point_holders --all --apply --yes  # only if the plan reports rows
```

The plan reads Postgres and the vector store and writes nothing. It reports
`released_rows` (memories whose context no longer holds the slug of the point
they name), `shared_points` (memories of the holder whose point a memory of
another context names too) and `foreign_points` (memories of the holder whose
point carries another context). Apply gives each released or other-context
memory a point of its own (copied from the shared point when it still holds
that memory's document, otherwise queued for the embedding pipeline) and
rebuilds a `foreign_points` point from the holder's memory (one embedding
request per document). It takes the locks the indexer takes (the holder's
context `FOR SHARE`, the memory rows `FOR UPDATE NOWAIT`, and the point-writer
lock that keeps the orphan sweep's delete pass out while a point is written); a
memory another transaction holds is counted `skipped` and taken by a later run.
Each memory commits on its own, so a run can be stopped (`--limit N` prints a `resume --after <id>`
line) and run again; once everything is repaired the plan counts nothing.
`missing_points` (a holder memory whose point is gone) are counted only
([`requeue_missing_points`](#memories-whose-vector-point-is-missing--issue-3317)
queues them for embedding again); the orphan sweep's
and the embedding pipeline's own repairs are unchanged.

## Supersede catch-up pass — Issue #2256

The post-embed supersede detection ([`supersede_candidate`](mcp-tools.md))
runs only inside the embedding pipeline, and a re-embed of unchanged text runs
none (#2092). Memories embedded before the detection existed, before
`SUPERSEDE_VERIFY_MODE=llm` was on, or while the judge was over its daily cap
carry no candidate until their text changes. The one-shot pass runs the same
detection for one context, in process, from each memory's stored vector: no
embedding call, no seed edge, no point write. Inside the API container, from
`backend/`:

```bash
python -m src.cli.supersede_catch_up --context <uuid>                # plan: how many rows
python -m src.cli.supersede_catch_up --context <uuid> --apply --yes  # run the detection
```

- Rows: embedded, live, not resource rows, no candidate, oldest first, at
  most `--limit` (default 200). `--include-unverified` also re-checks rows
  whose candidate has no judge verdict; `--before <ISO-8601>` (UTC when no
  offset) takes only rows created before that instant, and `--after
  <ISO-8601>,<memory id>` resumes past the `resume` line of an earlier run.
- Judge spend: with the judge on, each row may cost one call, counted on the
  workspace's bulk lane, `SUPERSEDE_VERIFY_MAX_BULK_CALLS_PER_DAY` (default
  500, see [Daily judge caps](#supersede-suggestions-and-k-nn-seeding-log-events-issue-2023)),
  a counter apart from live ingest's `SUPERSEDE_VERIFY_MAX_CALLS_PER_DAY`
  (#2510), so a run does not spend the cap ingest needs. The run stops once
  that counter advanced by `--max-judge-calls` (default 50, `stopped
  judge_budget` in the report), so run it early in the UTC day with headroom
  under the bulk cap. Past the bulk cap a pair at 0.85 or above is stored
  unverified and a pair below is skipped, as on ingest.
- Report: `processed`, `detected` (a candidate appeared), `updated` (stored
  again with a new target or verdict), `cleared`, `unchanged`, `failed` (the
  detection failed on the row; see `knn_seeding_failed` in the log),
  `no_vector` (no stored vector for the row), `skipped` (the row changed after
  the plan, or its text or embedding moved after its vector was read),
  `judge_calls` (how far the workspace's bulk judge counter advanced during
  the run, another catch-up run in the workspace included, live ingest not;
  `unknown` when Redis could not be read) and
  `stopped`. With the judge on, a run that cannot read the counter stops
  (`stopped counter_unreadable`) instead of going on without a budget; with
  the judge off it goes on. The report ends with a
  `resume --after <created_at>,<id>` line naming the last row reached (rows
  created in the same instant are not skipped). The INFO event
  `supersede_catch_up_completed` carries the same tally.
- A row whose nearest neighbour is not near enough stays without a candidate
  and is planned again by a run over the same range (nothing records
  "checked"); pass the `resume` line's `--after` to walk on through the
  context. An older memory never takes a newer one as its candidate, so of a
  near-duplicate pair only the newer row ends up with one.

## User-fact mark backfill — Issue #3068

[The user-fact mark](#supersede-suggestions-and-k-nn-seeding-log-events-issue-2023) judges a memory
after it is embedded. Memories embedded before `USER_FACT_MARK_MODE=llm` was set, memories past the
daily cap and memories whose judge call got no answer have no verdict for their text until their
next edit. The one-shot command judges them for one context, in process, through the same
judgement. Inside the API container, from `backend/`:

```bash
python -m src.cli.user_fact_backfill --context <uuid>                            # plan: how many memories
python -m src.cli.user_fact_backfill --context <uuid> --apply --yes              # judge them
python -m src.cli.user_fact_backfill --context <uuid> --apply --yes --reassert   # re-write payloads, judge nothing
```

- **Which memories.** The context's live, embedded memories that are not typed `fact` or `time`,
  not a tool guardrail, not written by a connector, not a resource-indexer row and do not carry the
  erased-author marker, and that have no verdict for their current text (never judged, or judged
  for an earlier text). Newest first. A memory judged "not about the user" for its text, or holding
  a valid mark, is passed over.
- **Pre-checks**, in this order. The command says why it judges nothing:
  - `blocked: the user-fact mark is off on this deployment (USER_FACT_MARK_MODE is not 'llm', or
    the vector store is not Qdrant)`
  - `blocked: this context's workspace was deleted` ([#3098](https://github.com/kagura-ai/memory-cloud/issues/3098))
  - `blocked: user_facts_lane is off for this context`
  - `blocked: this context's user_fact_mark setting is off` ([#3095](https://github.com/kagura-ai/memory-cloud/issues/3095))
  - `blocked: the plan of this context's workspace does not include the user_fact_mark feature
    (USER_FACT_MARK_REQUIRE_PLAN is on)`

  A plan still counts the memories when blocked (a read of Postgres only), so a backfill can be
  sized before the switch is turned on. `--apply` on a blocked context reads no memory, judges
  nothing and exits 1. The judge provider is not pre-checked: the first memory answers
  `no_provider` and the run stops.
- **Bounds.** At most `--limit` memories handed over per run (default 200), one call at a time.
  Calls count on the workspace's bulk daily cap, `USER_FACT_MARK_MAX_BULK_CALLS_PER_DAY` (default
  500), apart from the write-time caps and shared with the
  [daily catch-up of stored turns](#judging-stored-turns); a run that reaches it stops (`stopped cap`), and a run that
  cannot read the counter stops the same way (the `user_fact_mark_cap_reached` or
  `user_fact_mark_counter_failed` line on stderr says which). A memory whose call fails does not
  stop the ones after it, but 5 memories in a row whose call got no answer stop the run
  (`judge_failing`), and so do 3 vector payload writes that failed (`vector_store`). As at write
  time, a call that times out or cannot connect is tried up to three times for one memory, and every
  attempt counts on the cap. To allow more calls for one run, set
  the variable in the environment of the command's own process (for a container, in that exec's
  environment): `USER_FACT_MARK_MAX_BULK_CALLS_PER_DAY=<n> python -m src.cli.user_fact_backfill
  ...`. The counter is the workspace's total for the UTC day, not the run's.
- **Report.** The plan prints `memories read`, `not yet judged` (and `valid marks` with
  `--reassert`) when it read to the end, and `this run judges: <n>` (`this run re-asserts: <n>`).
  The planning pass of an `--apply` stops at `--limit` and prints no totals. An `--apply` prints
  `processed <n> memory(s)` (memories handed over that came back with a result, failed and skipped
  ones included), then `marked`, `unmarked`, `unusable` (the answer was not usable; stored as "not
  about the user"), `reasserted`, `failed` (no answer; the memory stays without a verdict),
  `payload_failed` (the vector point could not be written; the memory stays without a verdict, or
  keeps its mark on a re-assert), `skipped` (the memory changed after it was read, or another
  judgement got there first), `stopped`, `finished` (`yes` when the walk reached the end of the
  memories) and, when not finished, `resume --resume <created_at>,<id>` (the last memory the run
  finished with, or the `--resume` it was given when it finished none; a run without `--resume` that
  finished none prints no resume line, and running it again as it was is the same).
- **`stopped`**: `-` (the run reached `--limit` or the end), `cap`, `no_provider` (no judge provider
  is configured), `mark_off`, `lane_off`, `context_off` (`this context's user_fact_mark setting was
  turned off`) or `plan` (switched off or downgraded during the run),
  `judge_failing`, `vector_store`.
- **Exit codes.** 0: a plan; an `--apply` that ended at `--limit`, at the end of the memories or with
  `stopped cap` (go on with the resume line, or come back after the UTC day turns). 1: an error, an
  `--apply` that was blocked, or one that stopped for any other reason (fix the cause first; stderr
  says what). 2: usage. A script that loops over contexts must not read exit 1 as done.
- **How to continue.** Go on with the printed `--resume` line until a run reports `finished yes` or
  plans nothing. Run once without `--resume` to pick up memories that earlier runs left without a
  verdict (a run without a cursor starts at the newest memory and passes over what holds a
  verdict). After `judge_failing` or `vector_store`, fix the cause and repeat the run with the same
  arguments; if the same memories fail again, go on from the resume line, which lies past them. A
  run that stopped on a memory (the cap, a switch) does not move the cursor past it.
- **`--reassert`** judges nothing: it writes the vector payload `user_fact: true` again for the
  memories that hold a valid mark. It makes no model call and counts on no cap, so pass a larger
  `--limit` or follow the resume line to the end. Use it for a vector point left without the mark
  around a plan downgrade, or after an embedding-model switch. Do not run the backfill while the
  context's embedding model is being switched; run `--reassert` afterwards.
- **What a run reads.** A plain plan reads the text of every candidate memory of the context once,
  50 at a time, so a context of very many long memories takes minutes to plan. An `--apply` plans
  only up to `--limit`; on a context that is mostly judged it still reads the text of the judged
  memories it passes on the way, because "judged for this text" needs the text. `--resume` shortens
  both.
- **Stderr.** At the default level one `user_fact_mark_judged` line per judged memory (memory and
  context ids and the verdict, never text) shows the progress; `--log-level WARNING` keeps the
  warnings only. stdout is the report either way. The INFO event `user_fact_backfill_completed`
  carries the tallies and the cursor, also when the run ended in an exception.
- **What is sent.** The summary and the head of the content of the context's older memories go to
  the judge model, as the mark does for new ones. The operator chooses the contexts, and the
  command does not look at the workspace's state beyond its plan (it also runs for a workspace that
  is suspended or being removed). Run one at a time per context: two runs on one context are
  correct but call the judge twice for the memories both reach.
- **Cost.** Each billed call is a `caller='user_fact_mark'` row in `llm_call_log` with `lane: bulk`
  in `call_metadata`, part of the `user_fact_mark` source of the cost page. Count-only queries:

  ```sql
  -- judge calls per lane and day
  SELECT call_metadata->>'lane' AS lane, date_trunc('day', occurred_at) AS day, count(*)
    FROM llm_call_log WHERE caller = 'user_fact_mark' GROUP BY 1, 2 ORDER BY 2, 1;
  -- the contexts the mark judges: lane on, user_fact_mark auto (ids only)
  SELECT context_id FROM context_search_configs
   WHERE user_facts_lane IS TRUE AND user_fact_mark = 'auto';
  ```

## Orphaned vectors — Issue #1798

Postgres is the system of record; the vector store follows it. Every write
commits the row first and touches the vector afterwards, best-effort. A point
whose row is gone is never returned — recall hydrates hits from live rows — but
it takes a candidate slot and makes the point count useless as an integrity
check.

Two things keep the two stores in step:

- **Deleting a context removes its points**, from every `kagura_memories*`
  collection, right after the soft-delete commits (`merge_contexts` with
  `delete_source` included). Until v0.88.0 the points were kept, and nothing
  removed them later. A vector-store outage does not fail the delete; it logs
  `context_points_delete_failed` and the sweep below picks the points up.
- **An orphan sweep** runs daily at 04:30 UTC. It deletes a memory point whose
  row is gone or was soft-deleted more than an hour ago, and a resource point
  whose context is. It never deletes a point whose memory row is live, and it
  keeps every resource point of a live context — with two exceptions, both
  about a live resource-document memory, whose own point is the resource
  point: a summary point under the memory's id, and a content chunk point of
  the memory. Sleep Maintenance wrote such "label" points before v0.111.0
  ([#2065](https://github.com/kagura-ai/memory-cloud/issues/2065)); chunk
  points of such a memory are ones written before the resource indexer took
  the row over, holding text it no longer has
  ([#2101](https://github.com/kagura-ai/memory-cloud/issues/2101)). Set
  `ORPHAN_VECTOR_SWEEP_ENABLED=false` to turn the scheduled run off.

`forget` deletes its points right after its commit only when no point writer
is mid-transaction ([#2201](https://github.com/kagura-ai/memory-cloud/issues/2201)).
The resource indexer is one: it holds the point-writer lock from the first
upsert of a batch to that batch's commit (up to 100 events, embedded one by
one), so on a deployment with resource ingest a `forget` that runs while a
batch is running is deferred — that is the normal case there, not an
exception. A merge, a Sleep or session rollback and an admin restore hold the
lock the same way while they write. A deferred delete (also one that hits a
stalled vector store) logs `forget_point_delete_deferred`; the point is
queued in the `deferred_point_deletes` table by the same transaction that
deleted the memory. A drain job retries the queue every
`DEFERRED_POINT_DRAIN_INTERVAL_SECONDS` (default 300; 0 turns it off) and
waits up to `DEFERRED_POINT_DRAIN_WAIT_SECONDS` (default 30; 0 does not wait)
for the writers, so the point goes within minutes without the daily sweep,
with `ORPHAN_VECTOR_SWEEP_ENABLED=false` as well
([#2476](https://github.com/kagura-ai/memory-cloud/issues/2476)). Its log
lines are `deferred_point_deletes_drained`,
`deferred_point_deletes_writers_busy` (the writers outlasted the wait; the next
run retries), `deferred_point_deletes_failed` (a vector-store error; the
rows stay) and `deferred_point_deletes_task_failed` (the run itself raised —
for example the new code started before migration f21 was applied, when
`forget` fails as well because it writes to the table);
`deferred_point_deletes_backlog_old` warns when a queued point is older than a
day. While the drain waits, new writers queue behind it, so lower
the wait (e.g. to 5) where an indexer or merge stall of that length matters.
Once it holds the lock, a run takes at most 1000 points (fewest failed
attempts first, then oldest) and spends at most 15 seconds on the vector store;
what it does not finish stays queued for the next run.
Until the point goes it is not a recall hit, but it takes a candidate slot and
counts in `confidence`. The sweep stays the backstop for a point an embedding
task wrote after the forget. Apply the `f21_2476_deferred_point_deletes`
migration before starting this version: `forget` writes to the table.
`POST /api/v1/memory/forget-bulk` and the memories a `rollback_session` forgets
take the same path: their points are queued with the delete, removed only
after the commit, and deferred the same way
([#2480](https://github.com/kagura-ai/memory-cloud/issues/2480)). So do the
memories Sleep merges away: a run whose commit fails leaves them with their
points ([#2565](https://github.com/kagura-ai/memory-cloud/issues/2565)). Since
[#3021](https://github.com/kagura-ai/memory-cloud/issues/3021) neither Sleep
consolidation nor the legacy consolidation task (`SLEEP_ENABLED=false`)
archives or deletes a memory.

The resource indexer cleans up after itself as well. When a new version of a
document replaces the old one, the indexer deletes the old row. Once the
batch commits, it also deletes that row's points: the old version's resource
point, and, for a row first written by `remember(external_id=...)`, the
point under the row's own id and its content chunks. A delete event for one
version removes that version's resource point the same way. If the batch rolls
back, the rows come back and keep their points. A crash between the commit and
these deletes, or a point writer that is still open at that moment, leaves
points without a row, and the sweep removes them
([#2248](https://github.com/kagura-ai/memory-cloud/issues/2248)). The version
point deletes hold the point-writer lock, and every new writer waits behind
them, so they get at most 2 seconds together; a stalled vector store leaves the
rest to the sweep and logs `old_version_point_drain_timed_out` with the points
deleted and left ([#2478](https://github.com/kagura-ai/memory-cloud/issues/2478)).

These deletes skip a point that another live row still names. Only one live
context can serve a resource (`contexts.resource_id` is unique among live
contexts), and a resource point carries one `context_id`, which recall filters
on. A context that is unpublished or changes its `resource_id` keeps its rows,
and they keep naming their points. If another context then takes the resource
and indexes the same version, the point is rewritten for that context, and the
first context's copy of the document can no longer be recalled. The sweep judges
a resource point by the context in its payload, so it removes that point once
that context has no row for it, even if the first context's row still names it.
Serving one resource from several contexts at once would need per-context point
ids.

The scheduled run refuses to delete more than half of the points it scanned
and logs `orphan_vector_sweep_refused` instead: that is what a sweep pointed
at the wrong database looks like. A deployment that deleted large contexts
before v0.88.0 can be in that state legitimately, so **run the command once
after upgrading**, where the API runs (e.g. inside the API container):

```bash
python -m src.cli.sweep_orphan_vectors                 # plan: counts per collection, deletes nothing
python -m src.cli.sweep_orphan_vectors --apply --yes   # delete the orphans
```

The plan lists each collection with its point count and the orphans by reason
(no row, soft-deleted, context gone, document gone, label, chunk), next to the number of live embedded
memories — if the orphans are most of the store, check that `DATABASE_URL`
and `QDRANT_URL` belong to the same deployment before applying. `--apply`
scans again and looks every orphan up a second time before deleting it, then
prints the points left next to the live embedded memories. The two match on a
deployment without resource points, unless an embedding migration still holds a
context's points in its source collection (`migrate_context_embedding
--purge-source` removes those). A second
run reports 0 orphans. `--grace-hours` changes the one-hour grace period.

The sweep assumes this deployment's Postgres owns every point in the
`kagura_memories*` collections. If a second deployment (staging, an evaluation
stack) writes to the same Qdrant under the same collection names, its points
have no row here and would be deleted: set `ORPHAN_VECTOR_SWEEP_ENABLED=false`
on both and do not run the command.

A merge or a Sleep rollback that is still writing points makes the delete pass
wait, up to 30 seconds before each batch; past that the pass stops, keeps what
it has already deleted, and the next run takes the rest. The command then
prints what it deleted (if anything) and what is left, then the error, and
exits non-zero. Only one API
process per deployment runs the scheduled sweep.

The sweep reads Postgres one page of points at a time and ends its
transaction after each page, so a long scan is not cut short by
`idle_in_transaction_session_timeout`.

### Files left in contexts deleted before v0.101 — Issue #1966

Until #1960 (v0.101.0) deleting a context left its files live: hidden from
every listing and from the storage page, but still counted by the upload
quota (`workspace_storage_usage` and the Redis counter). The capacity lock and
the downgrade eligibility (#1961) never counted them, so such a workspace could
downgrade to Free and then have every upload refused with no lock to explain
it. Since #1966 the Redis counter reseeds from the same definition the lock
uses (committed files in live contexts or workspace-scoped), and the leftover
rows are cleared once with a one-shot command:

```bash
python -m src.cli.backfill_deleted_context_files                # plan: one line per deleted context, changes nothing
python -m src.cli.backfill_deleted_context_files --apply --yes  # contexts inside the file restore window
python -m src.cli.backfill_deleted_context_files --apply --include-past-window   # the rest (permanent, see below)
```

The command runs one context per transaction, rewrites that workspace's Redis
counter from the shared definition right after the commit
(`storage_quota_counter_reseeded`), and logs `deleted_context_files_backfilled`
per context (files, uploaded bytes, released bytes). A second run finds
nothing; a context restored, or deleted again, between the plan and its turn
is skipped. `--workspace <id>` limits a run to one workspace.

The files are stamped with their context's own `deleted_at`. For a context
deleted inside the file restore window (6 days) `restore_context` brings them
back with the context, like any deletion since #1960. For a context deleted
earlier — most of what this command finds — the plan prints `past window`:
those files cannot be restored and the nightly file GC removes their objects
on its next run. **That deletion is permanent**, so those contexts are skipped
unless `--include-past-window` is given. Until then such a context can still
be restored with its files; run the plan, read the warning, and keep the
backups' retention in mind before `--apply --include-past-window`.

### Erasures run before v0.124.0 — Issues #2243 and #2268

**Run this once after upgrading to v0.124.0** if any account was erased on
v0.113.0 through v0.123.x (do not run it on v0.123.0: the v0.124.0 run walks
double-erasure chains, stores the right bound and repairs failed requests,
see below; a run on v0.125.0 or later also pseudonymizes audit rows a failed
audit-log step left, #2287 — run it once on v0.125.0 before the next
erasure, whatever the earlier runs found; a run on v0.128.0 or later also
rewrites the erased member's email / sub on other actors' audit rows that
name them, #2298, and clears the IP and user agent on their own audit rows,
#2345 — run it once on v0.128.0 too; see
`docs/ops/erasure-runbook.md` §2.5). An erasure on those versions could leave the erased
member's `details` on memories other members authored: in the revision log
(the prior of the next `details` edit after theirs, #2235, fixed in v0.121.0;
erasures on v0.113.0 through v0.120.x) and as the memory's live value where
they made the newest `details` edit (#2244, fixed in v0.123.0). Erasures
before v0.113.0 had no revision log, and erasures from v0.123.0 on do all of
this as they run. Run `--apply` off-peak: each request holds the erased
member's memories locked until its commit, and patches the vector store after
each request's commit; a patch that fails re-queues the memory for embedding.
Plan first, then apply:

```bash
# inside the API container / venv, from backend/
python -m src.cli.reprocess_erasures --all                # dry run: one line per erasure with changes, writes nothing
python -m src.cli.reprocess_erasures --all --apply --yes  # write; --request <uuid> narrows the run to one erasure
```

The command reads the erasure requests that ran in Postgres — the completed
ones, and the `failed` ones whose Postgres step had committed — and uses the
pseudonym each one stores, except for a request that failed after the Postgres
step on a version before v0.124.0, whose row still stores the account id: the
pseudonym is derived with the deployment's salt (the erasure's own
derivation) and the row is repaired. Two kinds of completed request are
skipped and listed (the id itself is never printed): one the erasure sweep
marked complete without running it because the user row was already gone
(`never ran`; it stores the raw account id, or from v0.125.0 its pseudonym),
and one finalized before v0.58.1 that stores the raw account id (`stores the
account id`, which predates the revision log anyway). A request that failed
before its Postgres step erased nothing and is not listed (from #3222 its row
is pseudonymized with the account's own erasure, below). A value another erased member wrote is never put back: the walk goes
back past every erased member's edits to the last value a surviving member
wrote, so the result is the same whichever of two such erasures is processed
first. For each request, in one transaction:

1. where the erased member's `details` keys are live on a memory someone
   else authored, each goes back to the value it had before their write, or
   is removed when it had none — a new version with one revision row
   (`writer: erasure`, its prior the overwritten value without their keys);
   the memory's vector payload (`location`) is patched right after the
   commit;
2. their `details` are removed from every revision prior that still holds
   them. On memories they authored (scrubbed by the erasure), only revision
   rows that existed when the erasure locked them are touched (the summary's
   `memory_scrub_at`, stored since v0.124.0; for an older request its
   completion time) — what other members wrote there since stays as it is.

From v0.129.0 (#2275) both steps work per top-level `details` key on memories
other members authored: a key whose value the erased member introduced goes
back even where a later member's edit carried it unchanged, a key a later
member rewrote stays, a key the erased member removed stays removed, and only
their keys leave each prior (the authored memories still lose `details`
whole). Erasures on v0.129.0 or later do this as they run. For an erasure
before v0.129.0 the state the member wrote was stripped whole, so a key they
wrote that a later member's edit shows above it cannot be told from that
member's own: the plan prints `details keys ambiguous  <request id>  N key(s)
kept (stripped history, see runbook)` and nothing is applied for those keys.
After upgrading to v0.129.0, run the plan (`--all`, no `--apply`) once to read
these counts; a non-zero count is the input to a follow-up decision, not
something to apply.
`--revert-ambiguous` (#2389, opt-in) is that decision's switch: those live
keys are then removed — the value to go back to is in the stripped state, so
each is handled like a key whose value an earlier erasure removed — by the
same restore (a new version and one `writer='erasure'` row whose prior lists
the key's digest). The plan prints `would remove ambiguous details keys
<request id>  N key(s)`, the apply `removed ambiguous details keys …`, and the
audit row counts `details_keys_ambiguous_reverted`; a second run finds
nothing. The key leaves the live value and, like the erased member's keys,
every older revision prior that carried that value (counted in
`details_stripped`, its digest listed), so a rebuilt version no
longer shows it and counts it in `partially_unavailable_fields`. The live
erasure never removes them.

**Requests that failed after the Postgres step.** From v0.124.0, a request
whose payload, audit-log, Redis, audit-row or finalize step fails after the
Postgres step committed ends `failed` with `failure_reason` set to
`after_postgres_commit: <step>: <exception class>` (no exception text, which
can name the account); the member is erased in Postgres and their user row is
gone, so the request row is pseudonymized like a completed one (account id,
request IP and user agent replaced or cleared). On earlier versions such a row
kept the account id and the exception text. The command lists it as `would
repair` in the plan and `repaired` on `--apply`: the derived pseudonym is
stored, the request metadata cleared and `failure_reason` replaced by the
marker, in the same transaction as the request's restore and strip. When the
request's summary counts memory or revision rows it pseudonymized but none
carries the derived pseudonym (the salt is not the one the erasure used), the
row is skipped and left as it is; when it counts none, the row is repaired
anyway. Such a request has no completion time (`-` in the report); its strip
on the memories the member authored is bounded at its `started_at` plus one
hour (the sweep's own cutoff for a crashed run), so revision history other
members wrote there within that hour is stripped and marked too, and later
history stays. The marker's step is one of `payloads`, `redis`, `audit_row`
and `finalize` (and `audit_logs` on a request that failed on v0.124.x), or
`interrupted: sweep` (below).
Steps after the Postgres step that never ran are not re-run, except the
audit-log one (below).

**Requests interrupted after the Postgres step — Issue #2286.** A process
that dies after the Postgres step committed (a restart, an out-of-memory
kill, a cancelled task) runs no failure handler: the request stays
`in_progress` with the account id. From v0.125.0 the Postgres step writes its
summary (`postgres`, with `memory_scrub_at`) on the request row in its own
transaction, so the hourly erasure sweep, which picks the request up again
after an hour and finds the user row gone, can tell such a run from one that
never started. A request whose Postgres step committed ends `failed` with
`failure_reason` set to `after_postgres_commit: interrupted: sweep`, is
pseudonymized like any request that failed after its Postgres step, and keeps
the Postgres counts; the member's Redis state (sessions, rate limits, security
notices) is cleared then, best-effort. From v0.129.0 (#2363) the sweep also
repeats the second delete of the member's points that follows the commit (the
run may have died before it; counts in `qdrant_after_commit`, a failure in
`qdrant_after_commit_failed`); it skips it for a sub that signed up again.
From v0.128.0 (#2302) the sweep then
patches the vector payloads of the memories whose `details` the run put back
(found from the restore's own `memory_revisions` rows), as the run would have,
and records the counts in `deleted_data_summary.postgres.details_payload_*`; a
patch that fails re-queues the memory for embedding. The command processes the
request like any request that ran (nothing is expected to change: the restore
and strip ran in the Postgres step), and when the summary has no
`details_payload_synced` key (the sweep's own patch was interrupted, or the
row was closed before v0.128.0) it runs that patch once and records the counts
(`would resync payloads <request id> <n> memory(ies)` in the plan). The same
backstop covers any request marked `after_postgres_commit:` without that key,
such as a run that failed inside its own payload step. Not done
on this path: the `account_erasure` audit row and the completion email. The
sweep decides from the `postgres` summary, not from the user lookup (#2302):
if the member signed up again with the same identity before the sweep reached
the row, the request is closed the same way, the new account is never touched
and its Redis state is kept (`erasure_sweep_subject_reregistered`), and the
closed row no longer blocks a new erasure request of the new account. A request the sweep finds with no
`postgres` in its summary never ran: it is marked `complete` with the note
`user_row_already_absent` as before, and from v0.125.0 its account id, request
IP and user agent are replaced or cleared too (the summary then also carries
`"pseudonymized": true`). A request interrupted after its Postgres step on
v0.124.x or earlier has no `postgres` summary (it was written only after the
commit then), so the sweep marks it that way (`never ran`). Such a member is
still counted among the erased members, so a later erasure never puts their
value back: by the stored pseudonym when the row was closed on v0.125.0 or
later, by the pseudonym derived from the stored account id when it was closed
before. The command restores and strips nothing for these rows (still `never
ran`). On v0.124.x the audit-log step ran after the Postgres commit, so such a
run may also have left the member's audit rows with their account id and
email: the command finds those rows by the request's pseudonym as below and
pseudonymizes them — the plan lists `would pseudonymize audit rows <request
id> <n> row(s)` next to the `never ran` line. A row closed before v0.125.0
stores the account id; from v0.128.0 (#2302) the command repairs it by default
under `--apply`: the plan lists `would pseudonymize note row <request id>`, and
the row gets the pseudonym derived from the account id (the value the
erased-members set already used), its request IP and user agent cleared,
`initiated_by` replaced when it was the member's own id (an admin's id stays
until that admin is erased, Issue #3214 below)
and `"pseudonymized": true` in its summary; its audit residue is handled by
that pseudonym in the same transaction (with the #2298 / #2345 sweeps of
other members' rows naming the member and of request metadata), and the vector payloads of memories an
erasure restored under it (a run interrupted on v0.124.x ends up as such a
row) are patched once after the commit. Status and completion time stay, and
the account id is never printed.

**Audit rows left by a failed audit-log step — Issue #2287.** From v0.125.0
the pseudonymization of the member's own audit rows (`audit_logs.user_id`,
their email in `user_email` and `resource`) is part of the Postgres step: it
runs in the same transaction, so it cannot fail after the commit — a failure
rolls the whole step back, the user row stays, and the request ends `failed`
with its ids, retryable by a new request. Its count moved into the summary's
`postgres` object (`postgres.audit_logs_pseudonymized`). On v0.124.x and
earlier it ran after the commit, and a request whose audit-log step failed
left the member's audit rows with their account id and email. The command
pseudonymizes them, in the request's transaction, for any request in scope:
the rows are found by the pseudonym (an `audit_logs.user_id` no user row has,
whose pseudonym with the deployment's salt is the request's), and the email
by the request's email hash (those rows' `user_email` values whose sha256 is
the `user_email_hash` of one of the account's requests — two when the
account was erased, re-created with the same id under another email and
erased again; the rows are then handled once, under the older request). The plan lists `would
pseudonymize audit rows <request id> <n> row(s)`, the apply report
`pseudonymized audit rows …`. When no row carries the email the request was
made under, the account id is replaced and `user_email` left as it is (before
v0.134.0 the report added `email not recovered`). From v0.134.0 (#2359) the
addresses come from the account's address history instead — see "Which
address, and when" below. An account id that belongs to a user
again (re-registered) is never matched — also when it gets its user row
while the command runs: its rows may be the new account's, so they are kept and the plan prints `audit <request id> rows kept: the account
id is in use again`. With a salt other than the erasure's, nothing matches
and the rows stay. Rows where another member (an admin) acted on the erased
member are not the member's own rows and are not touched, here as during the
erasure. A second run finds nothing: the pseudonymized rows match no request.

**Which address, and when — Issue #2359 (v0.134.0).** An erasure and
`reprocess_erasures` used to match the member's address on other actors'
audit rows at any time: rows of another account that held the same address
before or after were rewritten too, and addresses the member had before an
email change stayed raw. The holdings are now rebuilt from existing data, no
migration: the member's `oauth_user_email_synced` audit rows (the HMACs of
the old and the new address under `AUDIT_HMAC_KEY`, kept by erasure) give
each address's holding, from the account's creation (live erasure) or its
first audit row (re-run) to the erasure; the older addresses' plaintext is
recovered from the table by HMAC. The live erasure looks for it among the
member's own audit rows first (by the `user_id` index) and streams the
distinct values of the whole `audit_logs` table only for an older address
none of them names — inside the erasure's Postgres transaction, so on a
large table such an erasure holds its locks longer; members who never
changed their email are not affected. The re-run streams the table once per
run. A row naming an address is rewritten only
inside the member's holding and outside every interval another account is
known to have held it (an instant both share goes to the other account).
The member's own rows (by account id) get each address inside the member's
holding whatever another holder's estimated interval says (outside it, an
address on such a row may be an admin's who got it later and acted on the
member). The erasure summary adds `postgres.audit_mentions_kept` and
`postgres.audit_addresses_not_recovered`; the re-run prints
`audit mentions <request id> <n> row(s) kept: …` and
`audit addresses <request id> <n> address holding(s) not recovered …` —
counts only. Both are left raw on purpose (fail closed): an earlier address
whose HMAC matches no value in the table (no row names it any more, or
`AUDIT_HMAC_KEY` changed since the sync — the count then rises on a second
run, after the first one pseudonymized the rows), a holding with no known
start or end, rows where another account held the address too, and in a
re-run the rows naming the first address before the account's first audit
row (it may not have been the member's yet). Rows an
erasure or a re-run before v0.134.0 rewrote by address without a time bound
cannot be told apart any more and stay as they are. After upgrading, run
`reprocess_erasures --all` (plan) and then `--all --apply --yes` once.

**The initiator of another member's erasure request — Issue #3214.** An
admin's erasure also writes the admin's pseudonym in
`erasure_requests.initiated_by` of every request the admin filed for another
member, in any status (counted as
`postgres.erasure_request_initiators_pseudonymized`), so
`GET /api/v1/admin/erasure-requests` no longer shows an erased admin's raw
id there. No migration. Admins erased before the upgrade are still named raw:
run `reprocess_erasures --all` (plan: `would pseudonymize erasure request
initiators <admin's request id> <n> row(s)`, counted on the admin's request)
and then `--all --apply --yes` once; an id that belongs to an account again
is left. Do it before rotating `AUDIT_PSEUDO_SALT`: the re-key cannot derive
the pseudonym of a raw id. Rolling back is safe; the previous release just
does not rewrite the column in new erasures.

**A member's earlier erasure requests — Issue #3222.** When an account's
erasure completes, its earlier requests that were cancelled or failed before
the Postgres step are pseudonymized in the same transaction, under the same
id-ordered lock as #3214: `user_id` becomes the pseudonym, a self-service
`initiated_by` too (an admin's id stays), the IP and the user agent are
cleared, and the salt's fingerprint is merged into the summary; status,
times and the retry block stay, and `failure_reason` keeps only its
structured part: a billing, workspace-transfer or lock-conflict reason stays,
a vector-store reason keeps its prefix and attempt count, and any other text
(an exception text, which can name the account) becomes `reason removed at
the account's erasure` (`failure_kind` `other`) (counted as
`postgres.earlier_erasure_requests_pseudonymized`). A request that failed
after its Postgres step, and one still open, are left to their own writers
(a self-service filing that raced the erasure stays `pending` until its token
expires; the sweep that cancels it pseudonymizes it).
No migration, no new setting. Accounts erased before the upgrade keep the raw
id on those rows: run `reprocess_erasures --all` (plan: `would pseudonymize
earlier erasure requests <completed request id> <n> row(s)`) and then
`--all --apply --yes` once; an id that belongs to an account again is left.
Do it before rotating `AUDIT_PSEUDO_SALT` (the re-key moves the rewritten
rows with the account's other values, but cannot derive the pseudonym of a
raw id). Rolling back is safe; the previous release just does not rewrite
those rows in new erasures.

**A vector-store outage at the first step — Issue #2282.** The erasure's
first step deletes the member's vectors (Qdrant, or LanceDB on Kagura Lite).
When it fails (connection, timeout or API error), nothing has been erased in
Postgres and the user row is still there. Some vectors may be gone: the delete
runs collection by collection, and a re-run deletes the rest. Before v0.125.0 the request then ended `failed`
and needed a new request. From v0.125.0 it goes back to `cooling_off` with
`scheduled_for` 15 minutes later and the attempt count in
`deleted_data_summary.retry` (counts, the step, the exception class and the
time — no account id, no error text); the first hourly erasure sweep after
that time runs it again, so the effective gap is up to an hour. After 4 attempts (the
first run included, roughly three to four hours of outage) the request ends
`failed` with `failure_reason` starting `vector_store_unavailable after 4
attempts:` and keeps its ids; create a new request once the vector store is
back. Any other error at that step (a configuration error building the
client, say) fails the request at once, as before. From v0.134.0 (#2418) the
workspace and Postgres steps take the subject's workspace rows without
waiting (the erasure holds the subject's `users` row, which the subject's own
workspace delete updates after locking the workspace). A lock lost to a short
holder (a memory create locks its workspace row until it commits) is tried
again for up to 0.75 s; one still busy rolls the
workspace and Postgres steps back (one transaction from v0.134.2: no
hand-over stays committed) and reschedules the request the same way, on the same attempt
budget (`retry.step` `workspaces` / `postgres`, `error_class`
`LockNotAvailable` / `DeadlockDetected`). From v0.162.0 (#2803) the
workspace step first clears the subject from the accounts it invited
(`users.admitted_by_user_id`), taking their `users` rows the same way: an
invitee row another transaction holds (a referral redeem, a sign-in
updating that account) reschedules at `workspaces` too, and the admin user
delete answers 409. After the last attempt it ends
`failed` with `failure_reason` starting `lock_conflict after 4 attempts:`. An admin force-erase that
hits the outage answers 503 `ERASURE-007` with `request_id` and
`scheduled_for` in `details`; the request is kept and the sweep runs it, so
do not retry the call (a second one answers 409 while the request waits), and
the member cannot cancel it. From v0.165.0 (#2834)
`GET /api/v1/admin/erasure-requests/{request_id}` shows where such a request
stands: its `status`, `scheduled_for`, the `retry` block and, once it failed,
its `failure_kind` ([Erasure requests](api-reference.md#erasure-requests)).
A member whose self-service request is waiting
can still cancel it on the account page; memories whose points were already
deleted then stay out of search results until they are re-embedded. From
v0.128.0 (#2304) the service re-queues them itself: when a request that
already spent an attempt at this step is cancelled, or fails after its fourth
attempt, every live memory the member authored that is embedded or being
embedded goes back to `pending` (count and time in
`deleted_data_summary.retry.embeddings_requeued` / `requeued_at`; one
embedding call per memory, worked off by the embedding sweep at its usual
rate, older rows first; a batch waits at most 5 seconds for a row lock, then
the re-queue stops and logs `erasure_embeddings_requeue_failed`). From
v0.129.0 (#2358) a request whose vector delete succeeded but that then failed
before the Postgres commit (a workspace-transfer error, an error inside the
Postgres step), and a retried request that fails for another reason (a
billing contract that started while it waited, a configuration error at this
step), re-queue them the same way once the `failed` row is written; its
`retry.attempts` is 0 when this step never failed, and an admin force-erase
does it before answering 409. A failure after the Postgres commit re-queues
nothing (the memories are the pseudonym's). From v0.129.0 (#2363) the
erasure's Postgres step also takes all of the member's surviving memories
out of the queue (including rows already `success`, #2393): they end `failed` with `embedding_error` starting
`erased_author:` and their retry budget spent, so the embedding sweep does
not recreate their points under the pseudonym (count in the summary's
`postgres.memories_embedding_dequeued`, which since #2393 equals the
survivor count, `memories_scrubbed`), and an embedding run already in
flight that writes after the vector delete removes its own point
(`embedding_points_removed_after_lost_claim`). A point a run wrote between
the vector delete and the Postgres step's row locks is removed by a second
delete of the member's points right after the commit (best-effort: counts in
the summary's `qdrant_after_commit`; a failure is logged as
`erasure_late_points_delete_failed` and recorded as
`qdrant_after_commit_failed`, and the request still completes; the sweep's
close of an interrupted request repeats this delete and records it the same
way on its `failed` row). The
`embedding_unsearchable_backlog` warning counts them as `erased`, not as a
provider problem, and they alone do not raise it. No automatic retry takes
them again: the admin retry-failed endpoint or an embedding-model switch of
their context brings them back, embedded under the pseudonym with no
`details`. Not covered: a request that
failed at this step before v0.125.0, one cancelled by SQL, one that failed
before the Postgres commit before v0.129.0, and a re-queue that failed; the
runbook's manual retry section shows how to re-queue those. A cancel that races the sweep's claim answers 409 and the
erasure runs. The logs are `erasure_retry_scheduled` (request id, attempt,
retry time, exception class) and, from the sweep, `erasure_sweep_retry_scheduled`.
Nothing changes for the `reprocess_erasures` command: a rescheduled request
has not run.

**Erasure rollout for #2393.** Keep erasure execution (including admin
force-erasure) and `reprocess_erasures` paused while old and new API,
scheduler or CLI processes coexist. Drain the old processes before
resuming these jobs. New erasure revisions store `details_restored_from`,
a map from key digests to restoration versions, so later erasures replay
each key from its own origin; key names, values and account ids are not
added to this metadata. New code reads legacy rows without the map using
the existing scalar `restored_from`. Older code ignores the map and can
misattribute a restored value, so do not roll erasure executors back after
new-format rows are written. No schema migration is required.

**Erasure rollout for #2389.** The same pause applies. New erasure revisions
store the `details` key digests in `erased_details_keys` and as the keys of
`details_restored_from` salted with the memory id (`sha256(memory id + NUL +
key)`), so one table of short key names no longer reverses every memory's
list. Rows written before keep the unsalted digests; nothing re-hashes them,
and new code matches a key by both spellings. Older code cannot match a
salted digest (it would read an erased key as a removal and miss a key's own
restore version, so its result could depend on the erasure order): drain the
old processes before resuming erasure execution and `reprocess_erasures`, and
do not roll erasure executors back after salted rows are written. No schema
migration is required.

All surviving authored rows now receive the erased-author terminal marker,
including a row an earlier embedding run had already completed. An old run
that writes after the erasure cannot use the normal success re-queue to
bypass the author change. Explicit admin retry or a context embedding-model
switch still rebuilds scrubbed rows under the pseudonym; stale-run cleanup
retains the shared-resource-point checks. A context merge (`merge_contexts`)
copies these rows still `failed` with the marker, an admin context restore
brings them back still `failed` with the marker, and a later erasure that
restores their `details` leaves them there, so none of these hands them back
to the embedding sweep. Survivors of an erasure before v0.129.0 carry no
marker (they stayed `success` with no point); a merge or a context restore
re-queues those, as before.

A restore whose value equals the live value still writes its version and
`erasure` revision row: that row records which member each key's value
belongs to, which a later erasure of another member reads, so the result
does not depend on the order of the erasures. The `details_restored` and
`details_keys_reverted` counts (and `reprocess_erasures` plan/apply output)
include these restores.

**Before `--apply`, read the `failure_reason` of every `would repair`
request** directly in the database (`SELECT id, failure_reason FROM
erasure_requests WHERE id = '<request id>'`) and keep a note of it: it is the
only record of which step failed, and the repair replaces it (the old text
can name the account, so it is not kept).

A request that changed gets one `account_erasure_reprocess` audit row (counts
— the audit rows pseudonymized among them — and the request id, under the pseudonyms of its `account_erasure` row).
The dry run writes and locks nothing and makes no vector-store call, and its
report prints request ids and counts, never values. It previews each request
on its own: where two erased members edited the same memory, applying the
first can uncover a restore for the second that the plan did not count — the
apply report and the audit rows list it, and a plan afterwards shows 0. A
second `--apply` changes nothing. A payload patch that fails does not fail the
run: the memory is re-queued for embedding, and the embedding sweep rewrites
its payload from the restored row within about a minute — until then its
point may still carry the erased member's `location`. A restored memory whose
embedding had not succeeded is re-queued in the transaction and its point, if
it has one, patched too. The apply report prints, per request, the patches
done, skipped (tombstone, a point another memory shares, a memory edited
since) and re-queued. An error stops the run with exit code 1; the requests
before it stay done (each is logged to stderr as `erasure_reprocessed` and has
its audit row) and a re-run picks up the rest.

Two changes reach erasures that run from v0.123.0 on, too:

- **A session rollback the erased member requested no longer counts as their
  `details` edit.** The rollback put back someone else's value, so the prior
  of the next edit over it stays (earlier versions stripped it). The value of
  a session the rollback undid is attributed to whoever wrote it, the same
  way.
- **A value a member erased earlier is never put back.** Until this command
  has run, a revision prior may still hold such a value (the #2235 leftover).
  From v0.124.0 a new erasure goes back past it to the last value a surviving
  member wrote (on v0.123.0 the `details` became empty instead); the leftover
  stays in that prior until the command's run for the earlier member strips
  it. Run the command soon after the upgrade, before relying on the revision
  history of memories that members erased on v0.113.0 through v0.120.x had
  edited.

Time memories (`type: time`) and erasure — Issue #2266:

- **Erasures of a member who authored a time memory failed before v0.124.0.**
  The erasure emptied the memory's `details`, which a time memory must not
  have (its trigger window is required), so the request ended `failed` with
  `valid_trigger_window_format` in its `failure_reason` — after the member's
  vectors had been deleted. To find them, list the erasure requests with
  `status = 'failed'` whose `failure_reason` contains
  `valid_trigger_window_format`. After the upgrade, create a new erasure
  request for each such account (the member's self-service request, or an
  admin force-erase): it completes, and its first step finds no vectors left.
- **What a time memory keeps.** On a time memory the erased member authored,
  `details` keeps only the trigger's window (`year` / `month` / `day` /
  `hour` / `minute` / `from` / `until`); the trigger's `text`, the location
  and every other key are removed. On a time memory another member authored
  whose `details` keys go back to earlier values, a `trigger` among those
  keys goes back to the earlier trigger (normalized if it was written before
  the memory became a time memory); where there was none, or it is
  unavailable, the memory's current window is merged in, without its
  `text`.
- **Vector payloads after the commit.** The erasure patches restored
  memories' payloads after its Postgres commit. A patch that fails re-queues
  the memory for embedding; the erasure summary counts it under
  `details_payload_requeued_after_error`. A memory whose re-queue failed too
  is counted under `details_payload_requeue_failed` and logged
  (`erasure_details_payload_requeue_failed`, with its memory id): re-queue it
  by hand (set its `embedding_status` to `pending`).

### Restoring a deleted context — Issue #1804

Deleting a context soft-deletes it and its memories, and removes their points.
The rows stay in Postgres until the tombstone purge
(`CLEANUP_DELETED_MEMORIES_RETENTION_DAYS`, default 30 days, counted from the
deletion), and a context can be restored from them within that window:

```bash
python -m src.cli.restore_context <context-id>                 # plan: what would come back, changes nothing
python -m src.cli.restore_context <context-id> --apply --yes   # restore
python -m src.cli.restore_context <context-id> --name notes-2 --apply   # under another name
```

or, as a system admin, `POST /api/v1/admin/contexts/{context_id}/restore` with
`{"dry_run": false}` (`dry_run` defaults to `true`; `new_name` restores under
another name). The restore is recorded in the audit log (`context_restore`),
under the admin for the endpoint and under `--actor` for the command (default
`cli:<OS user>`).

To find the id, `GET /api/v1/admin/contexts/deleted` (#2833) lists the
soft-deleted contexts of live workspaces, newest deletion first, with optional
`workspace_id`, `created_by` and `deleted_by` filters. Each row has the
context's id and name, its workspace, who created and deleted it,
`deleted_memories` (the rows a restore still has; `0` after the purge) and
two flags, `name_taken` and `resource_taken`: with both false the dry run
answers `200`, with either true `409` (`name_taken` is solved with `new_name`).
See [Deleted contexts](api-reference.md#deleted-contexts).

**What comes back.** The context row, and the memories its deletion
soft-deleted: they are live again and marked `pending`, and the embedding sweep
rebuilds their vectors — about 2,400 memories an hour. Until a memory is
re-embedded, recall does not find it. The context's search settings were never
deleted and still apply.

Documents a resource or a connector ingested come back too, and the sweep
rebuilds each one's vector as the indexer wrote it, not from the memory's
summary (which is only the label `[resource] doc vN`): the stored document is
projected again through the resource's latest schema, its text is embedded, and
the point is written under the document's own point id with its facets and
sortable fields. Recall, `forget` and the next version of the document treat it
as they did before the deletion, and nothing has to be ingested again. A schema
published while the context was deleted applies to the rebuilt vectors, as it
would to a re-index.

**What does not come back.**

- Memories the purge already removed. After the retention window the context
  comes back empty — the dry run shows the count before you apply.
- Memories forgotten before the deletion, and memories Sleep merged (or archived, before v0.185.0).
  They were already deleted when the context was; the dry run lists them as
  "stay deleted".
- The context's neural edges (deleted outright and not restored; Sleep edge discovery and recall-time association learning add edges again where they are switched on),
  its entries in members' context restrictions (`allowed_context_ids` — grant
  them again), and the resource tokens revoked with it.
- The vector of an ingested document the sweep cannot rebuild from its row: the
  resource has no schema left, or the memory's content was edited into
  something that is not a JSON document. The memory is live but ends `failed`,
  with an `embedding_error` that names the document, instead of being given a
  vector of its label. It is final after the first attempt (retrying cannot
  help until one of the two steps below is taken) and is logged once as
  `embedding_resource_unrebuildable`, a warning, not as
  `embedding_budget_exhausted` (the error for a memory that used up its
  retries; with `reason=claim_expired` its runs kept outliving their claim,
  for example a slow embedder on a very long content, and it ends `failed`
  with `embedding_error` `claim_expired: …` until the admin retry below resets
  it). The dry run and the restore both warn with the
  number of memories whose resource has no schema. Two ways to make such a
  memory searchable again:
  - publish the resource's schema again, then reset the failed memories with
    `POST /api/v1/admin/embedding/retry-failed?context_id=<context-id>` (system
    admin); the sweep rebuilds their vectors from the rows, and nothing has to
    be ingested again. This does not help a memory whose content is no longer
    a JSON document. The call resets every `failed` memory of the context,
    including the surviving memories of an erased member that the erasure
    took out of the queue (`erased_author:`, #2363): they are embedded again
    under the pseudonym, with no `details`;
  - ingest the document again as a newer version (the same version is refused
    as a duplicate).

  The rebuild reads the row, not the ingest history: a memory whose content
  was edited into another JSON document is rebuilt from what it holds now.

**Refusals.** A context that is not deleted; a context of a deleted workspace
(deleting a workspace is final); a context whose name a live context of the
workspace now has (restore with `--name` / `new_name`); a published context
whose `resource_id` a live context now serves. The restore is an admin action:
it does not count against memory quotas, and the workspace's context cap does
not refuse it (the dry run warns when the workspace goes over). Restoring the
source of a merge (`merge_contexts` with `delete_source`) brings back memories
and observations the target context already holds a copy of.

From v0.90.0 a context and the memories deleted with it share one deletion
time, and the restore takes exactly those. Memories deleted with a context
before v0.90.0 carry their own deletion time, a little earlier than the
context's; for such a context the restore takes those up to 10 minutes before
the context's deletion time, deleted by the same user, so a memory that user
forgot in those 10 minutes comes back too. The rows cannot tell such a
deletion from a v0.90.0 one of a context that had no live memories left, so
the window applies there as well; the dry run warns whenever it does, with
the number of memories it would bring back.

The older endpoint `POST /api/v1/admin/contexts/recover` rebuilds a context
from surviving vector-store points, for a context whose rows are gone. It finds
no points for a context deleted on v0.88.0 or later, and says to use the
restore above when the context's row is still there. When the row exists, the
recovered memories take its workspace; a `workspace_id` in the request that
names another workspace answers `400` `REQ-103` (#1963).

## Capacity-over purge rollout — Issue #1969

A Free workspace whose entitlement comes from the billing service
(`plan_name = free` and `entitlement_source = external_billing`) that stays
over the Free capacity for 30 consecutive days has its memories, contexts and
files deleted. The account and the workspace remain; the default context is
kept, empty, so the workspace is usable on Free. Self-hosted and
admin-managed Free workspaces are never stamped, mailed or purged.

The deletion is a soft delete: memories are tombstoned with
`deleted_by = 'system:capacity-purge'` and hard-deleted by the tombstone purge
after `CLEANUP_DELETED_MEMORIES_RETENTION_DAYS`; files are soft-deleted and
hard-deleted by the file GC after its 7-day retention. Neural edges are
dropped, as on a normal context delete.

The daily sweep (`capacity_purge_sweep`, 04:00 UTC, after the 03:15 UTC file
GC, single-flight across API processes) has three stages. Enable them one
deploy apart, in this order:

1. **Stamp**: always on. Writes `workspaces.capacity_locked_since` the first
   time a workspace is seen over the cap, and clears it once the workspace is
   within the cap or no longer Free and billing-managed, so a cleanup or a
   re-subscribe restarts the 30 days. Run it at least one day in production
   and check that the `capacity_lock_stamped` / `capacity_lock_cleared` events
   look right. One workspace that fails to evaluate is logged as
   `capacity_lock_stamp_failed` and left as it was; the others are still
   stamped or cleared (`failed` in `capacity_purge_sweep_done`).
2. **Notify**: `CAPACITY_PURGE_NOTICE_ENABLED=true`. Normally mails the owner on days
   0/7/14/23/27/29 of the stamp (`capacity_purge_notice_sent`; one Redis claim
   per workspace, stamp and stage, so a missed day sends one catch-up mail,
   not several). If the first notice is later than day 23, the remaining
   7/3/1-day warnings follow the actual deadline: the first notice, four days
   later, and six days later. For example, a first notice on stamp day 35
   yields warnings on days 35/39/41 and deletion no earlier than day 42.
   A missed final notice is sent at the next run; deletion waits until at
   least the following calendar day. The first mail of a lock, once sent or possibly sent
   (delivery timed out), is recorded in
   `workspaces.capacity_purge_first_notice_at`, and the final mail
   ("1 day left") in `workspaces.capacity_purge_final_notice_at`; the stamp
   stage clears both together with the stamp. These records are committed
   only after successful or uncertain delivery. A hard delivery failure
   leaves both columns unchanged and releases the claim. If recording a
   delivered mail fails, the claim is also released for the next run
   (`capacity_purge_notice_persist_failed`): that retry can repeat a warning,
   but a missing record delays deletion. No DB revert is needed after a
   failed send, so a DB outage cannot turn that failure into a deletion permit.
   Task cancellation during sending or recording also releases the claim for
   retry; uncommitted notice records are rolled back. A process crash or an
   unavailable Redis during claim release can still leave a claim until its
   45-day TTL expires. If its first/final notice record is missing, deletion
   waits too; the banner's projected date can advance on each daily run.

   **Stages 2 and 3 need a real mail provider** (`EMAIL_PROVIDER=resend`).
   The default logging stub reports every mail as sent without sending
   anything, so the final notice would be recorded and the purge would follow
   with no one warned. Without a real provider each run logs
   `capacity_purge_no_mail_provider` (warning) and skips both the notices and
   the purge, whatever the two flags say. Stamping still runs.
3. **Purge**: `CAPACITY_PURGE_ENABLED=true`. A workspace is purged by the
   04:00 UTC run on calendar day 30 of its stamp, provided its final mail
   went out on an earlier calendar day and its first mail at least 7 calendar
   days before the run. The date shown in the mails, in the web banner and
   as `capacity_lock.purge_at` on `GET /api/v1/workspace/usage/current` is
   that run: day 30 when the mails went out on schedule from day 23 or
   earlier, otherwise later (a week after the first mail, or the day after a
   late final mail), and never before the next run. The banner and the API
   show no date while the purge cannot run (this flag or stage 2 off, or no
   real mail provider). Because of the stamp stage, the first purge happens
   no earlier than 30 days after stage 1 ran. At most 5 workspaces
   are purged per run, oldest stamp first; the rest wait for the next run.
   The lock is checked again just before the purge. Before deleting
   anything, the purge commits an `audit_logs` row
   (`action = capacity_purge_started`, `resource = workspace:<id>`) with the
   lock start, the over counts and `purge_started_at`. If that commit fails,
   nothing is deleted (`capacity_purge_intent_failed`) and the next run
   retries. After the purge, a second row (`action = capacity_purge`) records
   the counts and bytes. A `capacity_purge_started` row with no
   `capacity_purge` row for the same workspace means a purge whose result
   was not recorded.

   **No deletion without a real warning.** A workspace on day 30 or later
   whose final mail has not gone out on an earlier calendar day, or whose
   first mail went out less than 7 calendar days ago, is not purged: it is
   logged as `capacity_purge_awaiting_final_notice` and counted as
   `purge_awaiting_notice` in `capacity_purge_sweep_done`. So
   `CAPACITY_PURGE_ENABLED=true` with the notices off deletes nothing; a
   final mail that fails or is sent late (a missed run catches up with it)
   moves the purge to the run after the day it went out; and notices turned
   on late (stage 2 enabled when stamps are already weeks old) give every
   owner at least a week between the first mail and the deletion. The mails
   and the banner name that later date: a stamp 35 days old at its first
   mail gets a "7 days left" mail, not a past date.

   **Upgrade from the stamp-only notice schedule (#2321).** An old final
   record less than six calendar days after the first notice is premature:
   it may have accompanied a "7 days left" mail. It cannot authorize deletion.
   The corrected final warning uses a separate Redis claim (suffix
   `:warning-week` for locks first notified after day 23), so the old
   stage-29 claim cannot suppress it. The same claim deduplicates later
   attempts, including when the old claim has expired. An upgrade during the
   warning week may send one extra catch-up mail: an old first notice on day
   35 only claimed stage 29, so the first new run on day 36 sends "6 days
   left" before the day-39/day-41 notices. The deletion date remains day 42.
   Deploy all sweep workers together before enabling the affected operation;
   an old worker still applies the old notice/deletion rules. No schema
   migration or manual notice-column reset is needed.

   **Memories outside live contexts go too.** The lock counts every live
   memory of the workspace. After the contexts, the purge tombstones every
   memory still live in the workspace (no context, or under a context deleted
   earlier) in the same 1,000-row chunks. Their vectors are removed by the
   orphan vector sweep, not by the purge. After a completed purge the lock is
   measured again; a workspace still over the cap is logged as
   `capacity_purge_still_over` (warning, with the counts) and is not purged
   again in that run.

Before stage 3, list what the next runs will purge:

```sql
SELECT id, capacity_locked_since,
       GREATEST(capacity_locked_since::date + 30,
                capacity_purge_first_notice_at::date + 7,
                capacity_purge_final_notice_at::date + 1) AS purge_date,
       capacity_purge_first_notice_at, capacity_purge_final_notice_at
FROM workspaces
WHERE deleted_at IS NULL AND capacity_locked_since IS NOT NULL
ORDER BY capacity_locked_since;
```

A row with both `capacity_purge_first_notice_at` and
`capacity_purge_final_notice_at` set, the final date at least six calendar
days after the first, and whose `purge_date` is on or before a run's
date (UTC) is purged on that run, unless it is within capacity by then. A row
with an empty notice column or a premature final notice is not purged yet.
Its `purge_date` above is only a lower bound (`GREATEST` skips empty columns):
the banner also projects unsent notices onto future runs.

**Re-subscribe or owner cleanup during a purge.** Before each context and
after every 1,000-memory chunk, the purge reads the workspace row again and
checks whether anyone other than the purge deleted a memory or a context of
the workspace since the purge started. The purge stops if the workspace
re-subscribed, was erased, was slot-suspended (#2918), or the owner started cleaning up
themselves. A slot-suspended workspace is never stamped and loses an existing stamp, so a
fresh 30 days starts after it is resumed. A
file deleted on its own does not count, because `file_objects` has no
`deleted_by`. The stamp is cleared, the audit row has `"aborted": true` and
`"aborted_reason"` (`resubscribed`, `erased`, `owner_cleanup` or `slot_suspended`),
`capacity_purge_aborted` is logged with the same reason, and no completion
mail is sent. If the workspace is still over the cap, the next stamp run
starts a new 30 days. Non-default contexts are purged first
and the default context last, so an abort leaves the default context's
memories alone. A context the purge stopped in is not deleted, but the chunks
of its memories that were already committed stay tombstoned.

**Restoring after a purge.** A deleted non-default context can be restored
within the tombstone retention, like any deleted context (see
[Restoring a deleted context](#restoring-a-deleted-context--issue-1804)). The
default context is never deleted, so a context restore cannot bring its
memories back. To recover them within the retention, run this in Postgres:

```sql
UPDATE memories
SET deleted_at = NULL, deleted_by = NULL, embedding_status = 'pending'
WHERE workspace_id = '<workspace-id>'
  AND context_id = '<default-context-id>'
  AND deleted_by = 'system:capacity-purge';
```

The embedding sweep then rebuilds their vectors. Memories tombstoned in a
context the purge stopped in, or before a crash part-way through a context,
have a `deleted_at` other than the context's. A context restore does not bring
them back; use the same `UPDATE` with that context's id.

**Completion mail is best-effort.** It is sent once, after the commit that
clears the stamp and writes the audit row, and is not retried. Each purge logs
`capacity_purge_completed` and then one of `capacity_purge_complete_mail_sent`,
`capacity_purge_complete_mail_failed` or `capacity_purge_complete_send_raised`,
all with the same `workspace_id`. A `capacity_purge_completed` with no
`capacity_purge_complete_mail_sent` for the same workspace means the owner
did not get the mail (`capacity_purge_complete_no_owner_email`: no address on
file). Alert on it and follow up by hand.

Other events: `capacity_purge_audit_failed` (the purge ran but its audit
commit failed; the `capacity_purge_started` row is the only record, the stamp
stays and the next run retries. That run usually finds the workspace within
capacity and only clears the stamp), `capacity_purge_intent_failed` (the
`capacity_purge_started` row could not be committed; nothing deleted, retried
next run),
`capacity_purge_nothing_to_delete` (due, but the purge removed nothing:
stamp cleared, audit row written, no mail) and `capacity_purge_failed` (the
purge raised; the stamp stays and the next run retries). The run summary is
`capacity_purge_sweep_done`.

## Embedding model migration — Issue #1525

`python -m src.cli.migrate_context_embedding` moves a context to another
embedding model without a window in which it has no vectors: it fills a second
collection (`--reembed`), checks it (`--verify`), then flips the routing
(`--switch`). The runbook is
[operations/embedding-model-migration.md](operations/embedding-model-migration.md).

**Resource-ingested memories** (documents a resource or a connector ingested)
are migrated as the indexer wrote them, not from the memory's summary, which
is only the label `[resource] doc vN`: the stored document is projected again
through the resource's latest schema, its text is embedded with the target
model, and the point is written under the document's own point id with its
facets and sortable fields. `--verify` looks for that point id and keeps it.
After the switch, recall, `forget` and the next version of the document treat
those memories as before, and nothing has to be ingested again.

A document that cannot be rebuilt from its row — the resource has no schema
left, or the memory's content was edited into something that is not a JSON
document — is skipped: it gets no vector in the new collection rather than a
vector of its label. `--reembed` and `--verify` list those memories on an
`UNREBUILDABLE` line; they do not fail the verification or stop the switch.
Ingest the document again as a newer version (the same version is refused as a
duplicate) to make it searchable.

A context migrated before v0.96.0 has label-only vectors for its
resource-ingested memories; ingesting the documents again as newer versions
repairs them.

**Content chunk vectors** ([#2015](https://github.com/kagura-ai/memory-cloud/issues/2015)).
A context with `content_chunks_enabled` on is migrated with its chunk points:
`--reembed` rebuilds them in the target collection with the target model (up
to 16 extra embedding inputs per memory of 1,500 characters or more; `--plan`
prints the estimate), and a flag turned off while it runs stops the chunk
writes. `--verify` lists memories whose number of chunk points in the target
differs from what their content splits into on a `CHUNKS_MISSING` line. On its
own `--verify` only reports them (the exit code depends on the summary points,
and re-running `--reembed` rebuilds them); when a switch follows (`--run`,
`--verify --switch`), the listed memories' chunks are rebuilt first and the
switch is refused (exit 2) while any remain. `--verify` and `--switch` also delete the chunk
points of memories forgotten meanwhile, and with the flag off `--verify`
removes every chunk point of the context from the target. Turning the flag
off deletes the context's chunk points from every collection, so the source
and the target agree. See [chunking-guide.md](chunking-guide.md).

### Content chunk vectors by default

| Variable | Default | Notes |
| --- | --- | --- |
| `DEFAULT_CONTENT_CHUNKS_ENABLED` | `false` | `content_chunks_enabled` written to **new** context search configs ([#2015](https://github.com/kagura-ai/memory-cloud/issues/2015)). `true` **sends memory content, not only summaries, to the embedding provider** (and the matched passage to the reranker) for every context created from now on; existing contexts are never changed, and a reset never turns the flag on. Needs the Qdrant vector store: `true` with `KAGURA_VECTOR_BACKEND=lance` refuses to start. Shown as `search_defaults.content_chunks_enabled` in `/system/info`. With `CONTENT_CHUNKS_REQUIRE_PLAN=true` a new context gets the flag on only where turning it on would pass: the workspace's plan has the `content_chunks` feature and is below its `max_content_chunk_contexts` (counted under the cap's lock); otherwise it is created off, and the owner can turn it on later within the cap. A `setup_resource` context is then always created off (its indexer rows are never chunked, so it would only take a slot). |

Turning the flag on for a context queues its existing long memories; the
embedding sweep rebuilds them with their chunk points. Sleep Maintenance
re-embeds a memory's chunks only when its content changed and counts the
chunk tokens in `sleep_reports` with the run's other embeddings; metadata-only
changes copy the new values onto the chunk points without an embedding.

### Content chunk vectors as a plan feature

| Variable | Default | Notes |
| --- | --- | --- |
| `CONTENT_CHUNKS_REQUIRE_PLAN` | `false` | Gate content chunk vectors by plan ([#2103](https://github.com/kagura-ai/memory-cloud/issues/2103)). `false` keeps every workspace able to turn `content_chunks_enabled` on in any number of contexts (the behaviour before it existed). `true`: turning the flag on needs a plan with the `content_chunks` feature (M and above, `403` `FEAT-001`) and a free slot under the plan's `max_content_chunk_contexts` (S 0 / M 1 / L 5 / XL 20, `429` `QUOTA-001`, `quota_type: content_chunk_contexts`); turning it off is always allowed. Shown as `features.content_chunks_require_plan` in `/system/info`. `features.content_chunks` says whether the vector store keeps chunk vectors at all (Qdrant; not the embedded LanceDB store); the plan comparison lists content chunks only then ([#3147](https://github.com/kagura-ai/memory-cloud/issues/3147)). |

With the gate on, a context whose workspace plan lacks the feature, or that
ranks past the cap, keeps its stored flag and its chunk points but is treated
as off: recall reads no chunk points for it, and writes, the Sleep rewrite,
the backfill and the embedding migration's chunk rebuild write none. The
contexts that stay active are the earliest-enabled ones
(`context_search_configs.content_chunks_enabled_at`, then the context id), so
the choice over the cap is deterministic. A downgrade purges nothing; an
upgrade makes the kept points active again (and re-queues what is missing,
below). The admin plan
change (`PUT /api/v1/admin/plans/workspaces/{id}/plan`) lists the contexts
that go inactive (`content_chunks_deactivated`, also logged as
`content_chunks_deactivated_by_plan`). The search-config response says why a
context's toggle is disabled (`content_chunks_disabled_reason`). A deleted
context that is restored with the flag on keeps it and ranks as enabled at the
restore, last under the cap: past the cap it is inactive (the restore is not
refused), and `content_chunks_in_use` can then read above
`content_chunks_limit` until the owner turns chunks off in some context.

**Re-queue when a context becomes active again**
([#2107](https://github.com/kagura-ai/memory-cloud/issues/2107)). An inactive
context writes no chunks: a memory written then has none, and a memory whose
content was edited then loses its old ones (they would hold the old text). An
embedding model `--switch` serves the context from a collection that may lack
its chunks (none were rebuilt while it was inactive), or hold the chunks of a
text edited between `--reembed` and the switch. Each of these stamps
`context_search_configs.content_chunks_gap_at`: the write, a merge into such a
context, and — with the gate on — every `--switch` of a context with the flag
on, active or not. The stamp is written at most twice a minute per context,
on its own transaction. A scheduler job beside the embedding sweep (every 60 s,
leader only, no setting) reconciles the stamped contexts that are active now,
whatever made them active: an upgrade, another context turning chunks off or
being deleted, a larger cap. Ten minutes after a context's last stamp (so a
long transaction that made the gap, such as a Sleep run, has committed) it
walks the context's memories, 1,000 per tick and up to 5 contexts per tick
(going round all stamped contexts, so ones that stay inactive hold nobody
back), reads the first chunk point of the long ones in the collection the
context is served from, and re-queues to `pending` only the memories with no
chunk point or with chunks of another text; the embedding sweep rebuilds them
at its usual pace. A tick re-queues at most enough to bring the context's
long memories waiting for the sweep to 100 and the deployment's memories
waiting for the sweep to 200, so new memories are not queued behind the
backfill, and skips a context already at its limit. When the walk reaches the end it clears the stamp, unless a new gap
moved it meanwhile (the next pass then starts over). A context that stays
inactive keeps its stamp. Turning the flag off or on clears it (on re-queues
every long memory anyway). Logged as `content_chunks_gap_recorded`,
`content_chunks_gap_requeued` and `content_chunks_gap_closed`. With the vector
store down, each tick logs up to 5 `content_chunks_gap_reconcile_failed`
warnings (one per picked context, with `context_id` and `error_class`) and one
`content_chunks_gap_reconcile_done` with `failed=5` (fewer when fewer stamped
contexts are active or some wait on their backlog, counted in `deferred`); the
stamps are kept and the next tick retries. The same `error_class` every minute
across several contexts means the vector store is unreachable; one `context_id`
failing on every tick points at that context (its collection, for example). A stamp that could
not be written logs `content_chunks_gap_stamp_failed` (warning), a failed seed
`content_chunks_gap_seed_failed` (error, every tick until it succeeds) and a
tick that fails as a whole `content_chunks_gap_reconcile_tick_failed` (error).
Until a memory is re-queued, its summary point still finds it.

Gaps made before this version were never recorded. With the gate on, the
scheduler leader stamps every context with the flag on once, on the
reconciler's first tick after it starts, retried every tick until it succeeds
(`content_chunks_gap_seeded` in the log; a marker row,
`marker:content_chunks_gap_seed` in `config_overrides`, keeps later starts
from stamping again), so each gets one pass once active: Qdrant point reads,
and only memories without current chunks are re-queued. With the gate off
nothing is stamped and nothing is recorded; turning the gate on later stamps
at the next start.

**Before turning the gate on** on a deployment where contexts already have the
flag on, list the contexts it would make inactive (no write; plan names and
caps are the code defaults — adjust them to any `PLAN_<KEY>_FEATURES` override):

```sql
WITH on_ctx AS (
  SELECT c.id, c.workspace_id, w.plan_name,
         row_number() OVER (
           PARTITION BY c.workspace_id
           ORDER BY coalesce(s.content_chunks_enabled_at, 'infinity'), c.id
         ) AS rn
  FROM context_search_configs s
  JOIN contexts c ON c.id = s.context_id
  JOIN workspaces w ON w.id = c.workspace_id
  WHERE s.content_chunks_enabled AND c.deleted_at IS NULL
)
SELECT * FROM on_ctx
WHERE coalesce(plan_name, 'free') NOT IN ('basic', 'pro', 'promax')
   OR rn > CASE plan_name WHEN 'basic' THEN 1 WHEN 'pro' THEN 5 ELSE 20 END;
```

### Recall LLM selector: removed in v0.192.0 (#2144, #3077)

Recall has not run the LLM selector since v0.191.0. v0.192.0 removes the rest:
the `llm_selector_enabled` field of `PUT /api/v1/contexts/{id}/search-config`,
the `update_search_config` argument, the `llm_selector_*` reply keys, the
`llm_selector` plan feature and its `max_llm_selector_contexts` limit, the
`llm_selector_contexts` quota type, `features.llm_selector_require_plan` in
`/system/info`, `search_config.llm_selector_enabled` in a context export, the
guide topic `recall.selector`, the settings and the code. A REST request
that still carries `llm_selector_enabled` is answered as before and the field is
ignored; an MCP call that still passes it is refused with `invalid_argument`,
which names the argument as removed.

v0.193.0 drops the columns `llm_selector_enabled` and `llm_selector_enabled_at`
of `context_search_configs` and the three admin keys v0.192.0 still sent with
fixed values: `max_llm_selector_contexts` in the admin plan tiers
(`GET /api/v1/admin/plans/tiers`) and in both breakdowns (`base`, `effective`)
of the workspace quotas (`GET /api/v1/admin/plans/workspaces/{workspace_id}/quotas`),
and `llm_selector_deactivated` in the admin plan-change result
(`PUT /api/v1/admin/plans/workspaces/{workspace_id}/plan`)
([upgrade note](#v01930-the-selector-columns-are-dropped-3077)).

What remains:

- The `llm_selector` cost source, for selector calls made before v0.191.0
  (`llm_call_log` rows with `call_metadata.stage='llm_selector'`).
- `recall_selector` in the operations lane constraint (never written).

Settings removed: `LLM_SELECTOR_REQUIRE_PLAN`, `LLM_SELECTOR_TIMEOUT_SECONDS`,
`LLM_SELECTOR_MAX_ROWS`, `LLM_SELECTOR_MAX_PROMPT_CHARS`,
`LLM_SELECTOR_MAX_CALLS_PER_DAY` and `PLAN_<KEY>_MAX_LLM_SELECTOR_CONTEXTS`.
They are ignored at start-up if still set; remove them from the environment.

## MCP recall defaults — Issues #2002, #2140

Two settings change what an MCP `recall` returns when the caller leaves an argument out. An explicit argument always wins, and the REST `POST /api/v1/memory/recall` is not affected.

| Variable | Default | Effect |
|---|---|---|
| `MCP_RECALL_DEFAULT_VERBOSITY` | `compact` | Result shape when the caller omits `verbosity` (`compact` or `full`). With `full`, such a recall with `max_chars` under 10,000 is a `validation_error`; callers pass `verbosity` `compact` or `minimal` for small budgets ([#3155](https://github.com/kagura-ai/memory-cloud/issues/3155)). |
| `MCP_RECALL_DEFAULT_FULL` | `3` | How many of the top results carry their `content` when the caller omits `full` (`0`-`100`; `0` returns summaries only). |

`MCP_RECALL_DEFAULT_FULL` is still a default: as with the built-in 3, only trusted rows (trusted context, not connector-ingested) get content, and an explicit `full=N` from the caller makes every row eligible. Like a bad verbosity, a value outside `0`-`100`, or one that is not a number (`abc`, `3.5`), stops the backend at startup instead of being clamped; note that Pydantic reads `3.0` as 3 and `1_0` as 10. A high value makes every argument-less recall build content that the `max_chars` budget (default 20,000 characters) then drops again from the lowest-ranked rows, so keep it small. The REST default stays `0`.

### Recall list hint — Issue #2754

| Variable | Default | Effect |
|---|---|---|
| `RECALL_LIST_HINT_ENABLED` | `false` | A single-context, non-degraded `recall` adds the optional key `hint` (after `related_tags`) when the candidates it already holds (those that passed the same filters and shadowing as the page, before the `k` cut) carry a returned row's tag more often than the page shows. The line names `list(filters={"tags": [tag]})`. |

The count is "at least N matching this search": it is taken over the recall's candidate pool, which is wider than `k` only when the search over-fetches, so it is never the context's total and costs no query. The tag with the most candidates wins (ties: more rows on the page, then alphabetical). Off, the reply is unchanged. MCP recall tool only: the line names the MCP `list` tool, so the REST `POST /api/v1/memory/recall`, the share-key recall, the agent bootstrap's recall component and `forget(query=...)` never compute or return it.

### Recall-time association learning — Issue #3023

| Variable | Default | Effect |
|---|---|---|
| `RECALL_ASSOCIATION_LEARNING_ENABLED` | `false` | With `ENABLE_NEURAL_MEMORY=true`, a recall (not keyword-only, not degraded, not a read-only `learning=False` call) runs the association learning pass after its search: memories returned together get their `origin='hebbian'` edge created or strengthened. |

Off (the default), recall writes no association edge. Nothing in the default recall ranking reads these edges; the readers are the opt-in graph boost (`KAGURA_GRAPH_BOOST_ENABLED`), `explore`, `list_edges`, explore hints and the graph metrics Sleep consolidation uses. Unchanged whatever the switch says: working → persistent promotion and the access counters at recall, seeding at write time (nearest-neighbour and tag co-occurrence seeds), the periodic decay and pruning of `origin='hebbian'` edges, `explore`, `create_edge`, Sleep edge discovery and the related index. Upgrading from a release before v0.185.0: recall stops writing these edges unless the key is set to `true`; existing edges are not deleted by the upgrade, and learned edges decay as they always did when nothing reinforces them.

## Public MCP endpoints — Issue #2675

A workspace owner can publish one resource context as an **anonymous, read-only MCP endpoint** at `/mcp/public/<public_id>` (how: [Resource Tokens Guide › Publishing a resource as a public MCP endpoint](resource-tokens-guide.md#publishing-a-resource-as-a-public-mcp-endpoint); client setup: [MCP Client Setup › Public read-only endpoint](mcp-clients.md#public-read-only-endpoint-no-sign-in)). The operator decides whether this deployment serves such endpoints at all.

| Variable | Default | Effect |
|---|---|---|
| `MCP_PUBLIC_ENDPOINTS_ENABLED` | `false` | Operator switch. Off: every `/mcp/public/*` request answers `404` before any database read, while the owner routes (`/api/v1/resources/{resource_id}/public-mcp`) keep working and report `serving: false`, so publications can be prepared before enabling. |
| `MCP_PUBLIC_RATE_LIMIT_PER_MINUTE` | `120` | `tools/call` per endpoint per minute, all anonymous callers together. The handshake / listing methods (`initialize`, `tools/list`, `server/discover`, `ping`) share a separate bucket of 5× this value; over it they answer HTTP `429` with `Retry-After: 60`. |
| `MCP_PUBLIC_SESSION_RATE_LIMIT_PER_MINUTE` | `30` | `tools/call` per MCP session per minute (session-based clients only). A session is a client connection, not a person. |
| `MCP_PUBLIC_USAGE_BUDGET_ENABLED` | `false` | Workspace-wide seven-day budget of anonymous public calls (#2805; contract: [Public usage budget](public-usage-budget.md)). On: every public `tools/call` that the minute buckets admit is charged to the workspace (all its endpoints together) before it runs, and refused with `usage_budget_exhausted` once the period's calls are used; an anonymous REST search of a context with a live publication is charged too. Off: nothing is counted. |
| `MCP_PUBLIC_USAGE_BUDGET_CALLS` | `25000` | Counted calls per workspace per seven-day period (1–1,000,000,000; `0` is refused at start-up, it never means unlimited). A period starts at the workspace's first counted call and the next one starts at the first counted call after it ended. |
| `SYNC_PUBLICATION_TEXT_OPERATIONS_ENABLED` | `false` | Experimental (#2995). A managing application, acting for the canonical owner through a synchronization installation's registered browser client with `integrations:manage`, sets the public description and usage guide of the installation's endpoint (`POST /api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/publication-text`; [Workspace sync installations](ops/workspace-sync-installations.md)). Advertised as `public.text.operations.v1` while `OIDC_ENABLED`, `MCP_PUBLIC_ENDPOINTS_ENABLED` and `SYNC_INTEGRATIONS_ENABLED` are on too. Off: the route answers `404` before authentication and runs no statement. Every existing `integrations:manage` grant of an installation's client gains this once it is on. |
| `SYNC_PUBLICATION_USAGE_STATS_ENABLED` | `false` | Experimental (#3035). The canonical owner, through a synchronization installation's registered browser client with `workspaces:read`, reads the usage statistics of the installation's public endpoint (`GET /api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/publication-usage-stats`, the owner statistics body; [Workspace sync installations](ops/workspace-sync-installations.md)). Advertised as `public.usage.stats.v1` while `OIDC_ENABLED`, `MCP_PUBLIC_ENDPOINTS_ENABLED` and `SYNC_INTEGRATIONS_ENABLED` are on too. Off: the route answers `404` before authentication and runs no statement, and the discovery document is unchanged. Its reads count in the owner statistics' 30 reads per minute per workspace. Every existing `workspaces:read` grant of an installation's client gains this read once it is on, with no new scope and no new consent. No migration. |
| `SYNC_SCHEMA_V2_ENABLED` | `false` | Record schema version 2 of staged feed synchronization (#3055): the `page` and `review` kinds and ten more product fields. On (and `OIDC_ENABLED`, `MCP_PUBLIC_ENDPOINTS_ENABLED`, `SYNC_INTEGRATIONS_ENABLED`, `SYNC_CREDENTIALS_ENABLED` and `SYNC_RUNS_ENABLED` on): a new installation stores version 2 at its first feed configuration, discovery advertises version 2's pair and `sync.schema.v2` (appended last), and `POST /api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/schema/upgrade` upgrades an installation once (one-way). Off: discovery, every version-1 `/schema` answer and decision are unchanged, the upgrade route answers `404` before authentication, and installations already on version 2 keep working. Needs migration `f70_3055_sync_schema_v2`. Turn it on only after every sync consumer of the deployment accepts both versions and every instance runs v0.188.0 or later and has been restarted with it: [Sync contract rollout](ops/sync-contract-rollout.md#record-schema-version-2-sync_schema_v2_enabled-3055), [Staged feed synchronization](ops/staged-feed-sync.md#record-schema-versions). |
| `SYNC_RESUME_RETAINED_FEEDS_ENABLED` | `false` | Resume from manual mode with some feeds left out (#3357): `POST /api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/management/resume/preview` accepts `retained_feed_ids`, the feeds that need no fresh candidate. Their unchanged rows stay in place, their edited and deleted rows return to the last committed records. Advertised as `sync.resume.retained.v1` while `sync.managed.v1` is. Not advertised: the discovery document is unchanged, the field is refused with `400` and any other preview body is ignored, as before. No migration. Turn it on once every API instance runs a release that has it: [Sync contract rollout](ops/sync-contract-rollout.md#resume-with-retained-feeds-sync_resume_retained_feeds_enabled-3357), [Retained feeds](ops/feed-managed-sync.md#retained-feeds). |

The buckets live in Redis and are keyed by the endpoint id and the server-minted session id only — no IP address or other client identifier is read or stored. **While Redis cannot be read, public `tools/call` is refused** (`temporarily_unavailable`, `retry_after_seconds: 60`): every public `recall` costs an embedding call, and the workspace's daily MCP quota applies to signed-in calls only. The handshake / listing methods stay available. The REST public search keeps its own fail-open bucket, except for an anonymous search the usage budget charges: that one is refused (`503`) while its bucket cannot be read.

**Usage budget operations (#2805).** Run the migration (`f48_2805_public_usage_budgets`) **before** setting `MCP_PUBLIC_USAGE_BUDGET_ENABLED=true`: with the switch on and no table, every public `tools/call` is refused (`temporarily_unavailable`, HTTP `200`) and so is every counted anonymous REST search (`503`): the budget fails closed (it uses Postgres, no Redis). The owner routes GET / POST / PATCH `/api/v1/resources/{id}/public-mcp` answer `503` `DB-002` (a publish or update is not saved) until the migration has run. The budget bounds the deployment's cost, not a workspace's availability: anyone can spend a workspace's budget (about 3.5 hours at the default limits for one endpoint), after which its public tool calls are refused until the period ends; per-client limiting in a reverse proxy is the operator's tool against that. The log shows `public_usage_budget_threshold` at 80, 95 and 100 % of a period. Inspect or refill a workspace's budget with `python -m src.cli.public_usage_budget show|reset <workspace-id>` (`reset` plans by default; `--apply --yes` sets the running period's count to 0 and keeps the period). Owners see it as `usage_budget` on the public MCP owner routes.

Fixed caps (not settings): request body 64 KiB, no JSON-RPC batches, `recall` query 500 characters and `k` ≤ 20, `explore` depth ≤ 2 and limit ≤ 25, `list_tags` limit ≤ 100, at most 10 filter tags, responses 10,000–40,000 characters (default 20,000).

Every request re-checks the publication with one indexed query (nothing is cached): an unpublished endpoint, a context that is no longer public or no longer bound to the resource, a removed resource or a deleted workspace answers the same `404` from the next request on, including on a session opened before. A workspace whose plan pauses public serving, or that is over its capacity, answers `503` with no details. The Origin allow-list of `/mcp` (`MCP_ALLOWED_ORIGINS`) and `MCP_REQUIRE_MIRRORED_HEADERS` apply unchanged. One log line `public_mcp_call` per `tools/call` records the endpoint, resource, tool, outcome and duration (no query text, memory id, session id or address).

## Public MCP custom domains — Issue #2809

A workspace owner can serve a published public MCP endpoint under a host name
they control, as `https://<host>/mcp`, after proving control of the name with
a DNS TXT record or, where `MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE` is set, with
one CNAME record to the claim's own target that also routes the name
([#2979](https://github.com/kagura-ai/memory-cloud/issues/2979)). The alias serves the same endpoint, sessions, limits, usage
budget and usage events as `/mcp/public/<public_id>`. Contract (states, DNS
records, Host rules, right and lease, cooldown, limits, owner API, permission
call, job, CLI, data lifecycle, log events):
[Public MCP custom domains](public-mcp-domains.md). The reference proxy part
(Caddy, on-demand certificates, shipped commented out):
[`terraform/single-server/README.md`, "Custom domains (optional)"](../terraform/single-server/README.md#custom-domains-optional).

| Variable | Default | Effect |
|---|---|---|
| `MCP_PUBLIC_DOMAINS_ENABLED` | `false` | Operator switch. Off: no statement on `public_mcp_domains`, the owner routes (`/api/v1/resources/{resource_id}/public-mcp/domains…`) and the permission call answer `404`, no job is registered, and **the application applies no Host rule**. On: the Host guard (below) applies, and `MCP_PUBLIC_DOMAINS_ROUTING_TARGET` must be set (start-up refuses otherwise). Allowed while `MCP_PUBLIC_ENDPOINTS_ENABLED` is off: every alias then answers `404`. |
| `MCP_PUBLIC_DOMAINS_AUTHORITY` | `entitlement` | Who has the right to custom domains: `entitlement` = the workspace's paid integration license `public-mcp-domains` (with tier `promax` and a current Max window, [Paid integration entitlements](ops/paid-integration-entitlements.md)); `operator` = every canonical workspace owner, no publisher needed. |
| `MCP_PUBLIC_DOMAINS_ROUTING_TARGET` | *(empty)* | The host name owners point their name at (CNAME target), for example `mcp-domains.example.com`. Must be a host name outside the special-use suffixes. Never claimable. |
| `MCP_PUBLIC_DOMAINS_APP_HOSTS` | *(empty)* | Further names the application is reached under, comma-separated: `name` = that host, `.name` = that host and every name under it. An entry is a bare host name of two or more labels, with no scheme and no port (a zone entry too: `.default.svc`, not `.svc`); any other entry refuses start-up. Added to the hosts of `FRONTEND_URL`, `API_URL`, `OIDC_ISSUER` and `KMC_MCP_URL`. Never claimable. |
| `MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES` | *(empty)* | Names never claimable, nor any name under them, comma-separated. Refused on the request path from the first request after a restart; the next check suspends a domain under them (`reserved`). |
| `MCP_PUBLIC_DOMAINS_REASSIGN_COOLDOWN_HOURS` | `168` | `0`–`2160`. Hours a released name stays closed to other workspaces (the releasing workspace may take it back at once). |
| `MCP_PUBLIC_DOMAINS_MAX_PER_WORKSPACE` | `3` | `1`–`50`. Domains (`pending`, `active`, `suspended`) per workspace; one per publication in any case. |
| `MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE` | *(empty)* | [#2979](https://github.com/kagura-ai/memory-cloud/issues/2979). A zone of your own, for example `domains-proof.example.com`, with a wildcard record `*.<zone>` that reaches the TLS proxy (DNS only). Set: every claim also gets a row-specific CNAME target `<label>.<zone>` (`verification.cname_target`), and a CNAME of the name to it proves control as the TXT record does; the check records which record proved it (`last_check.proof`); names in the zone are never claimable. Empty: off, every answer and lookup as before. A host name outside the special-use suffixes, at most 200 characters, not an application host nor under one; otherwise start-up refuses. The release that brings it reads the column of the revision `f60_2979_domain_proof_via` wherever it reads domain rows, whatever the switches say: run the migrations before starting the new code (the previous release keeps working against the migrated schema). Emptying or changing it makes every CNAME-only domain `missing` (suspended after the usual grace): have their owners publish the TXT record first. See "The CNAME proof" in [Public MCP custom domains](public-mcp-domains.md). |
| `MCP_PUBLIC_DOMAINS_TLS_REPORTER_TOKEN` | *(empty)* | Bearer credential of the edge certificate reporter ([#2941](https://github.com/kagura-ai/memory-cloud/issues/2941), "Edge certificate reports" in [Public MCP custom domains](public-mcp-domains.md)) and of the edge agent's claims list ([#2993](https://github.com/kagura-ai/memory-cloud/issues/2993), "Claims list for an edge agent"). Empty: every report and every claims list is refused (`404`), no statement runs on `public_mcp_domain_tls_reports` and every certificate is `unreported`. Set (with both switches on): reports are accepted and shown and the claims list answers. Apply the revision `f58_2941_domain_tls_reports` before setting it, also when only the claims list is wanted (the credential always switches the reports and the owner's certificate observation on, which read that table), and empty it before downgrading the revision (with the credential set and the table missing, the report route and the owner observation of a live domain answer errors, and the domain maintenance pass logs `public_mcp_domain_tls_report_purge_failed` each run). Once it is emptied, stored reports are neither shown nor deleted; clear them with `DELETE FROM public_mcp_domain_tls_reports;`. A value with a blank refuses start-up; under `ENVIRONMENT=production` it must be at least 32 characters and differ from the system-admin, billing and worker service credentials. Never logged. |

A malformed host name in the routing target, an application host or a
reserved suffix stops the process at start-up; the message names the
variable, never the value.

**The Host guard.** While the switch is on, a request whose `Host` is neither
an application host nor an internal shape (no `Host`, an address literal, a
single label such as `api-blue`, or a name under `localhost`, `local`,
`internal`, `invalid`, `test`, `example`, `home`, `lan`, `corp` or
`home.arpa`) reaches only the public transport on `/mcp` and `/mcp/`, as an
alias; every other path answers `404` without a session, rate-limit,
request-logging or CORS step, and a WebSocket is closed. More than one `Host`
header is refused with `400`. `X-Forwarded-Host` and `Forwarded` are never
read. At start-up the log line `public_mcp_domains_application_hosts` names
the application hosts (a warning when the list is empty).

**Before switching on:**

1. Run the migration first: `alembic upgrade head` runs
   `f51_2809_public_mcp_domains` (it follows the merge revision
   `f50_2807_merge_sync_heads`, beside `f51_2808_managed_sync`; the no-DDL
   merge revision `f52_2808_merge_feed_domains` joins the two and is the
   single head) **before** `MCP_PUBLIC_DOMAINS_ENABLED=true`. The revision creates one new,
   empty table and its indexes, with no foreign key and no statement on any
   existing table: it locks no existing table. (The same `alembic upgrade
   head` runs `f51_2808_managed_sync`, whose foreign keys take locks on
   `sync_installations`, `users` and `memories`, and on the feed tables
   `sync_feeds` and `sync_runs`.) Its
   downgrade drops the table and every binding with it, and so does a plain
   downgrade to `f50_2807_merge_sync_heads` and every downgrade to a revision
   below that: take the alias routing out of the proxy and switch
   the feature off first. Name the target: `alembic downgrade -1` is refused
   at the head (two parents), and
   `alembic downgrade f51_2809_public_mcp_domains` only unmerges
   `f52_2808_merge_feed_domains` and keeps the table. To drop this table
   alone, use
   `alembic downgrade f51_2809_public_mcp_domains@f50_2807_merge_sync_heads`
   (the database is then at `f51_2808_managed_sync`). A plain
   `alembic downgrade f50_2807_merge_sync_heads` also reverts
   `f51_2808_managed_sync` and drops the five managed-feed tables, which the
   v0.164.0 application reads on every content write (see
   [Feed ownership and safe manual operation](ops/feed-managed-sync.md)).
2. List in `MCP_PUBLIC_DOMAINS_APP_HOSTS` every name the API is reached under
   that the four URL settings do not already name (internal service names
   with dots included): once the switch is on, such a Host is treated as an
   alias candidate and answers `404` outside `/mcp`.
3. Put your own registrable domain and sibling hosts in
   `MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES`.
4. Create the routing target record (it must reach the TLS proxy directly) and
   set `MCP_PUBLIC_DOMAINS_ROUTING_TARGET`. Optionally (#2979) create a
   wildcard record `*.<zone>` for a zone used for nothing else and set
   `MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE`, so that one CNAME both routes and
   proves a name.
5. Check that the API container's resolver configuration (`/etc/resolv.conf`)
   reaches a recursive resolver you trust. The application reads DNS through
   it only, with no cache of its own, and does not validate DNSSEC. The new
   runtime dependency `dnspython` is in the image.
6. Confirm that a scheduler leader runs (`SCHEDULER_LEADER_ENABLED` in at least
   one process) and, after switching on, that `public_mcp_domain_maintenance`
   appears in the [operations status](#operations-status-scheduled-jobs-backlogs-llm-lanes--issue-2768).
   **Without a running scheduler leader every alias stops when its 72-hour
   lease passes, under either authority.**
7. Under `entitlement`, publish the `public-mcp-domains` license for the
   workspaces that have the right.
8. Switch the feature on, **then** enable alias routing at the proxy.

**The proxy's duties.** Certificates for customer names, and routing them, are
the proxy's: it asks
`GET /internal/public-mcp-domains/tls-permission?domain=<name>` (no
credential, on the internal network under an internal Host such as
`http://api-blue:8080`; `200` only for an active alias, `404` otherwise, `503`
when it cannot answer within 3 s or 4 such lookups already run in the
process) before it obtains a certificate, keeps `/internal/*` off the
internet, routes only `/mcp` and `/mcp/` on alias names, forwards `Host`
unchanged, refuses a request whose `Host` differs from the TLS server name,
and removes `Cookie` and `Authorization` upstream and `Set-Cookie`
downstream. The query of the permission call is replaced with
`domain=[REDACTED]` in every API log line.

**The job.** `public_mcp_domain_maintenance` (every 15 minutes and once at
scheduler start, only while the switch is on) deletes expired claims and
cooled-down released rows, releases domains whose workspace or publication is
gone, and re-checks every held domain about once an hour: each completed
check renews a 72-hour lease of an active domain whose right is active, and a
lost proof, an ended right or a reserved name suspends it. A run takes at
most 120 s of checks, 200 rows; its integer counts are in the job status.

**Operator command** (where the API runs; works while the switch is off):

```bash
python -m src.cli.public_mcp_domains list [--state S] [--workspace <workspace-id>]
python -m src.cli.public_mcp_domains show (--domain-id <id> | --hostname <name>)
python -m src.cli.public_mcp_domains release --domain-id <id>                  # plan
python -m src.cli.public_mcp_domains release --domain-id <id> --apply --yes    # release with the cooldown
python -m src.cli.public_mcp_domains release --domain-id <id> --skip-cooldown --apply --yes  # delete the row
```

Each change is audited as `cli:public-mcp-domains`. Host names go to the
terminal only.

**Stopping and rolling back.** Take the alias routing out of the proxy
**first**, **then** switch the feature off (`MCP_PUBLIC_DOMAINS_ENABLED=false`)
or roll back to a release without it. While the switch is off, and on a
release without the feature, the application applies no Host rule: a request
under an alias name that still reaches it is treated like any other host, and
on `/mcp` that is the authenticated transport (401 with a sign-in challenge).
The other ways to stop aliases:

- one name or one zone, at once and reversibly: add it to
  `MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES` and restart;
- one name for good: the operator CLI's `release`
  (`python -m src.cli.public_mcp_domains release --domain-id <id>` shows the
  plan, `--apply --yes` acts);
- every alias while the proxy still routes alias names: keep
  `MCP_PUBLIC_DOMAINS_ENABLED=true` and set
  `MCP_PUBLIC_ENDPOINTS_ENABLED=false` (this stops the fixed addresses too).

While the switch is off no job runs: the host names of released rows stay
until you remove them with the CLI or switch the feature on again, and no
lease is renewed.

## Public MCP usage events — Issue #2678

Each completed `tools/call` on a public MCP endpoint is also stored as a privacy-minimised **usage event** (tool, outcome, duration, opaque document keys; no query text, session id, address or client identifier). Schema, loss bounds, retention and the export cursor: [Public MCP usage events](public-mcp-usage-events.md).

| Variable | Default | Effect |
|---|---|---|
| `MCP_PUBLIC_TELEMETRY_ENABLED` | `true` | Persist usage events. Off: no writer runs and only the `public_mcp_call` log line remains. Has no effect while `MCP_PUBLIC_ENDPOINTS_ENABLED` is off (no public calls). |
| `MCP_PUBLIC_TELEMETRY_QUEUE_SIZE` | `2000` | Events held in memory per API process (100–100,000). A public call only enqueues; when the queue is full the event is dropped and counted in a `queue_full` gap row. This is also the most a process crash can lose. |
| `MCP_PUBLIC_TELEMETRY_FLUSH_INTERVAL_SECONDS` | `1.0` | Longest wait before a batch (≤ 200 events) is written (0.1–30). |
| `MCP_PUBLIC_TELEMETRY_WRITE_TIMEOUT_SECONDS` | `5.0` | Time budget of one batch write (0.5–60). A batch that fails twice is dropped and recorded as a `write_failed` gap row. |
| `MCP_PUBLIC_TELEMETRY_RETENTION_DAYS` | `90` | Days events are kept (1–3650); a daily 04:50 UTC job purges older ones. An export cursor older than the purged range answers `410 cursor_expired`. |
| `MCP_PUBLIC_TELEMETRY_SESSION_DETAILS_ENABLED` | `false` | Also store a daily session HMAC (keyed with `AUDIT_HMAC_KEY`) and the client's self-declared, **unverified** family on session-era events. Session counts are connections, not people. |
| `DEPLOYMENT_ID` | `default` | This deployment's name in export envelopes (`[a-z0-9][a-z0-9._-]{0,63}`); not stored per event. |
| `PUBLIC_SEARCH_TELEMETRY_ENABLED` | `false` | Also record REST public searches made with a key bound to a published context, and count the daily visitors such a key reports in `Kagura-Visitor` ([#3035](https://github.com/kagura-ai/memory-cloud/issues/3035), below). Needs `MCP_PUBLIC_TELEMETRY_ENABLED`. Anonymous REST searches are never recorded. Turn it on only after the proxy in front of the API drops `Kagura-Visitor` from its logs. |

The owner's statistics route (`GET /api/v1/resources/{resource_id}/public-mcp/usage-stats`, [#3035](https://github.com/kagura-ai/memory-cloud/issues/3035)) reads these events with no setting of its own: each read has a time budget of about six seconds, reads at most the newest 20,000 searches for its document list, and a workspace can read it 30 times per minute ([Statistics for the owner](public-mcp-usage-events.md#statistics-for-the-owner)).

Search never waits on the event writer: a slow or unavailable database loses telemetry (recorded as gap rows), not availability. A long-running write transaction anywhere on the database server delays the publication of events through the export cursor until it ends; events are late, never skipped. The owner route `GET /api/v1/resources/{resource_id}/public-mcp/usage-health` shows the last 24 hours, the gap rows and the answering process's queue. The daily purge also deletes the daily visitor rows whose UTC day is before its cutoff day.

<a id="after-a-logical-restore-3059"></a>

### After a restore (#3060)

The export order is `(epoch, txid, id)`: `txid` is the inserting transaction, a position of the database server's transaction counter, and `epoch` the export epoch stored in `public_mcp_usage_retention` when the event was written. The retention purge mark is a position in the same order. A **logical restore** (`pg_dump` and `pg_restore`, or any recovery from a logical backup) starts a new server whose counter is below the stored values, and a **physical restore of an older state** (a volume snapshot or base backup taken earlier) rewinds the counter. Either way, without a new epoch, new events would sort below positions readers already hold. A physical copy of the current state (`pg_upgrade`, a fresh base backup) keeps the counter and needs nothing.

**Stop the API for any restore** (both colours) and start it only after the restore and the step below.

**Automatic raise.** At start, before a batch of usage events and before a usage page, the API checks (at most once a minute per process after a success) whether a stored position of the current epoch (the events and the purge mark) is at or above the server's next transaction id. That is never true on a database that was not restored. When it is true, it raises the epoch (one process does; the others find it done) and logs `public_mcp_usage_epoch_raised` (warning, with `reason=counter_behind` and the old and new epoch). Readers then continue from their cursors, new events sort after every restored position, and the restored events are published as final. A failure of the check is logged as `public_mcp_usage_epoch_check_failed` and never stops the start; while it keeps failing in a process, that process writes no usage events (they are recorded as a `write_failed` gap once the check succeeds) and answers usage pages with `503` (`Retry-After: 5`). The check has its own time bound, apart from `MCP_PUBLIC_TELEMETRY_WRITE_TIMEOUT_SECONDS`: a raise may wait up to 3 seconds for usage batches in flight, and once started it runs to its end (it commits, or a server-side timeout ends it) even when the check that started it stops waiting. A raise that fails logs `public_mcp_usage_epoch_raise_failed` (warning, with the error type and the SQLSTATE when the database gave one, at most once a minute per process): its callers may only have logged their own timeout.

**After any restore, before the API starts,** run from `backend/` with the API's environment (e.g. a one-off API container):

```bash
python -m src.cli.public_mcp_usage_epoch raise --dry-run   # the epoch, when it was raised, the signal and the purge mark; changes nothing
python -m src.cli.public_mcp_usage_epoch raise             # raise the epoch
```

The automatic raise cannot see a restore where every stored value is below the new counter (few or no usage events, or an older snapshot whose stored rows are consistent with its counter) while a reader holds a cursor from the old server (a reader whose last page was empty holds one at the old server's horizon). Such a cursor is refused with `410 cursor_expired` while the counter is below it (log `public_mcp_usage_cursor_ahead`, a warning at most once a minute per process; the refused requests themselves are logged at info), and the reader restarts from `oldest_cursor`, receiving the retained events again with the same `event_id`. It would be silent only if that reader stayed away until the new counter passed its cursor. Running `raise` before the API accepts events closes the case completely: every cursor the old server issued is then in an earlier epoch. An unneeded raise costs nothing for the order (old cursors stay valid, new events sort after them), but see the rule below. Exit code 0 when done (or a dry run), 1 on failure (the raise waits at most 3 seconds for the epoch lock; run it again).

**Once the epoch is above 0, no instance of v0.188.0 or earlier may run against the database**, neither the other colour nor a rolled-back image: it orders events by `(txid, id)` across epochs, answers the longer cursors with `400 cursor_invalid`, and advances only part of the purge mark. A colour switch raises the epoch only when the counter is already behind, which is the case only on a deployment restored earlier and never caught up (below); otherwise the signal is false without a restore. So the rule matters for "restore, then start" and for that deployment's first upgrade: finish the switch to v0.189.0 or later before the first start after a restore, and do not roll back below v0.189.0 once `raise --dry-run` shows an epoch above 0.

A deployment restored while it ran v0.188.0 or earlier and never repaired (v0.188.0 logs `public_mcp_usage_txid_order_behind` at every start; the purge mark alone keeps it so, because the mark never moves back): the events written between that restore and the first start of v0.189.0 keep their epoch-0 positions below existing cursors; readers that need them start again without a cursor. Its counter is still behind, so the **first start of v0.189.0 raises the epoch at once**, also while the v0.188.0 colour still serves; decide before the switch ([v0.189.0 upgrade notes](#v01890-usage-export-epoch-3060), item 2).

### REST public searches in the owner statistics (#3035)

1. **Migration.** Run `alembic upgrade head` (revision `f67_3035_public_visitors`) **before** starting the new code: the new code names the two new columns. It adds the nullable columns `caller` and `route` to `public_mcp_usage_events` (each with a CHECK added `NOT VALID` and validated in a transaction of its own; a brief `ACCESS EXCLUSIVE` lock on that table only, under the migration `lock_timeout`), creates the table `public_mcp_daily_visitors`, adds the statistics `pmue_day_counts_stats` (day, tool and outcome of the events, for the owner's day counts), sets `autovacuum_vacuum_insert_scale_factor = 0.01` on `public_mcp_usage_events` (so the pages of recent events are vacuumed soon after they fill), and runs one `ANALYZE` of that table (a bounded sample; these three hold `SHARE UPDATE EXCLUSIVE` briefly, reads and inserts continue). It builds no index. No lock is taken on `users`, `workspaces` or `contexts`. The previous release keeps working on the migrated schema.
2. **The switch.** `PUBLIC_SEARCH_TELEMETRY_ENABLED` defaults to `false`; deploying changes nothing in the statistics. Turn it on after the proxy in front of the API drops `Kagura-Visitor` from its logs (the shipped single-server template does from this release on; [Credential headers in the proxy log](#credential-headers-in-the-proxy-log)); a different proxy, or a CDN in front of it, must be configured the same way.
3. **For every caller, switch or not,** the REST public search now ignores `use_rerank` (no caller is reranked); fetches twice `limit` and reads the returned rows once by primary key to drop repeats and rows that are not the context's live rows (a search can return fewer than `limit`; when that read fails the results are served without it); gives its four rate-limit refusals a `details.reason`; answers `503` `temporarily_unavailable` (`Retry-After: 300`) instead of `500` when the workspace cannot run searches for now, with no reason in the response (the operator line `public_search_failed` carries it); logs the stage timings and the embedding-cache hit on `public_search_completed` (info) and `public_search_failed` (error); and commits a bound key's last-used time right after its context check, before the search.
4. **With the switch on,** a REST public search made with a key bound to a context whose public MCP endpoint is serving is recorded as a usage event of that endpoint (route `rest`, caller `bound_key`) and appears on the owner's card and in the statistics. Not recorded: anonymous REST searches; searches refused because the workspace is capacity-locked or slot-suspended; searches with a key whose plan gives bound keys no allowance; searches of a context whose endpoint is not serving.
5. **Volume.** REST adds at most 200 recorded searches a minute per endpoint (the per-context limit every keyed request passes first) and public MCP at most 120: about 3.2 million event rows per endpoint in 7 days, 13.8 million in 30 and 41.5 million in 90 at that ceiling. The visitor table holds one row per endpoint, UTC day and distinct value: an application that sends one value per page view stores about one row per page view per day (at most one per recorded search), kept for the retention.
6. **Visitor rows** are written per API process in transactions of their own: a group of one endpoint and UTC day once at least ten distinct values are pending, ten minutes after that UTC day ends, and at shutdown; a crash loses that process's pending values. A search answered more than ten minutes after its UTC day ended counts no visitor (the log line `public_mcp_visitors_dropped` with `reason=late`). They are purged by the 04:50 UTC job with the events. Rotating `AUDIT_HMAC_KEY` during a day can count a value twice that day.
7. **Export.** The usage export stream (schema v1) does not carry REST rows; a gap row may count dropped REST events.
8. **Rollback.** A code rollback without downgrading `f67` leaves REST rows that the previous code reads as stateless public MCP recalls (counted and exported by it), visitor rows that are not purged until the new code runs again, and the statistics and the storage parameter (harmless). Downgrading `f67` deletes the REST rows in batches of 5,000 (each committed on its own; inserts continue) and drops the visitor table, the statistics, the storage parameter, both CHECKs and both columns.

### v0.188.0 migrations and per-day counts for the owner statistics (#3051, #3053, #3055, #3020)

1. **Migration.** Run `alembic upgrade head` **before** starting the new code. v0.188.0 has four revisions. The command runs the first two in one transaction and commits it before the third starts, so `f68`'s lock on `memories` is released before `f70` waits for `sync_feeds`; it then runs the constraint swap of the third in a transaction of its own, commits, validates the new constraint in another, and runs the fourth in the transaction that stamps the new head:
   - `f68_3051_carried_text_edit` ([#3051](https://github.com/kagura-ai/memory-cloud/issues/3051)) adds the nullable column `memories.carried_text_edited_at` (no default, no backfill, no index; a catalog change, no rewrite or scan). It takes a brief `ACCESS EXCLUSIVE` lock on `memories` under the migration `lock_timeout` ([Migration lock timeout](#migration-lock-timeout--issue-2300)): behind a long transaction on `memories` (a Sleep run, a bulk import) the upgrade fails after that timeout and applies nothing. Run it again; all four revisions are re-runnable, and the single-server `deploy.sh` retries a lock timeout on its own.
   - `f69_3053_usage_rollup` creates the table `public_mcp_usage_day_counts` (with the index `ix_pmudc_day`), to which the new usage writer adds every batch's calls in the batch's transaction, and `public_mcp_usage_closed_days`. It counts nothing and takes `ACCESS EXCLUSIVE` on the two new tables only.
   - `f70_3055_sync_schema_v2` ([#3055](https://github.com/kagura-ai/memory-cloud/issues/3055)) replaces the CHECK `ck_sync_feed_kind` on `sync_feeds` with one that also allows the kinds `page` and `review`. The drop and the `ADD CONSTRAINT ... NOT VALID` take a brief `ACCESS EXCLUSIVE` lock on `sync_feeds` under the same `lock_timeout`; the commit releases it, and the `VALIDATE` scan holds `SHARE UPDATE EXCLUSIVE` (reads and writes of feeds continue). While a transaction on `sync_feeds` (a feed configuration or run) holds it up, the upgrade waits here holding nothing on `memories`; past the `lock_timeout` it fails with the first two revisions committed and stamped, and the rerun starts at `f70`. If the `VALIDATE` fails or times out, the first two revisions and the constraint swap are already committed; run the command again. It can run before or after the new code. Its downgrade refuses, before changing anything, while a `page` or `review` feed exists or while any installation stores record schema version 2 (its latest `resource_schemas` row), feeds or not: v0.187.0 answers `409` on every feed route of such an installation.
   - `f71_3020_supersede_apply_switch` ([#3020](https://github.com/kagura-ai/memory-cloud/issues/3020)) inserts the `neural_config` row `sleep_supersede_apply_enabled` = `false` (`ON CONFLICT DO NOTHING`: a row an operator already created keeps its value). A single-row insert: `ROW EXCLUSIVE` on `neural_config` only, which reads and writes do not wait for. It can run before or after the new code (the code reads the switch off while the row is missing). Its downgrade deletes only that row.

   None of the four locks `public_mcp_usage_events`, `users`, `workspaces` or `contexts`, so the last `alembic upgrade head` of a multi-step upgrade stays as safe as before (earlier revisions of that step already take the same brief lock on `memories`). v0.187.0 keeps working on the migrated schema: it never names the new column or the new tables, and it writes only the two kinds the wider CHECK still allows.
2. **Backfill.** None in the migration. An hourly job (minute 20, scheduler leader, no setting) closes every retained UTC day that ended at least 15 minutes earlier: it counts the day again from its events, in a transaction of its own per day, newest first, and stops starting days after ten minutes (the next run goes on). Its first run after the upgrade counts the existing events, about one day's events per transaction (an index range scan of `public_mcp_usage_events`; inserts continue). Until a day is closed, the owner statistics count it from the events, as before. The job's runs are listed with the other scheduled jobs; it logs `public_mcp_usage_days_closed` with the number of days closed and left.
3. **Writes.** Each event batch adds one shared advisory lock per UTC day of its calls and one `INSERT ... ON CONFLICT DO UPDATE` of a few rows. Closing a day holds that day's lock exclusively while it counts, so a batch carrying a call of that day (written more than 15 minutes after its day ended) waits for it.
4. **Retention.** The 04:50 UTC purge also deletes the closed marks and the counts of every day that starts before its cutoff.
5. **Changeover.** While a v0.187.0 instance still runs next to the new code, its usage writer adds events without adding them to the day counts and without the day lock. That is harmless for a day that is not closed yet: the close job counts each day again from its events when it closes it. Only a day closed while an old writer could still write a call of that day can be short, and with the 15-minute rule that does not happen in normal operation: a writer stores a call's event within its flush interval (at most 30 s), its write timeout (at most 60 s) and one retry, a few minutes at most after the call, and a call counts for the UTC day it started on, so it would have to run and be written more than 15 minutes after its day ended. If it happens anyway (an old writer's batch stalled past that), the closed day stays short until it is recounted: delete its closed mark (`DELETE FROM public_mcp_usage_closed_days WHERE day = 'YYYY-MM-DD';`) after the last v0.187.0 instance stopped, and the next hourly run counts it again from its events (until then the statistics count that day from the events). A day already past the retention cutoff is not closed again.
6. **Rollback.** A code rollback without downgrading `f69` leaves the two tables unused (v0.187.0 does not read or write them); the days it writes events on are counted again when the new code closes them. Downgrading `f69` drops both tables.

### v0.189.0: usage export epoch (#3060)

1. **Migration.** Run `alembic upgrade head` **before** starting the new code. v0.189.0 has three revisions, run in this order: `f72_3060_usage_epoch` (this section), then `f73_3068_llm_log_user_fact` and `f74_3068_user_fact_mark` ([the user-fact mark](#v01890-the-user-fact-mark-3068)). After a commit point `f72` creates the function `public_mcp_usage_epoch()`, adds `public_mcp_usage_events.epoch` with a constant default before making the function its default (two catalog changes, no rewrite and no scan, under a brief `ACCESS EXCLUSIVE` lock on `public_mcp_usage_events`), and then adds `epoch`, `purged_through_epoch` and `epoch_raised_at` to the one-row `public_mcp_usage_retention` (with the CHECK `epoch >= 0`; a brief `ACCESS EXCLUSIVE` lock on that table), all under the migration `lock_timeout` (unlike the v0.188.0 revisions, this one does lock the events table briefly; behind a long transaction on it the upgrade fails after the timeout and is run again). It takes the events table before the retention table, the order the running previous release reads and purges them in, so it waits behind those transactions instead of deadlocking with them. A commit then releases both locks, and the index `ix_pmue_epoch_txid_id` is built concurrently: `SHARE UPDATE EXCLUSIVE` on the events table (reads and inserts continue) for a time linear in the table, which the retention bounds, with no lock timeout. No lock is taken on `users`, `workspaces` or `contexts`, so the last `alembic upgrade head` of a multi-step upgrade stays as safe as before. The revision reads the database to check for an index left INVALID by an interrupted build, so it does not run offline (`--sql`); it is re-runnable. The index `ix_pmue_txid_id` stays for v0.188.0.
2. **Mixed versions.** While the epoch is 0, v0.188.0 and the new release are interchangeable on the migrated schema (same order, same cursor strings): v0.188.0 never names the new column, and its inserts take the default too. Once the epoch is above 0 (a raise after a restore), no v0.188.0 instance may run ([After a restore](#after-a-restore-3060)).

   **Before the switch, check whether the counter is behind.** It is only on a deployment that was restored earlier and never ran the v0.188.0 catch-up: v0.188.0 logs `public_mcp_usage_txid_order_behind` at every start, and `python -m src.cli.public_mcp_usage_epoch raise --dry-run`, run from a one-off container of the new image after the migration, prints `counter behind: yes`. On such a deployment the first start of the new colour raises the epoch at once, while the v0.188.0 colour still serves: the rollback below this release closes before the new colour is validated (the `f72` downgrade refuses), and until the old colour stops it answers the new cursors with `400 cursor_invalid` and pages across epochs in `(txid, id)` order, so a consumer that alternates between colours restarts or reads events again. No event is lost either way. Choose one before the switch:
   - run the v0.188.0 catch-up first (`python -m src.cli.public_mcp_usage_txid_catch_up`, from a v0.188.0 image; [the v0.188.0 guide](https://github.com/kagura-ai/memory-cloud/blob/v0.188.0/docs/deployment.md#after-a-logical-restore-3059)) until `raise --dry-run` prints `counter behind: no`: the epoch stays 0 and the rollback stays possible; or
   - stop every v0.188.0 instance before the first start of the new release, and accept that there is no rollback below it.
3. **Writes.** Each inserted usage event calls the default function: a shared advisory lock and one primary-key read, a few milliseconds per 200-event batch. The inserting session must be READ COMMITTED (the application's default).
4. **Logs.** Removed with the v0.188.0 startup check and catch-up command: `public_mcp_usage_txid_order_behind`, `public_mcp_usage_txid_check_failed`, `public_mcp_usage_txid_caught_up`, `public_mcp_usage_txid_bound`. New: `public_mcp_usage_epoch_raised`, `public_mcp_usage_epoch_check_failed`, `public_mcp_usage_epoch_raise_failed`, `public_mcp_usage_cursor_ahead`. Move alerts on the old names. A deployment that already ran the catch-up after a restore is in a correct order in epoch 0; nothing happens at the upgrade. One that did not: item 2.
5. **Consumers** of `GET /api/v1/observability/events`: nothing changes while the epoch is 0. After a raise, cursors are longer (opaque) strings and every earlier cursor stays valid; `410 cursor_expired` gains a second cause (a cursor ahead of the server); `503 temporarily_unavailable` with `Retry-After: 5` while a process has not yet confirmed its order after a start; `coverage.unsealed_events` counts only the current epoch.
6. **Rollback.** Before any downgrade, check that `python -m src.cli.public_mcp_usage_epoch raise --dry-run` (from a one-off container of v0.189.0) prints epoch `0`. With an epoch above 0, do not downgrade below `f72`: no v0.188.0 instance may run against the database anyway, so stay on v0.189.0 or later. A downgrade to `f72_3060_usage_epoch` or above (undoing only `f74`, or `f74` and `f73`) is still allowed. A downgrade whose target is below `f72` (`f71_3020_supersede_apply_switch`, `base`) refuses in that case before changing anything, whether the database is stamped at `f74`, `f73` or `f72`: the downgrades of `f74` and `f73` check the target and the epoch first, so `alembic current`, the two `memories` columns and the caller CHECK stay as they were, and there is nothing to repair. The same holds on the way below `f70_3055_sync_schema_v2` for its refusal (a `page` or `review` feed, or an installation on record schema version 2): `f74`, `f73` and `f72` check it first. With the epoch at 0, stop every instance of v0.189.0 and run `alembic downgrade f71_3020_supersede_apply_switch`: it runs the downgrades of `f74` and `f73` first ([the user-fact mark](#v01890-the-user-fact-mark-3068), items 1 and 5), then drops the index, the column and its default, the function and the three retention columns. If a downgrade stops on a lock timeout part way, run the same downgrade again before any upgrade: a timeout in the `VALIDATE` of `f73`'s downgrade leaves `alembic current` at `f73_3068_llm_log_user_fact` with the previous CHECK already committed, and an `alembic upgrade head` from there would run only `f74` and leave the CHECK without `user_fact_mark`.

### v0.189.0: the user-fact mark (#3068)

1. **Migration.** Run `alembic upgrade head` **before** starting the new code: the new code reads the two new columns wherever it loads a memory row. Two of v0.189.0's three revisions, after `f72_3060_usage_epoch` ([usage export epoch](#v01890-usage-export-epoch-3060)):
   - `f73_3068_llm_log_user_fact` widens the CHECK `valid_llm_call_log_caller` with `'user_fact_mark'` (appended). The drop and the `ADD CONSTRAINT ... NOT VALID` take a brief `ACCESS EXCLUSIVE` lock on `llm_call_log` (no scan); the VALIDATE then runs in a transaction of its own under `SHARE UPDATE EXCLUSIVE` (reads and writes continue). Behind a long transaction on `llm_call_log` the ALTER fails after the `lock_timeout`; `alembic current` then shows `f71_3020_supersede_apply_switch` although `f72` is fully applied (its stamp shares `f73`'s transaction): run `alembic upgrade head` again, which runs `f72` once more (its brief locks on the two usage tables, the index kept) before `f73` and `f74`. Its downgrade restores the previous CHECK, keeps the ledger rows and validates only when none of them is a `user_fact_mark` row.
   - `f74_3068_user_fact_mark` adds the nullable columns `memories.user_fact` (boolean) and `memories.user_fact_digest` (32 characters): no default, no backfill, no index; a catalog change, no rewrite or scan, under a brief `ACCESS EXCLUSIVE` lock on `memories` within the migration `lock_timeout` (behind a long transaction on `memories` the upgrade fails fast: run it again. `alembic current` then shows `f72_3060_usage_epoch`, and the rerun runs `f73` once more, with its brief lock on `llm_call_log` and its VALIDATE scan, before `f74`). It starts after `f73` committed, so the lock on `memories` is never held while waiting for `llm_call_log`. Its downgrade drops both columns.

   Neither locks `users`, `workspaces` or `contexts`, so the last `alembic upgrade head` of a multi-step upgrade stays as safe as before. v0.188.0 never names the new columns or the new caller and keeps working on the migrated schema while the usage export epoch is 0 ([usage export epoch](#v01890-usage-export-epoch-3060), item 2, says when it may no longer run).
2. **The switch.** `USER_FACT_MARK_MODE` defaults to `off`: deploying changes nothing in recall or in what is sent to a model. Setting it to `llm` sends the text of the eligible memories of **every context whose `user_facts_lane` is already on** to the Sleep judge model (the paragraph **The user-fact mark** next to the supersede judge's settings says what is sent, the caps and the cost). From then on only the context owner or a workspace owner/admin may change a context's `user_facts_lane` (an editor gets `403` `AUTH-101` / `permission_denied`); with the switch `off` editors keep changing it as before.
3. **Clients.** With the switch on, a `user_facts` row may carry any `type`, not only `fact`: a client that assumed `type == "fact"` there must not. A row in the lane only by the mark is returned to its author and the author's linked accounts only; `fact` rows are returned to every reader of the context as before.
4. **Existing rows.** Rows written before the switch are judged at their next embed (an edit, or a re-queue); until then the lane reads them only if they are typed `fact`. From v0.191.0 the [backfill command](#user-fact-mark-backfill--issue-3068) judges them for one context.
5. **Rollback.** A code rollback without a downgrade leaves the columns and the vector payload key `user_fact` unread. A downgrade to `f73_3068_llm_log_user_fact` or `f72_3060_usage_epoch` is always allowed; one whose target is below `f72` refuses, before the downgrade of `f74` or `f73` changes anything, while a usage export epoch above 0 is stored ([usage export epoch](#v01890-usage-export-epoch-3060), item 6: check `raise --dry-run` first). After a downgrade and a re-upgrade, points may still carry `user_fact: true` over rows that are no longer marked; the lane drops such hits when it reads the row and they are corrected at the row's next judgement.

### v0.190.0: the user-fact mark as a plan feature (#3076)

1. **No migration**, and no setting has to change: `USER_FACT_MARK_REQUIRE_PLAN` defaults to `false`, which judges every workspace as v0.189.0 did and runs no plan query.
2. **A deployment that sells plans** sets `USER_FACT_MARK_REQUIRE_PLAN=true` before, or in the same deploy as, `USER_FACT_MARK_MODE=llm`: the mode alone judges every tier. With the gate on, only workspaces whose plan has `user_fact_mark` (M and above in the default tiers) are judged; the others cost no call, no cap count and no ledger row, and their lane returns `fact` memories. See **The user-fact mark** next to the supersede judge's settings.
3. **`PLAN_<KEY>_FEATURES` overrides** replace the whole set: add `user_fact_mark` to each tier that keeps the mark. Add it only together with the v0.190.0 code or after it: v0.189.0 does not know the name and refuses to start with it (`PLAN_<KEY>_FEATURES: unknown feature(s) user_fact_mark`), so a v0.189.0 process that starts after the variable changed (an old instance restarted while the new one rolls out, or a rollback) does not come up. Keep the name out of the environment of every v0.189.0 process.
4. **Clients.** Additive only: `user_fact_mark_state` on the search config (REST, and the MCP `update_search_config` / `get_context_info` results, where it is left out when undetermined), `user_fact_mark` on each plan tier row, and `features.user_fact_mark_require_plan` in `/system/info`. The `Returns:` text of `update_search_config` and the `get_context_info` guide name the new key.
5. **Rollback.** No schema changed, but two settings matter before a code rollback to v0.189.0:
   - Remove `user_fact_mark` from every `PLAN_<KEY>_FEATURES` override first: v0.189.0 refuses to start on it (item 3).
   - v0.189.0 does not read `USER_FACT_MARK_REQUIRE_PLAN` and judges every workspace while `USER_FACT_MARK_MODE=llm`. To keep the tiers without the feature unjudged, set the mode to `off` in the same rollback; the lane then returns `fact` memories only, on every plan.

   Marks stored while the gate was on are the same rows and keys as in v0.189.0, which reads them on every plan while the mode is `llm`.

### v0.191.0: user-fact mark backfill (#3068)

1. **No migration and no new setting.** `alembic heads` stays `f74_3068_user_fact_mark`.
2. **The command.** `python -m src.cli.user_fact_backfill --context <uuid>` judges the memories of
   one context that have no verdict for their text yet ([User-fact mark backfill](#user-fact-mark-backfill--issue-3068)). It
   plans by default; `--apply --yes` judges. `USER_FACT_MARK_MAX_BULK_CALLS_PER_DAY` (default 500)
   now has a caller: the command's calls count on it, apart from the write-time cap.
3. **Write-time changes.** A memory carrying the erased-author marker is never judged, and a verdict
   is stored only if the memory, read again under its row lock after the call, still holds the
   judged text and is still one the mark judges. A re-assert whose vector payload could not be
   written is now reported as `payload_failed` (before, it counted as `reasserted`).
4. **Rollback.** No schema changed. v0.190.0 has no backfill command; marks a backfill stored are
   the same rows and keys as those written at write time, and v0.190.0 reads them.

### v0.191.0: activity reads during a synchronization (#3075)

1. **No migration, no new setting, no table lock.** A rolling deploy is safe in either mix of
   v0.190.0 and v0.191.0 processes: a new activity read beside an old worker request is refused as
   before, and a new worker request beside an old read waits as before.
2. **Activity reads.** The six `GET .../activity` routes proceed during a worker request of the
   same workspace and no longer delay one ([Member API](ops/sync-activity.md#member-api)).
   `POST .../activity/requests`, the human record reads and the management reads still answer
   `409` while a worker request runs.
3. **`Retry-After: 1`.** A `409` (`RES-002`) for a held row lock now carries the header, on the
   standard error body and on the workspace synchronization routes; the worker protocol routes are
   unchanged. Status, code and message texts are unchanged, so no client has to change.
4. **Waiting on the workspace row.** Activity reads and worker requests share the workspace row. A
   change that needs the row to itself (a memory save, a member addition, a role change) waits
   until no activity read and no worker request holds it, which can be longer than before while
   reads overlap a long synchronization.
5. **Rollback.** No schema changed. v0.190.0's activity reads answer `409` during a worker request
   again, and its lock-wait answers carry no `Retry-After`.

### v0.191.0: the recall LLM selector is switched off (#3077)

1. **No migration, and no setting has to change.** Recall no longer runs the selector for any
   context ([Recall LLM selector](#recall-llm-selector-removed-in-v01920-2144-3077)).
   Instances still on v0.190.0 keep running it until they are replaced.
2. **Settings.** `LLM_SELECTOR_REQUIRE_PLAN`, `LLM_SELECTOR_TIMEOUT_SECONDS`,
   `LLM_SELECTOR_MAX_ROWS`, `LLM_SELECTOR_MAX_PROMPT_CHARS`, `LLM_SELECTOR_MAX_CALLS_PER_DAY` and
   `PLAN_<KEY>_MAX_LLM_SELECTOR_CONTEXTS` are read, validated at start-up as before and ignored.
   Leave them or remove them.
3. **Clients.** `llm_selector_enabled` is still accepted and stored, and `llm_selector_effective`
   is always `false`. Turning the flag on is no longer answered `403` `FEAT-001` or `429`
   `QUOTA-001`. `quota_usage` no longer lists the `llm_selector` meter and the operations status no
   longer lists the `recall_selector` lane. The field, the tool argument and the reply keys are
   removed in a later release: stop sending `llm_selector_enabled`.
4. **Logs.** No longer written: the `recall_selector_*` events, `llm_selector_deactivated_by_plan`,
   `llm_selector_status_load_failed`, `select_ms` on `recall_completed` and the `selector_applied` /
   `selector_dropped_count` keys of the recall audit row. Drop alerts and dashboards that read them.
5. **Rollback.** No schema changed. v0.190.0 reads the stored flags again, including flags stored
   while v0.191.0 ran. Where `LLM_SELECTOR_REQUIRE_PLAN` is off, every stored flag takes effect;
   where it is on, the plan and its cap apply again at recall time, so a flag stored on a plan
   without the feature or past the cap stays inactive. To see which contexts have the flag stored
   before a rollback (ids only):

   ```sql
   SELECT context_id FROM context_search_configs WHERE llm_selector_enabled IS TRUE;
   ```

### v0.192.0: the recall LLM selector is removed (#3077)

1. **No migration.** The columns `llm_selector_enabled` and `llm_selector_enabled_at` of
   `context_search_configs` stay in the database, unread and unwritten, and are dropped in
   v0.193.0, so that the previous release keeps working while both run during a deploy
   ([Recall LLM selector](#recall-llm-selector-removed-in-v01920-2144-3077)).
2. **Settings.** The removed variables are ignored if still set; remove them from the environment
   at your convenience. A `PLAN_<KEY>_FEATURES` value that still lists `llm_selector` is accepted
   and the name is ignored; remove it there too.
3. **Clients.** MCP callers must stop sending `llm_selector_enabled` to `update_search_config`
   (REST ignores it). Clients that read the removed answer keys find them absent. Dashboards on
   `select_ms` have had nothing to read since v0.191.0; the stage name is gone.
4. **Rollback.** No schema changed, so v0.191.0 runs on the same database and reports the stored
   flags again (still without effect). On v0.190.0 a stored flag takes effect again; this release
   offers no way to change a stored flag. To list the contexts that store one (ids only):

   ```sql
   SELECT context_id FROM context_search_configs WHERE llm_selector_enabled IS TRUE;
   ```

### v0.193.0: a per-context user-fact mark setting (#3095)

1. **Migration** `f75_3095_context_mark_setting`: adds `context_search_configs.user_fact_mark`
   (`VARCHAR(20) NOT NULL DEFAULT 'auto'`) and the CHECK `user_fact_mark_check`. A catalog change
   with a constant default, no rewrite and no backfill; a brief `ACCESS EXCLUSIVE` lock on
   `context_search_configs` only (the `ADD COLUMN` and the `ADD CONSTRAINT ... NOT VALID`), then a
   `VALIDATE` in its own transaction under `SHARE UPDATE EXCLUSIVE`, which lets reads and writes go
   on. No other table is locked. Run it before starting the new code; v0.192.0 keeps working
   against the migrated schema (it never names the column; its INSERTs take the default `auto`).
2. **No setting changes.** Nothing is judged that was not judged before.
3. **Order.** Run the migration, then start every API instance (and worker) of this release, then
   the web UI. Start the web UI only after no instance of the previous release serves the API: it
   is the only client that sends the field, and an older instance drops it.
4. **Clients.** Additive: the field `user_fact_mark` and the value `context_off` of
   `user_fact_mark_state`. A client that matches the state exhaustively should accept the new value;
   it appears only for a context someone set to `off`. An MCP client that sends `user_fact_mark` to
   an older server is refused (`invalid_argument`). An older REST server ignores the field and
   answers 200: a `PUT` that turns the lane on with `user_fact_mark: "off"` then turns the lane on
   with the mark running. Check that the answer carries `user_fact_mark` with the value you sent;
   the web UI does and says so when it was not stored.
5. **Upgrading with both versions serving.** Until the last instance of the previous release stops,
   it ignores the setting everywhere:
   - *Judging*: a memory of a context set to `off` through a new instance can be judged by an old
     API or worker process (its text is sent to the judge model).
   - *Reading*: an old instance's lane reads stored marks, so a recall it serves returns marked
     memories of a context set to `off`.
   - *A lost `off`*: a REST `PUT .../search-config` with
     `{"user_facts_lane": true, "user_fact_mark": "off"}` that lands on an old instance is answered
     200, turns the lane on and drops `off`; the context is then judged like any other. The answer
     carries no `user_fact_mark`, which is how a client can tell. MCP is not affected (an old
     instance refuses the unknown argument).

   Keep the overlap as short as the deploy allows and switch the web UI last. Nothing to clean up
   afterwards: a mark stored in the window is kept and not read once only new code runs.
6. **Rollback.** v0.192.0 does not read the setting: after a code rollback a context set to `off`
   is judged again while its lane is on and `USER_FACT_MARK_MODE=llm`. Count such contexts first:

   ```sql
   SELECT count(*) FROM context_search_configs
    WHERE user_fact_mark = 'off' AND user_facts_lane IS TRUE;
   ```

   Above 0, set `USER_FACT_MARK_MODE=off` for the time of the rollback. Keep the schema (v0.192.0
   works with the column); a downgrade of the revision drops the stored choices.

### v0.193.0: the selector columns are dropped (#3077)

1. **Upgrade from v0.192.0.** Migration `f77_3077_drop_selector_columns` drops
   `llm_selector_enabled` and `llm_selector_enabled_at` from `context_search_configs`
   (`DROP COLUMN IF EXISTS`; a database built without them is left as it is). A catalog change, no
   rewrite: a brief `ACCESS EXCLUSIVE` lock on `context_search_configs` only, under the migration
   lock timeout. v0.192.0 never names either column, so it keeps serving while the migration runs
   and until the new code takes over. An older release maps them and fails on the migrated schema:
   upgrade to v0.192.0 first, then to v0.193.0.
2. **Admin clients.** The admin answers no longer carry `max_llm_selector_contexts` (plan tiers,
   and the `base` and `effective` breakdowns of the workspace quotas) or `llm_selector_deactivated`
   (plan-change result); v0.192.0 sent them with fixed values (`0`, `[]`). A client that reads
   these keys strictly must be updated before the upgrade. No setting changes; nothing reads the
   columns since v0.192.0.
3. **Rollback.** A rollback to v0.192.0 works without the columns; keep the schema. A rollback to
   an older release needs the columns back: `alembic downgrade` past this revision adds them again,
   every context reading the flag off (the values stored before the upgrade are gone).

### v0.193.0: stored conversation turns (#3091)

1. **Migration.** An upgrade from v0.192.0 runs four revisions, in this order:
   - `f75_3095_context_mark_setting`: a brief `ACCESS EXCLUSIVE` lock on `context_search_configs`
     (see the user-fact mark setting above).
   - `f76_3091_turn_rows_index`: starts with a commit point, then builds the partial index
     `idx_memories_turns_live` on `memories` with `CREATE INDEX CONCURRENTLY`: `SHARE UPDATE
     EXCLUSIVE` on `memories` (reads and writes go on) for two scans of the table, with no lock
     timeout; it waits for transactions open on `memories` to end. It does not run with
     `alembic upgrade --sql` (it reads the database for an invalid leftover of the index).
   - `f77_3077_drop_selector_columns`: a brief `ACCESS EXCLUSIVE` lock on `context_search_configs`
     (see the selector columns above).
   - `f78_3091_store_turns`: starts with a commit point (it releases the lock f77 took), then a
     brief `ACCESS EXCLUSIVE` lock on `contexts` for four `ADD COLUMN`s with constant defaults (no
     rewrite) and two `NOT VALID` CHECKs, each validated in a transaction of its own under `SHARE
     UPDATE EXCLUSIVE`.

   No revision locks `users` or `workspaces`. Run the migration before the new code; the previous
   release keeps working against the migrated schema.
2. **With `STORE_TURNS_ENABLED` off** (the default) no turn is stored and no context can turn the
   setting on. One change reaches every deployment: a write of type `conversation` answers with
   the lint entry `store_turns_off` (the context does not store conversation turns, so the write
   was stored as an ordinary memory) and no longer draws `user_fact_type`. The new daily job
   `turn_retention_sweep` (03:30 UTC) runs and finds nothing to do while no context has ever had
   the setting.
3. **Turning the switch on** is a configuration change of its own, made only after every instance
   of the previous release has stopped serving, never in the deploy that brings this release (see
   [Stored conversation turns](#stored-conversation-turns)). Before it: the user-fact mark is on
   (`USER_FACT_MARK_MODE=llm`), and the deployment's own privacy notice covers stored conversation
   content and its retention period.
4. **Rollback.** Turning the switch off removes no stored turn. The previous release counts every
   live stored turn against the memory limit, runs no retention for them, may merge them in Sleep,
   and has no guard that keeps their contexts private (a context could then be shared with its
   turns in it). Before a rollback, count the live stored turns:

   ```sql
   SELECT count(*) FROM memories
    WHERE source = 'conversation_turn' AND deleted_at IS NULL;
   ```

   Above 0, have the stored turns deleted first (their context owners delete them, or a shorter
   retention period lets the daily job remove them) until the count is 0, or roll forward instead.
   Keep the schema: the previous release works with the new columns and the index; a downgrade of
   the revisions drops which contexts had the setting on.
5. **Admin context recovery** restores stored turns as ordinary memories without retention (the
   search store does not record the class).

### v0.194.0: judging stored turns (#3098)

1. **No migration.** The schema is the one of v0.193.0; `alembic heads` prints the same head.
2. **The turn lane.** The judgement of a stored turn after its embed counts on a cap of its own:
   the plan's `turns_per_day`, at most `USER_FACT_MARK_MAX_TURN_CALLS_PER_DAY` (unset by default).
   It no longer uses up `USER_FACT_MARK_MAX_CALLS_PER_DAY`, which now covers every other memory.
   Judge calls count on up to three caps per workspace per UTC day: after embeds of memories, after embeds
   of stored turns, and bulk (the backfill command and the catch-up). `user_fact_mark_cap_reached`
   and the `llm_call_log` rows can carry `lane` `turn`.
3. **A new scheduled job**, `turn_mark_catch_up` (02:30 UTC, leader-only, single-flight), judges
   stored turns left without a verdict ([Judging stored turns](#judging-stored-turns)). It does
   nothing where no stored turns wait or the mark is off. It counts on the bulk cap, so on a day it
   judges turns the backfill command finds less of that cap left. `TURN_MARK_CATCH_UP_ENABLED=false`
   turns it off alone.
4. **Retention holds unjudged turns.** `TURN_UNJUDGED_HOLD_DAYS` (default 7, 0 to 30) keeps a stored
   turn the mark has not judged yet (embedded, not erased) up to that many days past its period,
   where the mark runs for its context and the catch-up is on; the turns of a deleted workspace are
   removed at the period, as before. `TURN_UNJUDGED_HOLD_DAYS=0` keeps the v0.193.0 behaviour. Retention now finds its
   contexts by the stored turns they hold, so turns are also removed in a context whose setting
   history is not known.
5. **Notice version 2.** The store_turns notice names the hold (when it is above 0). Contexts turned
   on under version 1 stay on; a client that sends `ack` `1` to turn a context on gets the notice
   again (`store_turns_notice_required` over REST, `status: "notice"` over MCP) and sends `2`. Read
   the new wording against your own privacy notice before turning `STORE_TURNS_ENABLED` on.
6. **Clients.** Additive: `unjudged_count` and `unjudged_hold_days` on
   `GET`/`PUT /api/v1/contexts/{id}/store-turns`, `stats.turns_unjudged` on `get_context_info`
   (only when above 0).
7. **Upgrading with both versions serving.** Until the last v0.193.0 instance stops, its
   judgements of stored turns count on `USER_FACT_MARK_MAX_CALLS_PER_DAY`, and if it runs the 03:30
   retention it applies no hold. The web UI sends back the notice version the API gave it, so either
   order of API and web UI works; a web UI of v0.193.0 shows the server's text of version 2.
8. **Rollback.** v0.193.0 runs no catch-up and no hold: turns waiting for a verdict past their
   period are removed at its next retention run. Nothing to clean up in the schema.

### v0.195.0: Stored conversation turns: refused off-state writes, web-only turn-on (#3104)

1. **No migration.** The schema is unchanged.
2. **Breaking for clients that send turns where they are not stored.** A memory of type
   `conversation` written to a context that does not store turns (the setting off, or a shared,
   public, resource or connector context) is refused with a 409 `RES-002` / MCP `conflict`, reason
   `store_turns_off`, and nothing is stored. It used to be stored as an ordinary memory with the
   lint entry `store_turns_off`; that lint entry is gone. Rows stored that way stay as they are.
   An edit that gives another memory the type `conversation` is refused as well. With
   `STORE_TURNS_ENABLED` off (the default) this is the one change that reaches every deployment.
3. **Turning the setting on is web-only.** `update_context(store_turns=true)` and the REST `PUT`
   with an API key or an OAuth access token are refused (403 `AUTH-101`, a message naming the web
   setting); the `GET` reports `disabled_reason: "web_session"` to such callers and a new
   `can_turn_off`. `store_turns_ack` left the MCP tool: a client that still sends it gets the
   unknown-argument error. Turning the setting off works with a user credential in the web UI,
   over REST and with the MCP tool, while the workspace is over its capacity too, and for the
   person whose private context it is whatever their workspace role; not on the Google and
   Microsoft 365 tool views, and not with an agent credential.
4. **Notice version 3.** The web UI shows it and its checkbox is consent; it names the turns kept
   past the period exactly, that both sides are stored as sent, that the judgement is turned on for
   the context, and secrets and sensitive personal information. Contexts turned on under an earlier
   version stay on. Read the wording against your own privacy notice before turning
   `STORE_TURNS_ENABLED` on.
5. **Upgrading with both versions serving.** A web UI of the previous release shows the server's
   own text of version 3 and sends its version back, so either order of API and web UI works.
   An instance of the previous release still accepts a `conversation` write to a context that does
   not store turns (as an ordinary memory) until it stops.
6. **Rollback.** The previous release stores such writes as ordinary memories again and accepts
   turning the setting on over MCP and API keys. Nothing to clean up in the schema.

### v0.195.0: private contexts on member removal and account erasure (#3110)

1. **No migration.** The schema is unchanged.
2. **Member removal deletes private contexts.** Removing a member deletes each live private
   context the member created in the workspace, with every memory in it (stored conversation
   turns and rows others wrote there included), as an ordinary context deletion does: a soft
   delete with `deleted_by = 'system:member-removal'`, the files soft-deleted, the resource tokens
   of a context with a `resource_id` revoked, the vector points removed after the commit. A
   private context a linked account of the same person wrote in and can own passes to that
   account. The member's memories in private contexts other members created are tombstoned too.
   Shared contexts, connector write targets and the member's memories in shared contexts still
   move to the owner. Contexts that earlier removals handed to an owner are left as they are.
3. **Restoring.** `GET /api/v1/admin/contexts/deleted?deleted_by=system:member-removal` lists
   such contexts; the CLI `restore_context` or `POST /api/v1/admin/contexts/{context_id}/restore`
   brings one back with the memories the tombstone sweep has not erased yet (stored turns do not
   come back, see [Restoring a deleted context](#restoring-a-deleted-context--issue-1804)). It
   keeps its creator, the removed person.
4. **A new audit row.** Each removal writes one `audit_logs` row with action
   `workspace_member_removed_data`, `resource` `workspace:<id>`, the acting owner as `user_id`
   (`system:member-removal` when none is known) and counts only in `user_metadata`:
   `private_contexts_deleted`, `private_contexts_to_linked_account`, `private_memories_deleted`,
   `shared_contexts_moved`, `memories_moved`. No admin route lists this action; read it in
   Postgres:

   ```sql
   SELECT created_at, user_id, resource, user_metadata FROM audit_logs
   WHERE action = 'workspace_member_removed_data' ORDER BY created_at DESC LIMIT 50;
   ```

5. **Account erasure** deletes every private context the person created, in every workspace
   (after the linked-account hand-over and the connector write-target re-own), with every memory
   in it, and the person's memories in private contexts other people created. New counts in the
   erasure summary: `private_contexts_deleted`, `private_context_memories_deleted`,
   `private_context_bound_api_keys_deleted`, `private_context_resource_tokens_revoked`,
   `memories_in_others_private_contexts_deleted` and, after the commit,
   `private_context_points_failed`.
6. **`transfer_context_creator`** refuses a context that holds stored conversation turns unless
   `--delete-turns` is given; the `--repair-payloads` sweep follows the same rule for the turns
   `--from` still holds.
7. **Rollback.** The previous release hands a removed member's private contexts to the owner
   again. What this release deleted stays deleted (a soft-deleted context can still be restored
   as above). Nothing to clean up in the schema.

### v0.196.0: a storage limit of 0 means no file storage; negative plan limits refuse startup (#3112)

1. **No migration.** The schema is unchanged.
2. **`PLAN_<KEY>_STORAGE_LIMIT_BYTES=0` now means no file storage**, the zero-floor rule every
   other quota follows. Before this release the upload reservation and the usage dashboard read
   0 as "no limit" while the capacity lock, downgrade eligibility and the plan comparison table
   read it as "none". Now every upload on such a tier is refused with the ordinary storage quota
   error (`429`, `QUOTA-001`, `quota_type` `storage_bytes`, `limit` 0), the usage API reports the
   storage `limit` as `0` (the dashboard shows "not included") instead of `null`, and a storage
   add-on does not lift a base of 0. Files already stored stay readable and can be deleted.
   **Breaking:** a deployment that set a storage limit to 0 to mean "unlimited" must set a large
   value instead (for example `PLAN_PRO_STORAGE_LIMIT_BYTES=1099511627776`, 1 TiB) before it
   upgrades. The four default tiers have positive limits and behave as before.
3. **Negative plan limit overrides refuse startup.** Every numeric `PLAN_<KEY>_*` override
   (contexts, memories, memories/day, MCP calls/day, storage, sleep-enabled contexts, stored
   turns, turns/day, owned-workspace grant, embedding spend caps) must be 0 or more; a negative
   value stops the process with `PLAN_<KEY>_<NAME> must be 0 or more (got <value>)`. Check the
   environment for negative values before upgrading.
4. **Rollback.** The previous release reads a storage limit of 0 as "no limit" again and accepts
   negative overrides. Nothing to clean up.

### v0.196.0: a permission for `eligible_for` on a granted Max plan (#3114)

1. **Migration `f79_3114_eligible_on_grant`, before the new code.** It adds
   `workspaces.eligible_on_grant` (boolean, default false) and two nullable columns to
   `plan_changes`, and sets the permission for every workspace on the Max plan whose plan is not
   from billing (`entitlement_source` `admin_grant`, soft-deleted workspaces included). It takes a
   brief `ACCESS EXCLUSIVE` lock on `plan_changes` and commits it, then one on `workspaces`
   (catalog-only column add, then an `UPDATE` of the Max rows), each under the migration
   `lock_timeout`; no table is rewritten, and no lock on one table is held while waiting for the
   other. The previous release never names the columns, so it keeps working against the migrated
   schema.
2. **`eligible_for=kagura-public` on a granted Max plan** now needs the permission
   ([OIDC workspace access](ops/oidc-workspace-access.md#kagura-public-eligibility)). The
   migration keeps every workspace granted Max before it ran eligible; a workspace granted Max
   after it starts without the permission, including one the previous release granted while the
   new code rolls out: after the rollout, check the Max grants made since the migration and set
   the permission where it is wanted. A system administrator sets or clears it in the admin
   UI next to the plan change, or with
   `PUT /api/v1/admin/plans/workspaces/{workspace_id}/eligible-on-grant`; each change is in the
   plan change audit log. A Max plan from billing is not affected.
3. **Rollback.** `alembic downgrade f78_3091_store_turns` drops the three columns (and with them
   which workspaces were permitted); the previous release then counts every granted Max again.
   From this release's head the command also downgrades `f80_key_issuer` and drops the key
   marking with it (member credentials, item 6); there is no downgrade of f79 alone.
   A later re-upgrade runs the backfill again on the state at that time: every workspace then on
   a granted Max plan is permitted again, including one an administrator had cleared.

### v0.196.0: member credentials

1. **Migration `f80_key_issuer`** adds `api_keys.issued_by_user_id` (nullable, no default) and
   fills it for existing keys (below). It takes a brief `ACCESS EXCLUSIVE` lock on `api_keys` for
   the column and commits it before the backfill, which then takes row locks on the keys it marks
   only; it reads `audit_logs`, `workspace_operation_history` and `workspace_connectors` without
   locking them. Run it before the new code (`alembic upgrade head`); the previous release never
   names the column.
2. **Administrators revoke, members reissue.** "Regenerate" on another member's API key or OAuth
   app secret (`.../members/{user_id}/credentials/api-key/regenerate`, `.../oauth/regenerate`)
   revokes it and issues nothing (`"status": "revoked"`, secret `null`); the member is emailed and
   creates the replacement. Revoking another member's OAuth app secret also ends the app's
   grants in the same transaction: its pending authorization and device codes are deleted and
   every access and refresh token it was issued is revoked. A member regenerating their own
   secret leaves the app's tokens as they are. `rotate-kmc-key` returns the new connector key only to the key's owner
   (`kmc_api_key_returned`); the worker gets it with its configuration.
3. **Connector keys of a departing member** move to the workspace's owner under a new secret
   (member removal, account erasure, administrative deletion, `delete_admin`): the connector's
   `config_version` is bumped and its worker picks the key up on its next poll. A worker
   configured with a static key instead of its config needs the new key from the key's owner.
4. **Secrets handed out before the upgrade keep working until replaced** (in shared contexts; a
   key the migration marks loses its holder's private contexts at once, item 5). List them once,
   read only, with the upgrade time as the cut-off:

   ```bash
   python -m src.cli.delegated_credentials --before <upgrade time, ISO-8601>
   python -m src.cli.delegated_credentials --workspace <uuid>   # one workspace
   ```

   Each line names the workspace, the holder, who was given the secret and the key prefix or
   OAuth client id (never a secret). `issued_by_other`: the holder regenerates their own key, or,
   for a connector key, its owner calls `rotate-kmc-key`; `connector_key_moved`: the key's owner
   rotates it; `oauth_secret_issued_by_other`: the member regenerates the secret. The history it
   reads exists from v0.154.0 on, is recorded only while the workspace's plan has the operation
   history feature (Pro and above by default) and is kept for the history retention period (90
   days plus any retention add-on): a member whose key or OAuth secret an administrator
   regenerated before that release, in a workspace without the feature, or longer ago than the
   retention should regenerate it too. A key a workspace owner provisioned for a member with an
   owner API key (item 5) records no such history and is not listed: before the upgrade find it
   in the `member_api_key_provisioned` rows of `audit_logs` (`resource` `api_key:<public id>`);
   after the migration it is marked (`SELECT workspace_id, user_id, key_prefix, public_id FROM
   api_keys WHERE issued_by_user_id IS NOT NULL AND revoked_at IS NULL` lists every marked key,
   and its holder sees it as `issued_by_other` in their key list). A `connector_key_moved` line
   can also name a later key of a connector (one whose rotation left no history), which the
   migration does not mark; rotating it as above is harmless. Exit code 1 when anything is listed.
5. **Keys issued by someone other than their holder reach no private context of the holder.**
   A key a workspace owner mints for a member with an owner API key
   (`POST .../members/{user_id}/credentials/api-keys`, service identities and agent workloads)
   records the owner as its issuer. Such a key still acts as the member in shared contexts, but
   the member's private contexts are out of its reach on every path (REST, MCP, connectors,
   agent-bound keys in `shadow` and `enforce` mode, cross-context reads, a default context, an
   identity link): they are not listed, read, written or exported, and the key cannot create a
   context, make one private, mint keys or pass any owner/admin check (on MCP it acts as a member
   at most: no connector, resource, agent or secret administration), even if the member is an
   administrator or is promoted later. The member sees the key in
   their list marked as issued by someone else (`issued_by_other`) and can revoke it; a key the
   member regenerates themselves is theirs again. The migration marks existing keys from the
   records that name an issuer: owner-provisioned keys (audit log), keys whose latest recorded
   issue was by another account (operation history, from v0.154.0 on, in workspaces whose plan
   recorded it and within its retention, including keys an
   administrator regenerated and connector keys an administrator rotated before this release),
   and a connector's first key held by someone other than the connector's provisioner with no
   recorded issue. A key with no record stays as it was; the listing in item 4 shows what the
   history names. A key an owner provisions, or an administrator regenerates, between the
   migration and the new code is not marked: once the new code is up, run
   `python -m src.cli.delegated_credentials --mark --before <cut-off>` with the time the last
   instance of the previous release stopped serving as the cut-off (it reads issues recorded
   before that time only, fills unmarked keys only and prints how many it marked; `--mark`
   without `--before` is refused). A connector key that an administrator other than its holder
   rotated through a new instance before that time is marked too: rotate it again.
   - **Connectors.** Connectors create their write target as a private context. A connector key
     the migration marks (an administrator rotated it, or it moved on its provisioner's
     departure) stops writing there and recall answers "not found". After the upgrade, any
     administrator rotates the connectors the listing of item 4 names or whose writes fail
     (`rotate-kmc-key`); a key the new code rotates is its holder's own again, and its worker
     picks it up with its configuration. To avoid the gap, the key's holder (`holder=` in the
     listing) can rotate it before the migration: the listing ships with this release, so run
     it from the new image, where it works before `alembic upgrade head`. A rotation by another
     administrator under the previous release records that administrator as the issuer, and the
     migration marks the new key.
   - **Agent and service workloads.** One that needs its member's private context loses it: give
     the agent a shared context, or let the member issue the key. One whose key belongs to an
     administrator and that administers the workspace (connectors, agents, secrets, members)
     gets 403: let the administrator issue the key themselves. In every shared context its
     holder reaches, such a key acts as a member at most: it reads and writes memories as an
     editor (a viewer stays a viewer), even where the holder owns the context as a context member
     or administers the workspace, so deleting or merging a context, changing its summary, usage
     guide, lock, public flag, resource id or an owner-only search setting, and managing its
     members gets 403 (MCP: `permission_denied`). It registers no
     secret recipient key either: the holder registers their own.
6. **Rollback.** The previous release returns regenerated secrets to administrators again and
   moves connector keys without a new secret; it ignores `issued_by_user_id`, so keys issued by
   someone else reach their holder's private contexts again. Downgrading `f80_key_issuer`
   (`alembic downgrade f79_3114_eligible_on_grant`; a downgrade to `f78_3091_store_turns` passes
   through it) drops the column and the marking with it. After a rollback of the code only (the
   schema kept), the keys the previous release issues are not marked: once the new code serves
   again, repeat the `--mark --before` run of item 5 with the time the last instance of the
   previous release stopped serving this time. After a schema downgrade, a later re-upgrade runs
   the backfill again over every recorded issue, so a connector key another administrator
   rotated under the new code is marked then: rotate it again.

### The user facts lane caps (#3245)

1. **Migration** `f87_3245_lane_caps`: adds `context_search_configs.user_facts_lane_rows`
   (`SMALLINT NULL`, CHECK `user_facts_lane_rows_range`, 1-20) and `user_facts_lane_chars`
   (`INTEGER NULL`, CHECK `user_facts_lane_chars_range`, 500-20000). Nullable columns without a
   default, no rewrite and no backfill: a brief `ACCESS EXCLUSIVE` lock on `context_search_configs`
   only (the `ADD COLUMN`s and the `ADD CONSTRAINT ... NOT VALID`s), then each `VALIDATE` in its own
   transaction under `SHARE UPDATE EXCLUSIVE`, which lets reads and writes go on. No other table is
   locked.
2. **Order.** Run the migration before starting the new code: every search-config read of the new
   code selects the two columns and fails without them. The previous release never names them, so
   it keeps working against the migrated schema.
3. **No setting changes.** Every existing context reads both caps as unset, which is the lane as
   before (two rows, no character cap), until its owner sets one with
   `PUT /api/v1/contexts/{id}/search-config`.
4. **Rollback.** The previous release ignores the columns: a context with a cap gets the lane of
   two rows again. Keep the schema; `alembic downgrade f84_3166_audit_append_only` drops the CHECKs,
   the columns and the stored caps with them.

### The experimental Sleep job switches (#3245)

1. **Migration** `f88_3245_sleep_job_switches` (after `f87_3245_lane_caps`): adds
   `context_search_configs.sleep_lane_picker` and `sleep_lane_questions` (`BOOLEAN NOT NULL DEFAULT
   false`) and `sleep_topic_bundles` (`VARCHAR(10) NOT NULL DEFAULT 'off'`, CHECK
   `sleep_topic_bundles_check`: `off`, `timeline`, `qa`), and lets the
   `sleep_report_llm_usage` phase CHECK accept `lane_select` and `topic_bundle`. Constant defaults,
   no rewrite and no backfill: a brief `ACCESS EXCLUSIVE` lock on `context_search_configs` and on
   `sleep_report_llm_usage` (the phase CHECK is dropped and added in one statement), then each
   `VALIDATE` in its own transaction under `SHARE UPDATE EXCLUSIVE`. No other table is locked.
2. **Order.** Run the migration before starting the new code, which selects the three columns on
   every search-config read. The previous release never names them, so it keeps working against the
   migrated schema.
3. **The deployment switch.** `SLEEP_EXPERIMENTAL_JOBS_ENABLED` (environment variable, default
   `false`; `GET /api/v1/system/info` reports it as `features.sleep_experimental_jobs`). While it is
   off no experimental Sleep job runs, whatever a context's switches say. A run lists a job's phase
   only where a context turns that job on (the lane picker, below, is the first). Turn the switch on
   only after every API and worker instance runs a release that has the jobs, and only after reading
   [Experimental Sleep jobs](sleep-maintenance.md#experimental-sleep-jobs-3245).
4. **Rollback.** The previous release ignores the columns. Keep the schema;
   `alembic downgrade f87_3245_lane_caps` drops the columns and the CHECK, and restores the
   previous phase CHECK. Usage rows of the two new phases are kept (a cost ledger): while any
   exists the restored CHECK stays `NOT VALID`, and the next upgrade validates it again.

### The topic bundle tables (#3245)

1. **Migration** `f90_3245_topic_bundles` (after `f88_3245_sleep_job_switches`): creates
   `sleep_topic_bundles` and `sleep_topic_bundle_members` (memory ids, text digests, similarities
   and a superseded flag; no memory text) and inserts the `neural_config` row
   `sleep_topic_bundle_similarity` (0.60; `ON CONFLICT DO NOTHING` keeps an operator's value). The
   new tables are empty; creating their foreign keys takes a brief `SHARE ROW EXCLUSIVE` lock on
   `workspaces`, `contexts`, `memories` and `sleep_reports` (writes wait for the creation only).
2. **Order.** Run the migration before starting the new code, which reads the tables on a recall of
   a context with `sleep_topic_bundles` on and in the topic bundle phase. The previous release never
   names them. `f89_3245_lane_decisions` (below) comes after it: `alembic upgrade head` runs `f90`,
   then `f89`.
3. **Rollback.** Roll back the runs whose bundles should go first: a release without the topic
   bundle phase skips `bundle_write` actions. `alembic downgrade f88_3245_sleep_job_switches` drops
   both tables (derived data; a later run rebuilds them) and the config row; it goes below `f89`
   too, so the lane picker's ledger floor below applies first.

### The lane picker's ledger (#3245)

1. **Migration** `f89_3245_lane_decisions` (after `f90_3245_topic_bundles`): creates
   `sleep_lane_decisions` (one row per memory Sleep's lane picker judged: a probability, a reason
   code, the state and the type a pick replaced; no memory text) and lets the `memory_revisions`
   writer CHECK accept `sleep`. The new table is empty; the writer CHECK is dropped and added
   `NOT VALID` in one statement (a brief `ACCESS EXCLUSIVE` lock on `memory_revisions`), then
   validated in its own transaction under `SHARE UPDATE EXCLUSIVE`.
2. **Order.** Run the migration before starting the new code. The previous release never reads the
   table and never writes the `sleep` writer.
3. **Turning it off.** Before turning `SLEEP_EXPERIMENTAL_JOBS_ENABLED` off, revert the picks
   (`POST /api/v1/contexts/{context_id}/lane-decisions/revert` or `rollback_sleep_run`), and let
   running Sleep runs finish (or stop the workers) first. Set the same value on every API and
   worker instance: with the switch off a context that holds no committed pick is made shared
   without taking the pick lock, so a run that still writes first picks under the switch on would
   commit them into the shared context.
4. **With the switch off.** What differs from the previous release while
   `SLEEP_EXPERIMENTAL_JOBS_ENABLED` is unset and no context holds a pick:
   - the edit paths' row lock (`update_memory` and the other edits) and `rollback_session`'s row
     lock are `FOR NO KEY UPDATE` instead of `FOR UPDATE` (an edit never changes a memory's key);
   - `rollback_session`'s event reads carry the lane-retype predicate (the same statements); a
     rollback that would write `fact` as a memory's type reads the ledger once by that memory's id
     and, only when the ledger names it, the memory's type revisions: when the `fact` was Sleep's
     pick and the session's retype declined it, the pick's old type is written instead (the dry
     run plans the same). No lock, no ledger write; a rollback that writes no `fact` sends no
     ledger statement;
   - the admin Sleep report routes (`GET /admin/sleep-reports/{report_id}?include_actions=false`
     and `.../actions`, which now reads the report row instead of its id alone) and
     `get_sleep_report` with a credential that is not the person's own count the run's
     `lane_select` actions when the reader may not see them (one more statement; the REST
     detail with actions counts them from the rows it read); the REST responses carry
     `lane_select_actions_withheld`;
   - account erasure runs four more statements (`lane_picks.erase_subject`), user deletion three;
   - a context merge reads the ledger once, by the source context; making a context stop being
     private (contexts `PUT`, `update_context`, a share key, a connector write target) and writing a
     binding with a non-empty type filter read it once (`EXISTS`) and take no lock;
   - `get_context_info` reads the ledger for a context whose stored `sleep_lane_picker` is on.

   Memory create, edit, forget and recall send no new statement.
5. **Rollback.** Roll back the runs that picked rows first: a release without the lane picker
   skips `lane_pick` actions. `alembic downgrade f90_3245_topic_bundles` refuses, before
   changing anything, while a revision with writer `sleep` exists; otherwise it drops the table and
   restores the previous writer CHECK.

### Who wrote a memory: `origin` (#3288)

Migration `f93_3288_sleep_merge_winner_idx` (after `f92_3264_announcement_prompt`) must run
before the new code starts, and does four things:

- it adds `memories.carried_text_origin`, nullable and without a default: no rewrite, an instant
  `ACCESS EXCLUSIVE` lock on `memories` under the migration lock timeout. The new code reads the
  column; a context merge writes it on the copies it makes.
- it adds `memory_revisions.text_fields` in the same way (each revision names the text fields it
  changed) and fills it in for the existing revisions: 500 rows per committed statement, in id
  order, under the migration lock timeout. Writes go on. The time grows with the size of the log,
  as each row's stored values are read once; running an interrupted upgrade again continues where
  it stopped.
- it marks the copies of earlier context merges in `carried_text_origin` (writer `unknown`), 500
  rows per committed statement. Only memories made since the revision log began and missing from it
  are touched, so usually few.
- it builds `idx_sleep_actions_merge_winner`, a partial index on `sleep_actions (memory_id)` for
  merge rows. `recall` and `reference` read it to tell whether Sleep merged a duplicate into a
  memory they return. It is built `CONCURRENTLY`: writes go on, and the build waits for older
  transactions. An interrupted build is finished by running the upgrade again.

The previous release ignores all of it, so an application-only rollback is safe. The downgrade drops
them; run it only after the new code has stopped.

No writer is backfilled. A memory a connector stored or edited with its shared write key before the
upgrade is recorded as the key owner's and shows no `origin` to that person.

Copies a context merge made before the upgrade did not keep the writer, and rows rebuilt by an
admin's context recovery never had one: they show `origin: unknown` until their text is rewritten.
Copies of memories older than the revision log count as their author's, as those memories do.

`transfer_context_creator` moves a memory to another account and leaves its log as it is, so the
receiving account sees `origin: member` on the texts the other account wrote. When both accounts
belong to one person, link them in the account settings: linked accounts count as one.

## Audit trail retention — Issue #3166

Retention of `audit_logs` and `workspace_operation_history`, a hold on their
purges, and operation history for every workspace. All four default to the
behaviour of earlier releases and need a restart to change. Details, the
keep-list and the dry run: [Audit trails → Retention and holds](ops/audit-trails.md#retention-and-holds).

| Variable | Default | Effect |
|---|---|---|
| `OPERATION_HISTORY_RETENTION_DAYS` | `90` | Days every workspace keeps its operation history, before the per-workspace `history_retention_days` add-on. 30 to 36500; anything else stops startup. A shorter value hides older rows at once and the 05:10 UTC job deletes them. |
| `AUDIT_LOG_RETENTION_DAYS` | `0` | `0` keeps every `audit_logs` row. 90 to 36500 (1 to 89 stops startup) turns on a daily 05:25 UTC purge of older rows, except the actions code reads back as state and the rows of erased accounts. |
| `AUDIT_RETENTION_PURGES_SUSPENDED` | `false` | `true` holds the operation history purge, the `audit_logs` purge and the sync activity prune (a legal hold). It does not stop account erasure. |
| `OPERATION_HISTORY_ALL_WORKSPACES` | `false` | `true` records and shows operation history for every workspace, whatever its plan: every tier gets the `operation_history` feature ([Feature set override](#feature-set-override-plan_key_features) is not needed). Recording starts with the next change after the restart. |

Before setting or lowering a retention, export what you must keep and count
what would go: `python -m src.cli.audit_log_purge --dry-run --days N` (add
`--trail operation_history` for the history); the next daily run deletes. No
migration: the settings only change what the jobs and the read route do.

**An older release ignores the hold and the history retention.** v0.203.0 and
earlier know neither `AUDIT_RETENTION_PURGES_SUSPENDED` nor
`OPERATION_HISTORY_RETENTION_DAYS`, and their own purges keep running: the
scheduler leader deletes operation history older than 90 days at 05:10 UTC, and
every process prunes `sync.*` `audit_logs` rows older than 90 days. A hold, or a
history retention above 90 days, is honoured only once no older process is left:
set it after a blue/green switch has finished, not while an older instance may
still hold the scheduler leadership. A rollback lifts both: the older processes
delete the held rows at their next run, for good. Export what a hold protects
before rolling back. (`AUDIT_LOG_RETENTION_DAYS` simply stops on a rollback;
what it deleted stays deleted.)

### Audit export over HTTP

`GET /api/v1/audit/export` streams one trail as JSON lines for a log shipper
([Audit trails: Over HTTP](ops/audit-trails.md#over-http)). A system admin of
the process's `SYSTEM_ADMIN_MODE` may call it, and so may the holder of the
audit reader token below, in every mode (`off` included). The token is accepted
by this route only. All three default to empty (no reader credential) and need a
restart to change; no migration.

| Variable | Default | Effect |
|---|---|---|
| `AUDIT_READER_TOKEN` | *(empty)* | Bearer credential (`Authorization: Bearer …`) of an audit shipper; reads the export only. No blanks or commas. Under `ENVIRONMENT=production` it must be 32+ characters, not a shipped placeholder, and differ from `SYSTEM_ADMIN_SERVICE_TOKEN` (and its previous values), `BILLING_SERVICE_TOKEN`, `WORKER_SERVICE_TOKEN` and `MCP_PUBLIC_DOMAINS_TLS_REPORTER_TOKEN`. Use `openssl rand -hex 32`. |
| `AUDIT_READER_TOKEN_PREVIOUS` | *(empty)* | Comma-separated earlier tokens still accepted during a rotation (a startup WARNING while set; an `audit_reader_token_previous_used` log line with the slot when one matches). Production applies the same rules to each. |
| `AUDIT_READER_ALLOWED_CIDRS` | *(empty)* | Optional comma-separated CIDR ranges of the shipper; a matching token from another address answers `404`. A malformed range stops startup. The address is the TCP peer unless `FORWARDED_ALLOW_IPS` trusts a proxy. |

Each answer with rows stores one `audit_export_read` row: poll every 5 to 15
minutes with a large `max_rows` (a one-minute poll of three trails can write
4,320 rows a day). At most two exports run at once per process (`429` beyond).

## Audit trail stdout mirror — Issue #3166

Writes every stored row of the named audit trails to the API's stdout as one
JSON line, for a log agent to ship to a log platform. Off by default; needs a
restart to change. Details and the line format:
[Audit trails → Forwarding to a log platform](ops/audit-trails.md#forwarding-to-a-log-platform).

| Variable | Default | Effect |
|---|---|---|
| `AUDIT_STDOUT_MIRROR` | *(empty)* | Comma-separated subset of `audit_logs`, `operation_history` and `access_events`. Empty: off, nothing changes on any write path. An unknown name stops startup, and so does any trail while `AUDIT_HMAC_KEY` is a shipped placeholder. Each line has `"logger":"kagura.audit"`; keep those lines on the log platform. |

**Size the logs first.** One line is about 400-800 bytes per row. With the
[json-file defaults](#changing-the-cap--issue-2025) (50 MB x 3 per API color)
a busy deployment rotates mirrored lines out before a slow agent reads them:
raise `API_LOG_MAX_SIZE` / `API_LOG_MAX_FILE` or run an agent that keeps up.
The write is blocking: a log pipe that stops reading stalls the API.
`access_events` writes one line per audited memory operation; mirror it only
when the log pipeline is sized for that. A line is written at most once (a
crash between the commit and the write loses it); reconcile with the export
(`python -m src.cli.audit_export` or `GET /api/v1/audit/export`), where
`(trail, id)` identifies a row. No
migration; an older release ignores the variable.

## Observability API — Issue #2679

An internal, read-only API under `/api/v1/observability/*` for a self-hosted dashboard ([Observability API](observability-api.md)). It is read only with a scoped **observation credential** (`kagura_obs_…`) that the workspace owner issues at `/api/v1/observation-credentials`; sessions and owner API keys are refused there, and the credential is refused everywhere else.

| Variable | Default | Effect |
|---|---|---|
| `OBSERVABILITY_API_ENABLED` | `false` | Operator switch. Off: every observability route answers `404` (the unknown-path body) before any header is read. Credentials can be issued while it is off. |
| `OBSERVABILITY_API_ALLOWED_CIDRS` | *(empty)* | Comma-separated CIDR ranges allowed to call the API; any other client address gets the same `404`. Empty allows any address (the credential is still required). A malformed range stops startup. Behind a reverse proxy the address is the proxy's unless `FORWARDED_ALLOW_IPS` trusts it. |
| `OBSERVABILITY_API_RATE_LIMIT_PER_MINUTE` | `600` | Requests per credential per minute (Redis); over it `429` with `Retry-After: 60`. A Redis outage serves the request. |
| `OBSERVABILITY_INGESTION_SEAL_SECONDS` | `120` | `10`–`3600`. `ingestion-events` publishes only events received at least this long ago, so its ascending cursor cannot skip an ingest transaction shorter than the seal. |

Keep the API internal: besides the allow-list, block `/api/v1/observability/` at the reverse proxy for every network but the dashboard's.

## Reranking — Issue #1572

Recall is hybrid (semantic + BM25); a **cross-encoder reranker** can re-score
the candidate window before the top *k* is returned. Reranking is resolved per
context from its search config (`use_rerank`, `reranker_provider`,
`reranker_model` — the context Settings tab, `PUT /contexts/{id}/search-config`,
or the `update_search_config` MCP tool) and gated three ways at recall time:

1. **Plan** — the `reranking` feature: Basic (M) and up by default; Free (S)
   never reranks. Override per tier with `PLAN_<KEY>_FEATURES` (see Plan Tiers).
2. **Deployment** — `ENABLE_RERANKING=false` is the kill switch: no context
   reranks, whatever its config says.
3. **Caller** — `recall(use_rerank=...)`: **omit it to follow the context's
   config**; `false` forces reranking off; `true` still requires the context to
   allow it.

Providers: `voyage` and `cohere` are **BYOK** (a workspace-scoped external API
key resolved at recall time — there is no platform-key tier); `self_hosted` is
**keyless** and talks to an endpoint you run; it exists only where the deployment
[configures a reranker](#when-the-self-hosted-reranker-is-available). See
[Key-based reranking](#key-based-reranking--issue-3393) for what such a key sends
out and for a deployment that accepts no other key.

### Environment variables

| Variable | Default | Notes |
| --- | --- | --- |
| `ENABLE_RERANKING` | `true` | Deployment kill switch. `false` ⇒ no context reranks; `/system/info` reports `features.reranking=false` and the web UI hides the reranker card from the context search settings. |
| `HYBRID_FUSION` | `weighted` | How a hybrid recall fuses its semantic and keyword legs: the deployment default, which a context's `fusion` setting `auto` follows while the context's weights are 0.6 / 0.4: `weighted` \| `rrf` \| `keyword_floor` (case-insensitive; empty ⇒ `weighted`; any other value refuses start-up). See [Hybrid fusion](#hybrid-fusion--issue-2958). |
| `DEFAULT_RERANKER_PROVIDER` | `voyage` | `voyage` \| `cohere` \| `self_hosted`. Written to **new** context search configs. |
| `DEFAULT_USE_RERANK` | `false` | `use_rerank` written to new context search configs. `true` with `self_hosted` requires a [configured reranker](#when-the-self-hosted-reranker-is-available) (`RERANK_BASE_URL` or `SELF_HOSTED_BASE_URL`), else the API refuses to start. |
| `DEFAULT_RERANKER_MODEL` | — | Model written to new configs. Empty ⇒ the provider's default (`rerank-3-lite`, `rerank-v5.0-fast`, or for `self_hosted` `RERANK_MODEL` when `RERANK_BASE_URL` is set, else `SELF_HOSTED_RERANK_MODEL`). For voyage/cohere it must be a model the UI offers. |
| `RERANK_BASE_URL` | — | OpenAI/Jina-style `/v1/rerank` endpoint (vLLM `--runner pooling`, TEI, Infinity). When set, `self_hosted` makes **one batched** `POST {RERANK_BASE_URL}/v1/rerank` per recall. |
| `RERANK_MODEL` | `qwen3-reranker-0.6b` | Served model name on that endpoint (vLLM `--served-model-name`). |
| `RERANK_API_KEY` | — | Bearer token when the `/v1/rerank` endpoint is behind auth. |
| `RERANK_PROMPT_FORMAT` | `auto` | How the query and documents are sent to `/v1/rerank`. `qwen3` wraps them in the Qwen3-Reranker prompt template (system judge prompt, `<Instruct>` / `<Query>` on the query, `<Document>` plus the empty think block on each document); `raw` sends text verbatim; `auto` picks `qwen3` when the served model name (`RERANK_MODEL`, or a context's `reranker_model`) contains `qwen3-reranker` (case-insensitive), else `raw` — so if `--served-model-name` is something else, set `qwen3` explicitly. In the `qwen3` format the tokenizer's control tokens (`<\|im_start\|>`, `<\|im_end\|>`, `<think>`, …) in the query and in stored memories are broken up so content cannot close the document slot, each document body is cut to 2000 characters and the query to 1000 characters (recall accepts up to 8000), so the whole prompt — about 3100 tokens for common text, CJK included — fits a 4096-token `--max-model-len` and the template's closing tokens survive server-side truncation. With `raw` — including `raw` plus a server-side `--chat-template` — the text is sent as is: no token neutralising or truncation happens on this side. Set `raw` if the server applies the template itself (vLLM `--chat-template`), or the template is applied twice. A forced `qwen3` also templates contexts that override `reranker_model` with a non-Qwen model on the same endpoint; `auto` decides per model. Without `RERANK_BASE_URL` the same setting picks the format of the Ollama path (see [Ollama path](#ollama-path-no-rerank_base_url)). |
| `RERANK_INSTRUCTION` | — | The `<Instruct>` line of the Qwen3 template (both paths); empty ⇒ the model card default, `Given a web search query, retrieve relevant passages that answer the query`. Ignored for `raw`. |
| `SELF_HOSTED_RERANK_MODEL` | `dengcao/Qwen3-Reranker-8B:Q5_K_M` | Model scored one call per document on `SELF_HOSTED_BASE_URL`, used only when `RERANK_BASE_URL` is unset — see [Ollama path](#ollama-path-no-rerank_base_url). Setting it, also to the default, says that `SELF_HOSTED_BASE_URL` serves a reranker. The default is an Ollama-registry id — a pure-vLLM stack must set a model it actually serves, or better, use `RERANK_BASE_URL`. |

### When the self-hosted reranker is available

`SELF_HOSTED_BASE_URL` also serves embeddings and language models, so on its own
it does **not** turn the `self_hosted` reranker on. The deployment has one when at
least one of these is set:

- `RERANK_BASE_URL` (a `/v1/rerank` endpoint);
- `SELF_HOSTED_RERANK_MODEL`, to any non-empty value, the default included (the
  model `SELF_HOSTED_BASE_URL` scores with);
- `DEFAULT_RERANKER_PROVIDER=self_hosted` together with `SELF_HOSTED_BASE_URL`.

The last two score on `SELF_HOSTED_BASE_URL`, so they do not count while it is set
to an empty value.

Without one, `features.platform_reranker` is `false`; choosing `self_hosted` in a
context's search settings is refused (`422 VAL-001` over REST,
`invalid_search_config` from `update_search_config`); new and reset contexts never
get it; and a context that stores it already is not reranked: nothing is sent, the
hybrid order stays, and the workspace's Voyage AI or Cohere key is not used in its
place. Its other search settings stay editable. Keys of a workspace work as before.

> **Upgrade note (releases after v0.241.0).** Until v0.241.0, `SELF_HOSTED_BASE_URL`
> alone was enough. **If your contexts rerank on `SELF_HOSTED_BASE_URL` with none of
> the three settings above, reranking stops after the upgrade, without an error**
> (the API logs the warning `self_hosted_reranker_not_configured` once per process).
> That includes the `docker-compose.ollama.yml` overlay of `terraform/single-server`.
> To keep it, name the model before you upgrade; for the built-in default:
>
> ```bash
> SELF_HOSTED_RERANK_MODEL=dengcao/Qwen3-Reranker-8B:Q5_K_M
> ```
>
> `DEFAULT_USE_RERANK=true` with `DEFAULT_RERANKER_PROVIDER=self_hosted` and an empty
> `SELF_HOSTED_BASE_URL=` now refuses to start, as it does without the URL.
>
> Nothing changes with `RERANK_BASE_URL`, with `DEFAULT_RERANKER_PROVIDER=self_hosted`
> and `SELF_HOSTED_BASE_URL`, or for key-based reranking. Contexts that store
> `self_hosted`:
> `SELECT context_id, reranker_model FROM context_search_configs WHERE use_rerank AND reranker_provider = 'self_hosted';`

### Defaults of new contexts

The `DEFAULT_*` values apply to contexts created from now on; **existing rows
are never rewritten by a migration** (#1207 decision) — see the recipe below.
Unset, they are `false` / `voyage` / `rerank-3-lite`.

**Models of the API-key providers.** A context can name `rerank-3-lite` (the default),
`rerank-3`, `rerank-2.5`, `rerank-2.5-lite`, `rerank-2` or `rerank-2-lite`
for Voyage AI, and `rerank-v5.0-fast` (the default), `rerank-v5.0-pro`,
`rerank-multilingual-v3.0` or `rerank-english-v3.0` for Cohere. Before
[#3393](https://github.com/kagura-ai/memory-cloud/issues/3393) the defaults were
`rerank-2` and `rerank-multilingual-v3.0`; a context keeps the model it stores.
The stored key decides the provider: when a context names a model of the other
provider, the default of the key's provider is used.

`GET /api/v1/system/info` (public) exposes `features.reranking`
(`ENABLE_RERANKING` and, for a `self_hosted` default, a reranker is configured)
and `search_defaults: {use_rerank, reranker_provider, reranker_model,
content_chunks_enabled}` — names only, never URLs or keys. Three more flags tell
the ways to rerank apart: `features.platform_reranker` (`ENABLE_RERANKING`, and a
[self-hosted reranker is configured](#when-the-self-hosted-reranker-is-available)),
`features.reranker_keys`
(`ENABLE_RERANKING`, and an owner can store a Voyage AI or Cohere key) and
`features.byok_key_kinds` (the kinds of keys that can be stored).

### Key-based reranking — Issue #3393

**What is sent.** While a workspace has an enabled Voyage AI or Cohere key, every
recall that reranks sends the search query and the text of the candidate memories
to that provider, under the workspace's own account there. For a context with
content chunk vectors the text includes the matched passage of a memory's
content. A recall reranks when the context has `use_rerank` on and does not use
`self_hosted`, the plan has `reranking` and `ENABLE_RERANKING` is on. Without a
usable key nothing is sent to an external reranker.

A recall over several contexts (`context_ids`) is sent to an external reranker only
when every listed context has `use_rerank` on, does not use `self_hosted` and can use
a key of the same provider (a key scoped to one context serves that context only).
Otherwise nothing is sent and the results come back un-reranked. When the first
listed context has `use_rerank` on and uses `self_hosted`, the recall reranks with
the deployment's own reranker, whatever the other contexts have.

**Who can turn it on.** Only the workspace owner can store, replace, enable,
disable or delete a key. Turning `use_rerank` on in a context takes the editor
role there, as for the other search settings.

**The acknowledgement.** A request that stores, replaces or enables a Voyage AI or
Cohere key must carry `acknowledged_notice_version`, the current version of that
provider's notice (`reranker_notices` of `GET /api/v1/external-keys`); otherwise it
answers `422 BYOK-002` and changes nothing. The table `reranker_key_notices` keeps
one row per accepted request: account, workspace, context of a scoped key,
provider, notice version and time. The row stays when the key is deleted. It goes
with the workspace and with the account. A key stored before this release keeps
working without a row; the acknowledgement is asked for at its next change.

**What members see.** `GET /api/v1/contexts/{context_id}`, which every reader of a
context can call, has `external_reranker_provider`: the provider the context's
recalls send to now, or `null`. The search-config response, which takes the editor
role, has it too. Neither carries key material.

**In the web UI.** Workspace > Integrations > External API Keys offers the providers
whose kinds the deployment accepts. For a Voyage AI or Cohere key it shows what is
sent to that provider and stores, replaces or enables the key only after the owner
confirms it. The page opens for the workspace owner only. The reranker card of a
context's search settings is shown while `features.reranking` or
`features.reranker_keys` is true, so an owner can choose a key-based provider on a
deployment without its own reranker. The settings tab names the external reranker in
use to every reader of the context. The plan table and the card describe the feature as working with the workspace's own
API key unless `features.platform_reranker` is true.

**How to turn it off.** The owner disables or deletes the key (no acknowledgement
needed), which stops it for every recall of the workspace. Turning `use_rerank` off in
a context stops it for every recall that lists it. The operator removes
`reranker` from `BYOK_KEY_KINDS`, which stops the use of every stored reranker key
and refuses new ones, or sets `ENABLE_RERANKING=false`, which stops all reranking.

**A deployment that accepts reranker keys only and runs no reranker itself:**

```bash
ENABLE_BYOK=true                  # default
RESOLVE_STORED_BYOK_KEYS=true     # default
BYOK_KEY_KINDS=reranker           # no language-model or embedding keys
ENABLE_RERANKING=true             # default
DEFAULT_RERANKER_PROVIDER=voyage  # default; or cohere. Not self_hosted
DEFAULT_USE_RERANK=false          # default
# RERANK_BASE_URL stays unset
# ENABLE_COST_DISPLAY=false       # ENABLE_BYOK=true also opens the workspace cost dashboard
```

Language-model and embedding keys that are already stored are then ignored (the
platform credential is used) and can still be disabled and deleted. A context
whose stored provider is `self_hosted` does not use the key until another provider
is chosen in its search settings.

**Migration.** `g02_3393_reranker_key_notice` (after
`g01_3401_terms_source_start`) must run before the new code starts, which writes
the table when a reranker key is stored or enabled. It creates one empty table; its
two foreign keys take a brief `SHARE ROW EXCLUSIVE` lock on `users` and
`workspaces`, after the revisions before it in the same upgrade are committed. The
previous release runs on the migrated schema. `alembic downgrade
g01_3401_terms_source_start` drops the table: the recorded acknowledgements are
lost, the keys stay stored and in use.

### Hybrid fusion — Issue #2958

`HYBRID_FUSION` picks how a hybrid recall (`search_mode="hybrid"`) combines its
two legs by default, for every caller: MCP and REST recall, public search and the
public MCP tools.

Each context has its own `fusion` search setting (#2980; REST search-config
routes, MCP `update_search_config`, the Web UI's search settings): `auto`
(default), `rrf` or `weighted`.

- `rrf` / `weighted`: that fusion for this context, whatever `HYBRID_FUSION` says.
- `auto`: `weighted` when the context's `semantic_weight` / `bm25_weight` differ
  from 0.6 / 0.4 (compared at two decimal places), otherwise `HYBRID_FUSION`. A
  context whose owner tuned the weights keeps them on a deployment that runs
  `rrf`; `keyword_floor` is reached only through `auto` with the default weights.

Existing contexts read `auto`, so with `HYBRID_FUSION=weighted` (the default)
nothing changes. The setting is the column `fusion` of the revision
`f59_2980_context_fusion`; the release that brings it selects and inserts the
column on every search-config read and context creation, so run the
migrations before starting the new code (the previous release keeps working
against the migrated schema). A recall over several contexts (`context_ids`) uses the first
context's setting, as it does for the weights. The search-config answers carry
`fusion_effective`, the fusion the context's hybrid recall uses now.

- `weighted` (default, the fusion of every earlier release): each leg's scores
  are divided by that leg's top score and summed with the context's
  `semantic_weight` / `bm25_weight`.
- `rrf`: reciprocal rank fusion, `sum(1 / (60 + rank))` over the legs that
  returned the memory, scaled into (0, 1] (a memory first in both legs scores
  1.0). **The context's `semantic_weight` / `bm25_weight` are not used.** The
  scores are compressed (a memory first in one leg only scores about 0.5), so
  the bounded reinforce and graph-boost factors move the order more than they
  do under `weighted`.
- `keyword_floor`: the `weighted` scores, with the keyword leg interleaved 1:1
  into the order, `weighted` first and each memory once, so the keyword leg's
  hit *j* sits at position *j*·2 or better on the returned page. The floor
  only orders: **no score changes**, so a promoted keyword hit is reported with
  its own `weighted` score. Recall applies it as the last ordering step before
  the page is cut, after the reinforce and graph-boost re-sorts; only a
  selection plan, when one is set, orders after it. When a reranker scored the
  list, the reranker's order is final and no floor is applied. A memory folded
  under a newer version passes its best score and leg ranks to the version
  shown.

With `rrf` or `keyword_floor` and a reranker that runs, the rerank pool holds
the head of the fused list (its first half of the candidate window), then the
keyword leg's top hits not yet in it, then more of the fused list, so both the
memories the fusion ranks first and keyword hits it ranks low reach the
reranker; the reranker still scores at most the window. With `weighted` the
pool is the fused list cut to the window, as before. A recall whose semantic
leg fails still answers from the keyword leg alone (#1515). The recall
`confidence` is computed from the raw semantic similarity and is the same in
every mode whenever the semantic leg returns rows; without them it falls back
to the fused scores.

The `recall_completed` log line carries `fusion` (the fusion the recall used,
resolved from the context's setting; `HYBRID_FUSION` when no search ran) and
`leg_ranks`: for each result of the page, in page order, its rank in the
semantic and in the keyword leg (`null` where that leg did not return it).

### Keyword scoring (BM25) — Issue #2984

The keyword leg of recall scores like Okapi BM25 with field weights: each
point's `bm25` sparse vector carries, per field, the term-frequency saturation
(`k1` 1.2) and the length normalisation (`b` 0.75) against that field's average
length in the memory's context; Qdrant applies the IDF at query time as before.
The field weights are unchanged (summary 2.0, context summary 2.0, content 1.0,
summary reading 0.5; a resource document's text 1.0, with averages of its own).
The constants are not settings. [Concepts](concepts.md#hybrid-search) describes
the scoring.

The same release (#2986) indexes and searches Japanese words in Sudachi's
normalized form instead of the dictionary form, so spelling variants of a word
(引越し / 引っ越し, サーバ / サーバー) become one keyword token. Queries use the
new tokens as soon as the new code runs; memories written before keep their
old tokens until the rebuild below rewrites them (or they are written again),
so a query in one spelling can miss an older memory in another until then.

The field lengths are five nullable columns on `memories` (revision
`f61_2984_keyword_lengths`), written by every point writer (the embedding
pipeline, Sleep, the resource indexer, the embedding-model migration). A
context's averages are read from its live rows and cached for 5 minutes in each
API process, so a new memory is weighted with averages up to that old (and
without itself); the rebuild below brings every point of a context to its
current averages. A context merge copies the source's points as they are: the
copies keep the source context's weighting until the rebuild or their next
write. With the LanceDB store (`KAGURA_VECTOR_BACKEND=lance`) the weighting
does not apply (its own full-text index already scores with BM25), but the
normalized tokens do: run the same rebuild command there after the upgrade. On
LanceDB it rewrites every memory's token fields from the row, which rebuilds the
point's full-text column (no vectors are touched), and stores the lengths. It
rewrites only the rows whose stored tokens differ (`tokens_rewritten`); a
second run counts every row `unchanged`.

**Tokens of mixed words and of text without kana or kanji** (#3307). Text
without kana or kanji used to be lowercased and split at spaces only (`bikes.`
and `deploy_target` were tokens); it now gets the tokens the same text has
inside Japanese text (`bikes`; `deploy`, `target`). And in every language a word
that mixes ASCII letters and digits follows one rule: one with a name of two or
more letters in it keeps its parts and adds the whole word (`oauth2` is
`oauth 2 oauth2`, `100MB` is `100 mb 100mb`, `iPhone15Pro` is
`iphone 15 pro iphone15pro`), and every other such word is one token (`k8s`,
`s3`, an ordinal such as `21st`, a commit hash). A `#` or `++` right after a
single letter belongs to it (`c#`, `c++`).
A word of signs only (an emoji, `=>`) is no token, as inside Japanese text.
Text with kana or kanji used to hold such words in pieces only (`k 8 s`,
`oauth 2`, `c`), so its tokens change where it has one, and the keyword rebuild
of step 3 below rewrites those rows too.

Queries use the new tokens as soon as the new code runs. Rows keep their old
tokens until they are written again or the rebuild rewrites them, and until then:

- A query without kana or kanji also carries its words in the old form, so a
  query for an identifier as it is written (`deploy_target`, `v0.217.1`,
  `user@example.com`) keeps matching rows without kana or kanji. A keyword
  query for a part of an identifier (`target`), or for a word that stands next
  to punctuation in the text (`bikes` in `bikes.`), can miss them. (The embedded
  store cuts words at punctuation itself and finds these before the rebuild.)
- A query with kana or kanji (`k8s の設定`) also carries the old pieces of its
  one-token mixed words and finds the rows with kana or kanji through them.
- A query without kana or kanji for such a word (`k8s`) does not find a row
  with kana or kanji by keyword, as before this release.
- A query for a name with its number (`oauth2`) carries the name and the whole
  word, not the number. It finds rows of either kind. A query for the name alone
  (`oauth`) finds `oauth2` in a row with kana or kanji, and in one without them
  only after the rebuild.

After the rebuild all of these match. Running it after the upgrade to this
version is therefore recommended, with either vector store. There is no
migration for it.

Two smaller changes: a text over the tokenizer's input limit (49,149 bytes,
about 16,000 Japanese characters; only a resource document is indexed at that
length) used to be indexed as lowercased text and is now split into words, in
pieces of at most 12,000 characters, which the rebuild applies to stored
documents too; and a synonym of several words adds each word to a query once,
without its single letters, bare numbers and short function words. Other vectors of text with kana or
kanji are rewritten only where the context's averages moved. A feed-managed
context is left by the rebuild (`managed_contexts`), and its documents get the
new tokens when the feed writes them again.

**Upgrade.** In this order:

1. `alembic upgrade head` (it adds the five columns: a brief `ACCESS EXCLUSIVE`
   lock on `memories`, held for the migration's one transaction, no rewrite,
   no backfill, no other table locked). Run it before starting the new code, which selects the columns;
   the previous release keeps working against the migrated schema.
2. Deploy the new code. From then on every point written is weighted the new
   way. Points written before keep raw term frequencies, so keyword ranking
   mixes the two until step 3 finished.
3. Rebuild the keyword vectors, where the API runs, from `backend/`:

   ```bash
   python -m src.cli.rebuild_keyword_vectors --all                # plan: rows per state
   python -m src.cli.rebuild_keyword_vectors --all --apply --yes
   ```

   Per context, by id, it stores every live row's field lengths (tokenized
   from the row, as the writer does), then rebuilds every point's `bm25` vector
   with the context's averages read fresh. No embedding call, no dense vector
   change; a summary point's four token payload fields are rewritten when they
   differ from the row's tokenization (after this upgrade: every point with a
   Japanese spelling the normalized form changes). The report counts each row
   once: `skipped` = another writer holds it (locked, or changed between the
   two passes), `not_embedded` = a live row that is not embedded (pending,
   being embedded, failed), `missing_point` = its point is not in the vector
   store (or was removed during the run); none of these is an error. The
   writer of a `skipped` or `not_embedded` row weights it; a `missing_point` row
   has no writer coming, and the rebuild does not repair it:
   [`requeue_missing_points`](#memories-whose-vector-point-is-missing--issue-3317)
   lists such rows and queues them for embedding again. A feed-managed context
   (a sync feed, or one stopping) is left untouched and counted in
   `managed_contexts`. A second run
   over unchanged rows writes nothing (`unchanged`). `--context <uuid>`
   rebuilds one context; `--limit N` stops after N contexts and prints
   `resume --after <context id>` to go on from; an interrupted run is safe to
   start again (a context is redone, already rebuilt points count as
   `unchanged`). Each API process keeps its cached averages for up to 5
   minutes, so the weighting of new writes, and with it the ranking, settles
   within 5 minutes after the run.

   Time: plan for about a minute per 10,000 memories. It scales with the size
   of the collections and with the load on the database and the vector store
   while it runs, and it takes longer for long resource documents (their text
   is tokenized in both passes). An earlier figure of about 10 seconds per
   10,000 memories was measured against an otherwise empty local Postgres and
   Qdrant (loopback, one machine) and is not what a deployment with larger
   collections and live traffic sees.

Run the rebuild again for a context whose size changed a lot (an import, a big
cleanup): new writes follow its averages, earlier points keep the averages of
their write time.

In keyword-only recall (`search_mode="keyword"`) the scores are the BM25 scores
themselves; their spread is narrower than with raw term frequencies, so the
`confidence` level computed from it (when the semantic leg returns no rows) can
differ from before for the same query. Hybrid recall normalises each leg and is
not affected by the scale.

### Memories whose vector point is missing — Issue #3317

A memory can be recorded as embedded while its point is not in the vector
store: the store was restored from an older backup than Postgres, or a write was
lost after the row was marked. Such a memory is in `list`, recall never returns
it, and the embedding sweep passes it over. The keyword rebuild above counts
these rows (`missing_point`). This command finds them and puts them back in the
embedding queue, where the API runs, from `backend/`:

```bash
python -m src.cli.requeue_missing_points --all                  # plan: counts per context
python -m src.cli.requeue_missing_points --all --show-ids       # and the row ids
python -m src.cli.requeue_missing_points --all --apply --yes
python -m src.cli.requeue_missing_points --context <uuid> --apply --yes
```

The plan compares the embedded rows with the points that exist, 200 at a time,
and writes nothing. `--apply` sets the rows without a point to `pending` with a
fresh retry budget. The API's embedding sweep (every 30 seconds, 20 rows at a
time, oldest memory first) then writes the whole point again, dense and keyword
vector, and the content chunks where the context has them. Each re-queued memory
costs one embedding call plus its chunks, and a large re-queue is worked off
before the queued rows of newer memories. The calls count on the workspace's
embedding spend cap, where it has one. Where the user-fact mark or the supersede
judge is on, a memory never judged for its current text, or without a stored text
digest (a merged copy), can also cost judge calls on the workspace's daily live
caps. For a large re-queue, go context by context (`--context`, or `--limit` with
`--after`); `--limit` counts contexts, not rows, so it does not split one large
context. The rows of a suspended workspace wait until it is resumed. No migration; both vector stores (on LanceDB the command
only reads the store, so it can run next to the API).

The report has one line per context with missing rows, or that was left, then
the totals:

| Count | Meaning |
|---|---|
| `embedded_rows` | Rows compared with the vector store. A superseded memory is one of them, a forgotten one is not |
| `missing` / `requeued` | Rows without a point, found by the plan / queued by `--apply` |
| `changed` | Had no point when listed, but another writer changed or holds the row, or wrote its point, before it was confirmed. Left alone; run the command again to be sure |
| `not_embedded` | Pending, being embedded or failed: never touched |
| `resource_rows_left` | Resource memories that are not supposed to own the point they name (the context released the slug, or the point holds another context's document): `repair_resource_point_holders` has them ([Resource points follow the slug holder](#resource-points-follow-the-slug-holder)). With LanceDB, which holds no resource points, every resource memory |
| `managed_contexts` | Feed-managed contexts, left |
| `erasure_contexts` | Contexts an account erasure is working on, left: its subject wrote one of the memories, created the context or owns the workspace, or its vector cleanup is not finished. Run the command again afterwards |
| `migrating_contexts` | Contexts with points in a second collection, left: an [embedding migration](#embedding-model-migration--issue-1525) that has not switched yet, or whose source was not purged. `--include-migrating` takes them too; use it when the switch is done and the source is kept on purpose |

A vector store that is not the API's own (wrong settings, or a LanceDB path
relative to another directory) looks like one that lost everything. `--apply`
therefore refuses, with exit code 1 and before anything is written or created, when

- the collection (LanceDB: the table) of a context with missing rows does not
  exist: the report has a line `the collection ... does not exist`; or
- the store holds none of the points looked up in the whole run and more than 20
  rows are missing.

The plan says so too. Check `KAGURA_VECTOR_BACKEND`, and `QDRANT_URL` or
`KAGURA_LANCE_DB_PATH`. If the store really was lost, add `--store-was-lost`: the
command queues the rows and, with Qdrant, creates the missing collection (on
LanceDB the first write of the API creates the table). The check looks at one run,
so start with a plan over `--all` before you go context by context. A context
that lost all its points is refused on its own although the store is right: if the
plan over `--all` found points of other contexts, pass `--store-was-lost` for it.

`--limit N` stops after N contexts and prints `resume --after <context id>`. A
run can be stopped and started again: a queued row is `pending` and no longer
counted as missing. A row whose embedding then fails becomes `failed` with the
reason, as any other; a resource document that can no longer be rebuilt (its
schema is gone) ends there and needs a newer version of the document. A vector
store that cannot be read ends the run with exit code 1 and flags nothing.
The command checks summary and resource points, not content chunks: chunks lost
on their own are not reported.

### Self-hosted recipe (keyless reranking as standard equipment)

Serve a reranker behind `/v1/rerank` and make it the default for new contexts:

```bash
# e.g. vLLM: vllm serve Qwen/Qwen3-Reranker-0.6B --runner pooling \
#            --hf-overrides '{"architectures": ["Qwen3ForSequenceClassification"], "classifier_from_token": ["no", "yes"], "is_original_qwen3_reranker": true}' \
#            --served-model-name qwen3-reranker-0.6b --port 8002
RERANK_BASE_URL=http://reranker:8002
RERANK_MODEL=qwen3-reranker-0.6b
DEFAULT_RERANKER_PROVIDER=self_hosted
DEFAULT_USE_RERANK=true
```

Qwen3-Reranker is trained on a fixed prompt template; fed raw text it scores
nearly everything as relevant and reranking does worse than none. With the
served name containing `qwen3-reranker`, `RERANK_PROMPT_FORMAT=auto` applies
the template on the client side. If you name the model something else, set
`RERANK_PROMPT_FORMAT=qwen3`.

### Ollama path (no `RERANK_BASE_URL`)

Without `RERANK_BASE_URL`, a `self_hosted` context scores each candidate with
one request to `SELF_HOSTED_BASE_URL` (`SELF_HOSTED_RERANK_MODEL`), where the
deployment [says that it serves a reranker](#when-the-self-hosted-reranker-is-available). This is
slower than a batched `/v1/rerank` call and is meant for small Ollama
installs; **`RERANK_BASE_URL` (vLLM `/v1/rerank`, recipe above) is the
recommended self-hosted reranker.** `RERANK_PROMPT_FORMAT` picks the format
here too (#2033):

- **`qwen3`** (what `auto` picks for a model name containing
  `qwen3-reranker` — the default model is one): the Qwen3-Reranker template is
  sent to Ollama's native `POST /api/generate` with `raw: true` (no Modelfile
  chat template on top), `logprobs: true` and one output token, and the score
  is P(yes) / (P(yes) + P(no)) over the first token's top 20 alternatives —
  the model card's yes/no scoring. **Needs Ollama 0.12.11 or later** (older
  versions ignore `logprobs`, every score comes back unparseable and recall
  fails open). vLLM does not serve `/api/generate`: a 404 there (other than
  Ollama's "model not found") fails the recall open and logs
  `self_hosted_rerank_generate_unsupported` (warning, once per process) —
  with vLLM, set `RERANK_BASE_URL` and use `/v1/rerank`. Token neutralising
  and the 2000-character document and 1000-character query cuts apply as on
  `/v1/rerank`; 2000 is about four times the 500 characters the `raw` prompt
  sends per document, so expect noticeably longer per-document latency on a
  CPU or a small GPU. The prompt is sized for a 4096-token context; the
  request does not set `num_ctx` (a per-request value would make Ollama
  reload the model), so keep the model's context at 4096 tokens or more —
  below that, Ollama truncates the prompt and the scores lose their meaning.
- **`raw`**: the generic "Score the relevance … Score: " prompt on the
  OpenAI-compatible `/v1/completions`, with the number in the reply parsed as
  the score — for general instruction models only. **Not supported for
  Qwen3 rerankers**: measured on Ollama, `dengcao/Qwen3-Reranker-8B:Q5_K_M`
  answers `0` for almost every real memory and
  `dengcao/Qwen3-Reranker-0.6B:Q8_0` answers `!!!!!`. Control tokens in the
  query and memories are neutralised here as well; each document is cut to
  500 characters and the query to 1000 characters.

As on `/v1/rerank`, a forced `RERANK_PROMPT_FORMAT` (`qwen3` or `raw`) applies
to every self-hosted context's model, including a context that overrides
`reranker_model` with a different kind of model; `auto` decides per model.

`dengcao/Qwen3-Reranker-0.6B:Q8_0` is unusable on Ollama in either format:
its first-token distribution is flat (every token at the same logprob), so it
never says yes or no. Use the 8B build on Ollama, or the 0.6B model through
vLLM `/v1/rerank`.

A freshly created context on a plan with `reranking` now reranks with no user
action and no external key; a Free workspace does not
(`reranking_disabled_by_plan_tier` in the log). Then convert the contexts that
already exist (one-shot, idempotent):

```bash
# inside the API container / venv, from backend/
python -m src.cli.apply_rerank_defaults --all                # plan: convert/skip per context, writes nothing
python -m src.cli.apply_rerank_defaults --all --apply --yes  # write; --workspace <uuid> narrows the scope
```

The report goes to stdout; diagnostics go to stderr at `--log-level` (default `INFO`).

Only rows still carrying the **code default** (`use_rerank=false`,
`reranker_provider=voyage`, `reranker_model` `rerank-3-lite`, or the earlier defaults
`rerank-2` and `rerank-2-lite`) are converted; any other value is treated as an explicit choice and left alone. An
owner who explicitly picked the old default is indistinguishable and is
converted too. Re-running after `--apply` changes 0 rows.

### Fail-open behaviour

A reranker outage never fails a recall. When the provider raises (endpoint
unreachable, HTTP error, every document scoring failed), the un-reranked hybrid
results are returned and exactly one warning is logged:

```
rerank_failed_open provider=self_hosted error_class=ConnectError status_code=None context_id=... workspace_id=...
```

The event carries the error class and, for an HTTP error, the status code —
never the error text, which for an HTTP client error embeds the request URL
and any credentials in it.

A Voyage or Cohere failure is also logged by the provider, as
`voyage_rerank_failed` / `cohere_rerank_failed` (error) with `error_class`,
`status_code` (the provider's HTTP status, when the error has one), `model`,
`query_length` and `doc_count`. Neither line nor the error raised carries the
provider's error message, which can include the response body. The voyageai
library's own stdlib logger (`voyage`) is kept at `WARNING` whatever
`LOG_LEVEL` says: at `INFO` it logs a failed request's error message, at
`DEBUG` the request body (the query and every document). Leave the library's
`VOYAGE_LOG` environment variable unset in production: set to `info` or
`debug`, it prints the same request body and error detail straight to stderr,
whatever `LOG_LEVEL` and the logger level say.

A Voyage or Cohere call has a time limit of 15 seconds
(`RERANK_PROVIDER_TIMEOUT_SECONDS` in `services/reranker_service.py`): a call
that does not answer by then fails like any other provider error
(`error_class=TimeoutError` on the provider's line, `rerank_failed_open`
after it) and the recall returns the un-reranked results. The Voyage call
runs on the library's async client, so no worker thread waits on it.

A rerank whose scores carry no ranking is checked in one place for every
provider (Voyage, Cohere, `/v1/rerank`, the Ollama path), on the scores of all
candidates before the cut to *k* (#2033):

- **Every candidate scored 0**, or (Ollama path) no reply could be parsed:
  a failure — `rerank_failed_open` with
  `error_class=RerankNotDiscriminatingError`, and the hybrid scores are kept
  instead of being overwritten with 0.
- **Every candidate got the same non-zero score**: not a failure (two
  relevant memories at 1, or duplicate memories, can tie on a small list),
  but no ranking either — the hybrid order and scores are kept and
  `rerank_no_signal` (info, with `doc_count`) is logged.
- A single candidate is never judged, and neither is a provider reply with
  fewer results than candidates (only the returned results are mapped).

On the Ollama path a document whose request failed or whose reply holds no
score is *unscored*. Up to 20% of the candidates may be unscored: they keep
their hybrid order and are placed after the scored ones, reported with a
score scaled under the lowest scored one (the top unscored one ties with it
at most, the ratios of their hybrid scores are kept; [#2084](https://github.com/kagura-ai/memory-cloud/issues/2084)). Above 20% (for example most requests timing out)
the recall fails open with `RerankNotDiscriminatingError`. Either way one
warning per recall gives the counts:

```
self_hosted_rerank_unscored model=... rerank_format=qwen3 unparseable_count=1 failed_count=1 doc_count=10
```

Alert on `rerank_failed_open` (a structured log event — the backend has no
metrics counters). `reranking_disabled_by_deployment` (debug) and
`reranking_disabled_by_plan_tier` (info) mark the two deliberate skips.

### Calibration check

When `ENABLE_RERANKING` is on and either `RERANK_BASE_URL` is set or (without
it) `DEFAULT_RERANKER_PROVIDER=self_hosted` with `DEFAULT_USE_RERANK=true`,
every API process (each Uvicorn
worker) scores one relevant and one irrelevant document once at startup, in
the background (it never runs on a recall), through the reranker recalls use:
`RERANK_MODEL` on `/v1/rerank`, else `SELF_HOSTED_RERANK_MODEL` on the Ollama
path. It covers only that ops-level model, not a per-context `reranker_model`
override. `SELF_HOSTED_BASE_URL` alone does not start the Ollama check — it
also serves self-hosted embeddings — and neither does a self_hosted default
with reranking off by default: either way the check would make Ollama load a
reranker nobody uses. (`DEFAULT_USE_RERANK` does not gate the `/v1/rerank`
check.) A document that fails with a connect error, timeout or HTTP 5xx
retries the check even when the other document scored.

On the Ollama path the scores are always between 0 and 1, so both formats get
the 0.5 verdict below; an unparseable reply counts as 0 and is reported as
`unparseable_count` on `rerank_model_uncalibrated`. The toy pair is easy: a
pass does not prove the `raw` score prompt works on real memories (the 8B
model passes it and still answers `0` for most memories) — the per-recall
check in [Fail-open behaviour](#fail-open-behaviour) covers that.

With the `qwen3` format (and on the Ollama path, either format), the relevant
document must win by at least 0.5, else a warning is logged:

```
rerank_model_uncalibrated model=qwen3-reranker-0.6b prompt_format=qwen3 relevant_score=0.98 irrelevant_score=0.866 margin=0.114 min_margin=0.5
```

That usually means the template is applied twice (the server also runs
`--chat-template`: set `RERANK_PROMPT_FORMAT=raw`) or the model is not a Qwen3
reranker. A passing check logs `rerank_model_calibrated` (info).

With `raw` on `/v1/rerank` the score scale depends on the server
(probabilities, logits), so no verdict is given: the scores are logged as `rerank_calibration_observed`
(info). A Qwen3 reranker served under a name without `qwen3-reranker` shows up
here with close scores — set `RERANK_PROMPT_FORMAT=qwen3`.

Connect errors, timeouts and HTTP 5xx are retried twice (after 10 s, then
30 s) while the reranker loads; an HTTP 4xx, a malformed or incomplete
response (fewer than two scores) or the last failed retry logs
`rerank_calibration_check_failed` (warning, with the error class, the HTTP
status and the endpoint with any password masked) and the check is not
repeated until the next restart.

## Plan Tiers

Plans control resource limits per workspace. Defaults:

| Plan | Contexts | Memories | Memories/day | MCP calls/day | Owned workspaces |
|------|----------|----------|--------------|---------------|------------------|
| S (Free) | 1 | 1,000 | 50 | 1,000 | 1 |
| M (Basic) | 3 | 10,000 | 300 | 10,000 | 1 |
| L (Pro) | 20 | 100,000 | 2,000 | 50,000 | 3 |
| XL (Pro Max, key `promax`) | 1,000 | 100,000 | 10,000 | 250,000 | 20 |

The plan *key* (`free` / `basic` / `pro` / `promax`) is what the admin API,
the billing entitlement push and the `workspaces.plan_name` column use; the
size code is only its default display name.

**Memories/day** is a per-workspace quota on memory *creation* per UTC day
(counter in Redis, reset at 00:00Z; `resets_at` is returned with the 429).
It charges every path that creates a user-visible memory: MCP `remember`,
REST memory create, a brand-new `update_memory(external_id=...)`, and
connector / resource ingest (charged once per indexer batch, up front, for the
doc_ids not indexed yet — a re-sync of known docs is free, and a batch that
does not fit is left untouched and re-queued for the next UTC midnight). It
does **not** charge in-place updates (`update_memory` by id, `PATCH`), an
`external_id` replace, context merges, admin context recovery, or Sleep /
consolidation. If Redis is
down the check fails open. `0` follows the zero-floor rule used by every quota
field: the tier cannot create memories at all — it never means "unlimited".
Self-hosters who want no cap set a very large value. The same holds for
`PLAN_<KEY>_STORAGE_LIMIT_BYTES` (since v0.196.0, #3112): `0` means the tier has
no file storage (every upload is refused, a storage add-on does not lift it).
Every numeric `PLAN_<KEY>_*` override must be 0 or more; a negative value
refuses startup.

"Owned workspaces" is a *per-user* cap, not a per-workspace one:
`cap = 1 + users.workspace_slot_bonus + owned_workspace_grant`, where the
grant (0 / 0 / 2 / 19) comes from the highest tier among the workspaces the
user owns. Admin/referral slot bonuses stack on top. Only creating another
workspace is gated — a user above the cap (e.g. after a downgrade) keeps
every workspace. Enforcement is behind `ENFORCE_WORKSPACE_CAP` (default
`false` = log-only); see `docs/ops/workspace-cap-rollback.md`. With
`WORKSPACE_SLOT_SUSPENSION=enforce` (#2918, default `off`; needs
`ENFORCE_WORKSPACE_CAP=true`) an event that ends a paid contract or lowers a
plan's grant or the slot bonus, and does not raise the allowance, also suspends
the excess owned workspaces over the allowance, data kept, until slots return or the owner chooses others;
see [Workspace slot suspension](ops/workspace-slots.md).

Feature availability (the `features` set on each tier):

| Feature | S | M | L | XL |
|---------|---|---|---|----|
| Secret store (`secret_store`) | ✓ | ✓ | ✓ | ✓ |
| Shared contexts / team invitations / memory analysis | – | – | ✓ | ✓ |
| Memory analysis on the platform-managed LLM, no workspace key (`managed_llm`) | – | – | ✓ | ✓ |
| Resources — `setup_resource`, new resource tokens (`resources`) | – | – | – | ✓ |
| Connectors — `setup_connector` (`connectors`) | – | – | – | ✓ |
| Content chunk vectors (`content_chunks`; contexts: `max_content_chunk_contexts` 0 / 1 / 5 / 20), only where `CONTENT_CHUNKS_REQUIRE_PLAN` is on | – | ✓ | ✓ | ✓ |
| User-fact mark (`user_fact_mark`), only where `USER_FACT_MARK_REQUIRE_PLAN` is on | – | ✓ | ✓ | ✓ |
| Public — `set_public`, bound public API keys (`public_contexts`) | – | – | – | ✓ |

**Block-new-only rule.** The three XL-only rows gate *creation* only. A
workspace on M / L that already has resource tokens, connectors, public
contexts or bound public keys keeps them working end to end: the numeric caps
those objects serve against (`max_resource_tokens` 3 / 30, `max_connectors`
3 / 10, `public_calls_per_day` 1000 and `bound_public_calls_per_minute` 100
on L) are unchanged; only provisioning a *new* one is refused with a
`FEAT-001` / `plan_required` error whose `required_plan` is the XL tier. Rotating
(regenerating) an existing bound public key is allowed on any tier: it revokes
the old key and mints its replacement against the same, still-public context,
so the number of bound keys does not grow. Because those M / L caps stay above
zero, an `extra_connectors` (or other resource) add-on on M / L still stacks
mechanically, but it cannot unlock creation — such an add-on only matters on
XL.

**Back on S: suspended, not deleted** ([#1939](https://github.com/kagura-ai/memory-cloud/issues/1939)).
A workspace that returns to S keeps every object it made on a paid tier, but
the paid-only work those objects drive is suspended while the matching
effective limit is `0`. Nothing is stored: each gate re-reads the limit when it
runs, so re-subscribing resumes everything with no further action.

| Limit at `0` | Suspended | Kept |
|---|---|---|
| `max_connectors` | connector ingest (`FEAT-001`), worker dispatch (`GET /workers/config` answers the not-ready 404, so the worker skips the team), indexing, and the connector's own write key (`api_keys.connector_id`, named `connector:{id}`) — it fails verification (`401`) like a revoked key while the seats are `0` ([#1944](https://github.com/kagura-ai/memory-cloud/issues/1944)), so a worker still holding it cannot `remember` around the pause (a `401` together with the API log line `api_key_rejected_connectors_suspended` is this pause, not a revoked key; no re-issue is needed) | the connector, its token and its key |
| `max_resource_tokens` | ingest on ordinary resource tokens (REST and MCP `ingest_events`, `FEAT-001`), indexing | the tokens and resources |
| `sleep_enabled_contexts_limit` | Sleep's LLM phases (nightly and admin-triggered); a `full` context still runs the non-LLM retention purges | each context's `sleep_mode` |
| `public_calls_per_day` | public `search` / `info` without a bound key answer `429` (`api_public_daily`); a request that carries a session cookie is one of these, because the route does not read the session ([#2823](https://github.com/kagura-ai/memory-cloud/issues/2823)). On `search` a bound key is refused by its zero per-key bucket; on `info` it gets the same `429` | `is_public` and bound keys |
| `max_members_per_workspace` below the member count ([#1943](https://github.com/kagura-ai/memory-cloud/issues/1943)) | the members without a seat are refused (`403` `FEAT-001`, `feature: members`) after membership and role — seats go to the owner first, then the earliest joined; a non-member keeps its usual refusal. A member without a seat is refused on their own private context too ([#1957](https://github.com/kagura-ai/memory-cloud/issues/1957)) | every membership row; the owner can remove members or upgrade, and the members list marks `seat_paused` |
| `max_contexts_per_workspace` below the live context count ([#1943](https://github.com/kagura-ai/memory-cloud/issues/1943)) | content writes into the contexts beyond the oldest N (`remember`, updates, agent state, edges, uploads, feedback) are refused (`403` `FEAT-001`, `feature: contexts`); reads, listing, export, delete and metadata updates keep working | every context; the contexts list marks `writes_paused`, and deleting an older context frees its slot — and, since [#1960](https://github.com/kagura-ai/memory-cloud/issues/1960), its files and their storage (restorable with the context for 6 days, one day short of the file GC); `DELETE /api/v1/contexts/{id}/files` clears a context's files without deleting it |

Pending resource events are never dropped: a held-back batch stays queued and
is retried hourly. Resource ingest also honours the workspace `memory_limit`
for new documents, counted against the workspace's own live memories: a batch
applies its longest prefix, in event order, that stays within the limit (the
deletes in that prefix free room for the documents after them), and the rest
waits; a batch whose very first new document does not fit is held back. A
batch of only updates and deletes is never held back. `M` keeps
`sleep_enabled_contexts_limit` and `public_calls_per_day` at `0`, so Sleep and
anonymous public serving are suspended there too — except that a tier whose
`PLAN_<KEY>_FEATURES` includes `public_contexts` keeps serving its public
contexts anonymously (`public_calls_per_day` itself has no override).
The same evaluation applies between paid tiers (an XL → L drop seats the first 10 members and
keeps the oldest 20 contexts writable), and to an admin-managed Free workspace with several
members.

**Before upgrading a self-hosted deployment** whose Free workspaces hold more than one member
or context (a team on the default Free workspace, say): first set `PLAN_FREE_MAX_CONTEXTS`
to what they hold. The member limit has no such setting: a system admin moves a workspace with more
members to a plan with enough seats. There is no grace period — the
seats and slots take effect on the first request after the upgrade, and every member but the owner
of an over-cap Free workspace would answer `403 FEAT-001` until the cap is raised or members are
removed. Nothing is deleted either way. `GET /api/v1/workspaces/{id}/plan` lists what is suspended in `suspended`
(only features the workspace still has something for), and the web UI shows
the owner a banner.

Override via environment variables (`PLAN_<KEY>_<FIELD>`, key upper-cased):

```bash
PLAN_FREE_MAX_CONTEXTS=5
PLAN_FREE_MEMORY_LIMIT=5000
PLAN_FREE_MEMORIES_PER_DAY=1000000   # effectively no daily cap (0 = none)
PLAN_BASIC_MAX_CONTEXTS=10
PLAN_PRO_MAX_CONTEXTS=50
PLAN_PROMAX_MAX_CONTEXTS=2000
PLAN_PRO_OWNED_WORKSPACE_GRANT=4      # L owners may own 1 + 4 = 5 workspaces
PLAN_PROMAX_OWNED_WORKSPACE_GRANT=49  # XL owners may own 50
```

### Daily creation limit resets (#3260)

A workspace that reaches its daily creation limit (`memories_per_day`) waits for the next UTC
day, however far it is below its memory limit. A deployment can give each newly registered
account a few **daily limit resets** for the workspaces it owns: a workspace owner or admin
uses one, and the current UTC day's allowance of that workspace grows by a set number of
creations. Off by default.

| Variable | Default | Notes |
| --- | --- | --- |
| `DAILY_LIMIT_RESET_COUNT` | `0` | Resets an account gets in total, across every workspace it owns or has owned, at most 1000. `0` turns the feature off: no reply carries a new key, the write path reads nothing new, the web UI shows nothing. Negative or above 1000 refuses to boot. |
| `DAILY_LIMIT_RESET_AMOUNT` | unset | Creations one reset adds to the current UTC day's allowance, 1 to 1,000,000. Required when the count is above 0 (refuses to boot otherwise). |
| `DAILY_LIMIT_RESET_DAYS` | unset | Days after the workspace owner's registration (the account's creation) during which the owner's resets can be used, to the end of the UTC day on which they end, 1 to 36,500. Required when the count is above 0. |
| `DAILY_LIMIT_RESET_PLANS` | `free` | Comma-separated plan keys (`free`, `basic`, `pro`, `promax`) whose workspaces get resets. An unknown key refuses to boot. |

Example (placeholder values: 3 resets of 20 creations per account, usable during the first 7
days after registration, in workspaces on the lowest tier):

```bash
DAILY_LIMIT_RESET_COUNT=3
DAILY_LIMIT_RESET_AMOUNT=20
DAILY_LIMIT_RESET_DAYS=7
DAILY_LIMIT_RESET_PLANS=free
```

Rules the server keeps:

- **Explicit, by a person.** A reset is used with `POST /api/v1/workspaces/{workspace_id}/daily-limit-resets`
  ([API reference](api-reference.md#daily-creation-limit-resets)) or the button on the dashboard's
  Usage tab, never automatically. Browser session only (API keys and OAuth tokens get `403`), owner
  or admin of that workspace. Refused while the workspace is capacity-locked (`CAPACITY-001`) or
  slot-suspended (`SLOT-001`): its writes are refused anyway.
- **Only at the limit.** A reset can be used while today's creations are at today's allowance:
  they have reached it and are less than one amount above it. So it is never spent early, nor
  on a day whose count is already further above the allowance (after the allowance dropped
  during the day, for example on a plan change), where it would add nothing usable. While
  Redis is unreachable the day's count reads 0 and a use is refused; writes are not held back
  then (the daily limit fails open). A workspace at its total memory limit cannot use one either:
  that limit refuses its writes first. A use whose `UPDATE`s land after midnight UTC is refused
  (`not_at_limit`), so a reset is never credited to a day that has ended. The plan, today's
  allowance, the memory count and the person's role are read again once the use holds the
  workspace row (the row a memory write, a plan change and a role change hold too), so a change
  committed first decides. The day's count is read
  without a lock, so in the milliseconds a refused write's reservation sits in the counter before
  its refund a use can pass the check a little early; the day's allowance still grows by exactly
  one amount.
- **Today only.** The amount is added to the current UTC day; it does not carry over. Several
  resets on one day add up. The day's extra allowance is stored on the workspace row in
  PostgreSQL, so a Redis flush does not lose it (a flush restarts the day's count at 0, as
  before).
- **Concurrent uses** cannot spend more resets than the owner has, also when they are made in
  two workspaces of the same owner, and two uses for one reached limit add one amount (a guarded
  `UPDATE` of the workspace row, then of the owner's `users` row, in one savepoint).
- **Who gets them.** The resets belong to the workspace's owner (`owner_user_id`): one count
  per account across every workspace it owns or has owned, usable for `DAILY_LIMIT_RESET_DAYS`
  days from the account's `created_at` and to the end of the UTC day on which they end (so the
  window's end, `expires_at`, which every member of the workspace can read, is 23:59:59 UTC of a
  day and does not tell the time of day the owner registered), existing accounts included (one
  registered before the
  feature was turned on is inside or outside the window by its age). A use by a workspace admin
  is counted on the owner's account. Deleting a workspace and creating another, or creating a
  further workspace, starts no new window and no new count. The plan is checked per workspace at
  use time: a workspace that moves to a plan not listed cannot use the owner's remaining resets
  until it moves back. Lowering `DAILY_LIMIT_RESET_COUNT` below what an account used leaves it 0,
  never negative. A tier whose `memories_per_day` is `0` (it cannot create memories) gets none.
- **Ownership transfer.** The workspace follows its current owner: after a transfer it uses the
  new owner's window and count, so a transfer hands out no fresh resets and gives none back to
  the previous owner (resets the previous owner used stay counted on their account). An extra
  allowance a use added to the current UTC day before the transfer stays for the rest of that
  day.
- **What does not change.** The plan's memory limit still applies. Stored conversation turns keep
  their own daily limit (`turns_per_day`). Connected-source indexing held back by the daily limit
  still resumes at the next UTC midnight.

What the workspace sees: `GET /api/v1/workspace/usage/current` reports today's allowance in
`plan.memories_per_day` (resets used today included; the `memories_daily` meter keeps add-ons and
resets apart) and, only while the workspace's owner is inside their window and the workspace is
on a listed plan,
`daily_limit_resets` (`resets_left`, `resets_total`, `amount`, `expires_at`, `extra_today`,
`can_use`). When the daily limit refuses a write, the `QUOTA-001` refusal (REST `details`, the
MCP `quota_exceeded` envelope) keeps its message, code and fields and adds `resets_left` and
`reset_hint` while the owner is inside their window: how to use one when a use would be
accepted now, how many creations remain today when the request was refused below the allowance
(a batch larger than what is left), or that none are left. A refused item of a non-atomic
`remember_batch` adds `resets_left` only. The operation history's filters list the reset
operation only where the deployment offers resets (`offers_daily_limit_resets` in the
operation-history reply, absent otherwise).

Records: each use writes an audit row `workspace.daily_limit_reset_used` on every plan, and an
operation-history event `workspace.daily_limit_reset` (who, when, and as its `count` the amount)
where the workspace's plan records operation history. Operation history is recorded only for
the plans entitled to it, so with the default `DAILY_LIMIT_RESET_PLANS=free` the event is
stored only when `OPERATION_HISTORY_ALL_WORKSPACES` is on; turn that on to give the workspaces
that get resets this history too.

Statements: with the feature off nothing new runs anywhere. With it on, an allowed write runs no
new statement (today's extra allowance is on the workspace row the daily-limit check already
reads); a daily-limit refusal of a workspace on a listed plan reads the owner's row once (one
`SELECT` on `users`), as do the usage readout and a use.

Migration `f91_3260_daily_limit_resets` adds `daily_limit_resets_used` to `users` and
`daily_limit_reset_extra` and `daily_limit_reset_last_used_at` to `workspaces` (the two counts
`INTEGER NOT NULL DEFAULT 0`, CHECK `>= 0`). Run it before starting the new code; the previous
release keeps working against the migrated schema. The `ADD COLUMN`s are metadata-only and take
a brief `ACCESS EXCLUSIVE` lock on `users`, then, after a commit, on `workspaces` (never both at
once); the CHECKs are validated in transactions of their own.

### Migration `e95_1951_memories_ws_not_null` (#1951)

`memories.workspace_id` is `NOT NULL` from this migration on, so every memory
counts toward its workspace's limits (a row written before migration 063 could
still carry a NULL and escape them). The migration fills the NULL from the
memory's context and never rewrites a value that is already set. A row with
neither a workspace nor a context cannot be placed: one that is already
soft-deleted is purged (it was only waiting for the tombstone sweep), a live
one makes the migration **refuse to run** with the count and up to ten ids,
schema untouched. Check before upgrading:

```sql
-- live rows the migration cannot place (must be 0 before the upgrade)
SELECT id, user_id, created_at FROM memories
WHERE workspace_id IS NULL AND context_id IS NULL AND deleted_at IS NULL;

-- soft-deleted rows with neither: the migration hard-deletes these, whatever
-- CLEANUP_DELETED_MEMORIES_RETENTION_DAYS says — export the ids first if an
-- erasure audit needs them
SELECT id, user_id, deleted_at FROM memories
WHERE workspace_id IS NULL AND context_id IS NULL AND deleted_at IS NOT NULL;

-- rows the migration will fill (sizes the backfill; each is re-queued for
-- embedding so its search point gets the workspace payload)
SELECT count(*) FROM memories WHERE workspace_id IS NULL;

-- rows whose stored workspace disagrees with their context's. e95 leaves
-- them as they are; f14 (#1963, below) moves them to the context's workspace.
SELECT count(*) FROM memories m JOIN contexts c ON c.id = m.context_id
WHERE m.workspace_id <> c.workspace_id;
```

Such a live row has no context to restore from: give it a `workspace_id` (and
a `context_id`) by hand after checking its `user_id`, or delete it, then run
the migration again. The upgrade is one transaction, so `memories` is locked
from the `ALTER` to the commit — the backfill touches legacy rows only and the
`SET NOT NULL` scan is a single pass over the table. The `ALTER` waits at most
`lock_timeout` (10 s) for a reader to finish; past that the upgrade fails
without changing anything and you rerun it, rather than every query on
`memories` queueing behind the lock request.

### Migration `f13_1952_api_keys_connector_id` (#1952)

A connector's write key is linked to its connector by `api_keys.connector_id`
(`ON DELETE CASCADE`) instead of by its name `connector:{id}`. The migration
links every existing key of the same workspace whose name is exactly
`connector:` + a connector id (revoked rows included) and leaves look-alikes
unlinked (their reserved name puts them under the
[connector key scope](#connector_key_scope-2929)). The link decides the seat
pause above, the MCP
connector-credential handling, and deleting the connector — the key row is
removed with it (it disappears from the key list rather than showing as
revoked). A connector's key cannot be regenerated from the API keys page or the
member credentials (`422`); rotate it through its connector
(`POST /api/v1/workspace-connectors/{connector_id}/rotate-kmc-key`).

**Re-run the backfill once after the traffic switch.** The migration runs from
the new image before traffic moves, so the old image can still provision or
rotate a connector in between (or again after a rollback) and mint a key with
no link. Such a key has no link: it is not paused with the seats, but like
every `connector:` key it is accepted only where a connector key is
([`CONNECTOR_KEY_SCOPE`](#connector_key_scope-2929)).
Rotating the connector, or deleting it, takes care of it, and so does this
statement, which is idempotent and touches only unlinked rows:

```sql
UPDATE api_keys AS k
   SET connector_id = c.id
  FROM workspace_connectors AS c
 WHERE k.connector_id IS NULL
   AND k.workspace_id IS NOT NULL
   AND k.agent_id IS NULL
   AND k.bound_context_id IS NULL
   AND k.default_context_id IS NULL
   AND k.name LIKE 'connector:%'
   AND substr(k.name, length('connector:') + 1) = c.id::text
   AND c.workspace_id = k.workspace_id;
```

Keys still named like a connector key but linked to none — the connector was
deleted before the migration, or the key carries an agent or a default context
— are not paused with the seats, and are accepted only where a connector key
is ([`CONNECTOR_KEY_SCOPE`](#connector_key_scope-2929)): the connector
worker's MCP tools, no REST route. List them and revoke the ones nobody uses:

```sql
SELECT public_id, workspace_id, user_id, created_at
  FROM api_keys
 WHERE name LIKE 'connector:%' AND connector_id IS NULL
   AND revoked_at IS NULL AND workspace_id IS NOT NULL;
```

A key whose link points at a connector outside its own workspace is refused at
verification with the warning `api_key_rejected_connector_workspace_mismatch`;
only a direct write to the table can produce one.

A workspace-scoped key, a connector's write key included, is also refused (`401`)
while its owner does not hold the workspace — the workspace is deleted, or the
owner has no membership row in it and is not its owner — with the warning
`api_key_rejected_owner_not_in_workspace` (#2928). For a connector, rotating its
key mints the replacement under a current member or the workspace owner.

### Migration `f14_1963_memories_ws_ctx_fk` (#1963)

A memory now has to live in its context's workspace: the foreign key
`fk_memories_workspace_context` ties `memories (workspace_id, context_id)` to
`contexts (workspace_id, id)` (a new unique index, `ux_contexts_workspace_id_id`).
A memory without a context is unaffected, and a context with memories can no
longer move to another workspace (nothing in the application does that).

Rows written before the constraint can still disagree. The migration **moves
each one to its context's workspace**, so it counts toward that workspace's
memory limit from then on and shows up wherever its context is read. A
repaired row that is live, in a live context, is re-queued for embedding with
a fresh retry budget, because its search points still carry the old
workspace. `updated_at` is unchanged. The log lists how many rows moved, how
many were re-queued, the busiest `old -> new` workspace pairs and sample ids,
or says there were none.

A move can push a workspace over its memory limit. For a Free workspace whose
entitlement comes from the billing service (`plan_name = free`,
`entitlement_source = external_billing`) that means the capacity lock at once
(content reads and writes refused with `CAPACITY-001`, #1941) and the start of
the 30-day purge clock with its owner mails (see "Capacity-over purge
rollout" above). Size it before upgrading, and look at each receiving
workspace's live count against its plan's memory limit:

```sql
-- rows the migration will move (each to its context's workspace)
SELECT m.workspace_id AS old_ws, c.workspace_id AS new_ws, count(*)
  FROM memories m JOIN contexts c ON c.id = m.context_id
 WHERE m.workspace_id <> c.workspace_id
 GROUP BY 1, 2 ORDER BY 3 DESC;

-- receiving workspaces: live rows moving in, live rows today, plan
SELECT w.id, w.plan_name, w.entitlement_source, mv.moving_in,
       (SELECT count(*) FROM memories x
         WHERE x.workspace_id = w.id AND x.deleted_at IS NULL) AS live_now
  FROM (SELECT c.workspace_id AS ws, count(*) AS moving_in
          FROM memories m JOIN contexts c ON c.id = m.context_id
         WHERE m.workspace_id <> c.workspace_id AND m.deleted_at IS NULL
         GROUP BY 1) mv
  JOIN workspaces w ON w.id = mv.ws
 ORDER BY mv.moving_in DESC;

-- graph edges the migration will move
SELECT count(*) FROM neural_memory_edges e JOIN contexts c ON c.id = e.context_id
 WHERE e.workspace_id <> c.workspace_id;
```

Graph edges follow the same rule: an edge whose workspace differs from its
context's (the edges of the memories moved above carry the old workspace) is
moved to the context's workspace too, so the graph keeps finding it. The log
gives the number of edges moved. These batches take row locks only, not the
per-user graph lock, so a Sleep or graph batch run that touches the same
edges can make one side fail; rerun the migration if it is the one.

A memory whose context row is missing cannot exist while the `context_id`
foreign key holds; if one does, the migration refuses before writing any row,
with the count and up to ten ids.

Steps and locks, in order:

1. The unique index is built `CONCURRENTLY`: no write is blocked, and there is
   no timeout. It waits for every older transaction in the database,
   long-running and idle-in-transaction sessions included; if it seems stuck,
   look in `pg_stat_activity` for it waiting on a `virtualxid` and end the
   session it waits for.
2. The foreign key is added `NOT VALID` (no scan). The `ALTER` locks
   `memories`, then `contexts`, each wait capped by `lock_timeout` 5 s, so
   writers on `memories` can stall for up to about 10 s.
3. The rows to move are collected in one scan of `memories`, then moved in
   batches of 500, each committed on its own and locking only its own rows.
4. `VALIDATE` scans `memories` without blocking reads or writes.
5. Edges: one scan of `neural_memory_edges`, then batches of 500 as above.

The migration sets `statement_timeout = 0` for its own session while the
index build, the scans and `VALIDATE` run, so a role-level timeout does not
cut them off. A lock timeout, a deadlock or an interrupted index build fails
the migration; run it again and it resumes where it stopped (a rerun after
`VALIDATE` only repeats the edge step). From the `ALTER` on, no writer can
create a disagreeing row, so nothing needs re-running after the traffic
switch.

`POST /api/v1/admin/contexts/recover` follows the same rule: when the
context's row exists, its workspace is the one the recovered memories get,
and a request naming another `workspace_id` answers `400` (`REQ-103`).

### Migration `f15_2026_json_none_as_null` (#2026)

Every nullable JSON column now stores "no value" as SQL `NULL` for new writes.
Before, a Python `None` was written as the JSON value `null`, so `WHERE col IS
NULL` missed those rows. The application reads both forms the same way, so
nothing depends on which one a row holds. The exceptions are
`resource_events.event_metadata` and `indexer_state.metrics`: they have a
`'{}'` default and keep storing a JSON `null` that a caller wrote explicitly.

The migration rewrites the JSON nulls already stored in the small tables:
`sleep_reports` (the six `*_result` columns), `sleep_actions.details`,
`measurements.details`, `memory_analyses.quality`,
`bm25_idf_drift_log.top_divergent_terms`,
`erasure_requests.deleted_data_summary` and `workspace_connectors`
(`channel_ids`, `pii_guardrail_config`, `runtime_config`). Objects, values that
only look like a null (the string `"null"`, `[null]`, `{"a": null}`) and values
that are already SQL `NULL` are not touched, and neither is `updated_at`.
SQLAlchemy writes exactly `null`; a `json` value with whitespace around the
null (only hand-written SQL makes one) is not matched either.

It does **not** rewrite `memories` (see the optional procedure below).

Steps and locks, table by table:

1. One scan collects the ids of the rows to rewrite. It takes no row locks.
   The log gives the count.
2. The rows are rewritten in batches of 1000, each committed on its own. A
   batch locks only its own rows, in id order (`FOR NO KEY UPDATE`, which does
   not block foreign-key checks), and skips a row a request is holding instead
   of waiting for it. It re-checks each value, so a value written after the
   scan is never overwritten. Progress is logged every 100 batches, and the
   per-table line (values rewritten per column, rows not rewritten) is
   written even when the walk fails.

The migration sets `lock_timeout` 5 s (for the table locks) and
`statement_timeout = 0` for its own session. A lock timeout fails the
migration; run it again and it resumes, because rows already rewritten no
longer match. The session temp table and the `SET`s need a session-pinned
connection: a direct connection or the Cloud SQL proxy, not a
transaction-pooling pgbouncer. An offline upgrade (`alembic upgrade --sql`)
emits the statements below instead of the walk, all inside the script's one
transaction, which holds every row it rewrites until `COMMIT`: use it only in
a maintenance window.

**Re-run the rewrite once after `deploy.sh` has stopped the old color.** The
migration runs from the new image before traffic moves, and the old color
keeps writing JSON `null` until it is stopped, from requests and from its
scheduler (Sleep writes `sleep_reports` and `sleep_actions`). Rows it writes
after the scan keep it, and so do rows the walk skipped. Both forms read the
same, so nothing breaks in the meantime. Run each statement on its own
(autocommit, not inside `BEGIN`). Each one is idempotent and rewrites only the
leftovers, once per row. If one hits the lock timeout, run it again:

```sql
SET lock_timeout = '5s';

UPDATE sleep_reports SET
  edge_discovery_result = CASE WHEN pg_column_size(edge_discovery_result) < 16 AND edge_discovery_result::text = 'null' THEN NULL ELSE edge_discovery_result END,
  dedup_result = CASE WHEN pg_column_size(dedup_result) < 16 AND dedup_result::text = 'null' THEN NULL ELSE dedup_result END,
  merge_retention_result = CASE WHEN pg_column_size(merge_retention_result) < 16 AND merge_retention_result::text = 'null' THEN NULL ELSE merge_retention_result END,
  importance_result = CASE WHEN pg_column_size(importance_result) < 16 AND importance_result::text = 'null' THEN NULL ELSE importance_result END,
  consolidation_result = CASE WHEN pg_column_size(consolidation_result) < 16 AND consolidation_result::text = 'null' THEN NULL ELSE consolidation_result END,
  reindex_result = CASE WHEN pg_column_size(reindex_result) < 16 AND reindex_result::text = 'null' THEN NULL ELSE reindex_result END
WHERE (pg_column_size(edge_discovery_result) < 16 AND edge_discovery_result::text = 'null')
   OR (pg_column_size(dedup_result) < 16 AND dedup_result::text = 'null')
   OR (pg_column_size(merge_retention_result) < 16 AND merge_retention_result::text = 'null')
   OR (pg_column_size(importance_result) < 16 AND importance_result::text = 'null')
   OR (pg_column_size(consolidation_result) < 16 AND consolidation_result::text = 'null')
   OR (pg_column_size(reindex_result) < 16 AND reindex_result::text = 'null');

UPDATE sleep_actions SET
  details = CASE WHEN pg_column_size(details) < 16 AND details::text = 'null' THEN NULL ELSE details END
WHERE (pg_column_size(details) < 16 AND details::text = 'null');

UPDATE measurements SET
  details = CASE WHEN pg_column_size(details) < 16 AND details::text = 'null' THEN NULL ELSE details END
WHERE (pg_column_size(details) < 16 AND details::text = 'null');

UPDATE memory_analyses SET
  quality = CASE WHEN pg_column_size(quality) < 16 AND quality::text = 'null' THEN NULL ELSE quality END
WHERE (pg_column_size(quality) < 16 AND quality::text = 'null');

UPDATE bm25_idf_drift_log SET
  top_divergent_terms = CASE WHEN pg_column_size(top_divergent_terms) < 16 AND top_divergent_terms::text = 'null' THEN NULL ELSE top_divergent_terms END
WHERE (pg_column_size(top_divergent_terms) < 16 AND top_divergent_terms::text = 'null');

UPDATE erasure_requests SET
  deleted_data_summary = CASE WHEN pg_column_size(deleted_data_summary) < 16 AND deleted_data_summary::text = 'null' THEN NULL ELSE deleted_data_summary END
WHERE (pg_column_size(deleted_data_summary) < 16 AND deleted_data_summary::text = 'null');

UPDATE workspace_connectors SET
  channel_ids = CASE WHEN pg_column_size(channel_ids) < 16 AND channel_ids::text = 'null' THEN NULL ELSE channel_ids END,
  pii_guardrail_config = CASE WHEN pg_column_size(pii_guardrail_config) < 16 AND pii_guardrail_config::text = 'null' THEN NULL ELSE pii_guardrail_config END,
  runtime_config = CASE WHEN pg_column_size(runtime_config) < 16 AND runtime_config::text = 'null' THEN NULL ELSE runtime_config END
WHERE (pg_column_size(channel_ids) < 16 AND channel_ids::text = 'null')
   OR (pg_column_size(pii_guardrail_config) < 16 AND pii_guardrail_config::text = 'null')
   OR (pg_column_size(runtime_config) < 16 AND runtime_config::text = 'null');
```

**Columns that keep historical JSON null.** New rows store SQL `NULL` (apart
from the two exception columns), but older rows can hold JSON `null` in:

- `memories.details` and `memories.context` (not rewritten, see below), and
  `memories.supersede_candidate` (rewritten by e99 for #2022; rows written
  during that deploy can still hold JSON `null`)
- `audit_logs.user_metadata`
- `llm_call_log.call_metadata`
- `memory_access_events.event_metadata` (a trigger blocks UPDATE)
- `secret_access_log.req_meta` (a trigger blocks UPDATE; the hash chain
  hashes both forms the same)
- `resource_events.payload` (a delete event is `op = 'delete'`, not a NULL
  payload)
- `neural_memory_edges.metadata`
- `resource_events.event_metadata` and `indexer_state.metrics` (the exception
  columns: an explicit `None` is still stored as JSON `null`)

To count "no value" in these columns, match both forms. Check
`pg_column_size` first, so that the scan does not detoast the large values:

```sql
SELECT count(*) FROM llm_call_log
 WHERE call_metadata IS NULL
    OR (pg_column_size(call_metadata) < 16 AND call_metadata::text = 'null');
```

A SQL merge into one of them needs `NULLIF(col, 'null'::jsonb)` (for a `json`
column, `NULLIF(col::jsonb, 'null'::jsonb)`) before `||`, because
`'null'::jsonb || '{...}'` is an array, not an object.

**Optional: normalizing `memories`.** Nothing requires this: every reader
treats both forms the same. It only makes `IS NULL` counts on
`memories.details` / `context` exact. It is expensive. `details` is in a
partial-index predicate and `context` in an index expression, so nearly every
rewritten row is a non-HOT update into every index of the table. Since
`remember()` stored JSON `null` in both whenever they were omitted, expect the
count to be close to the whole table. Measured on 200k rows (192k rewritten,
a 362 MB table, PostgreSQL 16, local disk):

| | |
|---|---|
| WAL | 1.8 GB, about 10 KB per rewritten row (about 5x the table) |
| heap | +18% (more if a long transaction or `hot_standby_feedback` holds back pruning; up to 2x) |
| indexes | about 2x until vacuumed |
| time | 36 s warm, about 0.2 ms per row; several times that on cold network storage |

Size it first:

```sql
SELECT count(*) FROM memories
 WHERE (pg_column_size(details) < 16 AND details::text = 'null')
    OR (pg_column_size(context) < 16 AND context::text = 'null')
    OR (pg_column_size(supersede_candidate) < 16 AND supersede_candidate::text = 'null');
```

Before running it, check:

- free disk for about 10 KB × that count of WAL: in `pg_wal`, in the WAL
  archive, and for the retention of any replication slot;
- the replicas' lag tolerance (replaying the pruning can also cancel long
  queries on a standby);
- no long-running or idle-in-transaction sessions, which keep the dead row
  versions from being pruned.

Run it at a quiet time, outside the Sleep and purge windows, from `psql`
in autocommit mode (not inside `BEGIN`). The `DO` block commits after every
batch of 1000, locks rows in id order and skips rows a request holds, so it
can be stopped and started again at any time. The final `VACUUM (ANALYZE)`
restores the visibility map that the rewrite clears, so index-only scans work
again:

```sql
SET lock_timeout = '5s';
SET statement_timeout = 0;
DO $$
DECLARE
  after_id uuid := '00000000-0000-0000-0000-000000000000';
  batch_last uuid;
  n bigint;
  total bigint := 0;
BEGIN
  LOOP
    WITH ids AS (
      SELECT id FROM memories
       WHERE id > after_id
         AND ((pg_column_size(details) < 16 AND details::text = 'null')
           OR (pg_column_size(context) < 16 AND context::text = 'null')
           OR (pg_column_size(supersede_candidate) < 16
               AND supersede_candidate::text = 'null'))
       ORDER BY id LIMIT 1000
    ), locked AS (
      SELECT m.id FROM memories AS m JOIN ids USING (id)
       ORDER BY m.id FOR NO KEY UPDATE OF m SKIP LOCKED
    ), rewritten AS (
      UPDATE memories AS m SET
        details = CASE WHEN pg_column_size(m.details) < 16
                        AND m.details::text = 'null' THEN NULL ELSE m.details END,
        context = CASE WHEN pg_column_size(m.context) < 16
                        AND m.context::text = 'null' THEN NULL ELSE m.context END,
        supersede_candidate = CASE WHEN pg_column_size(m.supersede_candidate) < 16
                        AND m.supersede_candidate::text = 'null'
                        THEN NULL ELSE m.supersede_candidate END
        FROM locked WHERE m.id = locked.id
         AND ((pg_column_size(m.details) < 16 AND m.details::text = 'null')
           OR (pg_column_size(m.context) < 16 AND m.context::text = 'null')
           OR (pg_column_size(m.supersede_candidate) < 16
               AND m.supersede_candidate::text = 'null'))
      RETURNING 1
    )
    SELECT (SELECT id FROM ids ORDER BY id DESC LIMIT 1),
           (SELECT count(*) FROM rewritten)
      INTO batch_last, n;
    EXIT WHEN batch_last IS NULL;
    total := total + n;
    after_id := batch_last;
    COMMIT;
    RAISE NOTICE 'memories: % rows rewritten so far', total;
  END LOOP;
  RAISE NOTICE 'memories: done, % rows rewritten', total;
END $$;
VACUUM (ANALYZE) memories;
```

Downgrade is a no-op: every version of the code reads both forms the same.

### Migration `f17_2298_audit_logs_user_id_idx` (#2298)

Adds the btree index `ix_audit_logs_user_id` on `audit_logs (user_id)`. The
account erasure reads the member's audit rows by `user_id` inside its Postgres
transaction, and `reprocess_erasures` does so for every past erasure; without
the index each of those reads scans the table.

- The index is built `CREATE INDEX CONCURRENTLY IF NOT EXISTS` in an
  autocommit block: `audit_logs` stays writable during the build, and no table
  lock is held.
- It can be run again after an interrupted build: an `INVALID` leftover index
  is dropped first.
- It does not run offline (`alembic upgrade --sql`) and needs a direct
  database connection, not a transaction-pooling proxy.
- The old image never reads the index, so a blue-green deploy is safe. The
  downgrade drops it `CONCURRENTLY`.

Run `reprocess_erasures --all` (plan, then `--apply --yes`) only after the
index exists; see `docs/ops/erasure-runbook.md` §2.5.

### Migration `f35_1759_channel_routes` and `CONNECTOR_CHANNEL_ROUTING_ENABLED` (#1759)

Per-channel destination contexts for chat connectors. The migration adds
`workspace_connectors.unrouted_private_channels` (`default` | `skip`, NOT NULL,
server default `default`: existing connectors keep today's behaviour; its CHECK
is added `NOT VALID` and validated in a transaction of its own) and the empty
table `workspace_connector_channel_routes`. The old image never reads either,
so a blue-green deploy is safe.

| Variable | Default | Effect |
|---|---|---|
| `CONNECTOR_CHANNEL_ROUTING_ENABLED` | `false` | Off: the connector settings PATCH refuses to create or change a channel route or to set `unrouted_private_channels` to `skip` (`422`, `channel routing is not enabled on this deployment`); clearing them is always allowed, and the settings dialog shows no editor. On: admins can route each channel to its own context or skip it. Shown as `features.connector_channel_routing` in `/system/info`. |

**Rollout order:** upgrade the connector worker to a version that sends
`capabilities=channel_routes` on `GET /api/v1/workers/config`, then set the
flag. Whatever the flag says, a connector that has a route (or the switch on
`skip`) is not served to a worker without the capability (`404`, API log
`worker_config_not_ready` with `reason=channel_routing_unsupported`): that
worker would write every channel into the default context. The worker contract
is in [`docs/connector-ingest-contract.md`](connector-ingest-contract.md#worker-config-vend-per-channel-destinations-1759).

**Private destinations:** A route destination is a connector write target like the default context: a private context chosen as a destination serves the workspace from then on, so if its creator leaves the workspace or deletes their account it passes to the workspace owner with everything already in it instead of being deleted. The settings dialog says so on the row.

**Rolling back** below this release: an older image vends no routes, so its
worker config would send routed and skipped channels, private ones included,
into each connector's default context. Before rolling the image back, clear
the routes and set the switch back to `default` on every connector
(`PATCH /api/v1/workspace-connectors/{id}` with
`{"channel_routes": [], "unrouted_private_channels": "default"}`), or stop the
connector worker. The `f35` downgrade refuses to run while any connector still
uses routing.

### `CONNECTOR_KEY_SCOPE` (#2929)

A connector key — the API key a connector's worker holds: linked to its
connector by `api_keys.connector_id`, or carrying the reserved `connector:`
name — authenticates the MCP tools a connector worker uses (`recall`,
`remember`, `create_edge`, `reference`, `update_memory`, `list_edges`,
`delete_edge`, `forget`, `get_context_info`) and no REST route. Every other
MCP tool answers a `permission_denied` tool result with `error_code: "AUTH-204"`
and `tools/list` leaves it out. A REST route that authenticates an API key
answers `403 AUTH-204`, and a refused key is never tried as a browser session;
the public context routes (`/api/v1/public/{context_id}/search`, `/info`)
accept only public-bound keys and answer their own `403 AUTH-101`. Details: [MCP tools › Connector keys](mcp-tools.md#connector-keys)
and [the connector ingest contract](connector-ingest-contract.md#what-the-connector-key-is-accepted-for-2929).
No database statement depends on the setting.

| Variable | Default | Effect |
|---|---|---|
| `CONNECTOR_KEY_SCOPE` | `enforce` | `enforce`: a connector key is refused outside the lists above, logged as `connector_key_scope_refused`. `log`: the request is served and logged as `connector_key_scope_would_refuse`. Both events carry `surface` (`rest` or `mcp`), `target` (`<METHOD> <route template>` or the tool name), `key_prefix` and `connector_id`, never the key. Surrounding blanks are trimmed; any other value, an empty one included, refuses to start. |

**Upgrade:** the connector workers released so far call only the listed tools,
so `enforce` needs no worker upgrade. The bridge's `corpus-ingest` command
archives original files through the REST files routes, which do not accept a
connector key: the archive step is skipped (the ingest reports it as partial)
and a `connector_key_scope_refused` event names the route. A key named
`connector:…` without a link is a connector key too: list them with the query
in [Migration f13](#migration-f13_1952_api_keys_connector_id-1952) before
upgrading. Their events carry `connector_id: null`, with `key_prefix` and
`workspace_id` to find the key (`SELECT public_id, name, workspace_id, user_id
FROM api_keys WHERE key_prefix = '<key_prefix>' AND workspace_id = '<workspace_id>';`).
`log` exists for an operator whose own client uses a connector key in another
way: run with `log`, read the `connector_key_scope_would_refuse` events, move
that client to an ordinary API key, return to `enforce`.

### Share keys and their creator (#2930)

A share key is honoured only while the account that created it can share its
context, checked on every request. Sharing a context takes OWNER-level access
to it, the rule minting applies: on a shared context the workspace owner or an
admin, or a member holding the context's owner role whose access list reaches
it; on a private context only its creator (or an account linked to the
creator). When the creator leaves the workspace, loses the owner role, loses
the context from the access list or has no plan seat (until seated again), or
when the context or its workspace is deleted, `/api/v1/share/recall` and
`/api/v1/share/sessions` answer the same `401` as for an unknown key, and the
refused request records no use of the key. Removing a member revokes that
member's share keys for the workspace's contexts (one `credential.revoked`
operation record per key); deleting or erasing an account deletes its share
keys with its API keys. A caller with OWNER-level access to a context can list
every share key bound to it (`GET /api/v1/config/share-keys?context_id=<id>`;
`403 SLOT-001` while the workspace is slot-suspended) and revoke any of them
(`POST /api/v1/config/share-keys/{key_id}/revoke`, never blocked by a slot
suspension); both are session-only. Nothing needs to be configured.

Log events:

| Event | Level | Fields | Meaning |
|---|---|---|---|
| `share_key_refused_creator_cannot_share` | info | `share_key_id`, `context_id` | A share-key request was refused because the key's creator cannot share the context. The same request also logs the permission service's `context_access_denied` warning (`reason`, `context_id`, `user_id` = the key's creator). |
| `share_keys_revoked_on_departure` | info | `user_id`, `workspace_id`, `count` | A member removal revoked that member's share keys for the workspace (`member_credentials_cleaned_up` and `removed_member_from_workspace` carry `share_keys_revoked`). |

**Upgrade:** migration `f57_2930_share_key_creators` deletes the share keys
whose creating account does not exist (`share_keys.user_id` has no foreign
key), in one statement. It takes row locks on the deleted rows only (no table
lock, no DDL), so it is safe while the previous release serves traffic and as
part of the last `alembic upgrade head` step of the multi-step upgrade in
[How each account was admitted](#how-each-account-was-admitted-issue-2803). It
logs the number of rows deleted (`f57_2930 deleted share keys: N`) and nothing
else; offline (`alembic upgrade --sql`) it emits the statement without a
count. Its downgrade changes nothing. Run the same statement once more after
the traffic switch, for accounts deleted meanwhile by the previous image:

```sql
DELETE FROM share_keys AS s
 WHERE NOT EXISTS (SELECT 1 FROM users AS u WHERE u.user_id = s.user_id);
```

The upgrade revokes no share key: a key whose creator cannot share its
context is refused on every request, shows `status: active` in the list until
it is revoked or expires, and is honoured again if the creator regains that
access; a key revoked by a member removal stays revoked.

### Feature set override (`PLAN_<KEY>_FEATURES`)

A tier's `features` set is env-overridable too. `PLAN_<KEY>_FEATURES` is a
comma-separated list (whitespace around names is ignored) that **replaces**
the tier's whole set — list every feature the tier should have, not just the
additions. Since #1551 only XL may *create* resources, connectors and public
contexts; a self-host that wants them on a lower tier re-enables them like so:

```bash
# M keeps its defaults (api_keys, oauth, reranking, managed_embeddings,
# secret_store, content_chunks, user_fact_mark) and may now also create
# resources / connectors / public contexts.
PLAN_BASIC_FEATURES=api_keys,oauth,reranking,managed_embeddings,secret_store,content_chunks,user_fact_mark,resources,connectors,public_contexts
```

Rules the API enforces when it loads the registry (a violation refuses to
start, naming the variable):

- Every name must be one of the known features of the running release
  (`api_keys`, `oauth`, `secret_store`, `reranking`, `managed_embeddings`,
  `managed_llm`, `team_invitations`, `shared_contexts`, `memory_analysis`,
  `content_chunks`, `operation_history`, `user_fact_mark`,
  `resources`, `connectors`, `public_contexts`). A name added by a release
  is unknown to every earlier one, which then refuses to start: add a new
  name only together with the code that knows it or after it, and remove it
  from the override before rolling back to a release that does not know it.
  `llm_selector`, a feature of earlier releases, is accepted in a
  `PLAN_<KEY>_FEATURES` value and ignored.
- **Invariants.** Every tier must keep `secret_store` (the zero-knowledge secret
  store is on every tier), and `resources` requires `public_contexts` —
  `setup_resource` creates a *public* context, so a tier that may create
  resources must also be allowed to make contexts public.

The "minimum tier" for each feature — what `required_plan` on a `FEAT-001` refusal and the
plan-comparison matrix name — is recomputed from the *effective* tiers (the
lowest tier that has the feature), so with the example above a free workspace
gets `required_plan` M, not XL. `allows_shared_contexts` follows
`shared_contexts` automatically. The effective set per tier is logged once at
startup (`plan_tier_features_effective`). The web UI honours the override too:
since #1560 its create gates for `resources`, `connectors`, `public_contexts`
and `shared_contexts` read the per-tier booleans from
`GET /api/v1/workspaces/plans/tiers` rather than ranking tier names
(`frontend/src/hooks/usePlanFeatures.ts`). Surfaces that still pre-check a tier
rank rather than the matrix are being migrated in #1645.

To record operation history on every tier, set
`OPERATION_HISTORY_ALL_WORKSPACES=true` instead of listing `operation_history` in
each `PLAN_<KEY>_FEATURES`: it adds the feature to every tier, overridden or not
([Audit trail retention](#audit-trail-retention--issue-3166)).

### What a feature entry does at runtime (enforcement modes)

**A feature appearing in the registry is not by itself evidence of a runtime
gate.** The tier mapping says which tier owns a feature; it does not say that
anything refuses a tier without it. Each entry therefore also declares an
*enforcement mode* (`config/plan_tiers.py`, `FEATURE_ENFORCEMENT`):

| Mode | What happens on a tier WITHOUT the feature |
| --- | --- |
| `enforced` | A runtime check **refuses** the request (`FEAT-001` / `plan_required` / a raised error), on every deployment. |
| `conditional` | A runtime check refuses or withholds **only where a deployment setting turns it on**; with that setting at its default the request is served anyway. |
| `degrades` | A runtime check exists, but the request **still succeeds** with reduced behaviour. Nothing is refused. |
| `advertised` | **No runtime check at all.** The entry exists so the plan pages can list the feature; every tier behaves the same. |

Current modes:

| Feature | Mode | Where |
| --- | --- | --- |
| `api_keys` | `advertised` | Nothing checks it — every tier may create API keys. |
| `oauth` | `advertised` | Nothing checks it — OAuth login and clients work on every tier. |
| `secret_store` | `advertised` | Nothing checks it, and every tier must keep it (invariant above), so the row can never be false. |
| `reranking` | `degrades` | Recall still returns results, just unreranked (`reranking_disabled_by_plan_tier` at info). |
| `team_invitations` | `enforced` | Creating an invitation, adding a member directly and accepting an invitation (one issued before a downgrade) are refused. |
| `shared_contexts` | `enforced` | A non-private context visibility is refused. |
| `public_contexts` | `enforced` | Publishing a context / minting a bound public key is refused. |
| `memory_analysis` | `enforced` | The analysis run is refused (403). |
| `managed_embeddings` | `conditional` | The platform-key embedding fallback is refused **only** where `EMBEDDING_PLATFORM_FALLBACK_REQUIRES_MANAGED_PLAN` is on; it defaults to off, so a default deployment embeds on the platform key on every tier. |
| `managed_llm` | `enforced` | Memory Analysis with no BYOK key is refused (`VAL-001`). |
| `resources` | `enforced` | `setup_resource` / new resource tokens are refused. |
| `connectors` | `enforced` | `setup_connector` is refused. |
| `content_chunks` | `conditional` | Turning `content_chunks_enabled` on is refused, and contexts past `max_content_chunk_contexts` are searched and written without chunks, **only** where `CONTENT_CHUNKS_REQUIRE_PLAN` is on; it defaults to off. |
| `user_fact_mark` | `conditional` | Memories of a workspace without the feature are not judged and its user facts lane reads `fact` memories only (stored marks are kept, not read), **only** where `USER_FACT_MARK_REQUIRE_PLAN` is on; it defaults to off. Nothing is refused. |

The modes are a property of the **code**, not of a tier, so a
`PLAN_<KEY>_FEATURES` override does not change them — it only moves which tiers
carry which feature. `GET /api/v1/workspaces/plans/tiers` serves the map as
`feature_enforcement` on every tier row, so a UI can hard-disable a control for
an `enforced` feature and leave `conditional` / `degrades` / `advertised` ones
alone rather than inventing a gate the backend does not have. `backend/tests/config/test_feature_enforcement.py`
scans `backend/src` and fails when a declared mode and the real call sites drift
apart, so adding or removing a gate must update the mode in the same change.

The override changes *which* tiers may create; the numeric caps stay the
second gate, and several of them are 0 on the lower tiers with no env override
of their own:

- `max_resource_tokens` and `max_connectors` are 0 on Free — granting
  `resources` / `connectors` to Free still refuses at the count check, so grant
  them to M or above.
- `public_calls_per_day` and `bound_public_calls_per_minute` are 0 on Free
  **and M** — with the example above an M workspace can *create* a public
  context, but every public-API request against it is refused by the daily
  public quota, and no public-bound API key can be minted. To actually serve
  public traffic from the override, grant `public_contexts` (and `resources`)
  to L (`PLAN_PRO_FEATURES`) or above, whose public caps are non-zero.

Alternatively, for self-hosted single-user setups, simply assign the XL
(`promax`) plan to your workspace. Plan changes are **admin-only** by default. For SaaS deployments with self-service billing, enable Stripe:

```bash
BILLING_ENABLED=true
STRIPE_SECRET_KEY=sk_...
STRIPE_WEBHOOK_SECRET=whsec_...
STRIPE_PRICE_BASIC=price_xxx
STRIPE_PRICE_PRO=price_yyy
```

Plan display names in the web UI can be customized via `NEXT_PUBLIC_PLAN_FREE_DISPLAY_NAME` / `BASIC` / `PRO` / `PROMAX` (see [Frontend Environment Variables](#frontend-environment-variables)).

### Referral budget

The referral payout budget is the effective FREE → BASIC memory gap (`PLAN_BASIC_MEMORY_LIMIT − PLAN_FREE_MEMORY_LIMIT`), so lowering `PLAN_BASIC_MEMORY_LIMIT` — or otherwise narrowing the gap — shrinks it. When `ENABLE_REFERRALS=true`, the API refuses to start if `REFERRAL_MAX_GRANTS_PER_REFERRER × REFERRAL_REFERRER_REWARD_MEMORIES + REFERRAL_REFEREE_REWARD_MEMORIES` reaches the new gap (a fully-used referral chain would hand out the whole paid tier) — retune the `REFERRAL_*` values first.

### Pending referral grants

A referral bonus is credited to the oldest live workspace the user owns. A
grant earned while the user owns none (pending team invitations skip the
personal workspace), or one whose workspace was soft-deleted, is *pending*
until the user owns a live workspace again; creating one applies it. The
workspace row is taken without waiting, so when it stays busy for a moment
(a memory write holds it until its commit) the grant stays pending
([#2563](https://github.com/kagura-ai/memory-cloud/issues/2563)). It is then
applied when the user next opens the referral dialog (`GET /api/v1/referrals/me`),
and by a scheduler job every `REFERRAL_PENDING_GRANT_SWEEP_INTERVAL_SECONDS`
(default 300; 0 turns it off), which takes up to 100 users per run, oldest
grant first. The job runs whether or not `ENABLE_REFERRALS` is set, like the
apply on workspace creation: it credits grants already earned. Its log lines
are `referral_pending_grant_sweep_done` (with `candidates`, `users_applied`,
`grants_applied`, `busy`, `failed`), `referral_pending_grant_sweep_busy` (that
user's workspace was still busy; the next run retries),
`referral_pending_grant_sweep_user_failed` and
`referral_pending_grant_sweep_failed` (the run itself raised).

### Notices of a revoked referral grant

When an administrator revokes a grant
(`POST /api/v1/admin/referrals/{grant_id}/revoke`), both users of the grant are
emailed that the referral bonus was removed and what the memory limit of their
workspace is now ([#3316](https://github.com/kagura-ai/memory-cloud/issues/3316)),
in Japanese for an account whose language is Japanese and in English otherwise.
For a workspace that is then locked over the Free capacity it says that search
and saving are paused, for any other that new memories are refused at the limit.
The administrator's reason is not in the mail. The workspace and its limit are
left out when the bonus counted for no workspace the user owns now (a pending
grant, a deleted workspace, or one handed to another owner). Like the security
notices these mails cannot be turned off and go only to a verified address.

They are sent once, after the revoke is committed; a failed mail is not tried
again and never undoes the revoke. Revoking the grant again sends nothing. Each
revoke writes one `referral_revoke_notices` log line with `grant_id` and, for
each side, `referrer_notice` and `referred_notice`, without addresses:

| Value | Meaning |
|-------|---------|
| `sent` | The provider accepted the mail. |
| `logged_only` | `EMAIL_PROVIDER=logging`: nobody was mailed; the mail is one `referral_bonus_removed_email` line. |
| `uncertain` | The provider's answer never came; the mail may have gone out. |
| `failed` | The mail was not sent; the line before it says why. |
| `no_account` | The user's account no longer exists. |
| `no_address` | The account has no verified address. |
| `no_bonus` | The grant gave this side nothing. |

Tell a user with `failed`, `logged_only` or `no_address` another way if they
need to know.

## LLM & Embedding Pricing (cost tracking and spend caps)

Every token count the platform records — recall / remember embeddings, Sleep
and Memory Analysis LLM calls, reranking — is turned into USD by the
`llm_pricing` table: one append-only row per `(provider, model, unit_type)`
with a `price_per_unit`, a `unit_denominator` (1,000,000 = "per million
tokens") and an `effective_from`. The newest row whose `effective_from` is
before the call wins, so a price change never rewrites history. Alembic seeds
the OpenAI / Anthropic / Voyage / Cohere rate cards; the admin cost dashboard,
the per-workspace cost API and the embedding spend cap all read this table.

A model with **no** row is *unknown*, not free: its cost renders as `—`, the
call log marks `pricing_miss`, and the embedding spend cap does not apply.
This is deliberately the case for `self_hosted` models — a local Ollama is
free, but the same provider key also fronts paid OpenAI-compatible endpoints
(`SELF_HOSTED_BASE_URL` + `SELF_HOSTED_API_KEY`), and the platform cannot know
which one you run. (Earlier releases seeded those models at `$0`; that seed is
removed on upgrade so a paid endpoint no longer shows `$0.00`.)

### Where cost is recorded (`sleep_reports` vs `llm_call_log`)

Cost is recorded in two places, by shape:

- **Run-shaped: `sleep_reports`** (+ `sleep_report_llm_usage`). One row per
  Sleep Maintenance or Memory Analysis run, with per-phase / per-model usage
  aggregated across the run. All of Sleep's judges (edge discovery, dedup,
  consolidation, importance re-evaluation) are counted here, and only here.
- **Event-shaped: `llm_call_log`.** One row per provider call made outside a
  run: recall embeddings (`caller='recall'`, `call_type='embedding'`), the
  recall LLM selector stage of releases before v0.191.0 (`caller='recall'`,
  `call_type='completion'`, `call_metadata.stage='llm_selector'`, see
  [Recall LLM selector](#recall-llm-selector-removed-in-v01920-2144-3077)) and the write-time
  supersede check (`caller='supersede_verify'`, enabled by
  `SUPERSEDE_VERIFY_MODE=llm`).
  Each row stores its tokens, a cost snapshot priced when it is written,
  `paid_by` (`byok` when a stored workspace key was used, `platform`
  otherwise), and for the supersede check the verdict (`supersedes`,
  `parallel` or `unclear`) and confidence in `call_metadata`. Every call that
  spent tokens is recorded: an answer that could not be parsed has
  `outcome: unparseable`, and a call that failed after the provider had
  answered at least once (two unparseable answers, or one and then an API
  error on the retry) has `outcome: failed` with the tokens of the attempts
  that answered. Only a call that got no answer at all writes no row.

Sleep never writes per-call rows to `llm_call_log`. A run already has a row
that totals its calls, and counting the same spend in two tables would mean
reconciling them on every report. The per-run totals in `sleep_reports` are the
record of Sleep cost.

The admin and workspace cost dashboards combine Sleep, Memory Analysis, the
supersede check, the recall LLM selector (calls made before v0.191.0) and the
user-fact check, and each one appears as its own row in the *By Source* table
(sources `sleep`, `analysis`, `supersede_verify`, `llm_selector`,
`user_fact_mark`). They price the two kinds
differently: Sleep and Memory Analysis usage is priced from `llm_pricing` each
time the dashboard is read, so a price change also changes past Sleep figures,
while a supersede-check, selector or user-fact-check row keeps the cost it was
given when written. Both skip
`pricing_model = 'subscription'` rows, so a model billed by subscription shows
as cost unknown (`—`) in either (selector rows written before #2154 kept
subscription pricing and keep the cost they were given). A timed-out selector
call (`call_metadata.outcome='timeout'`, zero tokens because its usage never
came back) is counted as a call with unknown cost. Unknown cost is sticky like
a pricing miss: the user's period total, the model row and the selector's *By
Source* total over the selected range show `—` rather than a partial sum.
Recall embeddings are in `llm_call_log` but are not shown in the dashboards
yet. Because the ledger is a table, you can still answer questions such as
"how did the supersede verdicts split last week, and what did they cost?"
after your logs have rotated:

```sql
SELECT coalesce(call_metadata->>'verdict', call_metadata->>'outcome') AS verdict, count(*),
       sum(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)) AS tokens,
       sum(cost_usd) AS cost_usd
FROM llm_call_log
WHERE caller = 'supersede_verify' AND occurred_at >= now() - interval '7 days'
GROUP BY 1;
```

The log events for the same path (`supersede_verify_*`, the k-NN seeding
events and their levels) are listed in
[Supersede suggestions and k-NN seeding: log events](#supersede-suggestions-and-k-nn-seeding-log-events-issue-2023).

**Memory Analysis spend in Sleep Reports (#2219).** A Memory Analysis run
records its spend as a `sleep_reports` row with `source='analysis'`, also when
the run failed or was cancelled (#2088). The Sleep Reports pages show these rows
next to the Sleep runs, with a *Source* column and filter; the list endpoints
take `source=sleep|analysis|all` (default `all`). Such a row has no Sleep phase
results: its LLM calls belong to the cluster-labeling step, whose clusters are
on the analysis itself. The spend of LLM requests still in flight when an
analysis is cancelled cannot be recorded: the provider bills them, but no
response, and so no token count, ever arrives.

### Setting prices (`LLM_PRICING_OVERRIDES`)

Price a model — self-hosted or any other — with a JSON array:

```bash
LLM_PRICING_OVERRIDES='[
  {"provider": "self_hosted", "model": "qwen3-embedding:4b",
   "unit_type": "embedding_tokens", "price_per_unit": 0.02},
  {"provider": "self_hosted", "model": "my-llm",
   "unit_type": "input_tokens", "price_per_unit": 0.5},
  {"provider": "self_hosted", "model": "my-llm",
   "unit_type": "output_tokens", "price_per_unit": 1.5}
]'
```

- `provider` / `model`: the names usage rows record. For embeddings `model`
  is the **registry** name (`qwen3-embedding:4b`), not the upstream id an
  alias in `SELF_HOSTED_MODEL_ALIASES` maps it to.
- `unit_type`: one of `input_tokens`, `output_tokens`, `cache_read_tokens`,
  `cache_write_tokens`, `embedding_tokens`, `rerank_tokens`,
  `rerank_search_units`. An LLM needs at least `input_tokens` and
  `output_tokens` for its cost to be known.
- `price_per_unit`: USD per `unit_denominator` units (default `1000000`, i.e.
  per million tokens; a vendor quoting per 1k tokens can pass
  `"unit_denominator": 1000`). Must be below `10000` with at most 10 decimal
  places (the `NUMERIC(14, 10)` column) — anything the column could not store
  as written is refused rather than rounded or dropped. Optional
  `context_min_tokens` for tiered rate cards.
- **USD only.** Every figure in the platform is USD; a vendor billing in
  another currency is entered at the converted USD price (and re-entered when
  the exchange rate moves enough to matter).

The value is validated when the API starts — a malformed entry refuses to
boot, naming `LLM_PRICING_OVERRIDES` and the entry index. Valid entries are
then written into `llm_pricing`: when the currently effective row for that
key already has the same price, nothing happens; otherwise a new row with
`effective_from = now` is appended (the old row stays for history). To apply
a change without restarting, run the same sync from the API environment:

```bash
python -m src.cli.sync_llm_pricing            # print what would be inserted
python -m src.cli.sync_llm_pricing --apply    # append it
```

Other API workers see the new price within the 60-minute price cache, or
immediately after a restart.

### Spend caps on self-hosted embeddings

`self_hosted` embeddings are capped **iff their effective price is above
zero**. With a price set, `PLAN_<KEY>_EMBEDDING_DAILY_CAP_USD` /
`_MONTHLY_CAP_USD` (and the per-workspace override, the 80% / 100% owner mails
and the `QUOTA-002` 429) apply exactly as they do to platform-paid OpenAI
embeddings, on every tier and regardless of BYOK. Unpriced (no row) or priced
at exactly `0` (an explicit "this local model is free") stays uncapped. Spend
counters only advance when the backend reports `usage` tokens: vLLM and
OpenAI-compatible servers do, a bare Ollama does not — a capped Ollama would
count nothing.

## LLM Credentials (BYOK vs platform-managed)

Two paid features call an LLM on the workspace's behalf: **Memory Analysis**
(cluster labelling) and **Sleep Maintenance** (the judge behind edge
discovery, dedup, importance re-evaluation and consolidation). Where the
credential comes from is decided per feature:

- **`ENABLE_BYOK`** (default `true`) controls key *provisioning* only: with
  `false`, the External Keys console's create/update paths, the workspace cost
  dashboard and the OpenAI key-status probe return 404 and the web UI hides
  them. It does **not** stop the LLM / embedding / reranker services from
  *resolving* keys that were stored before the flip — the owner deletes those
  through the still-open management paths, or the operator sets
  `RESOLVE_STORED_BYOK_KEYS=false` (below). Stored keys stay deletable either
  way: `OPENAI_API_KEY` is only protected ("Required") while `ENABLE_BYOK` and
  `RESOLVE_STORED_BYOK_KEYS` are both on *and* OpenAI embeddings are in use
  (`EMBEDDING_PROVIDER=openai`, or a live context of the workspace on an OpenAI
  embedding model) — see
  [Protected keys](api-reference.md#protected-keys-is_protected-issue-1613).
  With BYOK off the External Keys entry of the Integrations menus shows for the
  owner only while the workspace still stores a key (#1616, #2968). The page at
  `/workspace/integrations/external-keys` is then a delete-only list of those
  keys (an enabled key can still be disabled; nothing can be added, edited or
  enabled), and with no key stored it answers that the feature is unavailable.
- **`BYOK_KEY_KINDS`** (default `llm,embedding,reranker`,
  [#3393](https://github.com/kagura-ai/memory-cloud/issues/3393)) names the kinds
  of keys that can be stored and are used, comma-separated. OpenAI keys are `llm`
  and `embedding`; Anthropic, Gemini, self-hosted and Ollama Cloud keys are `llm`;
  Voyage AI and Cohere keys are `reranker`. Storing, replacing or enabling a key
  of another kind answers `403 BYOK-001`, and stored keys of that kind are ignored
  as with `RESOLVE_STORED_BYOK_KEYS=false`: the platform credential is used. A key
  that serves two kinds is accepted when one of them is listed and used for the
  listed kind only. An unknown name stops startup, and so does a shorter list with
  `ENABLE_BYOK=false`. An empty value is the default.
- **Memory Analysis** was strict-BYOK: an enabled workspace OpenAI key had to
  exist, and the labelling calls refused the platform credential. Since
  #1569 the run resolves a *lane* instead (table below).
- **Sleep** resolves its judge key BYOK-then-env: a workspace key when one
  exists, else the platform credential for the configured provider.

### The platform-managed LLM lane (`MANAGED_LLM_*`)

```bash
MANAGED_LLM_PROVIDER=openai            # openai | anthropic | gemini | self_hosted
MANAGED_LLM_MODEL=gpt-5-nano            # the model id sent to that provider
# The matching platform credential must be present at boot:
#   openai → OPENAI_API_KEY, anthropic → ANTHROPIC_API_KEY, gemini → GOOGLE_API_KEY,
#   self_hosted → SELF_HOSTED_BASE_URL (+ SELF_HOSTED_API_KEY if the server needs one)
```

When set, a workspace whose plan carries the **`managed_llm`** feature (L / XL
by default; grant it to any tier with `PLAN_<KEY>_FEATURES`) can run Memory
Analysis with **zero** external keys. The run records `paid_by='platform'`,
the labelling calls use the platform credential only (a workspace's stored
key is never billed by accident), and the chain is the single managed model —
no cross-provider fallback. Sleep's judge also defaults to this pair when no
explicit `SLEEP_LLM_PROVIDER` / `SLEEP_LLM_MODEL` is set (a `neural_config`
row still wins). A half-configured lane (provider without model, missing
platform credential, `self_hosted` without an explicit `SELF_HOSTED_BASE_URL`)
refuses to boot, naming the variable. `GET /api/v1/system/info` exposes
`features.managed_llm` so the web UI knows a workspace key is not required.

**Lane resolution for a Memory Analysis run** (`services/analysis/llm_lane.py`):

| BYOK provisioning | Enabled workspace OpenAI key | `MANAGED_LLM_*` set | Plan has `managed_llm` | Lane |
|---|---|---|---|---|
| on | yes | any | any | **BYOK** — strict, OpenAI chain, `paid_by='byok'` (unchanged) |
| any | no (or BYOK off) | yes | yes | **managed** — platform credential only, `paid_by='platform'` |
| any | no (or BYOK off) | yes | no | refused (`VAL-001`), message names the plan feature |
| any | no (or BYOK off) | no | – | refused (`VAL-001`), message names both routes |

**Cost of the managed model.** Analysis needs no `llm_pricing` row for it —
an unpriced model runs with `memory_analyses.model_id = NULL` and
`cost_estimated_cents` / `cost_actual_cents` = `NULL` ("cost unknown", the
same posture #1570 gave unpriced embeddings). To track spend, price it with
`LLM_PRICING_OVERRIDES` (previous section); `/preview` and the run then quote
the same rate card. The REST `model_id` (an `llm_pricing` row to pin) is
honoured on the BYOK lane only — on the managed lane both `/preview` and
`start` refuse it with `VAL-001`, since the snapshot and cost attribution
must name the model the lane actually runs.

### Recipe: hosted deployment with no BYOK at all

```bash
ENABLE_BYOK=false                        # no key provisioning, no cost dashboard
RESOLVE_STORED_BYOK_KEYS=false           # optional hardening, see below
MANAGED_LLM_PROVIDER=self_hosted         # or openai / anthropic / gemini + its key
MANAGED_LLM_MODEL=qwen3:8b
SELF_HOSTED_BASE_URL=http://vllm:8000    # explicit, even if it equals the default
SELF_HOSTED_API_KEY=                     # if the server was started with --api-key
SELF_HOSTED_MODEL_ALIASES=qwen3:8b=Qwen/Qwen3-8B-Instruct   # wire id, if different
SELF_HOSTED_LLM_TIMEOUT_SECONDS=120      # a local model may need more than 60 s
LLM_PRICING_OVERRIDES='[{"provider":"self_hosted","model":"qwen3:8b","unit_type":"input_tokens","price_per_unit":0.05},{"provider":"self_hosted","model":"qwen3:8b","unit_type":"output_tokens","price_per_unit":0.20}]'
# PLAN_FREE_FEATURES=api_keys,oauth,secret_store,managed_llm   # to open it to every tier
```

Notes for `self_hosted` as the managed LLM: the `SELF_HOSTED_MODEL_ALIASES`
mapping applies to chat completions as well as embeddings (#1569); a backend
that rejects OpenAI's `response_format` (HTTP 400) gets one retry without it
and the JSON contract then rests on the prompt plus `LLMService`'s parse
retry; judge failures still count toward a Sleep report's `degraded` grade.

### Stop resolving stored keys (`RESOLVE_STORED_BYOK_KEYS=false`)

Opt-in hardening for a deployment that turned BYOK off and wants "off" to
mean off: `LLMService`, `EmbeddingService` and `RerankerService` skip their
`external_api_keys` lookups and use the platform env / settings credential
only (for `self_hosted`, `SELF_HOSTED_BASE_URL` — never a workspace's stored
URL). `EmbeddingService`'s BYOK existence probe (the spend-cap plan gate,
`paid_by` attribution and the shared-context read preflight) treats stored
keys as absent too, so a Free workspace is refused the platform fallback
rather than slipping through on an ignored key. Logged once per process as
`byok_key_resolution_disabled`. Requires
`ENABLE_BYOK=false` (refused at boot otherwise: users must not be able to
store keys the services ignore). Default `true` keeps the #1167 behaviour.
With it set, Sleep's judge calls on the managed lane also pass
`platform_only`; without it Sleep keeps BYOK-then-env. The ignored rows are
not deleted for you: each workspace owner can still list and delete their own
stored keys (#1613).

## Observations stored with a memory — Issue #3345

Migration `f97_3345_measurement_memory_link` (after
`f96_3344_measurements_time_idx`) must run before the new code starts: every
read of the measurement lane names the new column. The previous release names
neither the column nor the new table and keeps working on the migrated schema.

- It adds `measurements.memory_id`, nullable and without a default: no rewrite,
  a brief `ACCESS EXCLUSIVE` lock on `measurements`. Every existing observation
  stays standalone; no link is inferred.
- It creates `memory_write_receipts`, empty. Its foreign key takes a brief
  `SHARE ROW EXCLUSIVE` lock on `memories`.
- It builds `idx_measurements_memory_id` with `CREATE INDEX CONCURRENTLY`
  (writes go on) and then adds the foreign key to `memories`, `NOT VALID` first
  (a brief `ACCESS EXCLUSIVE` lock on `measurements` and `SHARE ROW EXCLUSIVE`
  on `memories`, bounded by the
  [migration lock timeout](#migration-lock-timeout--issue-2300)), validated in a
  transaction of its own. An interrupted upgrade is finished by running it
  again.
- A receipt is as long-lived as its memory; there is no sweep and no setting.
- **Rollback.** A release older than v0.225.0 must not serve a database that
  holds observations attached to a memory (`measurements.memory_id` is set). It
  does not know the link: its reads return the attached observations of
  memories in the trash and of memories the caller cannot read, and its Sleep
  dedup can merge a memory that has observations, which the later purge of that
  memory then deletes. The database cannot refuse a rollback of the code alone,
  so this is a rule for the operator. It holds for a rolling update too: stop
  the previous release's API and workers before combined writes are possible.

  Stop the API and the workers before `alembic downgrade` to
  `f96_3344_measurements_time_idx` or a lower target, whether or not an
  observation is attached yet. The command refuses while one is, before any
  revision changes anything. A target at `f97_3345_measurement_memory_link` or
  above is not refused for this reason. To go below on purpose, decide what the
  attached observations become:

  - delete them: `DELETE FROM measurements WHERE memory_id IS NOT NULL`; or
  - detach them:
    `UPDATE measurements SET memory_id = NULL WHERE memory_id IS NOT NULL`. A
    detached observation is a standalone one: every reader of the context can
    read it, also when its memory is in the trash or private to its owner. A
    later upgrade does not restore the link.

  To keep some and drop others, delete first and detach the rest. Then run the
  downgrade and start the older release. The downgrade drops the column and the
  receipts and keeps every standalone observation. A retry of an earlier
  combined write is a new write afterwards.

  With the API still running, a combined write can commit after the command's
  first check. The downgrade does not detach that observation: it refuses at
  `f97_3345_measurement_memory_link`, with the revisions above it already
  downgraded (`alembic current` shows it). Stop the API and the workers, then
  either decide the attached rows and run the downgrade again, or run
  `alembic upgrade head` before the current release serves again. What the
  downgrade of the revisions above dropped, such as the recorded creation
  sources of memories, does not come back.

  The downgrade reads the database, so it does not run offline
  (`alembic downgrade --sql`).

### Write receipts per calling client (Issue #3416)

Migration `g05_3416_receipt_caller_scope` (after
`g04_3410_oauth_grant_id_index`) must run before the new code starts: every
combined write names the new column. The previous release does not name it and
keeps working on the migrated schema.

- It adds `memory_write_receipts.caller_scope` (`VARCHAR(96)`, not null, default
  `''`): which client of the account wrote under the idempotency key, as an
  opaque value. Every existing receipt and every receipt of `remember` has `''`.
- The primary key becomes `(context_id, user_id, caller_scope, idempotency_key)`,
  so two clients of one account can use the same key.
- Locks, all on `memory_write_receipts`: a brief `ACCESS EXCLUSIVE` for the column
  (no rewrite), `SHARE UPDATE EXCLUSIVE` while the new index is built with
  `CREATE INDEX CONCURRENTLY` (combined writes go on; the build waits for open
  transactions), and a second brief `ACCESS EXCLUSIVE` to replace the key in one
  statement. Both `ACCESS EXCLUSIVE` waits are bounded by the
  [migration lock timeout](#migration-lock-timeout--issue-2300).
- An interrupted upgrade is finished by running it again. After a timeout at the
  last step the finished index is kept and only the key is replaced.
- **Rollback.** Once a receipt with a caller scope exists, a release older than
  the one that brings this revision must not serve the database: it finds and
  updates a receipt without the scope, so it can answer one client with the
  receipt of another. The database cannot refuse a rollback of the code alone, so
  this is a rule for the operator, for a rolling update too: stop the previous
  release's API and workers before such receipts are possible. While every
  receipt has `''` the previous release can serve.

  `alembic downgrade` to `g04_3410_oauth_grant_id_index` or a lower target
  refuses, before any revision changes anything, while such a receipt exists.
  To go below on purpose, stop the API and the workers and delete those receipts:
  `DELETE FROM memory_write_receipts WHERE caller_scope <> ''`. The memories and
  their observations stay; a later retry of one of those writes stores a second
  memory. Without such a receipt the downgrade puts the old key back and drops the
  column in one transaction, under `ACCESS EXCLUSIVE` on the table, and keeps every
  receipt. It reads the database, so it does not run offline
  (`alembic downgrade --sql`).

## Creation source of memories — Issue #3346

Migration `f98_3346_memory_source` (after `f97_3345_measurement_memory_link`)
must run before the new code starts: every read of `memories` names the new
column. The previous release does not name it and keeps working on the migrated
schema; what it writes in between has an unknown source.

- It adds `memories.source_ref`, nullable and without a default: no rewrite, a
  brief `ACCESS EXCLUSIVE` lock on `memories`. Existing memories stay unknown;
  nothing is backfilled or inferred.
- It creates `memory_sources`, empty. Its foreign key takes a brief
  `SHARE ROW EXCLUSIVE` lock on `workspaces`.
- It builds `idx_memories_context_source_ref` with `CREATE INDEX CONCURRENTLY`
  (writes go on). The index is partial and empty at that point, but the build
  reads the table once and waits for transactions already open on it. An
  interrupted upgrade is finished by running it again.
- `memory_sources` maps the reference a memory carries to the client id, key id
  or agent id behind it. The API returns only the reference. Account erasure and
  user deletion delete the rows of credentials that no longer exist; revoking a
  key keeps its row. There is no setting.
- **Rollback.** `alembic downgrade f97_3345_measurement_memory_link` drops the
  column and the table. Every recorded source is lost, and a later upgrade starts
  from unknown.

## Host profiles of an account — Issue #3385

Migration `g00_3385_host_profile_access` (after `f99_3378_workspace_kind`)
must run before the new code starts: its reads of `terms_acceptances` and
`email_signup_requests` name a new column. The previous release names none of
the new objects and keeps working on the migrated schema.

- It creates `account_host_profiles`: one row per account and host profile
  ([Additional public host names](#additional-public-host-names-issue-3355))
  with a state (`active`, `ended`), how it started (`signup`, `start`,
  `implicit`, `operator`) and two timestamps. Rows go with the account
  (`ON DELETE CASCADE`). A row is written with an account created on an
  additional profile, by an e-mail sign-up or by a Google or GitHub sign-in,
  and when an existing account starts such a profile by itself
  ([Account access per host profile](#account-access-per-host-profile-issues-3388-3389-3390-3391));
  in that release no profile could be enabled, so the table stayed empty. An
  account without a row may use the default profile only.
- It adds `terms_acceptances.host_profile` and
  `email_signup_requests.host_profile`, nullable and without a default: no
  rewrite, a brief `ACCESS EXCLUSIVE` lock on each table, bounded by the
  [migration lock timeout](#migration-lock-timeout--issue-2300). `NULL` is the
  default profile; every existing row stays `NULL` and nothing is backfilled.
  No index or CHECK of the two tables changes.
- Creating the table takes a brief `SHARE ROW EXCLUSIVE` lock on `users` for
  the foreign key. An interrupted upgrade is finished by running it again.
- The next revision, `g01_3401_terms_source_start` (Issue #3401), widens the
  CHECK on `terms_acceptances.source` by the value `start`: see "Starting a
  profile" in
  [Account access per host profile](#account-access-per-host-profile-issues-3388-3389-3390-3391),
  which has its locks and its rollback.
- A later revision, `g03_3405_oauth_host_profile` (Issue #3405; after
  `g02_3393_reranker_key_notice`), adds `host_profile_id` (`VARCHAR(64)`,
  nullable) to `oauth_clients`, `oauth_authorization_codes`,
  `oauth_device_codes` and `oauth_tokens`, and
  `grant_id` (`UUID`, nullable) to the last three: no default, no rewrite, no
  index, no constraint, a short `ACCESS EXCLUSIVE` lock on one table at a time,
  bounded by the [migration lock timeout](#migration-lock-timeout--issue-2300).
  `NULL` in `host_profile_id` is the default profile and every existing row
  stays `NULL`; `NULL` in `grant_id` is an approval recorded before the column
  existed or by an instance of the previous release, or a device code that is
  not approved. Nothing is backfilled. An interrupted upgrade is finished by
  running it again.
- The revision after it, `g04_3410_oauth_grant_id_index` (Issue #3410), builds
  the partial index `ix_oauth_tokens_grant_id` on `oauth_tokens (grant_id)` over
  the rows that have a grant id, with `CREATE INDEX CONCURRENTLY`: a
  `SHARE UPDATE EXCLUSIVE` lock on `oauth_tokens`, tokens are issued and
  refreshed meanwhile, and the build waits for the transactions that are open on
  the table. It can run before or after the new code, which is only slower
  without the index. An interrupted build is finished by running the upgrade
  again. `alembic downgrade g03_3405_oauth_host_profile` drops the index, also
  concurrently, and is refused by no row. A downgrade to a revision below
  `g03_3405_oauth_host_profile` that a row holds is refused before the index is
  dropped. When a lower revision stops for another reason, for example at a lock,
  the index is already gone and the database is still stamped at this revision:
  run the downgrade again, or, to keep the release, stamp
  `g03_3405_oauth_host_profile` and upgrade, which builds the index again.
- Three optional keys of a `HOST_PROFILES` entry are accepted (`self_signup`,
  `self_start`, `terms_version`).
- In that release no profile could be enabled: sign-in, sign-up and the terms prompt answer as
  before, also now that the decision is asked. While an entry is listed the
  decision reads the account's rows
  ([Account access per host profile](#account-access-per-host-profile-issues-3388-3389-3390-3391)).
- **Removing a profile from the setting.** A row of `account_host_profiles`
  outlives its entry. While another profile stays listed, an account that only
  has rows of removed profiles may use no host: its own profile is no longer an
  enabled entry, and the default profile is refused because the account has
  rows and none is for `default`. With no profile listed at all the rows are
  not read and every account may use the default profile. In that release no
  profile could be enabled, so no row was written and neither case could occur.
- **Rollback.** The previous release runs on the migrated schema, provided
  `HOST_PROFILES` uses none of the five optional keys this release adds:
  `self_signup`, `self_start`, `terms_version`, `workspace_plan` and
  `initial_context_name`. It refuses each of them as an unknown key at startup,
  so remove them first. `alembic downgrade f99_3378_workspace_kind` first runs
  the downgrades of the five later revisions: `g05_3416_receipt_caller_scope`
  (which puts the old key of `memory_write_receipts` back and drops
  `caller_scope`; see
  [Write receipts per calling client](#write-receipts-per-calling-client-issue-3416)),
  `g04_3410_oauth_grant_id_index` (which commits that, drops its index and
  commits that too), `g03_3405_oauth_host_profile`
  (its rollback is described below), `g02_3393_reranker_key_notice` (which
  drops `reranker_key_notices`) and `g01_3401_terms_source_start`, which
  commits the last three (see "Starting a profile"). It then drops the table and
  the two columns in one transaction.
  It refuses, before changing
  anything, while `account_host_profiles` has a row or a `terms_acceptances`
  row has a `host_profile`: without them such an account would read as one
  that may use the default profile, and such an acceptance as one of the
  default terms document. A downgrade to a lower revision refuses the same
  way before any revision above it changes anything. A value in
  `email_signup_requests.host_profile` is dropped with the column (those
  requests expire within the sign-up link lifetime).

  The command first takes `ACCESS EXCLUSIVE` on `memory_write_receipts`, and
  releases it when the downgrade of `g04_3410_oauth_grant_id_index` commits. It
  takes `SHARE UPDATE EXCLUSIVE` on `oauth_tokens` to drop the index, and releases
  it. It then takes `ACCESS EXCLUSIVE` on the four OAuth
  tables, then on `users`, `workspaces` and `reranker_key_notices`, then on
  `terms_acceptances`, and releases them when the downgrade of
  `g01_3401_terms_source_start` commits. This revision's own step takes
  `ACCESS EXCLUSIVE` on `users` first, then on
  `account_host_profiles`, `terms_acceptances` and `email_signup_requests`, and
  holds them until the command ends: requests that read an account wait that
  long. With a target below `f99_3378_workspace_kind` the same transaction
  then waits for `workspaces` while it holds `users`, and a request that read
  `workspaces` and next reads `users` closes a lock cycle. Run such a downgrade
  in a quiet window or with the API stopped: it can stop at the lock timeout or
  with `deadlock detected`. When it stops in this revision's step or a later
  one, or while the downgrade of `g01_3401_terms_source_start` validates its
  CHECK, the table, the columns and the rows of this revision are unchanged,
  but the earlier steps are committed: the database is stamped
  `g01_3401_terms_source_start`, the previous CHECK on
  `terms_acceptances.source` is back (not yet validated in the last case), and
  the seven columns of
  `g03_3405_oauth_host_profile`, the index of `g04_3410_oauth_grant_id_index`,
  the column of `g05_3416_receipt_caller_scope` with its place in the key and
  the table `reranker_key_notices` are dropped, with every grant id and every
  recorded acknowledgement. This release
  cannot read or issue an OAuth client, code or token in that state, and it
  cannot store a memory with observations. Run the
  command again; to keep the new release instead, stamp
  `g00_3385_host_profile_access` and upgrade before it serves again: the
  columns and the table come back empty (`caller_scope` as `''`), and the index
  and the key are built again.
- **Rollback of `g03_3405_oauth_host_profile`.**

  **Order.** Apply the revision before starting this release. This release
  names the new columns of a table whenever it loads or inserts a row of
  `oauth_clients`, `oauth_authorization_codes`, `oauth_device_codes` or
  `oauth_tokens`; the previous release names none of them, so the revision can
  be applied while the previous release serves.

  **While both releases serve.** An instance of the previous release writes
  authorization codes, device approvals and tokens without a grant id, and a
  token it refreshes does not carry the grant id of the row it replaces. A row
  without a grant id is valid; it is treated as one approved before the column
  existed, for good.

  **Rolling back the code alone.** First remove the key `oauth_issuer` from
  every `HOST_PROFILES` entry and the key `host_profile` from every
  `OAUTH_DEPLOYMENT_CLIENTS` entry: the previous release refuses both at
  start-up as unknown keys. The previous release then reads every client, code
  and token as one of the default profile and ignores both columns. Rows this
  release wrote stay valid: a grant id is ignored; a deployment-defined client
  whose row carries a profile id is a client of the default profile again, as
  its entry without the key says. No code or token row could carry a profile id
  in that release, because no additional profile could be served.

  **Downgrading the schema.** `alembic downgrade` to
  `g02_3393_reranker_key_notice` or lower refuses, before changing anything,
  while a row of the four tables has a `host_profile_id`. In that release only
  the start-up sync wrote one, for a deployment-defined client whose entry
  names a listed profile. To clear it, remove the key `host_profile` from the
  entry but keep the entry, start this release once (the sync resets the row),
  then downgrade. An entry that was removed whole leaves its row as it is: the
  client stays unknown on the default profile and the downgrade keeps refusing.
  Put the entry back without the key `host_profile`, start this release once,
  and remove the entry again afterwards if it is not wanted. The grant ids are
  dropped with their column. The downgrade checks the four tables and then
  locks them together until it ends; while it holds the lock, every request
  that reads or writes an OAuth client, code or token waits. Run it in a quiet
  window or with the API stopped, and run it again if it stops at a lock or
  with "deadlock detected": when it stops in this revision's own step it has
  changed nothing. With a target below `g01_3401_terms_source_start` a later
  step can stop after this one is committed: see the rollback above.

## Workspace kind — Issue #3378

Migration `f99_3378_workspace_kind` (after `f98_3346_memory_source`) must run
before the new code starts: every read of `workspaces` names the new column.
The previous release does not name it and keeps working on the migrated schema.

- It adds `workspaces.host_profile_id`, nullable and without a default: no
  rewrite, a brief `ACCESS EXCLUSIVE` lock on `workspaces`. Every existing
  workspace stays `NULL`, the standard kind; nothing is backfilled. A value is
  the id of a host profile
  ([Additional public host names](#additional-public-host-names-issue-3355));
  in that release no profile could be enabled, so no deployment wrote one.
- It adds the CHECK `valid_workspace_host_profile_id` (`NULL`, or an id of the
  form `HOST_PROFILES` accepts, never `default`), `NOT VALID` first and then
  validated in a transaction of its own, both bounded by the
  [migration lock timeout](#migration-lock-timeout--issue-2300).
- It builds the unique index `ux_workspaces_owner_host_profile` on
  `(owner_user_id, host_profile_id)` over live rows that have a profile, with
  `CREATE INDEX CONCURRENTLY` (writes go on): one live workspace per owner and
  profile. Standard workspaces are not limited by it. An interrupted upgrade is
  finished by running it again.
- `POST`, `GET` and `PUT /api/v1/workspaces` return `kind` (`standard` or
  `profile`); the profile id is not returned. The kind comes from the column,
  not from `HOST_PROFILES`: removing a profile from the setting does not change
  its workspaces.
- At sign-in the personal workspace is decided on the account's standard
  workspaces only: a workspace of a host profile is never chosen as the current
  workspace automatically and does not stand in for the personal one, and one
  that is the current workspace is replaced
  ([how](#workspaces-of-a-host-profile-and-the-host-of-a-request-issue-3423)). While no
  such workspace exists the outcome is the same as before.
- There is no setting.
- **Rollback.** The previous release runs on the migrated schema.
  `alembic downgrade f98_3346_memory_source` drops the CHECK, the index and the
  column in one transaction. It refuses, before changing anything, while any
  workspace (soft-deleted ones included) has a `host_profile_id`: without the
  column that workspace would read as a standard one. A downgrade to a lower
  revision refuses the same way before any revision above it changes anything.

## Workspaces of a host profile and the owned-workspace allowance — Issue #3383

A workspace that belongs to a host profile (`kind` is `profile`, see the
"Workspace kind" section above) is outside everything that is about the
standard workspaces of an account. No migration and no setting. Such a
workspace is prepared for an account that signs in on an additional profile. In
that release none could be enabled, so no deployment had one and the only visible
change was the two added fields of the admin user detail.

- **Owned count and cap.** The creation gate, `workspaces` on
  `/usage/current`, the admin user list and detail, and the slot-bonus change
  count standard workspaces only, and the plan of a workspace of a host profile
  grants no slots. `ENFORCE_WORKSPACE_CAP` on or off makes no difference to that.
- **Slot suspension.** Such a workspace takes no slot: it is never suspended,
  is not listed on `/api/v1/me/workspace-slots` and cannot be selected there.
  `python -m src.cli.workspace_slots status` reports the same numbers. A
  suspension row found on one counts for nothing and is pruned by the next
  reconcile.
- **Referral bonus.** It is credited to the oldest live standard workspace the
  user owns. A user who owns only a workspace of a host profile keeps the grant
  pending until they own a standard one.
- **Daily limit resets.** Not offered there: the usage readout shows none and
  the use route answers 409 `RESET-001` with `details.reason` `not_offered`.
- **`eligible_for`.** A workspace of a host profile is never listed and its
  access check answers 404 when the filter is given.
- **Admin user detail.** `workspace_summary.owned_workspaces` lists every live
  workspace the user owns, each with `kind` (`standard` or `profile`);
  `workspace_summary.profile_workspaces` counts the `profile` ones.
  `owned_count`, `cap` and `is_at_cap` are about standard workspaces:
  `owned_count` equals the list's length minus `profile_workspaces`.
- **Not changed.** Under `REQUIRE_MFA_FOR_PASSWORD=admins`, owning a live
  workspace of either kind keeps an account in scope. Which hosts reach such a
  workspace is in
  [Workspaces of a host profile and the host of a request](#workspaces-of-a-host-profile-and-the-host-of-a-request-issue-3423).
  Account erasure and user deletion differ in one point: a
  workspace of a host profile is never handed to another person (next section).

## Workspaces of a host profile: refused operations and fixed settings — Issues #3394, #3395, #3396

No migration and no setting. In that release no profile could be enabled, so no
deployment had a workspace of a host profile and the answers for the existing
workspaces stayed as they were, with one exception: the MCP tools `update_context` and `create_context`
answer `invalid_argument` when `is_public`, `is_locked` or `is_private` is
neither a boolean nor a string that spells one. Until now such a value failed
with a server error or a plan refusal or, as the number 0 or 1, was taken as
false or true. `update_context` refuses a `null` too;
`create_context` reads `is_private: null` as left out (a private context).

- **Plan and billing.** The plan of such a workspace is the `workspace_plan` its
  host profile named when the workspace was created (Issue #3384). Changing the
  entry later does not rewrite it, and no route changes it. An administrator
  cannot change the plan, the add-ons, the spend cap or the integration
  eligibility, and billing cannot write to it: each of these answers 409
  `WS-KIND-001`, and so do the billing handoff and the set-up of a
  synchronization feed.
- **Plan limits.** At a memory or context limit only the addition is refused;
  reading keeps working, and the over-capacity lock does not apply.
- **People and sharing.** Adding a member, creating or accepting an invitation,
  changing a member's role, transferring ownership, deleting the workspace,
  creating a share key, a resource token or a connector, and registering an
  agent are refused with 409 `WS-KIND-001` ([API reference](api-reference.md)).
  Removing a member is not refused.
- **Context settings.** Its contexts stay private, not public and without a
  resource ID: a request for another value answers 409 `WS-KIND-002`.
- **Account erasure and user deletion.** The workspace is deleted with its
  owner's account and never handed on. While another member is in it, the
  erasure is refused with 409 `ERASURE-005`, and deleting the user with a
  transfer of this workspace answers 409 `WS-KIND-001`. Remove the other member
  first: a transfer, a role change and deleting the workspace with the user
  while a member is in it are all refused. After that the erasure completes, and
  a user deletion takes the workspace when it is named in `delete_workspaces`.

## Workspaces of a host profile and the host of a request (Issue #3423)

A request reaches the workspaces of the host it was sent to. On the default
hosts these are the standard workspaces, on the hosts of an additional profile
the workspaces of that profile. Being a member of the workspace, or its owner, is
still required and does not change this. No migration and no setting. A
deployment without a workspace of a host profile sees no difference, and with
`HOST_PROFILES` empty no request runs an additional database statement.

- **Answers.** On a default host a workspace of a host profile answers like a
  workspace the account does not belong to: `403` `AUTH-101` where the request
  names the workspace, `404` where it names a context, a memory or a
  synchronization, and the same `access_denied` on `/mcp/w/{workspace_id}`. It is
  in no workspace list, over REST and over MCP. This holds for a web session, an
  API key and an OAuth token. Its owner therefore gets these answers for the
  operations that would otherwise be refused with `409` `WS-KIND-001`; an
  administrator and a person who accepts an invitation still get the `409`.
- **Current workspace.** One that the request does not reach reads as no current
  workspace. At the next sign-in on a default host it is replaced: by a standard
  workspace the account is a member of, by a new personal workspace when the
  account never had a standard one, and by none when its standard workspaces were
  all deleted.
- **API keys and observation credentials.** While `HOST_PROFILES` lists an entry,
  a stored API key or observation credential of such a workspace is refused with
  `401`, and no API key can be created for the workspace or for one of its
  contexts. The owner can still list, revoke and delete the key; rotating it
  answers `404`.
- **Not part of the rule.** Administrator and operator views, account erasure,
  user deletion, referral and slot accounting, the workers and the CLI work on
  workspaces of both kinds, as before.
- **Keep the entry listed.** As long as workspaces of a profile exist, keep its
  entry in `HOST_PROFILES`, with `"enabled": false` when the profile is off. With
  nothing listed, the checks that know a workspace by its id only are off and the
  stored credentials above work again. Opening the workspace itself stays refused
  on a default host.
- **Rollback.** No step is needed. The previous release does not apply the rule.

## Enabling a host profile outside production — Issue #3421

No migration of its own, and one setting, `HOST_PROFILES_ALLOW_ENABLED` (default
`false`). Without an entry with `"enabled": true` nothing changes. Such an entry
stops startup, as in the releases before, unless the four conditions of
[Trying a host profile outside production](#trying-a-host-profile-outside-production-issue-3421) hold.

- **Rollback.** Set `enabled` to `false` in every entry first: an older release
  refuses `true` at startup. A deployment that ever enabled a profile does not go
  back below this release, because its write receipts can carry a caller scope
  ([Write receipts per calling client](#write-receipts-per-calling-client-issue-3416)).

## Migration lock timeout — Issue #2300

`alembic upgrade` / `alembic downgrade` start every migration transaction with
`SET LOCAL lock_timeout` (default **5 s**). An `ALTER TABLE` needs an ACCESS
EXCLUSIVE lock; while it waits for one behind a long transaction, every later
query on that table queues behind it, so on a hot table (`memories`,
`api_keys`, `audit_logs`, `memory_revisions`) one slow reader would stall the
API. With the cap, a lock wait past 5 s fails the migration instead.

**What it looks like.** The upgrade stops with SQLSTATE `55P03`:

```text
sqlalchemy.exc.DBAPIError: (sqlalchemy.dialects.postgresql.asyncpg.Error) canceling statement due to lock timeout
```

In `deploy.sh` this is Step 2, and the deploy retries it on its own: a run
that fails on a lock timeout (55P03) is started again after 15 s, then after
45 s, 3 attempts in total, each logged as `Migration attempt N/3 hit a lock
timeout; retrying in …s`. `MIGRATION_RETRY_DELAYS` (default `"15 45"`, one
delay per retry) changes the backoff and the number of attempts. Any other
migration failure aborts at once. When every attempt times out, the deploy
stops with "hit a lock timeout on all 3 attempts": the new color is not
started and traffic is not moved.

An upgrade runs in one transaction, so a timeout rolls back every revision
since the last commit point — the start of the run, or the last autocommit
block (`CREATE INDEX CONCURRENTLY`, VALIDATE), which commits what
came before it. `alembic current` shows where the upgrade now stands.

**What to do.** A lock held for a moment (a slow request, a Sleep run) is
usually gone by the next attempt, which `deploy.sh` makes for you. Outside
`deploy.sh`, run the upgrade again (`alembic upgrade head`). If it keeps
failing, find the session holding the table:

```sql
-- sessions holding a lock on the table named in the failing statement
SELECT a.pid, a.usename, a.application_name, a.state,
       now() - a.xact_start AS xact_age, l.mode, left(a.query, 120) AS query
FROM pg_locks l
JOIN pg_stat_activity a ON a.pid = l.pid
WHERE l.relation = 'api_keys'::regclass AND l.granted
ORDER BY a.xact_start;

-- the oldest open transactions on the server
SELECT pid, usename, application_name, state,
       now() - xact_start AS xact_age, left(query, 120) AS query
FROM pg_stat_activity
WHERE xact_start IS NOT NULL
ORDER BY xact_start
LIMIT 10;
```

An `idle in transaction` session with a large `xact_age` is the usual cause.
Let it finish, or end it (`SELECT pg_cancel_backend(<pid>)`, then
`pg_terminate_backend(<pid>)`) once you know what it is, and run the upgrade
again.

**Override.** `KAGURA_MIGRATION_LOCK_TIMEOUT` sets the cap for the process that
runs alembic: a PostgreSQL duration (`500ms`, `30s`, `2min`; a bare number is
milliseconds; at most 2147483647 ms). `0` turns it off (the lock wait is unbounded, as before
v0.129.0). A longer value is a longer stall of the table while the `ALTER`
waits. Set it in the env file the migration container reads, or on the one-off
run (`docker compose run --rm -e KAGURA_MIGRATION_LOCK_TIMEOUT=30s ... alembic
upgrade head`). A value that is not a duration stops alembic before any schema
change.

- A revision that sets its own `lock_timeout` keeps it for its own statements
  (e91 and e95: 10 s; f14 and f16: 5 s); the override does not change those.
- This setting does not reach statements inside an autocommit block. A
  revision that wants a cap there sets its own: the backfill / VALIDATE steps
  of e99, f14 and f15 use 5 s, and a timeout there fails the same way.
  A revision added from v0.129.0 on VALIDATEs through a shared helper that
  runs the VALIDATE in a transaction of its own, so this setting caps it too
  (#2240).
  `CREATE INDEX CONCURRENTLY` has none: its wait for older transactions blocks
  neither reads nor writes.
- The setting is transaction-local, so it works through a transaction-pooling
  pgbouncer. An offline script (`alembic upgrade --sql`) does not carry it:
  `SET lock_timeout` in the `psql` session that runs the script.

## FIPS-mode PostgreSQL — Issue #2511

PostgreSQL 14 and later built against OpenSSL in FIPS mode refuses SQL `md5()`.
The API does not call it: the supersede detection checks that a memory's text
is unchanged with `sha256()` (core since PostgreSQL 11, allowed under FIPS).
One migration does:

- `f11_2092_embedded_text_digest` stamps `memories.embedded_text_digest` with
  `md5()` on the rows already embedded. On a FIPS-mode server it skips that
  backfill and the upgrade completes. The server log records the WARNING
  `f11 skipped the embedded_text_digest backfill, md5() failed (...)` at the
  default `log_min_messages`; the `alembic upgrade` output does not show it.
  Those rows keep a NULL digest, so each runs the supersede detection once
  (with `SUPERSEDE_VERIFY_MODE=llm`, possibly one judge call) on its next
  re-embed, such as a content-chunk backfill or an embedding-model switch, and
  is stamped then. Any other `md5()` error still stops the upgrade.

Before v0.141.0 the f11 upgrade stopped on such a server, and the detection
never stored a candidate.

## Database Connection Pool — Issue #1980

Each API process opens PostgreSQL connections through SQLAlchemy's `QueuePool` (`backend/src/db/base.py`). Three variables size it:

| Variable | Default | Meaning |
|---|---|---|
| `DB_POOL_SIZE` | `5` | Connections the pool keeps open (minimum `1`). |
| `DB_MAX_OVERFLOW` | `10` | Extra connections opened under load and closed again when returned (minimum `0`). |
| `DB_POOL_TIMEOUT` | `30` | Seconds a request waits for a free connection once `DB_POOL_SIZE + DB_MAX_OVERFLOW` are checked out (must be greater than `0`). |
| `EMBEDDING_TASK_CONCURRENCY` | `4` | Background embedding tasks one API process runs at once (minimum `1`, [#3034](https://github.com/kagura-ai/memory-cloud/issues/3034)). See below. |
| `DB_NULL_POOL` | `false` | Test processes only: open a fresh connection per checkout (SQLAlchemy `NullPool`) on both engines; the three sizing values are still validated but no engine reads them (#1988). Never set it in a deployment; the API logs `database_null_pool_enabled` when it is on. |

`DB_POOL_SIZE=0` and `DB_MAX_OVERFLOW=-1`, which SQLAlchemy reads as "unlimited", are refused at startup, and so is `DB_POOL_TIMEOUT=0`: the async pool's timed checkout cancels a zero-second wait before it can take an idle connection, so every request would read as `pool_exhausted`. For fail-fast behaviour use a small positive value such as `1`. `DB_POOL_SIZE + DB_MAX_OVERFLOW` must be at least `2`, because the scheduler leader keeps one pooled connection for the process lifetime and requests need another. Keep it at `15` or more: the analysis labeler borrows up to 8 connections at once next to its orchestrator session, and the API logs `database_pool_below_fanout` at startup when the configured pool is smaller than that.

**Sizing.** The sync engine used by the OAuth2 server shares the same three values, so one process can hold up to `2 × (DB_POOL_SIZE + DB_MAX_OVERFLOW)` connections. Across the deployment, `uvicorn workers × 2 × (DB_POOL_SIZE + DB_MAX_OVERFLOW)`, plus the connections the Sleep and background-worker jobs open, plus the operators' `psql` sessions, must stay below PostgreSQL's `max_connections`. Raise `max_connections` first if the sum does not fit.

**Background embedding tasks.** Every written memory (`remember`, each `remember_batch` item, an edit that changes the summary or content) is embedded by a background task that holds one pooled connection for its whole run. At most `EMBEDDING_TASK_CONCURRENCY` of them run at once per API process; the others wait for a slot, their memories stay `pending`, and the embedding sweep takes a memory that waits longer than 10 seconds (its claim keeps the two from embedding it twice). The sweep and a session rollback's re-embed run one memory at a time of their own and never wait for a slot, so a process runs at most `EMBEDDING_TASK_CONCURRENCY` + 1 (the sweep) + one per session rollback in flight embeddings at once. Next to these runs, the scheduler leader holds one connection for its lifetime and the sweep holds its own session while it runs, so at the defaults (`DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=10`) the leader process can have up to 8 of its 15 connections in background work (one more per further rollback in flight) and its request handlers then run on overflow connections; the other processes keep at least 10. Scheduled jobs on the leader (the resource indexer's drain, Sleep) hold a session of their own in addition while they run. A deployment whose pool is smaller than the default sets `EMBEDDING_TASK_CONCURRENCY` below `DB_POOL_SIZE + DB_MAX_OVERFLOW`. Raising `EMBEDDING_TASK_CONCURRENCY` speeds up large `remember_batch` calls at the cost of that headroom and of concurrent calls to the embedding provider: raise `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` with it.

**Usage rows.** The API writes one usage row per HTTP request of a web session; a request with an API key or an access token alone gets none. The row is written after the response is sent and the request's database session is closed ([#3397](https://github.com/kagura-ai/memory-cloud/issues/3397)), so it needs no second connection while the request holds one. The row of a streamed response is written when the stream ends, with the time at which the response started. A row that cannot be written is lost with the ERROR line `usage_logging_failed` or `request_logging_middleware_failed`; the response is not affected. On shutdown the API waits up to 5 seconds for rows still being written and logs `usage_rows_cancelled_on_shutdown` for the rest. MCP tool calls have usage rows of their own (`mcp:<tool>`), whatever the credential, written when the tool has returned; one that cannot be written is lost with the ERROR line `usage_logging_failed` or the WARNING `tool_usage_log_failed`.

**When the pool runs out.** A request that cannot get a connection within `DB_POOL_TIMEOUT` gets `503` with error `DB-002`, `Retry-After: 5` and `details.reason: "pool_exhausted"`; `connection_refused` (the database did not accept the connection), `deadlock` (Postgres aborted the transaction to break a lock cycle, SQLSTATE `40P01`; a retry normally succeeds) and `database_error` (any other SQLAlchemy failure) tell the other causes apart. The `database_error` log event carries the same `reason` field. A shorter `DB_POOL_TIMEOUT` (for example `5`) makes exhaustion fail fast as that 503 instead of holding the request for 30 seconds; the default stays `30` until the deployment's values are chosen.

Recall, explore and `reference` record access statistics (`access_count`, `last_used_at`, `accessed_by_clients`, and `reference_count` for `reference`) after the read commits, in a statement that skips rows another transaction holds instead of waiting for them (#1985). Under contention a surfacing can therefore go uncounted; the statistics are a lower bound, and a busy row never turns into a `deadlock` 503. The Hebbian learning pass of a recall is skipped (log `hebbian_update_skipped_busy`) while another pass, a graph batch task or that user's Sleep run holds the same user's graph: Sleep takes the lock for its whole run, so nothing is learned while a user sleeps.

One lane does not carry `details.reason`: MCP tool calls report the same failure as the envelope error `service_unavailable` (`backend/src/mcp_server/tools/_errors.py` classifies the pool timeout with the other dependency failures); the server log still names the exception type. A REST request whose credential lookup itself hits the exhausted pool gets the same `503` `DB-002` with `details.reason` as any other request, never a `401` that would make the client discard its credential and re-authorize: the `kagura_*` API-key lookup always propagated, and the OAuth Bearer lookup does so since #1981 (before that it answered `401`).

### Recall stage timings — Issue #1989

Every recall that completes logs one `recall_completed` line (also when the page is empty; a recall that raises logs nothing, so failed requests are absent from these numbers) with the time each stage took, as integer milliseconds:

| Field | Stage |
|---|---|
| `duration_ms` | From the start of `MemoryService.recall` to the log line (everything the caller waited for inside the service; authentication, the route handler and serialization are outside it). |
| `embed_ms`, `embed_cache_hit` | Query embedding (`SearchService.hybrid_search`); `embed_cache_hit: true` means the vector came from the cache, `false` a provider call (also one that failed). |
| `qdrant_ms`, `fulltext_ms` | The dense and the BM25 search. When a recall is `degraded` (#1515), the failed arm carries its time-to-failure: `embed_ms` for `embedding_unavailable`, `qdrant_ms` for `vector_search_unavailable`; the rest of the recall ran keyword-only. |
| `rerank_ms` | The cross-encoder rerank; absent when there was nothing to score or no active provider (never `0` for a skipped one). A rerank that failed open (`rerank_failed_open`) keeps its time-to-failure here. |
| `hydrate_ms` | The Postgres row fetch. |
| `finalize_ms` | Response build, explore hints, related tags, confidence and the `memory_access_events` row. |
| `commit_ms` | The read transaction's commit, before the post-commit writes. |
| `post_commit_ms` | The access-statistics and Hebbian writes that run after the read commits (#1985) and still delay the response. |
| `other_ms` | `duration_ms` minus the stages above: preparation and config lookups, the `llm_call_log` write after a cold embed, the plan-tier check before a rerank, and the binding, supersede, reinforce and selection passes between hydrate and the response build. |
| `candidates`, `results`, `k`, `context_count`, `degraded` | Size context: candidate pool, returned page, requested page, contexts searched; `degraded: true` when the semantic arm was unavailable (#1515). |

The stages run one after another, so `embed_ms + qdrant_ms + fulltext_ms + rerank_ms + hydrate_ms + finalize_ms + commit_ms + post_commit_ms + other_ms` equals `duration_ms` up to rounding. `memory_access_events.latency_ms` and `usage_stats` keep the total only; the breakdown lives in the log. A p50 / p95 per stage from the live color's JSON log (`LOG_COLORIZE=false`, the production default; the colored console renderer is not JSON):

```bash
docker logs kagura-api-blue --since 1h 2>&1 | grep recall_completed | jq -s '
  def pct(p): sort | .[((length - 1) * p | floor)];
  def stage(f): {p50: (map(f // empty) | pct(0.5)), p95: (map(f // empty) | pct(0.95))};
  {duration: stage(.duration_ms), embed: stage(.embed_ms), qdrant: stage(.qdrant_ms),
   fulltext: stage(.fulltext_ms), rerank: stage(.rerank_ms), hydrate: stage(.hydrate_ms),
   finalize: stage(.finalize_ms), commit: stage(.commit_ms), post_commit: stage(.post_commit_ms),
   other: stage(.other_ms)}'
```

To see the slow requests with their breakdown beside them: `... | grep recall_completed | jq -r '[.duration_ms, .embed_ms, .qdrant_ms, .fulltext_ms, .hydrate_ms, .finalize_ms, .commit_ms, .post_commit_ms, .candidates] | @tsv' | sort -n | tail`.

## Multiple API workers and Postgres connections — Issue #1980

By default each API container (`api-blue` / `api-green` in the single-server
compose files) runs **one** uvicorn process. `UVICORN_WORKERS` in `.env.prod`
starts that many worker processes per container instead (the compose files pass
`--workers ${UVICORN_WORKERS:-1}`). Unset, nothing changes.

Each worker is a full, independent process:

- **Its own connection pools.** Every worker opens its own async SQLAlchemy
  pool, its own sync pool (OAuth2 only) and its own Redis pool
  (`REDIS_MAX_CONNECTIONS` is per worker, see below). The DB pool size per
  engine is `DB_POOL_SIZE + DB_MAX_OVERFLOW` (Issue #1980).
- **Its own in-process caches.** The LLM price cache (`llm_pricing_service`),
  the tag vocabulary `TTLCache` (`tag_resolution`), the MCP rate-limit
  settings cache (`_RATE_LIMIT_CACHE`, 60 s) and the MCP capacity-gate
  "not a candidate" cache (`_NOT_CANDIDATE_CACHE`, 30 s) are per process.
  The two MCP caches are judgement caches: a workspace that has just hit
  its limit can pass on each worker until that worker's cached entry
  expires, so the admit window after a limit grows with the worker count. They are caches over
  Postgres / Redis, which stay the source of truth, so N copies only lower the
  hit rate; nothing becomes inconsistent.
- **Known limit: legacy MCP sessions are per process.** The session table of
  the legacy MCP era (`backend/src/mcp_server/session.py`, `MCPSessionManager`
  — clients that still open with the `initialize` handshake) and its `DELETE`
  tombstones (#1740) live in each worker's memory. With several workers a
  legacy client's next request can land on another worker, which re-adopts
  its server-minted session id as it would after a restart: the negotiated
  `protocol_version` is unknown there, so the revision `initialize` agreed on
  is lost. A `DELETE` tombstone is only honoured by the worker that received
  the `DELETE`; another worker may re-adopt that id. Clients on the current
  stateless revision (2026-07-28, `mcp_server/transport_stateless`) carry no
  session and are unaffected. This holds for `UVICORN_WORKERS > 1` until
  legacy sessions move to a shared store.
- **The background scheduler runs on one process of the deployment at a
  time.** Every worker runs the app lifespan, but only the one that takes the
  Postgres advisory lock `apscheduler_leader` registers the cron jobs and
  starts APScheduler (log line `scheduler_leader_acquired`, with its `pid`).
  Startup does not wait for this: the first attempt runs in the background
  right after boot. The leader keeps the lock on one connection of its own
  async pool, so that worker's effective DB pool is one connection smaller.
  The others log `scheduler_leader_standby` once and retry every
  `SCHEDULER_LEADER_RETRY_SECONDS` (default `60`, minimum `5`). When the leader
  process exits — a worker restart, or `deploy.sh` stopping the old color after
  a blue/green switch — Postgres drops its lock and a standby in either color
  takes over within that interval; a cron tick that falls in that gap is
  skipped. The leader checks its lock connection every
  `SCHEDULER_LEADER_PING_SECONDS` (default `10`, minimum `1`); when it breaks
  or stops answering (e.g. Postgres restarted) the leader stops its scheduler
  (`scheduler_leader_lost`) and competes again. If Postgres is unreachable at
  startup the worker logs `scheduler_leader_check_failed`, keeps serving
  requests and retries.
  `SCHEDULER_LEADER_ENABLED=false` switches the leader loop off in a process
  (#1988); the test suite sets it so no cron job runs inside pytest. Leave it
  on in every deployment: with it off everywhere, no process runs the jobs.

  The lock serialises schedulers, not job executions, and has two bounded
  overlaps:
  - **Handover:** the old leader's scheduler stops without waiting for running
    jobs, so a job already running on the old leader can overlap the new
    leader's first tick of the same job.
  - **Postgres restart:** after a Postgres restart the old leader keeps
    dispatching for at most `SCHEDULER_LEADER_PING_SECONDS` + 15 s while a
    standby may already hold the lock.

  The Sleep, neural and capacity purge jobs stay `single_flight` guarded
  against both.
- **Every worker still runs its own MCP session cleanup.** It cleans that
  process's session table (the known limit above), so it is a per-worker loop
  every `MCP_SESSION_CLEANUP_INTERVAL` seconds (default `600`), not a
  scheduler job.

### Sizing `POSTGRES_MAX_CONNECTIONS`

Every connection the workers can open must fit under Postgres'
`max_connections`, which the compose files set from `POSTGRES_MAX_CONNECTIONS`
(default `100`, the image's own default). Per color:

```
UVICORN_WORKERS × 2 × (DB_POOL_SIZE + DB_MAX_OVERFLOW)   # async + sync engine per worker
```

The scheduler leader's lock connection is checked out of that worker's own
async pool, so it does not add to this ceiling.

During a blue/green switch both colors run, so double it. Then add every
other client of the same Postgres — co-resident workers, Sleep or CLI runs
started with `docker compose exec` / `run`, an operator's `psql` — and keep
the total below `POSTGRES_MAX_CONNECTIONS` with some headroom. Example with the pool defaults (5 + 10)
and `UVICORN_WORKERS=2`: `2 × 2 × 15 = 60` per color, `120` during a
switch — above the default `100`, so raise `POSTGRES_MAX_CONNECTIONS` first.
Every Postgres connection costs memory on the data host, so prefer a smaller
pool over an enormous `max_connections`.

### How many workers

Start from the CPU, not from the pool: a 4-core host is typically served well
by 2–4 workers. Before adding workers, check under load that the API process
is actually CPU-bound; if it is waiting on a full DB pool (`503 DB-002`,
timeouts while CPU is idle), tune the pool (Issue #1980) first. Each worker
also holds its own copy of the application in memory.

### Rolling it out

1. Set `POSTGRES_MAX_CONNECTIONS` in `.env.prod` and recreate the Postgres
   container — it reads `max_connections` only at start, so this is a short
   database restart. Check with `SHOW max_connections;`.
2. Set `UVICORN_WORKERS` and deploy as usual; confirm exactly one
   `scheduler_leader_acquired` line across both colors.

On a split host the Postgres service is defined in `docker-compose.data.yml`
on the data host. That host does not `git fetch` this repository, so the
`command:` line for `max_connections` has to be carried over to its copy of
the file by hand — follow your ops runbook for changing the data host.

## Operations status (scheduled jobs, backlogs, LLM lanes) — Issue #2768

`GET /api/v1/admin/operations/status` reports the state of operations in
aggregates only, so an operator sees a job that stopped or keeps failing
without reading container logs. It sits behind the system-admin gate and follows
`SYSTEM_ADMIN_MODE` like every admin route: a system admin's session in
`session` mode, the operator console in `service` mode, `404` (and absent from
`/openapi.json`) in `off`. It reads stored rows only: the scheduler leader
writes them, and any API process answers, the `service` process included. That
process needs no LLM key and no scheduler for this route.

The response carries no user, workspace or context identifier, no email
address, no memory text and no exception message: job ids and names, queue and
lane names, provider and model names, times, integers and exception **class**
names only. It is safe to show on a status screen or hand to a tool. The read
runs in a read-only transaction with a 5 s statement timeout and a 10 s budget
for the whole request; entries the budget did not reach carry
`error_class: "DeadlineExceeded"`. Concurrent polls of one process share one
read, reused for 5 s. The response is sent with `Cache-Control: no-store`.

| Variable | Default | Effect |
|---|---|---|
| `OPERATIONS_STATUS_OVERDUE_GRACE_SECONDS` | `900` | Slack added to a job's expected interval before it is reported `overdue`. |
| `OPERATIONS_PROBE_INTERVAL_SECONDS` | `0` (off) | The opt-in LLM lane probe (below). `0` turns it off; otherwise at least `300` (a smaller value stops startup). |

### `jobs`

Every job the scheduler leader registers is recorded in `scheduled_job_status`,
one row per job updated in place (not a history). A job added later is covered
without further work. Fields per job:

- `trigger` (`interval` / `cron`) and `expected_interval_seconds`: the
  longest gap between two fires.
- `registered`: the job is part of the leader's latest registration. A job the
  current configuration no longer schedules keeps its row with
  `registered: false` and is never overdue.
- `last_started_at`, `last_finished_at`, `last_duration_ms`, and `running`: a
  run was started after the latest outcome.
- `last_outcome`: `ok`, `failed` (the job raised, or caught its own error and
  reported it) or `missed` (the run was skipped past its misfire grace).
  `last_outcome_at`, `last_success_at`, `consecutive_failures`, and
  `error_class`: the exception class name of the latest failed run.
- `counts`: the integer counts the latest finished run returned (for example
  `deleted`, `processed` / `failed`, `executed`). A run that was skipped because
  another process held its lock returns `{"skipped": 1}`. That run does not
  count as a success.
- `overdue`: registered, and no run started within the expected interval plus
  the grace. Interval jobs count from the later of their last start and the
  latest registration, so a deploy does not flag them. Cron jobs count
  from the later of their last start and the time the job joined the
  registration (kept while every registration since has included it, reset
  when one left it out), so a run skipped by downtime or across a deploy is
  flagged, and a newly added or re-enabled cron job is not flagged before one
  interval has passed. A run that hangs is flagged at its start plus the
  interval plus the grace.

Two things to know when reading it:

- **The outcome is job-level.** A run that returns normally is `ok` even when
  some of its items failed. The per-item failures are in `counts`. Watch
  `counts.failed` (the embedding sweep) and `counts.errors` (Sleep, the BM25
  drift run), and the `embedding_failed_*` backlogs.
- **A run interrupted by a restart or a leader change** shows as `failed` with
  `error_class: "CancelledError"` until its next run.

`scheduler_registered_at` is when the current leader registered its jobs. The
always-on `operations_lane_snapshot` job (every 5 minutes, no external call)
doubles as a heartbeat. If it is overdue, the leader is not running jobs.

### `backlogs`

Count and oldest item per work queue, read with the draining job's own
predicate. `drained_by` names the jobs that drain it. An empty list means people
drain it.

| Name | Queue | Drained by |
|---|---|---|
| `embedding_pending` / `embedding_processing` | Memories waiting for, or in, their embedding | `sweep_pending_embeddings` |
| `embedding_failed_retryable` | Failed embeddings with retries left | `sweep_pending_embeddings` |
| `embedding_failed_stalled` | Failed embeddings with no retries left (not searchable) | people: `GET /api/v1/admin/embedding/failures` says which workspaces and contexts hold them and why (#2832), `POST /api/v1/admin/embedding/retry-failed` resets them |
| `deferred_point_deletes` | Vector deletes waiting for their drain | `drain_deferred_point_deletes` |
| `erasure_pending` | Account erasures awaiting the user's confirmation | people |
| `erasure_cooling_off` / `erasure_cooling_off_due` | Erasures in their cooling-off period / past it | `sweep_pending_erasures` |
| `erasure_in_progress` / `erasure_failed` | Erasures running / failed | `sweep_pending_erasures` / people |
| `vector_erasure_jobs` | Vector payload erasures not yet complete | `sweep_pending_erasures` |
| `force_transfer_requests_pending` | Ownership force transfers awaiting a second admin | people: `GET /api/v1/admin/force-transfer-requests?status=pending` lists them (#2846) |
| `storage_object_deletions_due` | Stored objects due for deletion | `storage_object_deletion_sweeper` |
| `file_reservations_expired` / `file_soft_deleted_due` | Abandoned upload reservations / deleted files past retention | `orphan_file_sweeper` / `soft_delete_file_gc` |
| `files_awaiting_scan` / `files_unscanned` | Uploads due for their malware scan / files never scanned (listed while `FILE_SCAN_ENABLED` is on) | `file_scan_sweeper` |
| `files_scan_failed` | Files the scanner could not check (listed while `FILE_SCAN_ENABLED` is on) | people: rescan or delete |
| `files_quarantined` | Infected files still listed as blocked (always listed) | `file_quarantine_expiry` |
| `resource_indexer_due` | Resource indexers due to run | `resource_indexer` |
| `email_action_tokens_spent`, `email_signup_requests_expired`, `device_codes_expired`, `known_devices_stale` | Rows past their retention | the matching cleanup job |
| `referral_grants_pending` | Referral grants waiting to be credited (listed while the sweep is on) | `apply_pending_referral_grants` |

Each entry has `count`, `oldest_at`, `oldest_age_seconds`, and `error_class`
when the count could not be read.

### `llm`

One entry per platform-paid LLM lane the deployment configures: `embedding`
(the default embedding model), `sleep_judge`, `supersede_verify` (with
`SUPERSEDE_VERIFY_MODE=llm`), `analysis` (with
`MANAGED_LLM_PROVIDER`), and `rerank` (a self-hosted reranker: `RERANK_BASE_URL`,
or `DEFAULT_RERANKER_PROVIDER=self_hosted` with `SELF_HOSTED_BASE_URL`). Lanes served by a workspace's own
key are out of scope.

The leader writes the lane set at scheduler start and every 5 minutes:
provider, model and `credential_present` (whether the leader holds the platform
credential, never the credential itself). The usage comes from what is already
recorded, platform-paid calls of the lane's provider and model only:

- `last_success_at` (within 30 days);
- `calls_last_hour` and `calls_last_day`.

Notes on the sources:

- **`embedding`** counts recall query embeddings only (writes and cache hits
  are not ledgered), and only for contexts on the default embedding model. A
  provider that reports no token usage writes no ledger row, so with such a
  provider the lane's usage stays empty and only the probe shows its health.
- **`rerank`** is not ledgered (`usage_recorded: false`): only the probe shows
  its health.
- **`sleep_judge` and `analysis`** read the Sleep and Analysis reports' usage
  rows. A success is a row with calls and tokens under a report that did not
  fail.
- **`usage_attribution: "includes_workspace_keys"`** is set on `sleep_judge`
  while `RESOLVE_STORED_BYOK_KEYS=true`. Sleep records every run as
  platform-paid, even when a workspace's own key served it. Every other lane is
  `platform`.

### The probe (opt-in)

With `OPERATIONS_PROBE_INTERVAL_SECONDS` set, the leader makes one minimal call
per distinct provider and model of the configured lanes:

- a one-token completion (`max_tokens=16`, the answer is discarded);
- a short fixed text to embed (sent straight to the provider, not the
  embedding cache);
- a one-document rerank.

Each lane then shows `probe` with:

- `last_probe_at` and `last_outcome` (`ok` / `failed`);
- `last_latency_ms` and `error_class`;
- `consecutive_failures` and `last_success_at`.

A provider that fails shows as failed within one interval.

- **The calls are paid.** Leave it off unless you want the signal. `900`
  (15 minutes) is a reasonable value.
- **Platform credentials only.** It uses the deployment's own credentials
  (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `OLLAMA_API_KEY`,
  `SELF_HOSTED_BASE_URL`, `RERANK_BASE_URL`), never a workspace's own key or a
  workspace-stored self-hosted URL. Self-hosted lanes are probed too: no
  provider bill, but load on your inference server.
- **Ledgered as admin calls.** Completion and embedding probes are entered in
  the cost ledger (`llm_call_log`: `caller = 'admin'`, `paid_by = 'platform'`,
  `call_metadata.stage = 'operations_probe'`, no user, workspace or context).
  They stay out of the cost dashboards and out of the lane usage counts.
  Rerank probes are not ledgered.
- **Bounded.** Each call has a 20 s timeout and SDK retries off. One run has a
  budget of `min(interval / 2, 120 s)`. Targets past the budget are counted in
  the job's `counts.budget_skipped`.
- **`GET /health` does not change.** A provider outage never takes the API out
  of rotation.

### Polling for a stalled or failing job

Poll every 1-5 minutes with the operator console (`service` mode) or an admin
session, and alert on:

- any job with `overdue: true` (a stalled job or a dead leader);
- `consecutive_failures >= 3` (or `last_outcome == "failed"` for a daily job), with `error_class`
  as the first clue;
- a backlog whose `oldest_age_seconds` keeps growing, especially
  `erasure_cooling_off_due`, `embedding_failed_stalled` and
  `deferred_point_deletes`;
- `counts.failed` / `counts.errors` above zero over several runs;
- an LLM lane whose `probe.consecutive_failures` grows, or whose
  `credential_present` is `false`.

## Request limits of the REST API

Every account has a per-minute limit, and every workspace daily quotas, on the
REST API. The numbers come from the plan of the workspace the request acts in:
the account's current workspace (on an additional host profile, the account's
workspace of that profile), or the workspace an API key is scoped to. An account
without a workspace has the Free numbers.

| Plan | Requests/minute per account | Memory requests/day per workspace | Other REST requests/day per workspace |
|------|------|------|------|
| S (Free) | 100 | 1,000 | 100 |
| M (Basic) | 300 | 10,000 | 1,000 |
| L (Pro) | 1,000 | 50,000 | 5,000 |
| XL (Pro Max) | 5,000 | 250,000 | 25,000 |

- **Per minute** (clock minute): all callers of one account share the counter:
  web sessions, API keys and OAuth access tokens. Some route groups have a
  smaller limit on every plan and a counter of their own: writes under
  `/api/v1/contexts` 50; `/api/v1/config/api-keys*`, `/api/v1/oauth/token`,
  `/oauth/authorize`, `/oauth/introspect`, `/oauth/clients*` and writes under
  `/api/v1/auth/` 10 each. Reads under `/api/v1/contexts` and `/api/v1/auth/` use
  the plan's limit.
- **Memory requests/day** (`/api/v1/memory/*`): every caller. The number is the
  plan's MCP calls per day (`PLAN_<KEY>_MCP_CALLS_PER_DAY` and add-ons apply). MCP
  tool calls have a count of their own against the same number.
- **Other REST requests/day**: API keys and OAuth access tokens only, add-ons
  included. Requests of a web session are the web UI and are not counted here.
- **Not counted**: requests without an accepted credential; `/`, `/health`,
  `/docs`, `/redoc`, `/openapi.json` and `/static*`; the MCP endpoints (`/mcp*`)
  and the public API (`/api/v1/public/*`), which have limits of their own (the MCP
  endpoint of an additional host profile: see below);
  resource tokens, share keys and service credentials (a session cookie sent with
  a service credential is not counted either); a web session of a system admin
  (`SYSTEM_ADMIN_MODE=session`).

A counted answer carries `X-RateLimit-Limit`, `X-RateLimit-Remaining` and
`X-RateLimit-Reset`. Over a limit the answer is `429`: `RATE-001` with
`Retry-After: 60`, or `QUOTA-001` (`details.quota_type` `api_mcp_daily` or
`api_rest_daily`) with `Retry-After: 86400`. The day ends at midnight UTC. The
answer is JSON, except on the authorize page of an
[additional host profile](#additional-public-host-names-issue-3355), where it is a
page with the same headers.

**The MCP endpoint of an additional host profile (Issue #3428)** counts its
requests itself, per clock minute and apart from the counters above. The endpoint of
the default host has no such counters.

| Counted | Limit in a minute | Over it |
|------|------|------|
| Accepted requests of an account on the profile, a batch by its messages | the plan's requests per minute (table above), of the workspace of the profile | `429` with `Retry-After: 60` and `X-RateLimit-*` |
| Refusals of one token from one address: `401`, or `403` for an account that may not use the profile or has no workspace there | 30 | `429` with `Retry-After: 60`; the token is not looked up |
| Refused requests of one address, those `429` included | 300 | one `mcp_refused_requests_high` warning; nothing is refused |

The body is `{"error": "rate_limit_exceeded", "error_description": "Too many requests.
Retry after 60 seconds."}`. An accepted answer carries no limit header. A request
without credentials, or with an `Authorization` header that is malformed or sent
twice, is answered `401` and counted nowhere; `403 insufficient_scope` is an accepted
request. When the plan cannot be read, the request is served without a limit and
`mcp_profile_plan_unread` is logged as an error.

| Variable | Default | Meaning |
|----------|---------|---------|
| `REQUEST_LIMITS_MODE` | `enforce` | For the REST API and for the MCP endpoint of an additional host profile. `enforce` answers `429` over a limit. `report` moves the same counters and writes one `request_limit_would_refuse` warning per request that `enforce` would refuse; it refuses nothing and adds no `X-RateLimit-*` header. Any other value stops startup. |

**Report first, then enforce.** To see what the limits mean for a deployment before
any request is refused:

1. Set `REQUEST_LIMITS_MODE=report` in the environment of the API before it starts.
   The default is `enforce`.
2. Let it run for a few days of normal use, a working week for example.
3. Read the `request_limit_would_refuse` warnings in the API log, by `workspace_id`
   and `quota`, and change the plan or add-ons of a workspace that needs more.
4. Set `REQUEST_LIMITS_MODE=enforce`, or remove the variable, and restart the API
   (with Docker Compose `up -d`, as `restart` does not read the env file again).

The setting is read at startup only, and every API process needs the same value.
Going back to `report` works the same way. Both modes use the same counters: a
workspace that is over a daily number at the switch is refused until midnight UTC.

**Reading the warnings.** Each has `quota` (`per_minute`, `daily_mcp`,
`daily_rest`), `count`, `limit`, `caller` (`session`, `api_key`, `oauth_bearer`),
`plan`, `user_id`, `workspace_id` and `path`.
`quota=daily_rest` is an API key or access token on a route other than memory, for
example an SDK or CLI call; a workspace that needs more of those calls a day takes
another plan. With `enforce` the lines are `rate_limit_exceeded` and
`daily_quota_exceeded`, with the same fields.

The lines of the MCP endpoint of an additional host profile have the quota
`mcp_per_minute` or `mcp_refused_token` and the field `profile`. For a refused token
`user_id`, `plan` and `workspace_id` are empty, and `client` is a keyed hash of the
address; neither the token nor the address is logged. In `report` mode that endpoint
has no limit per minute, so use `enforce` where a profile is enabled.

## Redis Connection Pool (rate limits and daily quotas) — Issue #1556

Per-minute rate limits and daily quotas (see [Request limits of the REST API](#request-limits-of-the-rest-api)) are counters in Redis, incremented on every counted request. The singleton client (`backend/src/db/redis.py`) uses a `BlockingConnectionPool`: when all pooled connections are checked out, a request waits up to `REDIS_POOL_TIMEOUT_SECONDS` (default `2.0`) for one to free up instead of failing immediately. Size the pool with `REDIS_MAX_CONNECTIONS` (default `50`, per API worker process). Quota checks are **fail-open** by design — if Redis is down, or the pool wait times out, the request is allowed and the counter update is lost (or, if Redis fails between the `INCR` and the `EXPIRE` that follows it, only partially applied). Each such miss logs exactly one `quota_check_failed_open` warning with `quota` (`per_minute`, `daily_mcp`, `daily_rest`; on the MCP endpoint of an additional host profile `mcp_per_minute`, `mcp_refused_token`, `mcp_refused_client`), `key_prefix` and `error_class` fields. Alert on that event: a sustained stream of it means quotas are not being enforced and either Redis or the pool size needs attention.

## Redis Password (single-server compose) — Issue #1794

The single-server compose files run Redis without a password by default: it
listens only on the compose network (and, on a split host, on the data VM's
private address through the `data-expose` overlay). Set `REDIS_PASSWORD` in
`.env.prod` and Redis refuses unauthenticated commands; the API's default
`REDIS_URL` is built from the same variable, so on a single host that one line
is all:

```bash
# .env.prod
REDIS_PASSWORD=<output of: openssl rand -hex 32>
```

- **Use a hex password.** It needs no quoting in `.env.prod` and no encoding in
  a URL. Any other value has to be single-quoted in `.env.prod` — unquoted, the
  env-file parser expands `$` and cuts the value at ` #`; double-quoted, it
  still expands `$`. With `/ # ? [ ]` or `%` in it, it also needs an explicit
  `REDIS_URL` (below).
- **`REDIS_URL` in `.env.prod` overrides the built URL**, whole: scheme,
  password, host and port. Set it when Redis is somewhere else, or when the
  password has a character that breaks the built URL — the compose file pastes
  the password in as it is and cannot encode it. `/`, `#`, `?`, `[` and `]`
  make the URL unparseable: the API refuses to start and, being
  `restart: always`, keeps restarting. A `%` followed by two hex digits is
  decoded into another character, so the API sends the wrong password. Other
  characters (`@ : + =` among them) work unencoded. Step 1 of
  [Turning it on](#turning-it-on) catches both cases before Redis is restarted.
  To percent-encode the password without it landing in your shell history:
  `read -rs P && printf '%s' "$P" | python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.stdin.read(), safe=""))'`,
  then `REDIS_URL='redis://:<encoded>@redis:6379'`.
- **Split host:** the data VM's `.env.prod` needs `REDIS_PASSWORD` (Redis
  enforces it), the app VM's needs `REDIS_PASSWORD` too, or a `REDIS_URL` with
  the data VM's address — the built URL uses `REDIS_HOST`.
- **A password only in `REDIS_URL` protects nothing.** The API authenticates
  against a Redis without a password just as well, so `/readiness` stays green
  while Redis is open. `REDIS_PASSWORD` is what turns auth on; step 3 below is
  the proof.
- **Your shell wins over `.env.prod`.** Compose prefers a `REDIS_PASSWORD` or
  `REDIS_URL` exported in the shell that runs it; `unset` them first.
- **Where it ends up.** Redis gets the password as its `--requirepass` argument
  and as `REDIS_PASSWORD` in its environment, which its healthcheck uses. For
  an interactive client:
  `docker compose -f docker-compose.prod.yml exec redis sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" exec redis-cli'`.
  Like the PostgreSQL password, it is visible to anyone who can run
  `docker inspect` on the host; Redis rewrites its process title, so `ps` does
  not show it.
- **Unset or empty** keeps the old behaviour exactly: an empty `requirepass`
  means no auth.

**Upgrading to the release that ships this (v0.87.0).** The Redis service
definition changed, so the next whole-stack `docker compose up -d` — including
the `kagura-memory` unit at boot — recreates Redis once: a restart, data kept.
And `REDIS_URL` / `REDIS_PASSWORD` lines already in `.env.prod`, which the
compose files used to ignore, now apply — check with
`grep -nE '^(REDIS_URL|REDIS_PASSWORD)=' .env.prod` before you deploy and
remove any you did not mean (a `REDIS_URL` copied from the development
`.env.example`, for instance, points the API at its own container).

### Turning it on

Redis restarts with the new configuration and every client has to reconnect
with the password, so do it in a maintenance window. Between the Redis restart
and the API recreate, every request that needs Redis fails: session lookups
(signed-in pages, OAuth) error, and rate limits and quotas fail open. Run the
two commands of step 2 back to back.

```bash
cd /opt/kagura-memory/src/terraform/single-server
# 1. Add REDIS_PASSWORD to .env.prod (above), then check the render without
#    printing the secret. It prints two words and should print "True True":
#    Redis gets a password, and the API's REDIS_URL parses to a host, a port
#    and that same password. Do not go on to step 2 unless it does.
docker compose -f docker-compose.prod.yml --env-file .env.prod config --format json | python3 -c '
import json, sys, urllib.parse
s = json.load(sys.stdin)["services"]
# The render writes a literal $ as $$.
password = s["redis"]["command"][-1].replace("$$", "$")
try:
    u = urllib.parse.urlsplit(s["api-blue"]["environment"]["REDIS_URL"].replace("$$", "$"))
    url_ok = (
        u.scheme in ("redis", "rediss")
        and bool(u.hostname)
        and u.port is not None
        and urllib.parse.unquote(u.password or "") == password
    )
except ValueError:
    url_ok = False
print(password != "", url_ok)'

# 2. Restart Redis with the password, then recreate the running API colors so
#    they reconnect (xargs -r: with no color running, recreate nothing rather
#    than the whole stack; add --no-build on a registry-mode host):
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --no-deps redis
docker ps --format '{{.Names}}' | grep -oE 'api-(blue|green)$' \
  | xargs -r docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --no-deps --force-recreate

# 3. Verify — required: Redis healthy, refuses a client without the password,
#    API ready.
docker inspect -f '{{.State.Health.Status}}' kagura-redis      # healthy
docker exec kagura-redis redis-cli ping                        # NOAUTH Authentication required.
./scripts/deploy.sh --status
```

If step 1 prints `False` first, `REDIS_PASSWORD` did not reach Redis (not in
`.env.prod`, or emptied by a variable exported in your shell). If it prints
`False` second, the API would not reach Redis with that password: either the
password has a character that breaks the built URL (`/ # ? [ ]`, or `%`), or
an explicit `REDIS_URL` carries a different password. Switch to a hex password
or set an explicit, percent-encoded `REDIS_URL` (above), then run step 1
again. An API started with a URL that does not parse exits at start-up, and
its log says `REDIS_URL is not a valid URL` without quoting the value.

On a split host, step 2 runs in two places: Redis on the data VM
(`DATA_BIND_ADDR=… docker compose -f docker-compose.data.yml -f docker-compose.data-expose.yml --env-file .env.prod up -d --no-deps redis`),
then the API colors on the app VM with `-f docker-compose.app.yml`.

**What survives the restart.** Redis keeps its data on the `kagura_redis_data`
volume — an append-only file (`--appendonly yes`) plus the snapshot Redis
writes when it stops cleanly, and a compose recreate stops it with SIGTERM.
Sessions (`session:*`) and the embedding spend counters (`embed_spend:*`) are
reloaded with their TTLs: nobody is signed out and no spend is forgotten.
`scripts/tests/compose_redis_auth.bats` checks this against the image the
compose files pin.

To rotate the password, change it and run steps 2–3 again. To turn auth off,
remove it and do the same.

## Dated beta invite batches

Run `python -m src.cli.beta_invite_batches` in the API environment with its
database settings. `--inviter` is the **system admin user id**, not an email.
The role is checked from the locked database row on every operation.
The command only produces stock; sending the invites is a separate operation.
The beta invite feature must be enabled for recipients to use the links.

```bash
# Read-only plan: 20 daily batches, 50 invites per batch.
python -m src.cli.beta_invite_batches mint --inviter <ADMIN_USER_ID> \
  --start 2026-11-10 --days 20 --per-day 50 --valid-days 7 --label-prefix waitlist --timezone Asia/Tokyo

# Apply and capture the one-time credential export in a private file.
umask 077
python -m src.cli.beta_invite_batches mint --inviter <ADMIN_USER_ID> \
  --start 2026-11-10 --days 20 --per-day 50 --valid-days 7 --label-prefix waitlist \
  --timezone Asia/Tokyo --apply --yes > invites.csv

# Plan, then revoke an unused batch if the export leaks.
python -m src.cli.beta_invite_batches revoke --inviter <ADMIN_USER_ID> --label waitlist-2026-11-12
python -m src.cli.beta_invite_batches revoke --inviter <ADMIN_USER_ID> \
  --label waitlist-2026-11-12 --apply --yes
```

Labels are `<prefix>-YYYY-MM-DD`. Expiry is the sending date plus `--valid-days`
at `--expiry-time` (default `10:00`) in the required `--timezone` (e.g. `Asia/Tokyo`).
For example, the November 10 batch expires November 17 at 10:00 JST, regardless
of its mint date. Timezones use IANA names; ambiguous or nonexistent DST times
are rejected. Every expiry must be in the future and within 60 days of minting.
Limits are 60 sending days, 1,000 invites per day, and 10,000 per invocation.

Both `--apply --yes` are required to write; omit both for a read-only plan.
All dates are validated and committed in one transaction. If **any** target
label already exists for that inviter (even expired, revoked or redeemed), the
whole mint is refused. Restock using new dates or a new prefix; repeating the
same labels never doubles the stock. Use letters, digits, `_` and `-` in the
prefix, starting with a letter or digit (maximum 89 characters).

Mint stdout contains only CSV (`label,expires_at,invite_id,url`), with UTC expiry
instants; plans and diagnostics go to stderr. URLs are credentials and cannot
be retrieved after creation. Keep the export out of logs, source control and
shared storage. If output is lost after a successful commit, revoke its labels
and mint with a new prefix. Revoke prints the number changed and leaves used
invites, other labels and other inviters untouched. It is safe to repeat.

The dashboard loads 50 invites at a time with **Load more invites**. The
`GET /api/v1/beta-invites/me` endpoint accepts `limit` (1–100) and `offset` and
returns `next_offset` (`null` on the last page); quota counters cover all invites.
