# Kagura Memory Cloud — Single-Server Self-Host

Terraform + docker-compose configuration to run the full Kagura Memory Cloud
stack (API + Web UI + PostgreSQL + Qdrant + Redis + Caddy) on a single
Google Compute Engine VM behind Cloudflare.

## What you get

- **1 Compute Engine VM** (e2-medium by default, ~$40/mo in Tokyo) running
  Ubuntu 22.04 LTS with Docker pre-installed
- **Static external IPv4** attached to the VM
- **Firewall rules**: 443 from Cloudflare edge only, SSH via IAP tunnel (no
  public port 22 by default)
- **Minimum-privilege Service Account** attached to the VM with GCS write
  access to one bucket only
- **GCS bucket** reserved for future multimodal uploads (backend integration
  is tracked in a follow-up issue — the bucket is unused until then)
- **Caddy reverse proxy** terminating TLS with a Cloudflare Origin CA cert
- **docker-compose** stack with optional Ollama local-embeddings override (sets `EMBEDDING_PROVIDER=self_hosted`)

## Not included (deliberately)

- No automatic TLS for the main site. The Cloudflare Origin CA cert is its
  authoritative TLS material (15 year validity, no renewal hassle). The proxy
  obtains certificates from a public CA only for the optional custom-domain
  site, which ships commented out (see "Custom domains (optional)").
- No managed databases (Cloud SQL / Memorystore). All state lives on the VM.
- No backend GCS integration yet — the bucket exists but nothing writes to
  it until the multimodal issue lands.
- No automated snapshots / backups. Use `gcloud compute disks snapshot`
  manually until the backup scheduling issue lands.
- No Cloudflare provider in Terraform. DNS + Origin CA are configured
  manually in the Cloudflare dashboard — it's a 5-minute one-time setup.

## OS choice — Ubuntu 22.04 LTS

The VM image is pinned to `ubuntu-os-cloud/ubuntu-2204-lts`.

- **Ubuntu 22.04 LTS** — supported until April 2027, has an officially
  maintained Docker CE apt repository, and works with every tool you're
  likely to reach for (cloudflared, snap, standard apt packages). `startup.sh`
  installs Docker from the upstream repository — **Docker is NOT preinstalled**
  on Ubuntu images; expect `startup.sh` to take 2-3 minutes on first boot.
- **Container-Optimized OS (COS)** — not used. COS ships with Docker
  preinstalled but has a read-only root filesystem and heavy restrictions on
  where you can write files. Running docker-compose with host volume mounts
  on COS is painful. COS is designed for GKE nodes, not multi-service
  self-host stacks.
- **Debian 12** — viable, but you'd need to set up the Docker apt repo
  anyway and the LTS window is shorter than Ubuntu's. Ubuntu wins on
  ecosystem familiarity.

## How long startup takes

`terraform apply` → first reachable `docker compose up -d`:

1. VM create (~30 seconds)
2. Boot + `startup.sh` (~2-3 minutes: apt update, Docker CE install, daemon
   config, systemd unit, cron, prune rules)
3. First `docker compose up -d --build` (5-10 minutes on e2-medium for the
   backend and frontend images)

You can watch the startup script's progress via the serial console:

```bash
gcloud compute instances get-serial-port-output "$(terraform output -raw vm_name)" \
  --zone "$(terraform output -raw vm_zone)" --project "$PROJECT_ID" \
  | grep -a kagura
```

Look for `=== kagura startup complete: ready for docker compose up ===`.

## Prerequisites

1. **GCP project** with billing enabled
2. **`gcloud` CLI** installed and authenticated (`gcloud auth login`,
   `gcloud auth application-default login`)
3. **Terraform** ≥ 1.6
4. **A domain** you control (e.g., `memory.example.com`) with its DNS
   delegated to Cloudflare
5. **Google OAuth client** created in the Cloud Console (for admin sign-in)

## Step 1 — Prepare the GCP project

Replace `YOUR_PROJECT_ID` and `YOUR_TFSTATE_BUCKET` with your own values.

```bash
export PROJECT_ID=YOUR_PROJECT_ID
export TFSTATE_BUCKET=YOUR_TFSTATE_BUCKET   # must be globally unique
export REGION=asia-northeast1

gcloud config set project "$PROJECT_ID"

# Enable billing if you haven't already:
# https://console.cloud.google.com/billing/linkedaccount?project=$PROJECT_ID

# Create the Terraform state bucket (one-time)
gcloud storage buckets create "gs://${TFSTATE_BUCKET}" \
  --location="${REGION}" \
  --uniform-bucket-level-access

gcloud storage buckets update "gs://${TFSTATE_BUCKET}" \
  --versioning
```

## Step 2 — Configure Terraform

```bash
cd terraform/single-server

cp terraform.tfvars.example terraform.tfvars
vim terraform.tfvars      # set project_id and domain, at minimum
```

Initialize with the backend pointing at your state bucket:

```bash
terraform init \
  -backend-config="bucket=${TFSTATE_BUCKET}" \
  -backend-config="prefix=kagura-memory/single-server"
```

## Step 3 — Apply

```bash
terraform plan    # review carefully
terraform apply
```

On success you'll see outputs including `vm_external_ip` and a
`dns_setup_hint` that tells you exactly which Cloudflare record to create.

## Step 4 — Cloudflare DNS + Origin CA certificate

In the Cloudflare dashboard for your zone:

1. **DNS → Records → Add**
   - Type: `A`
   - Name: your subdomain (e.g. `memory`)
   - IPv4: the `vm_external_ip` from Terraform output
   - Proxy status: **Proxied** (orange cloud ON)
   - TTL: Auto

2. **SSL/TLS → Overview**
   - Mode: **Full (strict)**

3. **SSL/TLS → Origin Server → Create Certificate**
   - Key type: RSA (2048)
   - Hostnames: your domain (e.g. `memory.example.com`) plus `*.example.com`
     if you might need subdomains
   - Certificate Validity: 15 years
   - **Save the certificate and private key locally** — Cloudflare only
     shows them once

## Step 5 — Bring up the stack on the VM

```bash
# SSH into the VM using IAP tunnel (no public SSH needed)
gcloud compute ssh "$(terraform output -raw vm_name)" \
  --zone "$(terraform output -raw vm_zone)" \
  --project "$PROJECT_ID" \
  --tunnel-through-iap

# On the VM — add yourself to the docker group so you can skip sudo
sudo usermod -aG docker "$USER"
newgrp docker

# Prepare the working directory and pull the source
sudo mkdir -p /opt/kagura-memory
sudo chown -R "$USER" /opt/kagura-memory
cd /opt/kagura-memory
git clone https://github.com/kagura-ai/memory-cloud.git src
cd src/terraform/single-server
```

Copy the Origin CA cert + key from your workstation to the VM (run from
the workstation, not the VM):

```bash
# From your workstation
gcloud compute scp \
  ./cloudflare-origin-cert.pem \
  ./cloudflare-origin-key.pem \
  "$(terraform output -raw vm_name):/tmp/" \
  --zone "$(terraform output -raw vm_zone)" \
  --tunnel-through-iap
```

Back on the VM, move them into the Caddy mount:

```bash
sudo mv /tmp/cloudflare-origin-cert.pem /var/lib/kagura/origin-ca/cert.pem
sudo mv /tmp/cloudflare-origin-key.pem  /var/lib/kagura/origin-ca/key.pem
sudo chmod 0640 /var/lib/kagura/origin-ca/*
```

Edit `Caddyfile.tpl` to point at your actual domain (it defaults to
`memory.kagura-ai.com`). `Caddyfile.tpl` is the single source of truth; the
rendered `Caddyfile` is generated from it (see the generation step below) and
is gitignored, so always edit the template — never the rendered file:

```bash
cd /opt/kagura-memory/src/terraform/single-server
sed -i 's/memory.kagura-ai.com/YOUR_DOMAIN/' Caddyfile.tpl
```

Create `.env.prod`:

```bash
cp .env.prod.example .env.prod
# Generate the three server secrets (hex needs no quoting):
for v in API_KEY_SECRET AUDIT_HMAC_KEY AUDIT_PSEUDO_SALT; do
  sed -i "s|^$v=.*|$v=$(openssl rand -hex 32)|" .env.prod
done
vim .env.prod      # set KAGURA_DOMAIN, DB_PASSWORD, QDRANT_API_KEY,
                   # Google OAuth client, etc.
```

The API refuses to start under `ENVIRONMENT=production` (hard-coded in
`docker-compose.prod.yml`) while `API_KEY_SECRET`, `AUDIT_HMAC_KEY` or
`AUDIT_PSEUDO_SALT` is still a shipped placeholder, or while one of the first
two is shorter than 32 characters. The error in
`docker compose -f docker-compose.prod.yml logs api-blue api-green` names the
variables (never their values).
`alembic upgrade`, the admin CLIs (`create_admin`, `reset_password`, ...) and
the one-shot maintenance commands (`restore_context`, `sweep_orphan_vectors`,
...) are refused the same way before they touch the database, so set the secrets
before the first deploy. Run the loop above only on a fresh `.env.prod`: on an
existing install, change only the values that are refused — rotating a private
`AUDIT_HMAC_KEY`, `AUDIT_PSEUDO_SALT` or `API_KEY_SECRET` has side effects (see
the `Production secrets` section of `docs/deployment.md`).

Generate the rendered `Caddyfile` from the template. The rendered file is
gitignored (not committed), so it does not exist on a fresh checkout — and the
first `docker compose up` bind-mounts it into the caddy container, so it must
exist as a real file first. `deploy.sh` regenerates it on every subsequent
deploy/rollback; this one-off command covers the bootstrap before the first
deploy has run:

```bash
./scripts/deploy.sh --generate-caddyfile
```

Start everything (initial setup starts both API colors; Caddy defaults to
`api-blue`):

```bash
# Seed the marker FIRST (startup.sh already does this on a fresh VM). Both API
# containers bind-mount it as a single file, and Docker creates a DIRECTORY at
# a missing bind source — which no later `echo >` can fix without a recreate.
[ -e /opt/kagura-memory/active-color ] || printf 'blue\n' | install -m 0644 /dev/stdin /opt/kagura-memory/active-color
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --build
```

The first build takes several minutes (backend + frontend images).

### The active-color marker (#1448)

`/opt/kagura-memory/active-color` names the color **serving traffic right now** —
never the one a switch is heading toward. Every writer updates it only after the
new color is up and has passed readiness (`deploy.sh` Step 5; rollback after
`wait_for_readiness`), and the old color is drained only after Caddy has been
pointed away. An interrupted run therefore leaves the marker on the color that
is still serving, which is the recoverable state.

`deploy.sh` reads it to derive **both** colors, so a marker that disagrees with
reality makes the next deploy build the color that is live and drain the one
that is not. Two guards exist because of a 65-hour incident where the marker
named `blue` with no blue container:

- a missing or empty marker is a hard error, not a silent fallback to `blue`
- `--status` reports a marker whose color is not running, and `deploy` refuses
  to start from one

If you hit that error, look at what is actually running and write it back:

```bash
# Which color is actually up?
docker ps --format '{{.Names}}' | grep kagura-api-

# Write that one back — run whichever line matches:
echo blue  > /opt/kagura-memory/active-color
echo green > /opt/kagura-memory/active-color
```

#### Asking the API which color is live (#1482)

Co-resident consumers should **not** bind-mount the marker to follow the
active color — a single-file mount pins the inode at container start, and a
marker replaced by `mv` goes stale for the life of that container. Instead the
API reads the marker itself on every request and serves it on the internal
workers lane:

```
GET /api/v1/workers/active-color
Authorization: Bearer $WORKER_SERVICE_TOKEN
→ { "active_color": "green", "responding_color": "green" }
```

- `active_color` is the marker's current value, read per request.
- `responding_color` is the identity of the instance that answered
  (`DEPLOY_COLOR`, set per service in the compose file). When the two differ,
  the caller has reached a color that is no longer live and should re-target.
- A missing, unreadable or unknown marker answers `503` with error code
  `DEPLOY-001` and `details.reason` = `missing` | `unreadable` | `invalid` —
  never a guessed color. **All three can be transient**: the marker is
  republished in place during a switch, so treat any 503 from this route as
  retryable (the API itself re-reads once when it sees an empty file).
- The marker is compared **byte for byte** (`blue` or `green`, optional
  trailing newline), exactly like `deploy.sh`; `Blue` or ` blue` is `invalid`.
- The route lives under `/api/v1/workers/`, so Caddy keeps 404-ing it at the
  edge (`verify_workers_blocked` is unchanged).

For that read the compose files mount the marker into both API containers as a
**single read-only file** (`/run/kagura/active-color`), not the deploy
directory — that directory holds `.env.prod`. A single-file bind mount resolves
to an *inode* when the container starts, which is why:

- **The marker must only ever be written in place** — `cp` onto it, `tee`, or
  `deploy.sh`'s `write_marker()`. Never `mv`/rename over it, never save it from
  an editor (most write a new file and rename), never restore it from a backup
  by replacement. Any of those hands the running containers (and every legacy
  consumer that still mounts the file) a deleted inode: the host file changes,
  the endpoint keeps answering the old color, and nothing on the host notices.
  `deploy.sh` guards this on every flip: right after `write_marker()` it asks
  the new color's container `GET /api/v1/workers/active-color` and aborts
  *before* switching Caddy if the container does not see the value on disk.
  Recovery is a recreate, not a restart:
  `docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --no-deps --force-recreate api-blue api-green`
- the marker must exist **before** the first `docker compose up`; Docker
  creates a *directory* at a missing bind source, which the endpoint reports as
  `unreadable` and which `deploy.sh` then refuses as an empty marker
- it must be world-readable (`0644`): the containers read it as an
  unprivileged user. `write_marker()` enforces the mode, and `deploy.sh`
  refuses to run from a marker the containers could not read.
- adding the mount to a running stack needs `docker compose up -d api-blue
  api-green` (recreate); a plain `restart` does not apply a new mount

Once everything is healthy, enable the systemd unit so the stack comes back
after a reboot:

```bash
sudo systemctl enable kagura-memory
```

## Step 6 — Initialize the database and create the first admin

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod \
  exec api-blue alembic upgrade head

docker compose -f docker-compose.prod.yml --env-file .env.prod \
  exec api-blue python -m src.cli.create_admin
```

## Step 7 — Verify

```bash
# From anywhere
curl -sSf https://YOUR_DOMAIN/health
```

Expected: a JSON response with `status: "healthy"` (or similar).

Open `https://YOUR_DOMAIN` in a browser, sign in with the admin account
you just created, or via Google OAuth once the Google client is wired up.

## Optional: Ollama local embeddings

The default stack uses OpenAI embeddings. To run with Ollama instead (the
override sets `EMBEDDING_PROVIDER=self_hosted`, pointing the self-hosted
OpenAI-compatible slot at the bundled Ollama engine), bump the VM size first
(e2-medium is not enough):

```hcl
# terraform.tfvars
machine_type      = "n2-highmem-4"   # 4 vCPU / 32 GB
boot_disk_size_gb = 100
```

Re-apply Terraform, then on the VM:

```bash
docker compose \
  -f docker-compose.prod.yml \
  -f docker-compose.ollama.yml \
  up -d

# Pre-pull an embedding model
docker compose exec ollama ollama pull nomic-embed-text
```

The override provides embeddings only. To rerank on the same Ollama, set
`ENABLE_RERANKING=true` and `SELF_HOSTED_RERANK_MODEL` in `.env.prod` and pull
that model; see [docs/deployment.md, "When the self-hosted reranker is
available"](../../docs/deployment.md#when-the-self-hosted-reranker-is-available).

## Optional: ClamAV upload malware scan

Uploaded files can be scanned by a clamd you run next to the stack
(`FILE_SCAN_ENABLED`, off by default; with it off nothing changes). While it
is on, a file's download URL is held until clamd has checked the stored bytes,
and a file clamd flags is blocked. The full behaviour, the settings and the
failure policy are in [docs/deployment.md, "Upload malware scanning
(ClamAV)"](../../docs/deployment.md#upload-malware-scanning-clamav--issue-565).

clamd needs memory: ClamAV documents **3 GiB minimum, 4 GiB preferred**. The
default `e2-medium` (4 GB) already runs the stack and cannot host it as well,
so bump the VM first (or run clamd on a separate host on the private network):

```hcl
# terraform.tfvars
machine_type = "e2-standard-2"   # 2 vCPU / 8 GB
```

Set `REDIS_PASSWORD` in `.env.prod` first (clamd joins the compose network
Redis is on), then start clamd once; `deploy.sh` never touches it, and it
survives deploys (a deploy may print an "orphan containers" warning for it,
which is harmless):

```bash
docker compose \
  -f docker-compose.prod.yml \
  -f docker-compose.clamav.yml \
  --env-file .env.prod \
  up -d clamav

# Healthy once the signatures are loaded (a few minutes on the first start)
docker inspect -f '{{.State.Health.Status}}' kagura-clamav
```

Then set `FILE_SCAN_ENABLED=true` in `.env.prod` and run `./scripts/deploy.sh`.
On the split-host layout run the overlay on the **app** VM with
`docker-compose.app.yml` in place of `docker-compose.prod.yml`. The overlay
publishes no port (clamd's protocol has no authentication), caps the container
at `CLAMAV_MEM_LIMIT` (default `4g`), and mounts `clamav/clamd.conf`, which
sets the limits the scan relies on (`AlertExceedsMax yes`,
`StreamMaxLength 100M`). freshclam runs inside the container and needs
outbound HTTPS to the ClamAV mirror.

## Optional: split-host layout (app VM + data VM)

The compose stack can also run as two tiers on two hosts — one VM for the
stateless app tier, one for the databases. Useful when you want the databases
off the internet-facing host, or want to size the two tiers independently. The
single-host setup above is unchanged and remains the default.

| File | Tier | Services |
| --- | --- | --- |
| `docker-compose.prod.yml` | both (single host) | all seven |
| `docker-compose.app.yml` | app | `api-blue`, `api-green`, `web`, `caddy` |
| `docker-compose.data.yml` | data | `postgres`, `qdrant`, `redis` |
| `docker-compose.data-expose.yml` | data (overlay) | publishes the DB ports on the private NIC |

**On the data VM** — `DATA_BIND_ADDR` must be the private address; it has no
default so a typo cannot silently expose PostgreSQL on every interface:

```bash
DATA_BIND_ADDR=192.168.10.20 docker compose \
  -f docker-compose.data.yml \
  -f docker-compose.data-expose.yml \
  --env-file .env.prod up -d
```

**On the app VM** — point the data-tier hostnames at the data VM and deploy a
pre-built image instead of building from a source tree:

```bash
# .env.prod
POSTGRES_HOST=192.168.10.20
QDRANT_HOST=192.168.10.20
REDIS_HOST=192.168.10.20

export COMPOSE_FILE=docker-compose.app.yml
export KAGURA_IMAGE_SOURCE=registry
export KAGURA_IMAGE_REPO=registry.example.com/kagura-api
export KAGURA_IMAGE_TAG=v0.65.0
./scripts/deploy.sh
```

`POSTGRES_HOST` / `QDRANT_HOST` / `REDIS_HOST` default to the compose service
names, so on a single host the rendered config is identical to
`docker-compose.prod.yml` — `scripts/tests/compose_tier_split_parity.bats`
pins that, and fails CI if the two compositions ever drift apart. The only
intended difference is the API `depends_on` edges, which cannot cross hosts;
there, ordering is covered by `restart: always` plus the `/readiness` gate that
`deploy.sh` already runs before switching traffic.

`KAGURA_IMAGE_SOURCE` defaults to `build`, so the single-host deploy keeps
building on the VM exactly as before. In `registry` mode the pulled image is
re-tagged per color, which is what keeps `--rollback` meaningful: blue and
green must never share one local tag.

Two registry-mode guards worth knowing about, because both protect against a
*silent* wrong outcome rather than a crash:

- Every `compose up` on that path passes `--no-build`. The app services carry
  `build:` and no `image:`, so without it a tag mismatch would make compose
  build from whatever source tree is present and still report success —
  shipping a HEAD build under a `registry` log line.
- `--rollback` first checks that the previous color's image is actually present
  locally, and aborts with the exact `docker pull` / `docker tag` remediation if
  not. Rollback restarts the previous color from local Docker state that nothing
  in this repo owns; on a freshly provisioned app VM — the migration's first
  deploys, when a rollback is most likely — that state does not exist yet.
  Keep the previous release's tag pullable for as long as you might roll back.

## Custom domains (optional)

A workspace owner can serve a published public MCP endpoint under a host
name they control, as `https://<their name>/mcp`, once they have proved
control of the name with a DNS TXT record or, with the optional CNAME proof
zone (step 3 below), with the one CNAME that also routes the name. The
application side (states,
proof, the right to use it, limits, API, settings) is described in
[`docs/public-mcp-domains.md`](../../docs/public-mcp-domains.md). This section
covers the proxy: certificates for those names, and routing them.

**What ships.** `Caddyfile.tpl` carries the proxy part commented out: 30 lines
that start with the marker `#public-mcp-domains# ` at column 0. Three of them
sit in the global options (`on_demand_tls` with the `ask` address of the API's
permission path), the other 27 are a site after the main site. The lines go on
and off **together**: the site without the three global lines does not load
(see "Proxy version" below), and the three lines alone configure a
permission call that no site uses. With them on, the site:

- answers every TLS server name that no other site (the main site, a sibling
  vhost) claims, and obtains a certificate for such a name on demand, from the
  ACME issuer with the TLS-ALPN challenge on 443 (port 80 stays closed), only
  after the API's permission path
  (`http://api-<color>:8080/internal/public-mcp-domains/tls-permission`; Caddy
  appends `?domain=<name>`) answers 200, which it does only for an active
  alias;
- proxies a request only when its path is `/mcp` or `/mcp/` **and** its `Host`
  equals the TLS server name of the connection. Every other request is 404 and
  reaches no upstream: other paths (`/`, `/api/…`, `/internal/…`,
  `/mcp/public/…`), and a `Host` that differs from the server name
  (`localhost`, an address, a trailing dot, no `Host` at all);
- forwards the client's `Host` unchanged, removes `Cookie` and `Authorization`
  on the way up and `Set-Cookie` on the way down;
- writes no access log.

`scripts/tests/public_mcp_domains_live.bats` proves each of these against the
image the compose file runs; `scripts/tests/log_hygiene_static.bats` pins the
marker lines.

**Before you enable it:**

1. Deploy a release that contains the feature (`./scripts/deploy.sh` runs the
   migration `f51_2809_public_mcp_domains`; the revision creates one new table
   and locks no existing one).
2. Create the **routing target** record: one name in your zone, for example
   `mcp-domains.example.com`, an `A` record with the VM's `vm_external_ip`,
   **DNS only** (grey cloud: not proxied by Cloudflare, which holds no
   certificate for your customers' names). Owners point their names at it
   with a `CNAME`.
3. Optional, one record per customer name (#2979): pick a zone used for
   nothing else, for example `domains-proof.example.com`, and create the
   wildcard record `*.domains-proof.example.com`, **DNS only**, as an `A`
   record with the VM's address or a `CNAME` to the routing target of step 2.
   With `MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE` set to the zone, every claim
   gets its own CNAME target in it (`verification.cname_target`), and a
   `CNAME` of the customer name to that target both routes the name and
   proves control; the TXT record stays the way for a zone apex. The names
   of the zone are never claimable and never get a certificate: the
   permission path answers 404 for them, so `Caddyfile.tpl` is unchanged.
   The release that brings the setting reads the column of the migration
   `f60_2979_domain_proof_via` whatever the switches say; `./scripts/deploy.sh`
   runs the migrations before the new code. Emptying or changing the zone
   later makes every CNAME-only name lose its proof (suspended after 3
   absences and 72 hours): have their owners publish the TXT record first.
4. Open 443 to everyone (next paragraph).
5. Set the `MCP_PUBLIC_DOMAINS_*` settings in `.env.prod` (commented in
   `.env.prod.example`): `MCP_PUBLIC_DOMAINS_ROUTING_TARGET` to the record of
   step 2, `MCP_PUBLIC_DOMAINS_APP_HOSTS` to every further name the API is
   reached under, `MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES` to your own domain,
   and, for step 3, `MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE`.
   Confirm that a scheduler leader runs: without the periodic check every
   alias stops when its 72-hour lease passes.
6. Switch the feature on (`MCP_PUBLIC_DOMAINS_ENABLED=true`,
   `./scripts/deploy.sh`), **then** enable the proxy part below: the reverse
   of the stop order. (A new name gets no certificate while the switch is
   off, because the permission path answers 404 then, but a name whose
   certificate is still stored from an earlier run would be routed at once.)

**The firewall rule for 443.** Terraform admits 443 from Cloudflare's ranges
only. A custom name points straight at the VM, so the CA's TLS-ALPN
validation and every MCP client connect to it directly. Add a rule by hand
(Terraform does not manage it; a later `terraform apply` leaves it alone):

```bash
gcloud compute firewall-rules create <name_prefix>-allow-public-https \
  --network default --direction INGRESS --action ALLOW --rules tcp:443 \
  --source-ranges 0.0.0.0/0 --target-tags <name_prefix>-vm
```

What it exposes: the **main site's origin past the CDN**. The rule admits
direct connections to the VM on 443, so the main site also answers there
without the CDN in front of it (with its origin certificate, which is not
publicly trusted). Delete the rule when you disable the feature
(`gcloud compute firewall-rules delete <name_prefix>-allow-public-https`).

**Enabling** (on the VM, in `terraform/single-server`):

```bash
sed -i 's/^#public-mcp-domains# //' Caddyfile.tpl
./scripts/deploy.sh --generate-caddyfile
docker compose -f docker-compose.prod.yml --env-file .env.prod exec caddy \
  caddy validate --config /etc/caddy/Caddyfile
docker compose -f docker-compose.prod.yml --env-file .env.prod \
  up -d --no-deps --force-recreate caddy
```

**Disabling** is the reverse: restore the template, render, recreate.

```bash
git checkout -- Caddyfile.tpl     # then re-apply your own domain edit (Step 5)
./scripts/deploy.sh --generate-caddyfile
docker compose -f docker-compose.prod.yml --env-file .env.prod \
  up -d --no-deps --force-recreate caddy
```

The enabled template is a local edit, like your domain: `git reset --hard`
in "Update to a new release" restores the shipped (commented) template. Run
the `sed` again after the reset and before `./scripts/deploy.sh`, or the
deploy renders the proxy without the site and the aliases stop answering
(nothing else changes).

**Stopping and rolling back.** Take the alias routing out of the proxy
**first** (the disabling steps above), **then** switch the feature off
(`MCP_PUBLIC_DOMAINS_ENABLED=false`, `./scripts/deploy.sh`) or roll back to a
release without it. While the switch is off, and on a release without the
feature, the application applies no Host rule: a request under an alias name
that still reaches it is treated like any other host, and on `/mcp` that is the
authenticated transport (401 with a sign-in challenge). The other ways to
stop aliases:

- one name or one zone, at once and reversibly: add it to
  `MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES` and restart (`./scripts/deploy.sh`);
- one name for good: the operator CLI's `release`, run in the active API
  container (`python -m src.cli.public_mcp_domains release --domain-id <id>`
  shows the plan, `--apply --yes` acts; see the contract page);
- every alias while the proxy still routes alias names: keep
  `MCP_PUBLIC_DOMAINS_ENABLED=true` and set
  `MCP_PUBLIC_ENDPOINTS_ENABLED=false` (this stops the fixed addresses too).

**ACME account and CA limits.** The first certificate creates an ACME account
in the proxy's data volume. The template sets no contact address; to get the
CA's notices, add `email <your address>` to the global options (a comment
there marks the place). The CA's rate limits apply to this account and to
each registered domain, and a customer's `CAA` records must allow the CA.
The permission path answers 200 only for active aliases, and the application
limits names and activations per workspace, so certificate orders follow
verified names only.

**Certificate storage.** Certificates and the ACME account live in the
`kagura_caddy_data` volume (`/data` in the container, under
`/data/caddy/certificates/<issuer>/<name>/`). It survives restarts,
`up -d --force-recreate`, reboots and image updates. **Never run
`docker compose down -v`**: it deletes the volume, and every alias would need a
new certificate at the same moment.

**Purging a stored certificate.** A detached or released name answers 404 in
the application from the next request, but its stored certificate stays in
the volume until it expires. To remove it (lower-case name):

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod exec caddy \
  sh -c 'ls -d /data/caddy/certificates/*/<name>'      # check what matches
docker compose -f docker-compose.prod.yml --env-file .env.prod exec caddy \
  sh -c 'rm -r /data/caddy/certificates/*/<name>'
docker compose -f docker-compose.prod.yml --env-file .env.prod restart caddy
```

**Client URLs use the lower-case name.** The site compares `Host` with the TLS
server name as sent, and the application stores names in lower case: a client
configured with `https://Mcp.Example.org/mcp` gets 404. Give owners'
clients the name exactly as `GET …/public-mcp/domains` returns it.

**The proxy's own logs.** The site writes no access log, but the proxy's
runtime log (stderr, the default logger) names customer hosts: each step of
obtaining a certificate names the host, and a request whose upstream fails is
written as an `http.log.error` line with its `Host` (the scrub in "Logs"
applies; `Cookie` is dropped). These lines are kept as long as the container
log rotation keeps them.

**Proxy version.** On the image the compose files pin (`caddy:2.11.9-alpine`,
by digest), and also on v2.11.4 and v2.11.7, the site without the three
global lines does not load: Caddy refuses
on-demand TLS without a permission module ("on-demand TLS cannot be enabled
without a permission module"). Older images were not checked here; case 6 of
`scripts/tests/public_mcp_domains_live.bats` decides for the image you run.
The image is pinned by version and digest in both compose files (Dependabot
proposes patch and minor bumps; `postgres_pin_consistency.bats` keeps the two
files equal); run the live test after changing the pin. `deploy.sh` only
restarts the proxy, which keeps the container's current image, so after a pin
change recreate it on the host:
`docker compose -f docker-compose.app.yml pull caddy && docker compose -f docker-compose.app.yml up -d --no-deps caddy`
(the same with `docker-compose.prod.yml` on a single host).

## Operations

### SSH via IAP

No direct port 22 exposure needed:

```bash
gcloud compute ssh ${GCP_VM} \
  --zone asia-northeast1-a \
  --project $PROJECT_ID \
  --tunnel-through-iap
```

### Logs

```bash
docker compose -f docker-compose.prod.yml logs -f caddy
docker compose -f docker-compose.prod.yml logs -f api-blue api-green
```

**Rotation (#1591).** Every service in the compose files declares the
`json-file` driver, by default with `max-size: 50m` / `max-file: 3` (see
"Configurable cap" below), so container logs are
bounded on any host — `startup.sh` writes the same default into
`/etc/docker/daemon.json`, but a VM that was not provisioned by it has none.
`logging` is fixed when a container is **created**: `deploy.sh` recreates the
API colors (and `--web` the frontend), but it only ever *restarts* Caddy — the
one service whose log actually grows. After updating to a release that carries
the block, and after that release's `deploy.sh` run, recreate it once
(`:80`/`:443` drop for a few seconds; add `--no-build` in registry mode):

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod \
  up -d --no-deps --force-recreate caddy web
docker inspect -f '{{json .HostConfig.LogConfig}}' kagura-caddy   # max-size 50m, max-file 3
```

**Configurable cap (#2025).** Set `API_LOG_MAX_SIZE` / `API_LOG_MAX_FILE` in
`.env.prod` to change the API colors' cap, and `LOG_MAX_SIZE` / `LOG_MAX_FILE`
for every other service; unset, all four default to `50m` / `3`. A new value
applies only when a container is recreated: the next `deploy.sh` run recreates
the incoming API color only (the other one follows with the next deploy), and
`caddy` / `web` need the recreate above. A reboot runs a plain `up -d` through
`kagura-memory.service` and recreates every service with a pending change, the
data tier included, so recreate those yourself in a maintenance window right
after changing `LOG_MAX_*`. `deploy.sh` refuses a malformed value (size
`<number>k|m|g`, file count a positive whole number). A stopped standby color keeps its log
files, so count both colors' API logs when planning the disk. Details:
[`docs/deployment.md` → Changing the cap](../../docs/deployment.md#changing-the-cap--issue-2025).

Recreating a container also discards its old, possibly oversized, log file.
The data services (`postgres` / `qdrant` / `redis`) restart when recreated — do
those in a maintenance window, and upgrade a pre-v0.87.0 Qdrant volume first
([Qdrant upgrade runbook](../../docs/ops/qdrant-upgrade-runbook.md)): recreating
`qdrant` starts the pinned image on it. Full procedure, including the split-host files:
[`docs/deployment.md` → Container log rotation](../../docs/deployment.md#container-log-rotation).

**Invite tokens (#1591).** The `log` block in `Caddyfile.tpl` scrubs closed-beta
invite tokens (#1581) from the access log — `REDACTED` in the token slot of
`/join/…`, `/api/v1/beta-invites/…/preview` and `invite=…`, and no `Referer` /
`Cookie` / Next.js router-state headers — while every other request is logged
in full. `log default` in the template's global options applies the same scrub
to Caddy's default logger (stderr), which writes a second, `http.log.error`
line about every request whose upstream failed — a `502` during a
`deploy.sh --web` restart, for instance. A template change is applied by the
normal `deploy.sh` run (it re-renders `./Caddyfile` and restarts Caddy); no
recreate is needed for the log format. Lines written before that stay until
they are rotated out or the container is recreated. Sibling vhosts dropped into
`/opt/kagura-caddy-extra/` configure their own access logging; their error
lines pass through the same default logger. See
[`docs/deployment.md` → Closed-beta invite links](../../docs/deployment.md#closed-beta-invite-links-issue-1581).

**Sign-in and authorize requests.** Both `log` blocks also write `REDACTED` for the
query of `/api/v1/oauth/authorize` and of the Google and GitHub callbacks, and for the
values of `return_to` and `code`. See
[`docs/deployment.md` → Authorize requests in the logs](../../docs/deployment.md#authorize-requests-in-the-logs).

**Resource tokens.** Both `log` blocks also drop the `X-Resource-Api-Key`
request header — the resource token an ingester authenticates
`POST /api/v1/resources/<slug>/events` with. Caddy redacts only `Cookie` and
`Authorization`-style headers by itself, so without the delete every ingest
request (and the `http.log.error` line of one that hit a restarting API) would
record the token in plaintext; resource tokens do not expire. The delete is
spelled in Go's canonical form because the filter lookup is case-sensitive. If
your Caddy ran a template without this delete, re-issue the token of every
resource that ingested through it while those log lines were kept
(`POST /api/v1/resource-tokens`, switch the ingester, then
`DELETE /api/v1/resource-tokens/{id}`), recreate the `caddy` container to
discard the old log file (`up -d --no-deps --force-recreate caddy`, as in the
rotation step above) and delete any exported copies. Commands:
[`docs/deployment.md` → Credential headers in the proxy log](../../docs/deployment.md#credential-headers-in-the-proxy-log).

**Visitor values.** Both `log` blocks also drop the `Kagura-Visitor` request
header: the visitor value a server may send with an API key bound to a public
context on the REST public search, so the owner's statistics can count daily
visitors (#3035). The application turns the value into a keyed hash at once
and never stores it as sent, so the proxy log does not keep it either. Redeploy
the template (and drop the header in any other proxy or CDN in front of the
server) before an operator turns on `PUBLIC_SEARCH_TELEMETRY_ENABLED`.

### Manual snapshot

```bash
gcloud compute disks snapshot ${GCP_VM} \
  --zone asia-northeast1-a \
  --snapshot-names "kagura-memory-$(date +%Y%m%d-%H%M)"
```

### Update to a new release (zero-downtime)

The stack uses **blue-green deploy** for the API container. Caddy always
routes to one color; the deploy script builds the other, waits for it to
be ready, switches Caddy, then drains and stops the old color.

> ⚠️ **One-time migration — the release that stops tracking `Caddyfile` (#849).**
> The rendered `Caddyfile` is now gitignored, so `git reset --hard origin/main`
> **deletes the on-disk `Caddyfile`** on existing servers. A normal
> `./scripts/deploy.sh` run immediately afterward regenerates it (before Caddy
> is restarted), so the bundled `reset --hard` → `deploy.sh` sequence below is
> safe. **Do not reboot or `docker compose up` Caddy in between** — with the
> file missing, Docker would create a *directory* at the mount path and Caddy
> would fail. If unsure, run `./scripts/deploy.sh --generate-caddyfile` right
> after the reset to re-materialize the file before anything else.
>
> If you previously customized the **rendered** `Caddyfile` in place (the old
> README instructed editing it directly), copy those edits into `Caddyfile.tpl`
> **first** — otherwise the regenerated file reverts to the template's default
> domain.

> ⚠️ **One-time — v0.87.0 moves Qdrant from 1.15 to 1.19 (#1793).** Qdrant
> only upgrades one minor version at a time, and 1.19 started on a 1.15
> volume crash-loops. `deploy.sh` never recreates Qdrant, but once the checkout
> is on v0.87.0 any whole-stack `up -d` does — including the `kagura-memory`
> unit at the next boot. So deploy v0.87.0 as step 3 of
> [`docs/ops/qdrant-upgrade-runbook.md`](../../docs/ops/qdrant-upgrade-runbook.md),
> in one maintenance window with the boot unit disabled, rather than on its own.

```bash
# On the VM
cd /opt/kagura-memory/src
git fetch && git reset --hard origin/main

cd terraform/single-server
./scripts/deploy.sh           # zero-downtime blue-green deploy (regenerates Caddyfile)
```

The script handles building, migrations, readiness checks, Caddy reload,
the bridge-worker restart, and draining automatically. Use
`./scripts/deploy.sh --status` to see which color is active,
`./scripts/deploy.sh --verify-bridge` to check the chat-bridge worker is on
that color, or `./scripts/deploy.sh --rollback` to switch back.

> **One mutating run at a time
> ([#2776](https://github.com/kagura-ai/memory-cloud/issues/2776)).** A deploy,
> `--rollback`, `--web` and `--generate-caddyfile` first take a non-blocking
> `flock` on `/opt/kagura-memory/deploy.lock` (next to the marker, outside the
> source tree; override with `DEPLOY_LOCK_FILE`). The holder writes its pid,
> start time and mode into that file. A second run started meanwhile changes
> nothing and exits at once with:
>
> ```text
> [deploy] ERROR: another deploy.sh run holds /opt/kagura-memory/deploy.lock (pid=… started=… mode=…).
>        Refusing to start '…': nothing was changed. Let that run finish …
> ```
>
> Wait for the first run (a deploy whose output looks stuck usually is not)
> and start again. The kernel drops the lock when the holding process exits,
> also on failure or a signal, so there is no stale lock to delete; the file's
> contents just describe the last holder. `--status`, `--verify-bridge` and
> `--help` take no lock and work during a deploy. The host needs `flock`
> (util-linux).
>
> The lock covers what the script does, not your shell: in
> `./scripts/deploy.sh | tee deploy.log` the shell truncates `deploy.log`
> before `deploy.sh` starts, so a refused second run would still empty the
> first run's log. Give each run its own log file (for example
> `tee "deploy-$(date -u +%Y%m%dT%H%M%SZ).log"`) or append with `tee -a`.
> The same holds for the steps above it: check that no deploy runs
> (`flock -n /opt/kagura-memory/deploy.lock true` succeeds) before you move the
> checkout with `git fetch` / `git reset --hard`.

> **The co-resident consumer worker.** Both the deploy and the rollback path
> restart it right after the Caddy switch (Step 6b), because a flip would
> otherwise leave it talking to the color being drained — surviving only on a
> connect-level failover, which masks the mismatch instead of reporting it
> ([#1476](https://github.com/kagura-ai/memory-cloud/issues/1476)). A host
> without that container logs a skip; a restart that fails logs a warning and
> does **not** abort the deploy.
>
> **The restart alone is not always enough**
> ([#1480](https://github.com/kagura-ai/memory-cloud/issues/1480)). If the
> consumer's env sets a static internal URL, that value wins over the marker
> template and is baked into the container at create time — so `docker restart`
> brings the worker back on the *same old color*. Step 6b now **verifies** where
> the worker actually landed and prints a loud `BRIDGE NOT VERIFIED` block when
> it cannot prove the new color. The deploy still succeeds (the API cutover is
> independent and already done), but it will not read as clean. Check any time
> with:
>
> ```bash
> ./scripts/deploy.sh --verify-bridge   # exits non-zero if not on the active color
> ```
>
> **The preferred fix is to stop pinning at all**: have the consumer ask the
> API which color is live — `GET /api/v1/workers/active-color` on the workers
> lane (#1482, see above) — and re-target when `responding_color` differs from
> `active_color`. Leaving the static internal URL blank so the worker follows
> the marker *template* (a bind mount of the marker file) still works, because
> this script publishes the marker **in place** — see `write_marker()` — but it
> is the legacy/transitional path: it depends on the inode never changing,
> which the endpoint does not.

Tunable environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `READINESS_TIMEOUT` | 60 | Seconds to wait for `/readiness` |
| `DRAIN_TIMEOUT` | 30 | Seconds to drain old container |
| `WORKERS_GATE_TIMEOUT` | 30 | Seconds to wait for the post-switch security gate (`/api/v1/workers/*` blocked at Caddy) before aborting and leaving the old color running |
| `WORKERS_GATE_INTERVAL` | 2 | Seconds between security-gate retries |
| `BRIDGE_WORKER_CONTAINER` | (host-specific) | Co-resident consumer worker to restart after a color flip. Not a compose service of this stack, so it is addressed by container name; skipped when not running |

### Update the frontend (in-place rebuild)

The API uses blue-green; the frontend (`kagura-web`) is rebuilt **in
place** because its `NEXT_PUBLIC_*` build args (e.g. `NEXT_PUBLIC_API_URL`
derived from `${KAGURA_DOMAIN}`) are baked into the Next.js bundle at
build time. Blue-green doesn't apply.

The full `--web` run takes roughly **3–5 minutes** on the default e2-medium
VM — almost all of it is `npm ci` + `next build` inside the new image. The
container restart itself, and the readiness check that follows it, complete
in under a minute. The frontend is unavailable during the restart window
(the API stays up).

```bash
# On the VM
cd /opt/kagura-memory/src
git fetch && git reset --hard origin/main

cd terraform/single-server
./scripts/deploy.sh --web    # rebuild + restart kagura-web, in-place
```

`--web` uses the same `dc()` wrapper as the API deploy, so
`--env-file .env.prod` is always present and `${KAGURA_DOMAIN}` interpolates
correctly into the `NEXT_PUBLIC_*_URL` build args. Forgetting `--env-file`
when rebuilding `web` manually produced a silently broken bundle
(`TypeError: Invalid URL` at build time — see #643 root cause); `--web`
removes that footgun by funneling the call through `dc()`.

Under the hood, `--web` runs three steps:

1. `dc build --no-cache web` — fresh build, picks up source + build args
2. `dc up -d --no-deps --force-recreate web` — restart in place;
   `--no-deps` keeps `postgres / redis / qdrant / caddy / api-*` untouched
3. Wait for `/api/health` from inside the container (same path as the
   Dockerfile `HEALTHCHECK`)

Tunable environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `WEB_READINESS_TIMEOUT` | 30 | Seconds to wait for web `/api/health` **after** `dc up` returns (does not bound the build itself) |
| `WEB_READINESS_INTERVAL` | 2 | Seconds between health-check attempts |

**Web rollback**: there is no `--web --rollback`. The frontend is
rebuilt in place, so the previous image is no longer addressable. To
roll back the frontend, `git revert` the offending commit and re-run
`./scripts/deploy.sh --web`.

**Regression check after `--web`** — the existing blue-green flow must
remain untouched:

1. `./scripts/deploy.sh --status` — note the current active API color
2. `./scripts/deploy.sh --web` — rebuild the frontend
3. `./scripts/deploy.sh --status` — confirm the active API color has
   **not** moved (this proves `--web` did not touch the API containers)
4. (optional) `./scripts/deploy.sh --rollback` followed by
   `./scripts/deploy.sh` — confirm API blue-green still cycles cleanly

### Migration discipline

Database migrations run **before the new color starts** (and so before the
Caddy switch), so both old and new containers can coexist on the same schema.
The deploy order is:

1. acquire the new image (build, or pull in registry mode)
2. `alembic upgrade head` in a one-off container from that image
   (`docker compose run --rm --no-deps -T api-<new>`; no uvicorn, so no
   startup task runs, and no data-tier service is recreated)
3. start the new color
4. wait for its readiness
5. write the active-color marker
6. switch Caddy (6b: restart the bridge worker)
7. drain and stop the old color

The new color's startup tasks therefore never see the old schema
([#2048](https://github.com/kagura-ai/memory-cloud/issues/2048)). A failing
migration stops the deploy at step 2, before the new color exists; the old
color keeps serving (revisions that commit outside the migration transaction,
such as `CREATE INDEX CONCURRENTLY`, may already have applied, so check
`alembic current` before re-running). In registry mode, step 2 fails before the
migration when the image compose would run is missing locally or is not the
one step 1 tagged, instead of building it from the source tree.
`--rollback` never runs migrations.

The flip side: the schema now changes before the new image has proved it can
boot. If the new color then fails readiness (step 4), the deploy aborts with
the database already migrated and the old color serving on it, which the
forward-compatible rule below is what makes safe.

- **Forward-compatible** (additive columns, new tables): always safe. The old
  color keeps serving on the migrated schema from step 2 until the drain.
- **Backward-incompatible** (drop columns, type changes): require a
  **two-phase deploy**:
  1. First deploy: add new columns/tables, update code to use both old and new
  2. Second deploy: remove old columns after the previous deploy is verified

### Rollback

If the new color misbehaves after switching:

```bash
./scripts/deploy.sh --rollback
```

This starts the previous color if it's not running, waits for readiness,
then flips Caddy back and reloads. Safe to run at any time after a deploy.

### Caddy extension point (sibling services)

Other services co-resident on this VM (for example
a consumer worker's webhook receiver on its own subdomain) can publish
their own HTTPS vhost through this server's Caddy **without any further change
to the memory-cloud repository**. The mechanism is a one-time extension point:

- `Caddyfile.tpl` ends with a top-level `import /opt/kagura-caddy-extra/*.caddy`.
- The caddy container bind-mounts `/opt/kagura-caddy-extra` read-only
  (`docker-compose.prod.yml`).
- `startup.sh` provisions `/opt/kagura-caddy-extra` (root-owned, `0755`).

A sibling service publishes a vhost by dropping a `*.caddy` file into
`/opt/kagura-caddy-extra/` on the host (requires sudo — the directory is
root-owned). Each file may contain full top-level vhost blocks, e.g.:

```caddy
# /opt/kagura-caddy-extra/aw.caddy   (owned by the ai-worker operator)
aw.kagura-ai.com {
	tls /etc/caddy/origin-ca/cert.pem /etc/caddy/origin-ca/key.pem
	# Upstream MUST be reachable from inside the kagura-caddy container — see
	# "Reaching the sibling's upstream" below. The host-gateway form works
	# regardless of which compose project the sibling runs in:
	reverse_proxy host.docker.internal:9000
}
```

**Reaching the sibling's upstream.** `kagura-caddy` runs on this compose
project's default network (there is no explicit `networks:` block in
`docker-compose.prod.yml`), so it resolves a sibling **service name** only if
the sibling is on that same network. A service from a *separate* compose project
is on a *different* network by default, so a bare `reverse_proxy ai-worker:9000`
will **not** resolve. Two working options:

- **Host-gateway (simplest, cross-project):** the sibling publishes a host port
  (e.g. `127.0.0.1:9000`) and the vhost proxies to `host.docker.internal:9000`
  (as in the example above). This works out-of-the-box — the caddy service in
  `docker-compose.prod.yml` already maps `host.docker.internal` to the host
  gateway (`extra_hosts: "host.docker.internal:host-gateway"`), so no
  memory-cloud change is needed. The sibling just needs to publish its port on
  the host.

- **Shared network (service-name DNS):** the sibling's compose joins this
  project's network as an `external` network, after which `reverse_proxy
  ai-worker:9000` resolves by service name. Find the network name with
  `docker inspect kagura-caddy -f '{{json .NetworkSettings.Networks}}'` (it is
  this project's `*_default`), then in the sibling's compose:

  ```yaml
  networks:
    kagura_shared:
      external: true
      name: <kagura-caddy's network, e.g. single-server_default>
  services:
    ai-worker:
      networks: [kagura_shared]
  ```

**Applying changes — recreate vs reload (read this):**

| Situation | Command | Why |
|---|---|---|
| **First rollout of this mount** (deploying the change that adds the `/opt/kagura-caddy-extra` volume) | `docker compose -f docker-compose.prod.yml --env-file .env.prod up -d caddy` | A bind mount is fixed at container **creation** time. `docker compose restart` (and `deploy.sh`'s `restart caddy`) restart the *existing* container and do **not** apply a newly-added mount — the directory would be invisible inside the container. The container must be **recreated** once. |
| **Adding / editing a `*.caddy` file** after the mount already exists | `docker compose -f docker-compose.prod.yml --env-file .env.prod exec caddy caddy reload --config /etc/caddy/Caddyfile` | The mount is already present, so Caddy only needs to re-read config. A reload is sufficient and zero-downtime. |

> The issue that introduced this called for "confirm with `caddy reload`" — that
> is correct for steady-state `*.caddy` edits, but **not** for the first rollout
> of the mount itself, which requires the `up -d caddy` recreate above.

**Verifying a rollout** (the recreate momentarily drops `:80`/`:443` as the
container is replaced — do it in a maintenance window or accept a brief blip):

```bash
cd /opt/kagura-memory/src/terraform/single-server

# 1. Validate BEFORE bouncing — never recreate the container on a broken config.
#    --env-file .env.prod matters: compose parses the whole file (all services),
#    so omitting it mis-interpolates ${KAGURA_DOMAIN} etc. — see the build-args note above.
docker compose -f docker-compose.prod.yml --env-file .env.prod exec caddy \
  caddy validate --config /etc/caddy/Caddyfile

# 2. Apply: recreate (first rollout of the mount) or reload (steady-state edit).
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d caddy        # first rollout
# docker compose -f docker-compose.prod.yml --env-file .env.prod exec caddy \
#   caddy reload --config /etc/caddy/Caddyfile                                     # later *.caddy edits

# 3. Confirm EXISTING vhosts are unaffected (acceptance: "no impact on existing
#    vhosts") — re-check the main endpoints AFTER the recreate, not just the new one.
curl -fsS https://memory.kagura-ai.com/health        # expect 200
curl -fsS -o /dev/null -w '%{http_code}\n' https://memory.kagura-ai.com/   # main site

# 4. Confirm the NEW sibling vhost responds.
curl -fsS https://<sibling-domain>/...               # e.g. aw.kagura-ai.com
```

An empty `/opt/kagura-caddy-extra/` is valid — Caddy tolerates the glob import
matching zero files, so the extension point is harmless until a sibling uses it.

## Teardown

```bash
terraform destroy
```

By default the assets bucket is **not** force-deleted; empty it manually if
you want `destroy` to remove it, or set
`assets_bucket_force_destroy = true` in `terraform.tfvars`.

## Cost (rough, Tokyo region)

| Item | Monthly |
|---|---|
| e2-medium VM | ~$34 |
| Static external IP | ~$3 |
| pd-balanced 30GB boot disk | ~$4 |
| GCS assets bucket (empty → few GB) | ~$0-2 |
| Egress via Cloudflare | ~$2-5 |
| **Total** | **~$45-50/mo** |

## Security notes

- The VM's service account has write access **only** to the assets bucket.
  It has no other GCP permissions.
- Port 22 is closed at the GCP firewall by default. Use IAP for SSH.
- Port 443 is allowed only from Cloudflare's published IPv4 ranges. Refresh
  `cloudflare_ipv4_cidrs` in `variables.tf` periodically from
  <https://www.cloudflare.com/ips-v4>.
- Cloudflare Origin CA cert + key live at `/var/lib/kagura/origin-ca/` with
  mode `0640` and are mounted read-only into the Caddy container.
- PostgreSQL, Qdrant and Redis publish no host port in any of these compose
  files (only the split-host `data-expose` overlay does, on `DATA_BIND_ADDR`),
  so there is nothing to tunnel to: reach them from the VM with
  `docker compose -f docker-compose.prod.yml exec postgres psql -U kagura -d kagura`
  (likewise `exec redis redis-cli`), or from a one-off container on the compose
  network as in `docs/ops/postgres-18-migration-runbook.md`. The static guard
  `scripts/tests/compose_port_bind.bats` fails CI if a data-store port is ever
  published without a bind address.
- Redis runs without a password unless `REDIS_PASSWORD` is set in `.env.prod`
  (#1794) — worth doing on a split host, where Redis listens on the data VM's
  private address. Turning it on restarts Redis; sessions survive. With a
  password, `exec redis redis-cli` needs it:
  `exec redis sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" exec redis-cli'`.
  Procedure: [`docs/deployment.md` → Redis Password](../../docs/deployment.md#redis-password-single-server-compose--issue-1794).
- Secrets in `.env.prod` are VM-local. Moving them to GCP Secret Manager is
  a follow-up issue.
