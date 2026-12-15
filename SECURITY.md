# Security Policy

## Reporting Vulnerabilities

If you discover a security vulnerability, please report it responsibly:

1. **Do NOT open a public GitHub issue**
2. Use [GitHub Security Advisories](https://github.com/kagura-ai/memory-cloud/security/advisories/new) to report privately
3. Or email security@kagura-ai.com

We aim to acknowledge reports within 48 hours and provide a fix within 7 days for critical issues.

## Supported Versions

| Version | Supported |
|---------|-----------|
| Latest release | ✅ |
| Previous minor | ✅ (security fixes only) |
| Older | ❌ |

## Security Design

### Authentication

- **OAuth2** (Google, GitHub) for user login
- **API Keys** for programmatic access (SHA-256 hashed, Fernet encrypted at rest)
- **JWT** for session tokens (configurable expiry, HS256)
- **HttpOnly cookies** for session storage
- **OAuth / MCP bearer credentials**: access and refresh tokens use SHA-256
  digest storage after the operator completes the [staged storage rollout](docs/ops/oauth-token-hash-rollout.md)
  (#2399). The compatible bridge deployment still writes raw tokens until all
  old readers and writers are drained. Explicit finalization converts every
  existing token row, including revoked and expired rows, enforces hash-only
  writes, and switches issuance to digest storage atomically. Stored digests
  cannot be used as bearer credentials. Clients keep their existing token
  values, expiry times, scopes and refresh rotation behavior. This is separate
  from OAuth client-secret hashing: confidential clients already store hashed
  client secrets, and public clients have no secret. Finalization cannot be
  reversed into plaintext; rollback requires a hash-compatible server binary.
- **Linking a sign-in provider** (a Google / GitHub identity added to an
  account from the profile page) starts only after fresh proof of the account
  — the current password, a passkey, or a verified sign-in within the last
  five minutes, as for adding a passkey — and completes only in the browser
  session that started it: the provider callback must carry that session's cookie, and the
  session must still hold the account. Otherwise the callback refuses
  (`/profile?error=link_failed`) and attaches nothing, so the authorization
  URL the page is sent to is of no use to any other browser. During an
  upgrade, a link started on a release without this check fails the same way
  for at most the OAuth state lifetime (5 minutes); starting it again works.
- **A Google / GitHub sign-in** finishes only in the browser that started it:
  `/auth/{provider}/login` gives that browser an HttpOnly cookie
  (`__Host-` prefixed in production) bound to the sign-in, and a provider
  callback opened without it answers `/login?error=oauth_other_browser` before
  the provider is asked anything and creates nothing. During an upgrade from a
  release older than 0.159.0, a sign-in started before the upgrade fails once,
  for at most the OAuth state lifetime (5 minutes).
- **Email + password** for existing accounts. A password reset — by emailed
  link, or by an operator with the `reset_password` CLI (choices 1 and 3) —
  signs out every browser session, revokes every OAuth / MCP token and
  pending grant (authorization code, device code), deletes every passkey
  and unlinks every Google / GitHub identity of the account. The grant
  revocations are in the database transaction of the new password; the
  sessions live in Redis and are deleted just before that transaction
  commits, so the password is never committed while old sessions survive (a
  commit that then fails leaves the old password with the sessions already
  signed out; the CLI says so and the reset is run again). A consent or
  device approval racing the reset is refused rather than left behind as a
  grant the reset could not see. API keys and OAuth client secrets are not
  revoked automatically — review them in Settings after a suspected
  compromise. The two paths differ in three ways:
  - the CLI reset writes no audit row and sends no notice (see below);
  - the CLI must reach the session store (Redis, `REDIS_URL`): it refuses to
    reset the password when the store is unreachable, and rolls the reset
    back and exits non-zero when deleting the sessions or the commit fails,
    so it never reports success while old sessions survive. Its messages
    name the store's host and port and the error type only, never the URL's
    credentials or a statement's parameters;
  - the CLI's "Disable MFA only" (choice 2) changes no credential and revokes
    nothing — sessions, tokens and known devices are kept. After a suspected
    compromise, reset the password (choice 1 or 3).
- **Requiring a second step** (`REQUIRE_MFA_FOR_PASSWORD`, off by default,
  #3162): with `admins` or `all`, an account it covers must use TOTP or a
  passkey after its password. Every browser session is judged on every
  request from the account's current rows: an account in scope without a
  second step reaches only the set-up routes, whichever way it signed in; a
  session opened with the password alone (or before the sign-in method was
  recorded, in 0.203.0) on an account with a second step signs in again. The
  refusal comes from the route (`AUTH-311`, `AUTH-313`, `AUTH-304`), never
  from the session layer, and code that uses another account of the same
  browser session (identity links, adding an account, the provider-link
  callback) judges that account too. Not covered: Google, GitHub and passkey
  sign-ins are not asked for a second step, and API keys, OAuth / MCP grants,
  identity links and providers attached earlier are kept. Until an account in
  scope sets up a second step, its password alone is enough to set one up on
  it; see `docs/deployment.md` for this and the recovery paths.
  `python -m src.cli.sign_in_status` (read-only) lists the accounts a value
  covers, with their API keys, grants, linked accounts and providers, and
  `--check` exits 1 while one of them has no second step.
- **Switching password sign-in off** (`PASSWORD_LOGIN_ENABLED=false`, #3162):
  the password step, both second steps of a password sign-in and the emailed
  password links answer `403 AUTH-312` before any lookup, password check or
  attempt counter; every session opened with a password must sign in again
  (`AUTH-313`); email sign-up is off with it. Passkey, Google and GitHub
  sign-ins are unaffected, and `REQUIRE_MFA_FOR_PASSWORD` has no effect. The
  recovery CLI still writes passwords and asks before it removes the passkeys
  and providers that are the account's only ways in; security notices then
  point at the administrator instead of "Forgot password?".
- **Security-change notification emails** — the account owner is emailed
  (mandatory, no opt-out) when:
  - a password is set, changed or reset with an emailed link;
  - a sign-in method is added (a Google / GitHub identity linked) or removed
    (the password, or an unlinked identity);
  - an OAuth / MCP client is authorized: by browser consent when it grants
    the client something new — the first authorization, a scope the user has
    not granted it before, or a client whose name, redirect URIs or scope
    changed since the user's last grant (an unchanged repeat consent sends
    nothing: the code only reaches the client's registered redirect URI) — and
    by device-flow approval every time (a device code can be phished — an
    attacker starts the flow and gets the victim to approve it);
  - an API key is created or regenerated (including a connector's write key),
    an OAuth client is registered or its secret regenerated — also when a
    workspace admin or owner does it, whom the email then names;
  - a provider sign-in changes the account's email address: the previous
    address is told, and the notices still pending go to it;
  - a browser signs in (password, with or without MFA, Google or GitHub)
    from a device the account has not signed in from before. The browser is
    recognized by a long-lived HttpOnly device cookie; only the keyed HMAC of
    its value is stored, with first/last sign-in times — not the IP address
    or user agent. Those go into the email and, like every notice's details,
    sit in the notice queue (Redis) only while a notice is coalesced or
    retried, at most about eight days. The user agent is not part of the
    match — it is spoofable. An account's first browser
    sign-in ever registers the device silently (so the device the account
    was created from sends nothing); from then on the account stays armed. A
    password reset (emailed link or CLI) forgets every known device but not
    that the account is armed, so the next sign-in from each browser — the attacker's included,
    even when it comes first — is reported. Devices not seen for
    `KNOWN_DEVICE_RETENTION_DAYS` (default 180, at most 365) are forgotten by
    a daily job and reported again on their next sign-in, at most
    `KNOWN_DEVICE_MAX_PER_USER` (default 20) are kept per account, and
    account erasure deletes them. An authenticated password change keeps the
    known devices: it already signs the other browsers out, and forgetting
    them would report every one of the owner's own browsers again. CLI / MCP
    sign-ins (device flow, token endpoint) carry no cookie and are not
    covered;
  - a password sign-in with MFA fails the second factor until the account's
    sign-in budget (5 failures per 5 minutes, shared by the password and the
    second step, whether a code or a passkey) is spent: whoever sent the codes
    or the passkey had the password. Wrong passwords alone send nothing —
    anyone who knows a login ID can send them. The passkey second step
    (#3162) is offered to an account that has MFA and a passkey; it takes its
    attempt from that budget, not from the passkey sign-in counter, and a
    pending step completes once, by either factor.

  Each email lists the UTC time, IP address, user agent and the key or client
  name. A notice about a change a workspace administrator made to a member's
  credentials names the administrator instead and leaves out the IP address
  and user agent, which are the administrator's. It never carries a secret,
  token, key value or action link; the "Wasn't you?" paragraph points to the
  pages that list sign-in methods, API keys and OAuth apps and to "Forgot
  password?". Untrusted names and user agents are normalized and defanged so
  no link survives. The first three occurrences of one event within the
  coalescing window (10 minutes by default) are each sent at once; later ones
  are sent as one follow-up digest. A notice whose send fails is retried
  twice. Emails go only to a verified address — one proven through an emailed
  password link, or one an OAuth provider attested as verified at sign-in (a
  linked provider alone is not enough) — never to `@local` accounts.

  Operator CLI actions (`reset_password`, `create_admin`, ...) run outside the
  API and send no notice. Share keys (read-only, bound to one context) and
  connector resource tokens do not send notices either.

### Authorization (RBAC)

Two-level role-based access control:

- **Workspace level**: Owner > Admin > Member > Viewer
- **Context level**: Owner > Editor > Viewer
- All API routes enforce authentication via FastAPI dependencies
- Workspace and context access validated on every request

### Data Isolation

3-level isolation ensures complete data separation:

1. **Workspace ID** — organization boundary
2. **Context ID** — project/topic boundary
3. **User ID** — personal boundary (for private contexts)

All Qdrant vector searches and PostgreSQL queries include isolation filters.

### Secrets Management

- All secrets loaded from environment variables (never hardcoded)
- API keys encrypted with Fernet (AES-128-CBC + HMAC-SHA256)
- API key plaintext never stored — only SHA-256 hash for lookup
- `.env` files excluded from git via `.gitignore`

### Rate Limiting

- Per-user rate limiting via Redis
- Tier-based limits (configurable per plan)
- Per-endpoint overrides for sensitive routes (auth, API key operations)
- Fail-open design (Redis failure doesn't block requests)

### Input Validation

- All SQL queries use SQLAlchemy ORM or parameterized `text()` — no f-string SQL
- Context names validated against `^[a-z0-9_-]+$`
- Request body validation via Pydantic models
- UUID format validation on all ID parameters

## Security Advisories

### 2026-04-14 — Cross-tenant Resource ingest (fixed in v0.12.0)

**Severity**: Critical (OWASP A01: Broken Access Control / CWE-639: Authorization Bypass Through User-Controlled Key)
**Affected versions**: all versions before v0.12.0 with Resource Ingest enabled (Issue #238 onward).
**Fixed in**: v0.12.0
**Discovered during**: internal design audit (#322 parent epic #321).
**Recommendation**: All self-hosted operators should upgrade to v0.12.0 as soon as possible. See [`docs/resource-foundation-migration.md`](docs/resource-foundation-migration.md) for the step-by-step migration guide.

#### Description

The Resource Ingest API (`POST /api/v1/resources/{resource_id}/events`) authenticated tokens by `(token_hash, resource_id)` only and never verified that the token's creator was a member of the workspace whose Context owned that `resource_id`. Because `contexts.resource_id` had no global uniqueness constraint, two workspaces could legitimately create Contexts with the same `resource_id` string. An authenticated attacker (self-signup + PRO plan) could then:

1. Create a Context in their own workspace with the same `resource_id` as a victim's Context
2. Obtain a Resource Token for that `resource_id` (the existing per-workspace CRUD check allowed this)
3. Send ingest events that the victim's indexer would consume and write into the victim's memory store

#### Remediation (v0.12.0)

1. **Ingest-path workspace boundary**: `verify_resource_token` now enforces `WorkspaceMember.user_id == ResourceToken.created_by AND WorkspaceMember.workspace_id == Context.workspace_id`. Mismatches return 403 and emit a `cross_tenant_ingest_attempt` structured warning log.
2. **Schema-level tenant isolation**: Alembic migration `a96` adds a global partial UNIQUE index `ux_contexts_resource_id_active ON contexts (resource_id) WHERE resource_id IS NOT NULL AND deleted_at IS NULL`. Cross-workspace `resource_id` collisions are now impossible at the database level.
3. **Audit logging**: Structured warnings are emitted for unbound resources, missing token attribution, and membership violations. No raw token material is ever logged — only the integer `token_id` (DB PK), the token's public id (`rtok_…`, since #1008), the workspace UUIDs, and the request's client IP.

#### Upgrade steps for self-hosted operators

1. Before upgrading, run the collision audit query to detect any pre-existing active duplicates that would block the new UNIQUE index. Because the index is global on `resource_id` for active rows, **both same-workspace and cross-workspace duplicates** would abort the migration, so the query must match the index predicate with `COUNT(*) > 1`:
   ```sql
   SELECT resource_id,
          COUNT(*) AS active_count,
          COUNT(DISTINCT workspace_id) AS ws_count
   FROM contexts
   WHERE resource_id IS NOT NULL AND deleted_at IS NULL
   GROUP BY resource_id
   HAVING COUNT(*) > 1;
   ```
2. If rows are returned, resolve each active duplicate (`UPDATE contexts SET resource_id = ... WHERE id = ...`) before upgrading. The `a96` migration will abort if any active duplicates remain.
3. Run `make migrate` (or your standard Alembic upgrade step). `a96` uses `CREATE UNIQUE INDEX CONCURRENTLY` and does not hold a table lock.
4. Restart API containers to pick up the updated `verify_resource_token` dependency.
5. Monitor logs for `cross_tenant_ingest_attempt` warnings — ongoing hits indicate either active exploit attempts or legitimate callers whose token attribution needs review.
