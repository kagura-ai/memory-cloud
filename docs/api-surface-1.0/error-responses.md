# Error Response Shapes — pre-1.0 surface enumeration

> Issue: #622 — pre-1.0 public API surface enumeration and freeze
> Enumerated at commit 20ae959a2c79cacd2cf7922512ad780f540e9c60 (main HEAD, 2026-06-12)

Method: exhaustive `grep -rn "error_code" backend/src --include='*.py'` (all 80 occurrences triaged), full read of `backend/src/utils/exceptions.py`, the exception handlers in `backend/src/api/main.py`, the MCP transport/tool error paths, and a per-file census of raw `raise HTTPException(` sites.

---

## Canonical shape

### 1. REST — structured errors (`MemoryCloudException` family)

Emitted by `memory_cloud_exception_handler` (`backend/src/api/main.py:313-339`) for every `MemoryCloudException` subclass:

```json
{
  "error": "<error_code>",
  "message": "<human-readable message>",
  "details": { "...": "..." }
}
```

| Field | Presence | Description |
|---|---|---|
| `error` | always | Machine-readable error code. Set per exception class; falls back to the exception **class name** if the constructor receives `error_code=None` (`exceptions.py:39`) — no current raise site exercises the fallback, but it is live behavior. ⚠ |
| `message` | always | Human-readable message (`exc.message`). |
| `details` | always (may be `{}`) | The exception's `**details` kwargs. **Exception:** for `AuthorizationError` and `AdminProtectionError` the handler forcibly serializes `details: {}` (CWE-639 defense in depth, `main.py:331`) — the private `reason` attribute is log-only and never serialized. |

HTTP status comes from `exc.status_code` (per-class; see catalogue). Notable headers:

- `DatabaseConnectionError` paths (incl. the `SQLAlchemyError` and connection-error handlers, `main.py:342-403`) add `Retry-After: 5` and return the same 3-field body via `_database_unavailable_response` (wraps `DatabaseConnectionError` → `DB-002`, 503). Since #1980 `details.reason` is always present: `pool_exhausted` (SQLAlchemy `TimeoutError`, a `QueuePool` checkout timeout), `connection_refused` (the connection-error handler), `deadlock` (since #1985: a `DBAPIError` whose driver error carries SQLSTATE `40P01`, i.e. Postgres aborted the transaction to break a lock cycle; safe to retry) or `database_error` (any other `SQLAlchemyError`). The connection-error handler is registered on `ConnectionRefusedError` / `ConnectionResetError` / `ConnectionAbortedError` / `BrokenPipeError` (not base `ConnectionError`).
- The request limits of the REST API (`backend/src/services/request_limits.py`) return the **same 3-field shape**, inline from the middleware for a web session and through the handler for an API key or OAuth access token: `RATE-001` 429 with `Retry-After: 60`; `QUOTA-001` 429 with `Retry-After: 86400`; both with `X-RateLimit-Limit/Remaining/Reset` (the per-minute limit). Since #1644 that inline body merges the exception's own `details` (so the gate annotation and `quota_type` survive) instead of replacing them with `{retry_after}`. One answer is not JSON: for a web session over a limit, `GET` and `POST /api/v1/oauth/authorize` of an additional host profile answer with an HTML page, whatever `Accept` says, with the same status and headers (#3427).
- `SCAN-001` (409, #565: the file's malware scan has not finished) adds `Retry-After: 30` (the exception's `response_headers`, which the handler sends with the body); the same request succeeds once the scan says clean.
- `RES-002` for a held row lock (#3075: `LockBusyError` and its subclass `SyncLockBusyError`) adds `Retry-After: 1`: a row lock taken without waiting was held by another transaction, nothing about the data is wrong, and the same request succeeds once that transaction ends. Status, code and message texts are those the plain `ConflictError` had ("Workspace is being modified; retry the operation", "Synchronization state is changing; retry", "Feed management is changing; retry", "Identity authority is changing; retry", "Account authority is changing; retry", "Workspace membership is changing; retry", "Service authority is changing; retry", "Manual data is changing; retry the preview"). The global handler and the workspace synchronization routes (whose body is only `{"error": "RES-002"}`) send it; the synchronization worker protocol routes do not. A browser script on another origin cannot read the header (CORS exposes no response headers); such a caller repeats on the 409 itself.
- Deprecated `/api/v1/attachments/*` returns the same 3-field shape inline as `RES-004` 410 with RFC 8594 `Sunset` / `Deprecation` / `Link` headers (`backend/src/api/routes/attachments.py:29-54`) — emitted inline precisely because the global handler does not propagate those headers.

**One body adds a fourth key — the files dedup 409 (#1693).** `POST /api/v1/files/reserve` answers a sha256 the workspace already holds (an active or in-flight file) with `DuplicateFileError` (`RES-002`, 409). When that file is in the **same context** as the request — both unbound counts as the same — and its upload has completed (`status` `uploaded`), the body also carries it as a top-level `existing_file`, in the same shape the files API returns for a file (`FileObjectOut`: `id`, `workspace_id`, `context_id`, `filename`, `content_type`, `size_bytes`, `sha256`, `status`, `scan_status` (#565), `created_at`, `uploaded_at`), and the message ends with `; reuse file_id=<id>`:

```json
{
  "error": "RES-002",
  "message": "file with sha256=<sha256> already exists in workspace; reuse file_id=<id>",
  "details": {},
  "existing_file": { "id": "<id>", "workspace_id": "<workspace>", "context_id": null, "filename": "report.pdf", "content_type": "application/pdf", "size_bytes": 1024, "sha256": "<sha256>", "status": "uploaded", "scan_status": "clean", "created_at": "2026-01-01T00:00:00Z", "uploaded_at": "2026-01-01T00:00:05Z" }
}
```

A same-context file whose earlier upload has not completed (`reserved`: the PUT or the confirm failed or is still running) is not handed out, because no bytes are stored behind it yet: the body has no `existing_file`, and the message ends with `; an earlier upload of this file has not completed yet` instead of naming the file. The slot frees once that upload is confirmed, or once the orphan sweeper marks it `failed`. A same-context file the malware scan blocked (#565: `scan_status` `infected`, or `error` while `FILE_SCAN_ENABLED` is on) is not handed out either: no `existing_file`, and the message ends with `; an earlier upload of this file was blocked by the malware scan`. A file whose scan is still `pending` is handed out (same bytes; its download URL answers `SCAN-001` until the scan finishes). A duplicate bound to **another** context gets the plain three-key body, with no `existing_file` and no file id in the message, so a caller cannot learn about a file in a context it cannot read (#1136). Clients return `existing_file` as the upload result instead of failing; both SDKs read it from this top-level key. No other exception adds keys to the body. The MCP `init_file_upload` tool reports the same case as its `conflict` error, whose message carries the same `reuse file_id=<id>` suffix.

> ⚠ Note vs. intent: issues #401/#602/#603/#604 standardized on this `{error, message, details}` shape (confirmed in the #602 PR body: callers read `exc.reason` instead of `exc.detail`; frontend consumes the uniform shape). The shape is **not** `{detail, error_code}` — `detail` is the *non-conforming* FastAPI default, below.

### 2. REST — raw `HTTPException` → canonical via the global handler (since #992 Phase 2)

Since #992 Phase 2 a global `StarletteHTTPException` handler (`api/main.py`) reshapes every raw `raise HTTPException` into the canonical envelope, so the **shape is frozen across the whole surface** even where a semantic code has not yet been assigned:

```json
{ "error": "HTTP-<status>", "message": "<the detail string>", "details": {} }
```

- `error` carries the reserved `HTTP-<status>` placeholder namespace (e.g. `HTTP-404`), distinct from the semantic `AUTH-`/`ADMIN-`/`VAL-`/`REQ-` codes. SDKs route on the shape uniformly today; per-site semantic codes are a post-1.0 improvement.
- `exc.headers` is passed through, so RFC 6750 `WWW-Authenticate: Bearer` challenges survive (`oauth.py`, `auth/dependencies.py`).
- Shape-only: the handler does NOT apply the CWE-639 deny-class `details` strip (a raw `HTTPException` carries no structured `details` — only a string `detail` → `message`). The remaining raw 403 detail strings were audited for forensic leakage in the #992 review; the one cross-workspace existence-oracle smell is tracked in **#1011**.

> **#992 (resolved on the REST surface):** the original census counted **366** raw raise sites. **Phase 1** converted 36 auth-boundary 401/403 route-level sites onto the canonical `MemoryCloudException` family (single-line **and** multi-line forms; `oauth.py:327/341` left raw for their RFC 6750 `WWW-Authenticate` header) and added the 422 `RequestValidationError` handler. **Phase 2** froze the *shape* of the remaining **~296** raw sites in one place via the global `StarletteHTTPException` stopgap handler above — the two-shapes-coexisting problem is gone. Assigning each placeholder `HTTP-<status>` a semantic `NAMESPACE-NNN` code is a gradual post-1.0 improvement, ratchet-guarded by `tests/api/test_raw_httpexception_guard.py` so the raw count cannot grow.

### 3. REST — 422 validation (canonical, since #992 Phase 1)

A `RequestValidationError` handler is registered in `backend/src/api/main.py` (`request_validation_exception_handler`, added in #992 Phase 1). Request-body validation failures now emit the canonical envelope:

```json
{
  "error": "VAL-001",
  "message": "Request validation failed",
  "details": {
    "errors": [
      { "loc": ["body", "field"], "msg": "...", "type": "..." }
    ]
  }
}
```

- HTTP 422, `error: "VAL-001"` — matches the `ValidationError` shape raised from service code, so the two 422 paths now agree.
- The handler projects each pydantic error to a trimmed `{loc, msg, type}` and **drops `input`/`ctx`/`url`** — the rejected payload is never echoed back (CWE-639 / info-disclosure defense for the frozen surface).

### 4. MCP tool errors (in-band, JSON-in-TextContent)

`_error_response` (`backend/src/mcp_server/tools/_helpers.py`) — every MCP tool error is a JSON-RPC **success** whose `CallToolResult` carries `isError: true` (#1622) and a single text item holding:

```json
{ "status": "error", "error": "<code>", "message": "<message>", "...extra fields" }
```

```json
{ "jsonrpc": "2.0", "id": "<request id>",
  "result": { "content": [{ "type": "text", "text": "{\"status\":\"error\",...}" }], "isError": true } }
```

This is the MCP *tool execution error* mechanism: the model gets the envelope and can self-correct, and clients (e.g. hook runners) see the failure without parsing the envelope. Success results carry no `isError` key. Both transports (legacy `initialize` sessions and stateless 2026-07-28) emit the same flag; the helper marks its return value and the transport reads it, so a hand-built `{"status": "error"}` payload in `mcp_server/tools/` fails `tests/mcp_server/test_error_envelopes.py`.

`MemoryCloudException` is caught in tool handlers and its `error_code`/`message`/`details` pass through verbatim (e.g. `backend/src/mcp_server/tools/resource.py:1162-1175`), so REST codes like `CONNECTOR-001` appear unchanged on the MCP surface.

**Unexpected failures (#1684).** The dispatch catch-alls in `execute_tool_call`, the per-tool `except Exception` arms and the transport fallbacks share one vocabulary, `backend/src/mcp_server/tools/_errors.py`:

- a *refusal* (`MemoryCloudException` below 500, a plain `ValueError`, a `PermissionError`) keeps its message under a stable code (`validation_error`, `permission_denied`, `not_found`, `conflict`, `quota_exceeded`, `rate_limit_exceeded`, `feature_not_available`) plus `help`; `AuthorizationError` / `AdminProtectionError` never forward `details`, and a `PermissionError`'s text is never returned. A builtin `ValueError` / `PermissionError` refusal is logged with its text and traceback. The handlers whose catch-all always returned a fixed message (analysis, `api_keys`, `agent_bootstrap`, `secrets`; #1247 — and `get_context_info`) pass `echo_value_error=False`, so a plain `ValueError` there is a server failure;
- anything else is a *server failure*: `error` is the tool's legacy `<tool>_error` code or else the `cause`; the envelope adds `cause` (`timeout` / `service_unavailable` / `internal_error`), `help`, `correlation_id` (the request's W3C trace id when set, else random), `retryable` (true for read-only tools and the repeat-safe writes `recall`, `get_agent_bootstrap` and `secret_register_pubkey`), `retry_after_seconds` (retryable calls, transient causes) and `outcome: "unknown"` (other writes). The exception text, type and traceback are logged (structured `mcp_tool_failed` event) under the `correlation_id` and never returned.

**One log line per error result (#3172).** Every `tools/call` result that leaves the server with `isError: true` — on both authenticated eras and on the anonymous public endpoint — writes one structured `mcp_tool_error` event, at `_tool_call_result` in `backend/src/mcp_server/transport.py`, the one function every result is sent through. So the tool-error counts an MCP client shows can be matched to the server log, also for the paths that log nothing else (`context_id_required`, `invalid_context_id_format`, `context_not_found`, capacity-lock refusals, envelopes a handler builds itself). Fields:

- `tool`: the tool name; `unknown` for a name the registry does not hold (the client chose it).
- `error`: the envelope's `error` code (snake_case, or a REST-family code such as `CONNECTOR-001` that `setup_connector` returns); `unknown` when it cannot be read.
- `argument`: the name of the one argument that failed validation, when the envelope names it (`since`, `filters.created_after`; [#3246](https://github.com/kagura-ai/memory-cloud/issues/3246)); never its value. Left out for errors without a single failing argument.
- `profile`: the tool view the URL selects (`core` when it names none, `full`, `google`, `microsoft`, `write`, `tools` for a `?tools=` allowlist); `public` on the public endpoint; left out when there is no request URL or `?profile=` names no profile.

Level: `info` for errors the caller caused (invalid or missing arguments, not found, refused, over a limit), `warning` for server failures: an envelope with a `cause` or a `correlation_id`, the codes `internal_error`, `timeout`, `service_unavailable`, `server_error`, `db_error`, any `*_unavailable` code, the REST-family codes raised with a 5xx status (`CONNECTOR-002`, `CONNECTOR-003`, `DB-*`, `EXT-*`, `INT-*`, `CFG-*` …), an unreadable code, and an aggregate (`batch_failed`, `partial_rollback`) one of whose items failed that way or was left `not_attempted`. A batch whose items were all refused stays `info`. The line never carries arguments, messages, context or memory ids, or other user data. The lines the error paths already write (`mcp_tool_refused`, `mcp_tool_failed`, `mcp_tool_<tool>_invalid_argument`, `public_mcp_tool_refused`) stay; a success writes no line.

Before #1684 the dispatch catch-alls returned `{"status": "error", "error": "<str(e)>"}` with no `message`. Caller-facing contract and migration notes: `docs/mcp-tools.md` › Errors.

### 5. MCP transport — JSON-RPC protocol errors

Exceptions that escape `execute_tool_call` in `tools/call` map to a JSON-RPC error object (`backend/src/mcp_server/transport.py`), HTTP 200. In practice `execute_tool_call` catches handler exceptions itself and returns them as the in-band envelope above (with `isError: true`), so this path is reached only by transport-level failures:

```json
{
  "jsonrpc": "2.0", "id": "<request id>",
  "error": {
    "code": -32xxx,
    "message": "<fixed sentence from the #1684 vocabulary>",
    "data": { "error": "<code>", "help": "...", "cause": "...", "correlation_id": "...", "retryable": false, "outcome": "unknown" }
  }
}
```

`data` is the vocabulary of §4 (server-failure fields only for server failures). Before #1684 it was `{"exception_type": "<PyClassName>", "details": "<str(e), truncated 500>"}` and the `-32603` message was `Internal error: <str(e)>`; neither the exception's text nor its type is returned any more.

| JSON-RPC code | Trigger | Site |
|---|---|---|
| `-32001` | `cause: timeout` — tool execution timeout (custom) | `handle_streamable_http_post` — `tools/call` fallback |
| `-32002` | `data.error: permission_denied` (`PermissionError`, 401/403 `MemoryCloudException`) — permission denied (custom) | same |
| `-32602` | `data.error: validation_error` (a plain `ValueError`, or a 4xx `MemoryCloudException` with no more specific code) — invalid params (standard) | same |
| `-32603` | anything else — internal error (standard) | same |

Since #1684 the code is derived from the classification in `data`, not the Python type, so the two never disagree: a `ValueError` subclass (a server failure) gets `-32603`, an `httpx` timeout `-32001`.

Requests whose `method` the transport does not implement (anything other than `initialize` / `tools/list` / `tools/call` / `ping` / `server/discover`, e.g. `resources/list`) get a standard `-32601` **Method not found**, also HTTP 200 (the terminal branch of `handle_streamable_http_post`, #1541). Before #1541 this path dereferenced a `session.transport` attribute that no longer existed and was an unconditional HTTP 500.

| JSON-RPC code | Trigger | Site |
|---|---|---|
| `-32601` | unknown / unimplemented request method (standard) | `handle_streamable_http_post` — terminal branch |
| `-32602` | `tools/list` on a URL whose tool profile cannot be served — unknown `?profile=` value, or a `?tools=` allowlist matching no tool (#1601); no `data` | `handle_streamable_http_post` — `tools/list` branch |
| `-32600` | body is not a JSON-RPC object (a scalar, or a batch array on a session that did not negotiate `2025-03-26`), or a message without a string `method` — with or without an `id`, so a malformed id-less envelope is not mistaken for a notification — HTTP **400** (standard) | `handle_streamable_http_post` / `_dispatch_message` — envelope guards |
| `-32600` | on a `2025-03-26` session: an empty batch, a batch of more than 50 messages, or one containing `initialize` — HTTP **400**. Other invalid elements get their own `-32600` inside the answer array (#1740) | `_handle_batch` |

**Origin (#1740).** Before authentication, on both eras and every method, a request whose `Origin` header is present and not allow-listed (`CORS_ORIGINS`, the `FRONTEND_URL` origin, `MCP_ALLOWED_ORIGINS`; `null` never is) gets HTTP **403** with `{"jsonrpc": "2.0", "id": null, "error": {"code": -32600, "message": "Forbidden: the request Origin is not allowed for this MCP server"}}`. A request without `Origin` is not affected.

#### Modern (MCP 2026-07-28) requests — stateless path

The server is dual-era (#1544). The tables above describe the **legacy** half (`initialize` handshake, `Mcp-Session-Id`). A request that carries per-request `params._meta["io.modelcontextprotocol/protocolVersion"]` — and every `server/discover`, even a bare probe — is served statelessly by `handle_stateless_post` (`backend/src/mcp_server/transport_stateless.py`) — no session is minted, required, or echoed — and follows the 2026-07-28 error contract instead:

| HTTP | JSON-RPC code | Trigger |
|---|---|---|
| 400 | `-32600` | message without a string `method`, or a request `id` that is not a string / integer |
| 400 | `-32602` | `_meta.protocolVersion` not a string, `_meta.clientCapabilities` present but not an object; `tools/call` without a string `name`, or with `arguments` that is neither an object nor `null` (an explicit `null` is treated as omitted, like the reference SDK) |
| 400 | `-32602` | `tools/list` on a URL whose tool profile cannot be served — unknown `?profile=` value, or a `?tools=` allowlist matching no tool (#1601). The legacy path keeps HTTP **200** for the same code |
| 400 | `-32020` **HeaderMismatch** | `MCP-Protocol-Version`, `Mcp-Method` or (for `tools/call`) `Mcp-Name` header present but undecodable or different from the body value (`Mcp-Name` is Base64-sentinel-decoded first), or absent (#1740; not for `server/discover`, and not with `MCP_REQUIRE_MIRRORED_HEADERS=false`) |
| 400 | `-32022` **UnsupportedProtocolVersion** | requested version is not a modern revision this server serves — settled before every other rule; `data` = `{ "supported": [...], "requested": "..." }`. `supported` lists the legacy revisions too — they are reachable through `initialize` |
| 404 | `-32601` | unknown / unimplemented method (`resources/*`, `prompts/*`, `subscriptions/listen`, …). The legacy path keeps HTTP **200** for the same code |
| 200 | `-32602` | an exception escaping `execute_tool_call` that the #1684 vocabulary classifies as `validation_error` (a plain `ValueError`, or a 4xx `MemoryCloudException` with no more specific code) |
| 200 | `-32603` | any other exception escaping `execute_tool_call`. `message` and `data` come from the #1684 vocabulary (§4, §5) — the exception text is logged, not returned. The legacy-range `-32001` / `-32002` are **not** used on this path |

**Mirrored headers.** The spec makes the mirrored headers MUSTs, and since #1740 an absent one is answered `400` `-32020` like a contradicting one. `MCP_REQUIRE_MIRRORED_HEADERS=false` restores the earlier leniency: the request is served and a warning naming the gaps is logged; a contradicting header is still rejected. `server/discover` is exempt either way — it is the probe a client sends before it knows what to mirror. An absent `_meta.clientCapabilities` (body metadata nothing here relies on) stays tolerated and logged. The `MCP-Protocol-Version` header is not an era signal (legacy session clients send it too).

**Client session id (#2122).** `params._meta["ai.kagura/sessionId"]` on a `tools/call` and the `Kagura-Session-Id` header (either era) are optional and never produce an error: a value outside 1-128 characters of `[A-Za-z0-9._-]` is dropped and logged, and the call is served without it. They are not mirrored headers.

Successful results carry `resultType: "complete"` and `_meta["io.modelcontextprotocol/serverInfo"]`; `server/discover` and `tools/list` additionally carry the `ttlMs` / `cacheScope` caching hints.

⚠ The application `error_code` does **not** pass through this path — a `MemoryCloudException` falls into the `-32603` bucket and `data.error` carries its #1684 vocabulary code. (In practice `execute_tool_call` catches it first, path 4 above.)

### 6. MCP transport — OAuth 401 challenge (RFC 6750)

Auth failure before dispatch (`transport.py:531-580`): HTTP 401, body `{"error": "<code>", "error_description": "<text>"}` plus a `WWW-Authenticate: Bearer realm=..., error=..., error_description=..., resource_metadata=...` header. Codes are deliberately restricted to the RFC 6750 §3.1 vocabulary — internal `AUTH-xxx` codes must NOT leak into the challenge:

| Code | Trigger | Site |
|---|---|---|
| `invalid_request` | missing/malformed Bearer credentials (default) | `transport.py:543` |
| `invalid_token` | `TokenExpiredError` / `TokenRevokedError` / `InvalidTokenError` | `transport.py:547` |

**Too many requests (#3428).** The MCP endpoint of an additional host profile answers a request over its limits with HTTP **429**, `Retry-After: 60`, no `WWW-Authenticate` and the body `{"error": "rate_limit_exceeded", "error_description": "Too many requests. Retry after 60 seconds."}`, which is neither the REST shape nor a JSON-RPC error. The `X-RateLimit-*` headers are sent only when the account is over the requests per minute of its plan. The endpoint of the default host does not send this answer.

---

## Error code catalogue

**Total: 110 distinct error code values** in the tables A to E below. The six JSON-RPC numeric codes are counted; `invalid_token` is one value and stands in two tables (three emitting classes plus the RFC 6750 path).

### A. `MemoryCloudException` hierarchy (REST canonical shape) — `backend/src/utils/exceptions.py`

| Code | Exception class (file:line of code assignment) | HTTP | Meaning |
|---|---|---|---|
| `AUTH-001` | `AuthenticationError` — exceptions.py:54 | 401 | Authentication failed (generic). |
| `AUTH-002` | `InvalidCredentialsError` — exceptions.py:64 | 401 | Invalid credentials. |
| `AUTH-003` | `TokenExpiredError` — exceptions.py:71 | 401 | Token expired. |
| `AUTH-101` | `AuthorizationError` — exceptions.py:92 | 403 | Insufficient permissions (uniform message; `details` always stripped, CWE-639). |
| `AUTH-301` | `PasswordLinkInvalidError` — exceptions.py | 400 | Password reset / set-up link unknown, expired, used, or sent to a previous address (one message for every cause, #1678). |
| `AUTH-302` | `CurrentPasswordMismatchError` — exceptions.py | 403 | Current password re-entered to change / remove it is wrong (403, not 401: the session is valid, #1678). |
| `AUTH-303` | `PasswordSetupNotAllowedError` — exceptions.py | 400 | No set-a-password link for a local CLI (`@local`) account (#1678). |
| `AUTH-304` | `MemoryCloudException` — api/routes/password.py, mfa_settings.py, auth/sign_in_policy.py; `HostProfileAccessUnavailableError` — exceptions.py | 503 | The account's browser sessions could not be revoked (Redis); the password reset / set-up / change / removal was rolled back — retry (#1678). Also: the session store is unavailable to the TOTP set-up, or, with `REQUIRE_MFA_FOR_PASSWORD` on, the sign-in policy could not read the account (a request that needs the session user, or a second step being set up); nothing was done — retry (#3162). Also: while `HOST_PROFILES` lists a host profile, the check whether the account may use the host of the request could not be read; no session was written — retry (#3388). In the second step of a password sign-in the code can be used by then: sign in from the start. |
| `AUTH-305` | `IdentityLinkSignInRequiredError` — exceptions.py | 403 | An identity link needs both accounts proved on this browser within the last 10 minutes — a password sign-in, or a Google sign-in with a recent `auth_time` (GitHub only with `IDENTITY_LINK_ALLOW_OAUTH_SIGNIN_PROOF`); prove them again and retry (#1803, #1818). |
| `AUTH-306` | `UnlinkedProviderSignInError` — exceptions.py | 401 | A Google / GitHub identity with no `user_oauth_providers` row (the account removed that sign-in method) may not sign in. Raised inside the OAuth callbacks only, which redirect to `/login?error=provider_unlinked` with no session; never a JSON response. |
| `AUTH-308` | `SignupNotAllowedError` — exceptions.py | 403 | `POST /auth/signup/email/complete`: the sign-up controls, run again when the account would be created, refused it (the beta invite was used, revoked or expired since the link was sent, registration closed, or the workspace invitation is gone). The link is spent (#1734). |
| `AUTH-309` | `SignupAccountExistsError` — exceptions.py | 409 | `POST /auth/signup/email/complete`: the address already has an account (created after the link was sent). The link is spent; sign in or reset the password (#1734). |
| `AUTH-310` | `ProviderLinkWrongBrowserError` — exceptions.py | 403 | `POST /auth/link-confirm/complete`: the emailed provider link confirmation was opened in another browser than the one that started the provider sign-in. Nothing was connected and the link stays usable in that browser (#2786). |
| `AUTH-311` | `MfaEnrolmentRequiredError` — exceptions.py | 403 | `REQUIRE_MFA_FOR_PASSWORD` covers the account and it has no second step (TOTP or a passkey): the session reaches only the set-up routes until one is set up; `GET /auth/me` reports `mfa_enrolment_required` (#3162). |
| `AUTH-312` | `PasswordLoginDisabledError` — exceptions.py | 403 | `PASSWORD_LOGIN_ENABLED=false`: `POST /auth/login`, `POST /auth/mfa/verify`, `POST /auth/passkeys/mfa/options` and `/mfa/verify`, `POST /auth/password/reset-request`, `/reset`, `/setup`, and `POST /me/password/setup-request` are refused before any lookup, password check or attempt counter. Also `POST /auth/profile-start/preview` and `/confirm` (#3401), on a host profile with a Google client only for the ticket of a password sign-in. Sign in with a passkey, Google or GitHub (#3162). |
| `AUTH-313` | `SignInAgainRequiredError` — exceptions.py | 401 | `REQUIRE_MFA_FOR_PASSWORD` covers the account, it has a second step, and this session was opened with the password alone (or before the sign-in method was recorded): sign in again with the second step. Also a session opened with the password alone that tries to add a second step to an account that already has one. Also, with `PASSWORD_LOGIN_ENABLED=false`, every session opened with a password (or, before the sign-in method was recorded, on an account that has one). The browser session is kept; other accounts it holds are not affected (#3162). |
| `AUTH-314` | `TurnstileVerificationError` — exceptions.py | 403 | Only while Turnstile is on (#3243; both keys set and `TURNSTILE_ENABLED` not `false`): `POST /auth/login`, `POST /auth/password/reset-request` and `POST /auth/signup/email/request` without a `turnstile_token` that siteverify accepts for that form's action (`login`, `password_reset`, `email_signup`) and a hostname in `TURNSTILE_HOSTNAMES`. Also when siteverify cannot be reached (fail closed). Raised after the route's own rate limit and before its work; not a failed password attempt. No client address is counted on `POST /auth/login`: its refusals never turn into a 429. The web UI resets the widget and asks again. |
| `AUTH-315` | `HostProfileAccessRefusedError` — exceptions.py | 403 | Only while `HOST_PROFILES` lists a host profile (#3388): the account may not use the host the request came in on (`POST /invitations/accept`: the default host), or that host offers no email sign-up. One fixed message for every cause; it names no account, host or profile and does not say whether an account exists. Returned only after the credential of the path was accepted; `POST /auth/signup/email/request` carries none and answers by the settings of the host alone. A profile is enabled only [outside production](../deployment.md#trying-a-host-profile-outside-production-issue-3421); no other deployment returns it. |
| `AUTH-316` | `ProfileStartTicketError` — exceptions.py | 400 | The confirmation of a host profile start cannot be completed (#3401): no confirmation is pending for this browser, it was used or has expired, it belongs to another host profile, the account changed since it signed in, or the account cannot start the profile any more (or has already started it), or the ticket is of a Google sign-in the profile does not offer any more. One fixed message for every cause; no access row, acceptance or session was written (an account that is no longer allowed leaves one `sign_in_failed` record). Sign in again. Answered on an additional host profile only, which is enabled only [outside production](../deployment.md#trying-a-host-profile-outside-production-issue-3421). |
| `AUTH-317` | `ProfileStartTermsError` — exceptions.py | 409 | The terms version sent with the confirmation of a host profile start is not the current one of that profile (#3401). The pending confirmation is kept: reload and confirm again. Answered on an additional host profile only, which is enabled only [outside production](../deployment.md#trying-a-host-profile-outside-production-issue-3421). |
| `AUTH-201` | `APIKeyError` — exceptions.py:129 | 401 | Invalid or missing API key. |
| `AUTH-202` | `APIKeyRevokedError` — exceptions.py:139 | 401 | API key revoked. |
| `AUTH-203` | `APIKeyExpiredError` — exceptions.py:146 | 401 | API key expired. |
| `AUTH-204` | `ConnectorKeyScopeError` — exceptions.py | 403 | #2929: a connector key (linked to a connector, or named `connector:…`) on a REST route that authenticates an API key: no REST route accepts one, and a refused key is never tried as a browser session. The public context routes (`/api/v1/public/{context_id}/search`, `/info`) accept only public-bound keys and answer their own 403 `AUTH-101` instead. Message "This credential is not accepted on this route"; `details` is empty. On MCP the same code is the `error_code` of a `permission_denied` tool result for a tool outside the connector worker's tools ([mcp-tools.md › Connector keys](../mcp-tools.md#connector-keys)). Not raised under `CONNECTOR_KEY_SCOPE=log`. |
| `ADMIN-001` | `AdminProtectionError` — exceptions.py:117 | 403 | System-admin invariant blocks operation (initial/last admin); `details` always stripped. |
| `SYSADMIN-001` | `SystemAdminNotConfiguredError` — exceptions.py | 503 | #2767: `SYSTEM_ADMIN_MODE=service` and `SYSTEM_ADMIN_SERVICE_TOKEN` is empty; every system-admin route fails closed. |
| `SYSADMIN-002` | `SystemAdminCredentialError` (an `AuthenticationError`) — exceptions.py | 401 | #2767: in `service` mode the bearer credential is missing, uses another scheme, or is wrong (one message for all). Sends `WWW-Authenticate: Bearer`. A session cookie alone gets it too. |
| `SYSADMIN-003` | `OperatorEmailInvalidError` (a `BadRequestError`) — exceptions.py | 400 | #2767: `X-Operator-Email` missing, repeated, or not a plain ASCII address (local part `[a-z0-9._+-]`, at most 246 characters). Checked only after the credential passed; the value is never echoed. |
| `SYSADMIN-004` | `OperatorPrincipalNotSupportedError` — exceptions.py | 403 | #2767: a service operator called a route that acts on the caller's own account (sleep run, undo-merge, the deprecated `GET /admin/memory-health`) or applied `POST /admin/contexts/recover` (`dry_run=false`). |
| `SYSADMIN-005` | `ActingAdminGoneError` (an `AuthenticationError`) — exceptions.py | 401 | #3198: the acting admin's account no longer exists (erased or deleted after `require_admin` let the request in). Raised by every admin write that records its actor, before it writes; a write that meets the erasure while it runs waits for it first. The force-transfer routes raise the same class with `WS-OWNER-003` (#3176). Never for an operator principal. |
| `RES-001` | `NotFoundException` — exceptions.py:159 | 404 | Resource not found. On an additional host profile also the answer of every read of a person's own data while the account has no live workspace there (`Workspace not found`). |
| `RES-002` | `ConflictError` — exceptions.py:188; `DuplicateFileError`, `ConnectorTeamConnectedHereError`, `ConnectorTeamConnectedElsewhereError`, `LockBusyError`, `SyncLockBusyError` (subclasses) | 409 | Resource conflict. `DuplicateFileError` is the files dedup on `POST /files/reserve`: for a same-context `uploaded` duplicate the body adds a top-level `existing_file` (see [the note above](#1-rest--structured-errors-memorycloudexception-family), #1693). The two connector-team subclasses (#1753) add `details.reason`: `connector_team_connected_here` (with `connector_id`, `display_name` of the caller's own connector) or `connector_team_connected_elsewhere` (no other details — nothing about the other workspace). `WorkspaceSlotsBusyError` (#2918, experimental) adds `details.reason: "workspace_slots_busy"`: another change to the same owner's workspace slots is in progress; retry the same request (nothing was committed). `LockBusyError` / `SyncLockBusyError` (#3075) are the refusals for a held row lock: same body, plus `Retry-After: 1` (see "Notable headers" above). `SupersedeEdgeConflictError` (#2308/#2600) adds `details.reason: "edge_exists"` and `existing_edge`; `SupersedeTargetError` (#3210, an accept of a supersede suggestion on `PATCH /memory/{id}`) adds `details.reason: "target_superseded"` (another live memory already supersedes the candidate) with `target_superseded_by` when the caller may see that memory (or `already_current: true` instead when the memory itself heads that chain), or `"supersede_target_busy"` (another request holds the candidate) with `Retry-After: 1`; nothing was written either way. |
| `RES-003` | `MemoryGoneError` — exceptions.py:174; `BetaInviteGoneError` — exceptions.py:595 | 410 | Resource soft-deleted (distinct from 404 so clients stop retrying). Since #1581 also a closed-beta invite link that existed but is expired or already redeemed (`GET /beta-invites/{token}/preview`) — one message for both reasons. |
| `RES-004` | *(no class — inline `JSONResponse`)* — api/routes/attachments.py:30 | 410 | Deprecated `/api/v1/attachments/*` retired; carries Sunset/Deprecation/Link headers. |
| `VAL-001` | `ValidationError` — exceptions.py:195 | 422 | Service-layer validation error (shape/format). On an additional host profile also a measurement series without `unit` or `unit_mode=unitless`. ⚠ Coexists with the non-conforming FastAPI 422. Since #1644 the shared-context refusal is **no longer** here — it moved to `FEAT-001` at 403, matching what the REST route already answered for the same condition. The managed-LLM refusal stays `VAL-001`/422 and gains a [gate annotation](#gate-refusals-1644) (`plan` when the deployment has a managed model, `deployment` when it has none). |
| `REQ-001` | `BadRequestError` (default) — exceptions.py:217 | 400 | State-precondition failure (call sites may override the code, e.g. `REQ-101`/`REQ-102`). |
| `MEDIA-001` | `UnsupportedMediaTypeError` — exceptions.py:254 | 415 | Content-Type not in allow-list; `details.allowed` lists accepted types. |
| `SCAN-001` | `FileScanPendingError` — exceptions.py | 409 | #565: `GET /files/{file_id}/download-url` while `FILE_SCAN_ENABLED` is on and the file's malware scan has not finished (`scan_status` `pending`; also a `clean` file whose stored object changed since the scan, without checksum binding). Message "This file is still being checked for malware. Try again shortly."; `Retry-After: 30`; `details` `{file_id, scan_status: "pending"}`. Raised only after the access checks (a caller who cannot read the file gets the 404). MCP: `file_scan_pending` with `retry_after_seconds`. |
| `SCAN-002` | `FileBlockedError` — exceptions.py | 409 | #565: the malware scan blocked the file: `scan_status` `infected` (refused whatever the switch says) or `error` (the scanner could not check it; refused while `FILE_SCAN_ENABLED` is on). Message "This file cannot be downloaded: the malware scan blocked it."; `details` `{file_id, scan_status}`; no `Retry-After`; the finding's name is never in the body. Raised only after the access checks. MCP: `file_blocked`. |
| `BONUS-001` | `InsufficientReasonError` — exceptions.py:283 | 400 | Slot-bonus shrink below owned count requires a reason. |
| `BONUS-002` | `BonusBelowZeroError` — exceptions.py:301 | 400 | Resulting workspace_slot_bonus would be negative. |
| `RATE-001` | `RateLimitError` — exceptions.py:318; also the per-minute request limit (services/request_limits.py) | 429 | Per-minute rate limit exceeded; `Retry-After` + `X-RateLimit-*` headers on the request limits. |
| `QUOTA-001` | `QuotaExceededError` — exceptions.py:339; also the daily API quotas (services/request_limits.py) | 429 (**403** on two caps) | Quota exceeded; `Retry-After: 86400` on the daily API quotas. Since #1644 every **typed** instance — one whose `quota_type` is in the [frozen vocabulary](#quota_type-vocabulary-frozen) — carries the [quota gate block](#gate-refusals-1644) (`gate: "quota"`, `quota_type`, and `current`/`limit` where counts exist). An untyped `QUOTA-001` (the 1 MB memory-size guard, a missing workspace) is not a plan quota and carries **no** `gate`; the total memory cap is typed (`quota_type: "memories"`) since #3022 — see [Not every `QUOTA-001` is a gate](#not-every-quota-001-is-a-gate). ⚠ Two caps answer **403**, not 429, because they always have and clients branch on it: the resource-token cap (`POST /resource-tokens`) and — under its own `CONNECTOR-001` code — the connector seat cap. `QuotaExceededError` takes a `status_code` kwarg for exactly those two; everything else uses the 429 default. |
| `QUOTA-002` | `EmbeddingSpendCapExceeded` — exceptions.py:383 | 429 | BYOK embedding spend cap reached (`details.period` = daily/monthly). Carries `gate: "quota"` and `quota_type` (`embedding_spend_daily` / `embedding_spend_monthly`) but **no** `current`/`limit`: the cap is USD, and the canonical count pair is integers. `cap_usd` / `current_usd` remain the numbers to render. |
| `FEAT-001` | `FeatureNotAvailableError` — exceptions.py:602 | 403 | Feature not available on current plan tier. Since #1551 also the "may create" refusal for XL-only features — `POST /resource-tokens` (`details.feature="resources"`), connector provisioning (`"connectors"`, REST and MCP `setup_connector`, where MCP surfaces it under `plan_required` with `required_plan`), `PUT /contexts/{id}` with `is_public=true` and the bound public API-key mint (`"public_contexts"`). The message names the current plan (`feature_denied_message`); the minimum tier is in `required_plan`. Existing objects on lower tiers are never refused (block-new-only). Since #1644 it also covers `team_invitations` (`POST /invitations`, previously a raw `HTTPException(403)`), `shared_contexts` (previously `VAL-001`/422 on the service path), `sleep_mode`, `managed_embeddings` (previously `CFG-001`/500) and `managed_llm`; every instance carries the [feature gate block](#gate-refusals-1644), and `details.gate` distinguishes a **plan** refusal from an **allowlist** (rollout kill switch) or **deployment** (operator switch) refusal — the three used to be wire-identical. |
| `CAPACITY-001` | `CapacityLockedError` — exceptions.py | 403 | Capacity-over lock (#1941): a Free workspace whose entitlement came from the billing service holds more memories or file bytes than Free allows. Search and saving (recall, reference, explore, pinned loads, remember, memory edits, uploads, context creation) are refused until it is cleaned up or re-subscribed; listing, deleting, export and guardrails stay allowed. Carries the [capacity gate block](#capacity-001-403--capacity-gate-1941). On MCP the envelope code is `capacity_locked`. |
| `DB-001` | `DatabaseError` — exceptions.py:406 | 500 | Database operation failed. |
| `DB-002` | `DatabaseConnectionError` — exceptions.py:416; also via `SQLAlchemyError`/connection-error handlers (api/main.py:342-403) | 503 | DB unavailable; `Retry-After: 5`. Since #1980 the handler path always sets `details.reason`: `pool_exhausted` (connection pool checkout timed out), `connection_refused` (DB did not accept the connection), `deadlock` (#1985: the transaction was a deadlock victim, SQLSTATE `40P01`; retry) or `database_error` (any other SQLAlchemy failure). Code, status, message and header are unchanged. The reads of a person's own data on an additional host profile answer it for every database error; on the default host some of these routes answer `HTTP-500`. |
| `EXT-001` | `ExternalServiceError` (default) — exceptions.py:426; inherited by `QdrantError` (exceptions.py:434-438) and direct raises in storage/factory.py:47,65, storage/r2.py:102 | 502 | Generic external-service error. ⚠ Qdrant has no dedicated code; `EXT-101` is an unexplained gap before Redis's `EXT-102`. |
| `EXT-102` | `RedisError` — exceptions.py:445 | 502 | Redis service error. |
| `EXT-201` | `OpenAIError` — exceptions.py:452 | 502 | OpenAI API error (direct, non-fallback-chain). |
| `EXT-202` | `CohereError` — exceptions.py:459 | 502 | Cohere API error. |
| `EXT-203` | `VoyageError` — exceptions.py:469 | 502 | Voyage AI reranker error. |
| `EXT-204` | `StripeError` — exceptions.py:482 | 502 | Stripe API unexpected-shape error. |
| `EXT-205` | `EmailDispatchError` — exceptions.py:511 (status overridden to 503 at :515) | 503 | Email-provider dispatch failed; retriable. |
| `invalid_token` | `TokenRevokedError` — exceptions.py:526; `InvalidTokenError` — exceptions.py:535; RFC 6750 challenge — mcp_server/transport.py:547 | 401 | OAuth2 token revoked/invalid. ⚠ RFC 6750-mandated lowercase vocabulary, intentionally outside the `NAMESPACE-NNN` convention; on the REST path it surfaces in the canonical body as `"error": "invalid_token"`. |
| `CFG-001` | `ConfigurationError` — exceptions.py:546 | 500 | Server configuration error. Since #1644 this **no longer** includes the managed-embeddings plan refusal ("add a BYOK key, self-host a model, or upgrade"): a refusal that can never succeed on retry does not belong in the server-error class, so it answers `FEAT-001` at 403. A genuinely missing credential is still `CFG-001`. |
| `CFG-002` | `ConfigReadOnlyError` — exceptions.py:206 | 409 | #1580: `PUT /config/{key}` / `POST /config/batch` always refuse — every key is env-backed (set via environment, applied on restart/redeploy) and nothing reads a stored override. `details.keys` lists the refused keys; a batch is refused as a whole. |
| `INT-001` | `InternalError` — exceptions.py:553 | 500 | Internal server error (structured). |
| `ERASURE-001` | `ErasureRequestNotFoundError` — exceptions.py:564 | 404 | No erasure request found. |
| `ERASURE-002` | `ErasureTokenInvalidError` — exceptions.py:571 | 400 | Erasure confirmation token missing/expired/mismatched. |
| `ERASURE-003` | `ErasureForbiddenError` — exceptions.py:583 | 403 | Erasure not permitted (e.g. password mismatch). |
| `ERASURE-004` | `InitialAdminCannotBeErasedError` — exceptions.py:598 | 403 | Initial system admin is a protected account. |
| `ERASURE-005` | `WorkspaceTransferRequiredError` — exceptions.py:617 | 409 | Must transfer workspace ownership before erasure. |
| `ERASURE-006` | `ErasureAlreadyInProgressError` — exceptions.py:630 | 409 | Erasure request already pending/in progress. Since #2282 also `DELETE /me/account/erasure-request` when the hourly sweep claimed the request between the read and the cancel (compare-and-set on its status); `details.existing_status` names the request's current status and the erasure runs. |
| `ERASURE-007` | `ErasureRetryScheduledError` — exceptions.py:1409 | 503 | #2282: the vector-store delete (the erasure's first step) failed; nothing was erased in Postgres and the request is back in `cooling_off`, run again by the first hourly sweep after `details.scheduled_for`; the subject cannot cancel it. #2418: also when the workspace or Postgres step met a row lock another operation holds (`error_class` `LockNotAvailable` or `DeadlockDetected`; the step is rolled back), on the same attempt budget. Only `POST /admin/users/{id}/erase` returns it (it runs the erasure inline). `details`: `request_id`, `attempt`, `max_attempts`, `scheduled_for`, `error_class`. After the last attempt the request is `failed` and the call answers the vector store's own error (or 409 `RES-002` for a lock conflict). |
| `BILLING-005` | `BillingContractActiveError` — exceptions.py:1177 | 409 | #1940: a paid subscription is still running (including a scheduled cancellation). Refuses `DELETE /workspaces/{id}` on that workspace, and `POST /me/account/erasure-request` / `erasure-confirm` while the user owns one; a self-service erasure that reaches the sweep in that state ends `failed`. `details.workspace_ids` lists the workspaces. Deletable once billing has pushed the workspace back to Free. |
| `SLOT-001` | `WorkspaceSlotSuspendedError` — exceptions.py | 403 | #2918 (**experimental**): the workspace is suspended because its owner owns more workspaces than their allowance (a subscription ended, or an admin lowered a plan or the slot bonus); its data is kept. Only while `WORKSPACE_SLOT_SUSPENSION=enforce`. Carries the [workspace slot gate block](#slot-001-403--workspace-slot-gate-2918). On MCP the envelope code is `workspace_suspended`. |
| `SLOT-002` | `WorkspaceSlotsFullError` — exceptions.py | 409 | #2918 (**experimental**): `PUT /me/workspace-slots/selection` names a suspended workspace while workspaces with a paid subscription hold every active slot, so no swap can make room. No `gate`. `details`: `cap`, `active_slots`, `active_count`, `contracted_count`, `next_tier`, `cap_on_next_tier` (both null on the top tier), `unmet` (the selected ids that stay suspended). |
| `SLOT-003` | `WorkspaceSlotVersionConflictError` — exceptions.py | 409 | #2918 (**experimental**): `PUT /me/workspace-slots/selection` with an `expected_version` other than the current one; nothing was saved. No `gate`. `details`: `expected_version`, `current_version`. Read the state again and resubmit. |
| `SLOT-004` | `WorkspaceSlotTransferRefusedError` — exceptions.py | 409 | #2918 (**experimental**): a voluntary ownership transfer while slot suspension is enforced, and the new owner has no free workspace slot: their allowance after the transfer (counting the incoming workspace's tier and contract) is not above the number of workspaces they have active now. Their saved selection plays no part, and a workspace under a billing contract into a full account is refused too. No `details`: nothing about the recipient's workspaces is disclosed. |
| `WS-KIND-001` | `WorkspaceKindRestrictedError` — exceptions.py | 409 | The operation is not available in a workspace of a host profile, whoever calls. `details.reason` is `workspace_kind`; `details.action` names the operation. Repeating the request gives the same answer. On MCP the envelope code is `conflict`. |
| `WS-KIND-002` | `FixedSettingError` — exceptions.py | 409 | The request would change a context setting whose value is fixed in a workspace of a host profile. `details.reason` is `fixed_setting`; `details.setting` is the first refused setting, `details.settings` all of them. Nothing was changed. On MCP the envelope code is `conflict`. |
| `BYOK-001` | `KeyKindNotAcceptedError` — exceptions.py | 403 | #3393: storing, replacing or enabling an external API key of a provider whose kinds the deployment does not accept (`BYOK_KEY_KINDS`). Nothing was changed. `details.gate` is `deployment`; `details.provider` is the key's provider, `details.accepted_kinds` the accepted kinds (`llm`, `embedding`, `reranker`). |
| `BYOK-002` | `RerankerKeyNoticeRequiredError` — exceptions.py | 422 | #3393: storing, replacing or enabling a Voyage AI or Cohere key without the current version of the provider's notice in `acknowledged_notice_version`. Nothing was changed. `details.reason` is `missing` or `outdated`; `details.provider`; `details.notice_version` is the version to show and send. |
| `BETA-INVITE-001` | `BetaInviteQuotaExceededError` — exceptions.py:552 | 409 | #1581: `POST /beta-invites` at the per-user cap. Since #1595 also `POST /beta-invites/{id}/reissue` of an `expired` invite at the cap (the invite is left untouched). `details.reason` = `"quota_exceeded"` (stable discriminator), `details.quota` = the cap. |
| `BETA-INVITE-002` | `BetaInviteAlreadyRedeemedError` — exceptions.py:565 | 409 | #1581: `DELETE /beta-invites/{id}` — and since #1595 `POST /beta-invites/{id}/reissue` — on an invite that was already used. `details.reason` = `"already_redeemed"`. |
| `BETA-INVITE-003` | `BetaInviteAlreadyRevokedError` — exceptions.py:579 | 409 | #1595: `POST /beta-invites/{id}/reissue` on an invite that was already revoked (including the second request of a double-click — nothing is minted). `DELETE` stays idempotent and never emits it. `details.reason` = `"already_revoked"`. |
| `REFERRAL-001` | `ReferralCodeInvalidError`, `ReferralCapReachedError` — exceptions.py | 400 | #1470: `POST /referrals/redeem` with an unknown code, or one whose owner has no referral left. One code and one message for both, so that probing cannot tell that a code exists. |
| `REFERRAL-002` | `ReferralSelfError` — exceptions.py | 400 | #1470: `POST /referrals/redeem` with the caller's own code. |
| `REFERRAL-003` | `ReferralAlreadyRedeemedError` — exceptions.py | 400 | #1470: the caller already redeemed a code, revoked or not. |
| `REFERRAL-004` | `ReferralWindowClosedError` — exceptions.py | 400 | #1470: the caller signed up longer ago than the redeem window. `details.window_hours`. |
| `MCPNOTICE-001` | `McpNoticeTextRejectedError` — exceptions.py:673 | 422 | #2762: `POST /admin/mcp-notices` with a text the notice sanitiser refuses. `details.reason`: `empty`, `too_long`, `too_many_bytes`, `control_or_format_char`, `invisible_char`, `markup_char` or `link`. The text is never echoed. |
| `MCPNOTICE-002` | `McpNoticeWindowInvalidError` — exceptions.py:692 | 422 | #2762: the notice's window is refused. `details.reason`: `ends_before_start`, `already_expired`, `too_long` (more than 30 days), `starts_too_far_ahead` (more than 90 days) or `starts_in_the_past` (more than 60 seconds back). |
| `MCPNOTICE-003` | `McpNoticeActiveLimitError` — exceptions.py:706 | 409 | #2762: 3 notices are already live or scheduled. `details.limit`. |
| `MCPNOTICE-004` | `McpNoticeNotFoundError` — exceptions.py:721 | 404 | #2762: `POST /admin/mcp-notices/{notice_id}/withdraw` with an unknown id. |
| `MCPNOTICE-005` | `McpNoticesNotOfferedError` — exceptions.py:730 | 409 | #2762, #3324: `PUT /me/mcp-notices` turning notices on, or `POST /me/mcp-notices/prompt` with `yes`, while `MCP_NOTICES_ENABLED` is off. Turning them off always works and is never refused by the per-user limit (only requests that turn them on count toward its 20 an hour). |
| `MCPNOTICE-006` | `McpNoticeWordingStaleError` — exceptions.py:743 | 409 | #2762, #3324: `PUT /me/mcp-notices` turning notices on, or `POST /me/mcp-notices/prompt` with `yes`, with a `wording_version` other than the current one; reload the page. |
| `MCPNOTICE-007` | `McpNoticeDailyLimitError` — exceptions.py:757 | 409 | #2762: 5 notices were already created in the last 24 hours (withdrawn ones count). `details.limit`. |
| `RESET-001` | `DailyLimitResetRefusedError` — exceptions.py | 409 | #3260: a daily creation limit reset cannot be used now. `details.reason`: `not_offered`, `window_ended` (`details.expires_at`), `none_left` (`details.resets_left`), `not_at_limit` or `over_limit` (both with `details.used_today`, `details.limit`), `memory_limit_reached` (`details.memory_count`, `details.memory_limit`). |
| `ANNOUNCE-001` | `AnnouncementEmailsNotOfferedError` — exceptions.py | 409 | #3264: `POST /me/announcement-emails/prompt` with `yes` while `ANNOUNCEMENT_EMAILS_ENABLED` is off. `no` and `dismissed` are never refused. |
| `ANNOUNCE-002` | `AnnouncementEmailsWordingStaleError` — exceptions.py | 409 | #3264: `POST /me/announcement-emails/prompt` with `yes` and a `wording_version` other than the current one; reload the page. |

### B. Service/route-level codes (raised as `MemoryCloudException`/subclass with overridden code)

| Code | Call site | HTTP | Meaning |
|---|---|---|---|
| `CONNECTOR-001` | `MemoryCloudException` — services/connector_provisioning.py:407 | 403 | Connector seat limit reached for plan. Code and status are unchanged by #1644; the refusal gains the [quota gate block](#gate-refusals-1644) with `quota_type: "connectors"`, so a client reads it the same way it reads every other cap. `max_connectors` / `active_connectors` stay beside the canonical `limit` / `current`. |
| `CONNECTOR-002` | `MemoryCloudException` — services/connector_provisioning.py:503 | 503 | Connector seat lock unavailable (PG 55P03 lock timeout); retry. |
| `CONNECTOR-003` | `MemoryCloudException` — services/connector_provisioning.py (`rotate_kmc_key`) | 503 | Connector key heal lock unavailable (PG 55P03 lock timeout, #2305); retry. |
| `EXT-ANA-001` | `ExternalServiceError` subclass — services/analysis/llm_caller.py:83 | 502 | Entire OpenAI fallback chain exhausted (`details.upstream_provider_error=true`, `attempted_models`). |
| `REQ-101` | `BadRequestError` — services/system_admin_service.py:111 | 400 | User is already a system admin. ✅ **#992 Phase 2**: re-namespaced from `ADMIN-101` to the `REQ-*` (BadRequestError) family — resolves the `ADMIN-001` (403 protection) vs `ADMIN-1xx` (400 precondition) collision; `ADMIN-*` now uniformly means admin-protection. |
| `REQ-102` | `BadRequestError` — services/system_admin_service.py:184 | 400 | User is not a system admin. ✅ **#992 Phase 2**: re-namespaced from `ADMIN-102` → `REQ-102` (same rationale). |
| `REQ-103` | `BadRequestError` — api/routes/admin.py (`POST /admin/contexts/recover`) | 400 | The request's `workspace_id` names another workspace than the existing context's (#1963). |
| `SLEEP-001` | `MemoryCloudException` — api/routes/admin_sleep.py:234 | 500 | Admin user id missing from session (defensive). ✅ **#992 Phase 2**: renamed from snake_case `admin_user_id_missing` to the `NAMESPACE-NNN` convention. |
| `SLEEP-002` | `MemoryCloudException` — api/routes/admin_sleep.py (`_raise_if_sleep_running`) | 409 | A sleep run is already in progress for this user: the caller on `POST /admin/sleep/run`, the target user on `POST /admin/users/{user_id}/sleep/run` (#2838). ✅ **#992 Phase 2**: renamed from `sleep_run_in_progress`. |
| `SLEEP-003` | `MemoryCloudException` — api/routes/admin_sleep.py | 404 | No eligible contexts for sleep maintenance; on `POST /admin/users/{user_id}/sleep/run` (#2838), the named context is not eligible for that user. ✅ **#992 Phase 2**: renamed from `sleep_target_not_found`. |

### C. MCP-only codes assigned via `error_code` variable — `backend/src/mcp_server/tools/resource.py`

Emitted in the MCP tool envelope (`{"status":"error","error":...}`); the logged HTTP-equivalent status is shown.

| Code | Call site | HTTP-equiv | Meaning |
|---|---|---|---|
| `resource_id_conflict` | resource.py:1026 | 409 | `resource_id` already in use in this context. |
| `context_name_conflict` | resource.py:1029 | 409 | Context name already exists in this workspace. |
| `conflict` | resource.py:1032 | 409 | Other uniqueness-constraint violation (sanitized). |

### D. JSON-RPC protocol codes — `backend/src/mcp_server/transport.py`

| Code | Site | Meaning |
|---|---|---|
| `-32001` | transport.py:246 | Tool execution timeout (custom). |
| `-32002` | transport.py:249 | Permission denied (custom). |
| `-32602` | transport.py:252 | Invalid params (standard). |
| `-32603` | transport.py:255 | Internal error (standard; catch-all — application `error_code` is NOT propagated here ⚠). |
| `-32601` | transport.py `handle_streamable_http_post` (terminal branch) | Method not found (standard) — any request method the transport does not implement (#1541). |
| `-32600` | transport.py `handle_streamable_http_post` (envelope guards) | Invalid Request (standard) — non-object / batch body, or missing `method` (checked before the notification 202, so it applies to id-less envelopes too); HTTP 400 (#1541). |

### E. RFC 6750 challenge codes — `backend/src/mcp_server/transport.py`

| Code | Site | Meaning |
|---|---|---|
| `invalid_request` | transport.py:543 | Missing/malformed Bearer credentials (default). |
| `invalid_token` | transport.py:547 | Token expired/revoked/invalid (also catalogued in §A). |

### Supplementary: MCP `_error_response` literal codes (outside the `error_code` grep, same `"error"` field)

These 41 distinct snake_case literals are passed directly as the first argument to `_error_response(...)` across `backend/src/mcp_server/tools/*.py` and `mcp_server` dispatch — they occupy the same `"error"` field on the MCP surface and are listed for surface completeness (occurrence counts from `grep -rhoP '_error_response\(\s*"[^"]+"'`):

`internal_error` (37), `validation_error` (29), `missing_fields` (20), `workspace_required` (13), `invalid_context_id_format` (5), `invalid_report_id` (3), `invalid_memory_id_format` (3), `db_error` (3), `workspace_not_found` (2), `permission_denied` (2), `not_found` (2), `invalid_arguments` (2), and one each of: `update_search_config_error`, `update_context_error`, `unknown_tool`, `setup_resource_error`, `setup_connector_error`, `service_unavailable`, `quota_exceeded`, `missing_required_fields`, `merge_contexts_error`, `list_tags_error`, `list_resource_tokens_error`, `list_my_bindings_error`, `list_analyses_error`, `invalid_search_config`, `invalid_context_id`, `invalid_argument`, `ingest_events_error`, `get_usage_error`, `get_resource_schema_error`, `get_resource_impact_error`, `get_cluster_error`, `get_analysis_error`, `get_active_analysis_error`, `describe_binding_error`, `delete_context_error`, `create_context_error`, `conflict` (also §C), `binding_not_found`, `analyze_context_error`.

⚠ `invalid_argument` vs `invalid_arguments`, and `missing_fields` vs `missing_required_fields`, are accidental near-duplicates.

Since #1684 the per-tool `<tool>_error` codes of the unexpected-failure arms are passed as `error=` to `_errors._tool_exception_response(...)`, which the literal grep above does not see, and `_errors` also emits `timeout`, `service_unavailable`, `internal_error`, `validation_error`, `permission_denied`, `not_found`, `conflict`, `quota_exceeded`, `rate_limit_exceeded` and `feature_not_available` for exceptions that reach it. The file tools' `service_unavailable` literal above is gone: their storage failures now reach the dispatch catch-all and `_errors`.

---

## Gate refusals (#1644)

A **gate refusal** is a refusal caused by what the caller's workspace is allowed to do —
its plan, a quota, a rollout allowlist or an operator switch — rather than by the shape of
the request. Since #1644 every one of them carries a machine-readable `details` block, so a
client never has to match on prose or infer a reason from a bare status code.

`details.gate` is an **additive annotation, orthogonal to `error` and `status`**. Nothing was
renamed and nothing was removed: an older client that ignores the new keys sees the same
status, the same message and the same pre-existing detail fields it always did.

### The `gate` vocabulary

| `gate` | Meaning | Carries an upgrade path? |
|---|---|---|
| `plan` | The workspace's tier does not include the feature, or its cap was reached. | Yes — `required_plan` when a tier lifts it. |
| `quota` | A cap was reached. | Only when a higher tier raises that cap. |
| `allowlist` | A rollout kill switch. Plan-neutral: no tier turns it on. | Never. |
| `deployment` | The operator disabled the feature on this deployment. | Never. |
| `capacity` | The workspace holds more than its Free plan allows (#1941); search and saving pause until it is cleaned up. | Re-subscribing lifts it; so does deleting down to the cap. |
| `workspace_slot` | The workspace is suspended because its owner owns more workspaces than their allowance (#2918, experimental); data is kept. | The owner resumes it on the account page (`manage_url`), by choosing it within the allowance, adding a slot or upgrading. |
| `role` | Vocabulary member only — **never serialized**. Role refusals are `AUTH-101` and have their `details` stripped wholesale (CWE-639 defence in depth); a client identifies them by the code. | — |

### `FEAT-001` (403) — feature gate

```jsonc
{
  "error": "FEAT-001",
  "message": "Feature 'team_invitations' not available on M plan.",
  "details": {
    "gate": "plan",                  // "plan" | "allowlist" | "deployment"
    "feature": "team_invitations",   // registry key
    "required_plan": "pro",          // nullable — PLAN_ORDER key
    "required_plan_display": "L",    // nullable — the tier's display_name
    "current_plan": "basic"          // nullable
  }
}
```

| Field | Type | Required | `null` when |
|---|---|---|---|
| `gate` | `"plan" \| "allowlist" \| "deployment"` | yes | — |
| `feature` | `string` | yes | — |
| `required_plan` | `string \| null` | no | no tier carries the feature (a `PLAN_<KEY>_FEATURES` override can strip it); always absent or `null` for `gate != "plan"` |
| `required_plan_display` | `string \| null` | no | mirrors `required_plan`: a tier label, or `null` when no tier has the feature |
| `current_plan` | `string \| null` | no | the caller had no workspace row |

Both halves ship on purpose: `required_plan` is the **key** a UI decides with (display labels
are per-deployment and per-locale, and the server cannot know the browser's locale), while
`required_plan_display` is the **label** a CLI or SDK consumer renders, having no tier matrix
of its own.

### `QUOTA-001` / `QUOTA-002` / `CONNECTOR-001` — quota gate

```jsonc
{
  "error": "QUOTA-001",
  "message": "Context limit reached. Your S plan allows 1 context(s) per workspace.",
  "details": {
    "gate": "quota",
    "quota_type": "contexts",        // frozen vocabulary, below
    "current": 1,                    // int
    "limit": 1,                      // int
    "required_plan": "basic",        // nullable
    "required_plan_display": "M",    // nullable
    "current_plan": "free",          // nullable
    "feature": null,                 // set when the cap belongs to a named feature
    "resets_at": null                // ISO-8601, time-windowed quotas only
  }
}
```

`required_plan` (#3111) is the first tier above `current_plan` that holds what the refused
request needs: today's or the live count plus the amount requested (one, or the whole batch).
An add-on bonus is independent of the plan and stays on a change between paid plans, so the
bonus the workspace holds now counts on top of each higher tier's base; a tier whose base is 0
holds nothing. On the caps a bonus can raise (memories per day, total memories, contexts,
members, connector seats, analysis runs, sleep-enabled contexts) `required_plan` is therefore
present exactly when an upgrade would let the request through, and `null` on the top tier or
when no tier holds the request. Stored turns (the pool and `turns_per_day`) follow the same rule
with no bonus. A client shows no upgrade action on a `null`.

`current` / `limit` are **added alongside** every pre-existing field, never replacing it. The
legacy names that keep shipping, per refusal:

| Refusal | Pre-existing keys that stay | Canonical aliases added |
|---|---|---|
| Analysis daily quota | `used_today`, `limit_today`, `addon_bonus`, `remaining_today`, `resets_at` | `current`, `limit` |
| Memories per day | `limit`, `used_today`, `requested`, `resets_at` | `current` |
| Stored turns per day (#3091, `turns_per_day`) | `limit`, `used_today`, `requested`, `resets_at` | `current` |
| Stored turns (#3091, `turn_memories`) | none (new) | `current`, `limit`; also `remedies` (below) |
| Total memories (#3022) | none (the refusal was untyped before) | `current`, `limit`; also `remedies` and, where the caller and the target context are known, `never_delivered_count` (below) |
| Workspace cap | `owned_count`, `cap`, `tier`, `next_tier` | `current`, `limit` |
| Storage bytes | `limit`, `current`, `requested` | already canonical |
| Sleep-enabled contexts | `limit`, `current`, `addon_bonus`, `requested` | already canonical |
| Connector seats (`CONNECTOR-001`) | `max_connectors`, `active_connectors` | `current`, `limit` |
| Embedding spend (`QUOTA-002`) | `period`, `cap_usd`, `current_usd` | none — the cap is USD |
| Daily API quotas (rate-limit middleware) | `retry_after` on the 429 | none — a rolling counter, no cap pair to render |

**Two families therefore carry no numbers**: `QUOTA-002` and the rate-limit family. They are
still `gate: "quota"`, and a client renders a number-free message for them rather than
interpolating a `limit` it was never sent.

### Not every `QUOTA-001` is a gate

`QuotaExceededError` is also raised for limits no tier lifts: the 1 MB memory-size guard on
remember / update / patch and the "workspace not found" anomalies. They
answer `QUOTA-001` / 429 as they always have, but with `details: {"quota_type": null}` and no
`gate`: the server stamps `gate: "quota"` only on a refusal whose `quota_type` is in the frozen
vocabulary below, so an untyped raise cannot be read as an upsell. A client falling back to the
error code (a server predating #1644 sends no `gate`) applies the same rule — `QUOTA-001` is a
quota gate only when it names a frozen `quota_type`; counts alone do not qualify. `QUOTA-002`
and `CONNECTOR-001` each name exactly one cap, so their code is enough.

### The total memory cap (#3022)

The workspace's total (live) memory limit was an untyped `QUOTA-001` until #3022; it now
carries the quota gate block with `quota_type: "memories"`, `current` / `limit` (the live count
and the effective limit), `current_plan` and `required_plan` (the first higher tier whose base
limit plus the kept add-on and referral bonus holds one more memory; `null` when none does). Two keys are its own:

- `remedies` — `["cleanup"]`, or `["cleanup", "admin"]` on a deployment without billing: the
  tokens of the MCP `plan_headroom` notice. `"upgrade"` is no longer sent
  ([#3328](https://github.com/kagura-ai/memory-cloud/issues/3328)): a client that offers an
  upgrade reads `required_plan`.
- `never_delivered_count` — on `POST /memory/remember` and the MCP writes: how many of the
  caller's own memories in the target context are never delivered (the `total` of
  `GET /memory/list?context_id=…&never_delivered=true` for the same caller). Read after the
  refused write is rolled back and left out when it cannot be read in time. When it is above 0
  the message gains one sentence naming it, after a full stop; the prefix
  `Memory quota exceeded. Current: N, Limit: M (<plan> plan + addons)` is unchanged.

A client that classifies by `gate` (the SDKs do) now reads this refusal as a quota refusal
instead of a generic error.

### Stored conversation turns (#3091)

A context with `store_turns` on stores memories of type `conversation` as stored turns, in a pool
of their own per workspace. Its refusals:

- `QUOTA-001` / 429 with `quota_type: "turn_memories"`: the workspace's live stored turns are at
  `turn_memory_limit`. `current` / `limit`, `current_plan`, `required_plan` (the first higher tier
  whose base turn limit holds one more; the pool has no bonus) and `remedies` built by the rule of
  the total memory cap: `["cleanup"]`, and `"admin"` on a deployment without billing.
  Never `"wait"` (that token is the daily reset; that retention makes room is said by the message).
  No `never_delivered_count`.
- `QUOTA-001` / 429 with `quota_type: "turns_per_day"`: stored turns created today are at
  `turns_per_day`; the keys of the memories-per-day refusal, no `remedies`.
- `FEAT-001` / 403, `gate: "deployment"` or `"plan"`, plus `store_turns_paused` (`deployment` or
  `plan`): the context has the setting on, but the deployment stopped storing turns or running the
  user-fact mark, or the workspace's plan no longer includes the mark (`feature: "user_fact_mark"`
  with the plan keys). The deployment refusals of turning the setting on and of a paused write name
  `feature: "store_turns"`. Nothing was stored.
- `RES-002` / 409 with `details.reason`: `store_turns_changed` (a turn write met a concurrent
  turn-off; nothing was stored); `store_turns_off` (#3104: a `conversation` write, or an edit
  giving a memory that type, to a context that does not store turns; nothing was stored); on `PUT /contexts/{id}/store-turns` `store_turns_private_only`,
  `store_turns_share_key`, `store_turns_mark_off` and `store_turns_notice_required` (with `notice`
  and `notice_version`); and `store_turns_on` / `stored_turns_remain` on the changes a context that
  stores turns or still holds them may not make (sharing, publishing, a `resource_id`, a connector
  destination, a merge, a share key; turning the user facts lane or the user-fact mark off).
- `RES-002` / 409 with `details.reason` and `details.field` on
  `POST` / `PATCH /admin/oauth-registration-clients` (#3298): `duplicate_name` (`name`),
  `duplicate_redirect_uri` (`redirect_uris`) and `builtin_collision` (either field).

MCP carries the same values in its envelope (`quota_exceeded`, `feature_not_available`,
`conflict` with `reason`).

### MCP envelopes carry the same block

On the MCP surface a gate refusal arrives as the in-band tool error (§4). The mappers that see
one forward the same keys the REST `details` carries — `gate`, `feature`, `required_plan`,
`required_plan_display`, `current_plan`, and on a quota `quota_type` / `current` / `limit` /
`resets_at` — as top-level envelope fields: `feature_not_available` and `quota_exceeded` from
the analysis tools; `plan_required` from `create_context`, `update_context` (`is_public`),
`setup_resource` and `setup_connector` (whose seat cap keeps its `CONNECTOR-001` code);
`quota_exceeded` from `remember`, `update_memory` (the create half of an `external_id` upsert),
`init_file_upload`, `register_agent`, and the context and token caps of `create_context` /
`setup_resource`. The total memory cap adds `remedies`, `never_delivered_count` and a `help`
there (`remember_batch` puts the three on its envelope once). Every envelope keeps the `error` code and
the fields it carried before (`required_plan`, `help`, the legacy counts); the gate keys are
added beside them. The `quota_exceeded` envelopes omit `null` values, which a client reads the
same as `null`. No tool reply suggests an upgrade, a purchase or a re-subscription (#3328): `message` and `help`
name the limit and what helps without one. `test_gate_error_contract.py` lists which refusals reach an MCP tool and why the
rest do not.

### `CAPACITY-001` (403) — capacity gate (#1941)

```jsonc
{
  "error": "CAPACITY-001",
  "message": "This workspace is over the Free plan's capacity (200 memories and 50 MB over). ...",
  "details": {
    "gate": "capacity",
    "memory_count": 1200,          // live (not soft-deleted) memories in the workspace
    "memory_limit": 1000,          // effective_memory_limit (plan + addons + referral)
    "over_memories": 200,          // 0 when the memory axis is within the limit
    "used_bytes": 157286400,       // bytes the owner can still delete: uploaded, not soft-deleted files that are workspace-scoped or in a live context (#1961) — the same figure downgrade-eligibility reports; files left in a deleted context are not counted
    "storage_limit_bytes": 104857600,
    "over_bytes": 52428800,        // 0 when the storage axis is within the limit
    "cleanup_url": "<frontend_url>/workspace/settings/plan"
  }
}
```

The envelope is unchanged by the capacity-over purge
([#1969](https://github.com/kagura-ai/memory-cloud/issues/1969)): a workspace that stays
locked for 30 days has its memories, contexts and files deleted, and the date that happens is
on `GET /api/v1/workspace/usage/current` as `capacity_lock.purge_at` (ISO-8601 UTC), not in
this error. `purge_at` is `null` until the daily sweep has stamped the workspace, and while the
purge cannot run (the purge flag, the countdown mails or a delivering mail provider is off).
Otherwise it is the daily run that purges: the latest of day 30 of the lock, seven days after
the first countdown mail and the day after the final one, never before the next run
([#1971](https://github.com/kagura-ai/memory-cloud/issues/1971)).

The lock applies only when the plan is `free` **and** `entitlement_source` is
`external_billing` (the workspace came back from a subscription); a self-hosted or
admin-managed Free workspace is never locked. It is computed on every gated call, never
stored, so deleting down to the cap unlocks the next call. No `feature` and no `quota_type`:
the refusal is not one feature or one cap. On MCP every blocked tool is refused once the
caller may reach the target — the lock is checked after authorization, in the context resolver
or the service the tool calls ([#1954](https://github.com/kagura-ai/memory-cloud/issues/1954)),
so a context the caller cannot read answers with the usual `context_not_found` instead. The
Sleep report tools (`get_sleep_report`, `rollback_sleep_run`) name their target with
`report_id` and check the report's context's workspace after authorization. The analysis and
resource / connector tools, and a blocked tool that names no context or report, are checked on
the caller's own (session) workspace. The refusal carries
`error: "capacity_locked"`, the same keys as top-level fields, and a `help` naming how
much to remove, what still works (`list`, `forget`, `delete_context` — which since
[#1960](https://github.com/kagura-ai/memory-cloud/issues/1960) also frees the context's files —
`delete_file`, the storage page's bulk clear backed by `DELETE /contexts/{id}/files`,
`get_usage`, export from the web UI). `cleanup_url` is a REST field only: no tool reply carries it. On REST the refusal comes from the memory
service (recall, reference, explore, pinned loads, remember, edits), uploads, context
creation, and the graph, analysis (all but cancel), agent-state (all but delete), feedback, workspace
sleep-report, agent-bootstrap and share-key routes. A caller who is not a member of the locked
workspace (a share-key or public-context reader on REST) gets the refusal with every number and
`cleanup_url` set to `null`; no MCP tool serves a non-member, so MCP never sends that form. Guardrails stay available while locked (MCP `load_guardrails`, REST `/memory/guardrails` and
`/memory/guardrails/digest`, `get_context_info`'s guardrails, the session instructions): they are
small, bounded safety rails, and blocking one door while the others serve the same entries would
protect nothing. The storage figure (`used_bytes`) is the one `services/storage_counts.py`
defines and the downgrade-eligibility read shares ([#1961](https://github.com/kagura-ai/memory-cloud/issues/1961)):
uploaded, not soft-deleted files that are workspace-scoped or bound to a live context —
every live context, another member's private one included (the owner frees those by
removing the member, which deletes the member's private contexts with their files). Files of a soft-deleted context stay
in the upload-quota counter (the context can be restored, and uploads keep honouring that
counter) but are not counted toward the lock or eligibility: no listing shows them, so no
one could delete them to lift a lock. `GET /api/v1/workspace/usage/current`
reports the same numbers under `capacity_lock` (`null` when not locked), and MCP `get_usage`
under `capacity_lock`.

### `SLOT-001` (403) — workspace slot gate (#2918)

**Experimental** (may change in a minor release); only while `WORKSPACE_SLOT_SUSPENSION=enforce`.

```jsonc
{
  "error": "SLOT-001",
  "message": "This workspace is suspended because you own more workspaces than your plan allows. ...",
  "details": {
    "gate": "workspace_slot",
    "workspace_id": "a2d94c1b-55e7-4f0a-8c3e-7b6d2e9f4a21", // absent for a caller outside the workspace
    "manage_url": "<frontend_url>/profile/workspaces"     // the owner's account page; null for a member
  }
}
```

When an owner owns more workspaces than their allowance, the excess ones are suspended (data
kept) and serve nobody: every member, every credential (session, OAuth, global and workspace
API keys, agent and connector keys, resource tokens, share keys, management grants, observation
credentials, the sync worker) and every public reader is refused. The check runs after
authorization: a caller who cannot reach the workspace or the context gets the usual refusal or
uniform 404 instead. The `details` depend on who asked: the owner gets `workspace_id` and the
absolute `manage_url` of the page that chooses which workspaces stay active; a member gets
`workspace_id` and `manage_url: null` (the message tells them to ask the owner); a caller
outside the workspace (share key, public reader, management or observation credential, sync
worker) gets `gate` only. A public MCP endpoint of a suspended workspace pauses (503, like a
plan pause). The OIDC `GET /api/v1/me/workspaces/{id}/access` answers 200 with `read` and
`sync.manage` false instead of refusing; the internal billing and sync control routes are not
gated. What stays usable for the owner only: `GET /api/v1/contexts/{id}/export` (with their
session, an API key or an OAuth token), `DELETE /api/v1/workspaces/{id}`,
`POST /api/v1/billing/handoff`. Revoking a credential is never refused by the gate: the
member-credential revoke routes and withdrawing a sync authorization address the workspace by
path; revoking a resource token, an observation credential or a management grant acts on the
caller's current workspace, which a suspended workspace cannot become (an API key scoped to it
can). Each keeps its own authorization. Switching to another workspace and the account routes
are not workspace-scoped.

Suspended workspaces are listed with `slot_suspended: true` by `GET /api/v1/workspaces`. The
owner manages them through `/api/v1/me/workspace-slots` (status, preview, selection, exportable
contexts), which answers `SLOT-002` / `SLOT-003` (no `gate`, see the catalogue) and 422
`VAL-001` with `details: {"field": "workspace_ids", "invalid_ids": [...]}` for duplicate ids or
ids of workspaces the caller does not own (one message whether or not the id exists). A request
whose shape is wrong (more than 500 ids, a malformed UUID, a missing `expected_version`, an
unknown `scenario`) is the framework's 422 `VAL-001` with `details.errors` instead. `PUT
.../selection` answers 409 `RES-002` with `details.reason: "workspace_slots_busy"` while
another change for the same owner is in progress: nothing was saved, retry the same request.

On MCP the envelope code is `workspace_suspended`, with the same keys as top-level fields and a
`help` saying who can resume it. A tool call that names its target (`context_id`, `context_ids`,
`workspace_id`, `file_id`, `report_id`) is checked on that target's workspace, so a context in an
active workspace keeps working while the session workspace is suspended; a call that names no
target is checked on the session workspace (`guide` and `describe_tools` always answer).
`initialize` succeeds: when the selected guardrail context's workspace is suspended, the
instructions carry one notice line instead of the digest.

### `quota_type` vocabulary (frozen)

`contexts`, `members`, `workspace_limit_reached`, `memories`, `memories_per_day`,
`turn_memories`, `turns_per_day`, `memory_analysis`, `sleep_enabled_contexts`, `storage_bytes`, `agents`, `resource_tokens`,
`connectors`, `content_chunk_contexts`, `embedding_spend_daily`,
`embedding_spend_monthly`, `api_mcp_daily`, `api_rest_daily`, `api_public_daily`.

Frozen in `backend/src/config/constants.py` and enumerated by
`backend/tests/api/test_gate_error_contract.py`, which fails if a refusal emits a type outside
this set, if a type here has no live refusal, or if a new refusal site is added without
declaring which vocabulary it belongs to. `workspace_limit_reached` reads like prose but is
kept verbatim: it is already on the wire and renaming it would break existing clients.

### Status codes

Codes and statuses do not move for the sake of the annotation. #1644 moved exactly two, each
as its own revertable commit:

| Refusal | Was | Now | Why |
|---|---|---|---|
| Shared contexts, service path | `VAL-001` / 422 | `FEAT-001` / 403 | The REST route already answered `FEAT-001`/403 for the identical condition; one condition was producing two different refusals depending on which door the caller came through. |
| Managed embeddings | `CFG-001` / 500 | `FEAT-001` / 403 | A plan refusal can never succeed on retry; answering 5xx polluted error-rate SLOs and invited clients to retry. |

The resource-token cap keeps **403** and becomes `QUOTA-001`; the connector seat cap keeps
**403** under `CONNECTOR-001`. Unifying those two with the 429 default is a follow-up.


---

## Non-conforming emissions

Raw `raise HTTPException(` statements bypass the canonical `{error, message, details}` shape and emit FastAPI's `{"detail": ...}` instead — no machine-routable code.

**Count: 369 grep matches across 42 files; 3 matches are docstring examples only (`api/middleware/session.py:19,154`, `utils/error_messages.py:8`), leaving 366 real raise sites in 40 files.** Full per-file table (grep-match counts; the 3 docstring-only matches are marked):

| Count | File |
|---|---|
| 31 | backend/src/api/routes/oauth.py |
| 29 | backend/src/api/routes/member_credentials.py |
| 29 | backend/src/api/routes/contexts.py |
| 24 | backend/src/api/routes/auth.py |
| 19 | backend/src/api/routes/admin.py |
| 18 | backend/src/auth/dependencies.py |
| 17 | backend/src/api/routes/resource_tokens.py |
| 12 | backend/src/api/routes/workspace_connectors.py |
| 12 | backend/src/api/routes/external_keys.py |
| 12 | backend/src/api/routes/connectors_slack.py |
| 11 | backend/src/api/routes/api_keys.py |
| 10 | backend/src/api/routes/memory.py |
| 10 | backend/src/api/routes/invitations.py |
| 9 | backend/src/api/routes/workspace.py |
| 9 | backend/src/api/routes/resource_ingest.py |
| 9 | backend/src/api/routes/me_oauth.py |
| 9 | backend/src/api/routes/admin_plans.py |
| 8 | backend/src/plugins/billing/routes.py |
| 8 | backend/src/api/routes/public_search.py |
| 8 | backend/src/api/routes/analyses.py |
| 6 | backend/src/api/routes/workspace_plan.py |
| 6 | backend/src/api/routes/bm25_drift.py |
| 5 | backend/src/api/routes/workspaces.py |
| 5 | backend/src/api/routes/users.py |
| 5 | backend/src/api/routes/neural_config.py |
| 5 | backend/src/api/routes/cost_aggregation.py |
| 5 | backend/src/api/routes/context_search_config.py |
| 5 | backend/src/api/routes/config.py |
| 4 | backend/src/utils/auth_helpers.py |
| 4 | backend/src/auth/analysis_gates.py |
| 4 | backend/src/api/routes/workers.py |
| 4 | backend/src/api/routes/agent_state.py |
| 4 | backend/src/api/routes/admin_signup_gate.py |
| 3 | backend/src/api/routes/sleep_reports.py |
| 2 | backend/src/api/routes/system.py |
| 2 | backend/src/api/middleware/session.py *(docstring examples only — not emitted)* |
| 1 | backend/src/utils/error_messages.py *(docstring example only — not emitted)* |
| 1 | backend/src/utils/db_helpers.py |
| 1 | backend/src/api/routes/resources.py |
| 1 | backend/src/api/routes/me_account.py |
| 1 | backend/src/api/routes/feedback.py |
| 1 | backend/src/api/routes/admin_neural.py |

Representative sites (4 of 366 listed; full per-file counts above):

- `backend/src/utils/db_helpers.py:79` — generic `handle_db_operation` helper converts *any* exception to `HTTPException(500, detail=...)`, institutionalizing the non-canonical shape for every caller. ⚠
- `backend/src/auth/dependencies.py` (18 sites) — auth-dependency 401/403s in `{"detail": ...}` shape, sitting beside the canonical `AUTH-xxx` family. ⚠
- `backend/src/api/routes/oauth.py` (31 sites) — largest single-file cluster.
- `backend/src/utils/error_messages.py` — `ErrorMessages` constants module explicitly documents the `raise HTTPException(400, ErrorMessages.X)` pattern as the recommended usage. ⚠

Other non-conforming shapes (not raw HTTPException):

1. **FastAPI 422** — `{"detail": [ ... ]}` array shape; no `RequestValidationError` handler exists (§Canonical shape, point 3). ⚠
2. **MCP `-32603` catch-all** — swallows `MemoryCloudException.error_code` when a tool handler lacks its own catch (§Canonical shape, point 5). ⚠
3. ✅ **RESOLVED (#992 Phase 2)**: the three REST snake_case codes were renamed to `SLEEP-001/002/003` (§Catalogue B); the REST surface now uses `NAMESPACE-NNN` uniformly. (The 41 MCP `_error_response` snake_case literals at the section above are a separate MCP-surface concern, out of #992's REST scope.)

---

## Follow-up candidates

Issue acceptance allows at most 2 sub-issues; candidates are grouped into 2 bundles accordingly.

### Bundle 1 — Code-vocabulary normalization before freeze (mostly P1)

| Priority | Item | Feeds from |
|---|---|---|
| ✅ DONE (#992 Phase 2) | Renamed the 3 snake_case REST codes in `api/routes/admin_sleep.py` → `SLEEP-001/002/003` (tests + OpenAPI example + the frontend mock updated). | §B |
| ✅ DONE (#992 Phase 2) | Resolved the `ADMIN-*` collision by re-namespacing the 400 preconditions `ADMIN-101/102` → `REQ-101/102` (the BadRequestError family). `ADMIN-*` now uniformly means admin-protection (403). | §B |
| ✅ DONE (#992 Phase 1) | ~~Decide the 422 story~~ — **resolved**: a `RequestValidationError` handler now wraps FastAPI validation errors in the canonical envelope under `error: "VAL-001"` (`{loc, msg, type}` projection, `input` stripped). The two 422 shapes now agree. | §Canonical 3 |
| P2 | Give Qdrant a dedicated code (the `EXT-101` gap before Redis `EXT-102` strongly suggests it was reserved for Qdrant); keep `EXT-001` as the generic fallback only. | §A ⚠ |
| P2 | Remove the class-name fallback in `MemoryCloudException.__init__` (`error_code or self.__class__.__name__`) or make `error_code` required — the fallback can silently mint undocumented codes. | §Canonical 1 ⚠ |
| P2 | De-duplicate MCP literals `invalid_argument`/`invalid_arguments` and `missing_fields`/`missing_required_fields`. | §Supplementary ⚠ |
| P2 | Document (do not rename) the intentional RFC 6750 lowercase vocabulary (`invalid_token`, `invalid_request`) as a frozen exception to the convention. | §A, §E ⚠ |

### Bundle 2 — Eliminate `{"detail": ...}` emissions (continuation of #401/#602/#603/#604)

| Priority | Item | Feeds from |
|---|---|---|
| ✅ SHAPE DONE (#992 Phase 1+2) | **Route-level 401/403 (Phase 1)**: the 21 raw sites in `auth.py`, `oauth.py`, `public_search.py`, `workspace.py`, `member_credentials.py`, `admin.py` raise the canonical `AUTH-*`/`ADMIN-001` family with semantic codes. **Dependency-layer emitters** `auth/dependencies.py`, `auth/analysis_gates.py`, `utils/auth_helpers.py` are still raw `HTTPException` but their **shape is now canonical** via the Phase 2 global handler (placeholder `HTTP-<status>` code); their `WWW-Authenticate: Bearer` headers (`auth/dependencies.py:505/521`, `oauth.py` Bearer challenges) are preserved by the handler's `exc.headers` passthrough. Assigning these dependency-layer emitters semantic `AUTH-*` codes is the post-1.0 gradual follow-up. | §Non-conforming |
| P1 | Retire `utils/db_helpers.py:79` (`handle_db_operation` → `HTTPException(500)`) in favor of `DatabaseError`/`InternalError`, and stop `utils/error_messages.py` documenting the raw-raise pattern. | §Non-conforming ⚠ |
| ✅ DONE (#992 Phase 2) | Registered the global `StarletteHTTPException` stopgap handler that re-shapes `{"detail": ...}` → `{error: "HTTP-<status>", message, details: {}}`, freezing the *shape* of all ~296 remaining raw raises in one place (the chosen alternative — full per-site migration was out of scope for the pre-1.0 window). Assigning each placeholder `HTTP-<status>` a semantic `NAMESPACE-NNN` code (largest files first: `contexts.py` 29, `oauth.py` 26, `resource_tokens.py` 17, `auth.py` 17, `member_credentials.py` 15, `admin.py` 15) is the post-1.0 gradual follow-up, ratchet-guarded by `tests/api/test_raw_httpexception_guard.py`. | §Non-conforming |
| P2 | Propagate `error_code` through the MCP `-32603` catch-all via `error.data` (e.g. `data.error_code`) so transport-level failures stay SDK-routable. | §D ⚠ |
