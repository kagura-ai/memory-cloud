# Design sign-off: `memory_access_events` schema + deny-logging review (RFC-0002 F3)

- **Status**: Implemented by [#1278](https://github.com/kagura-ai/memory-cloud/issues/1278) / PR #1284; remaining operation emission and deny capture are tracked by [#1286](https://github.com/kagura-ai/memory-cloud/issues/1286)
- **Issue**: [#1260](https://github.com/kagura-ai/memory-cloud/issues/1260) — gating item F3 of RFC-0002
  (Agent Memory & Context Control Plane; RFC text maintained locally and currently
  unpublished — it would land at `docs/rfc/0002-agent-memory-context-control-plane.md`;
  this document is self-contained and does not require it)
- **Consumers**: maintainers of P0-5 (`memory_access_events` migration + audit writer),
  the CSO review record for the deny-logging layer, ops (retention escalation, F7)
- **Depends on**: the Agent Registry & Context Bindings sign-off
  (`docs/design/agent-registry-and-bindings.md`, F1,
  [#1258](https://github.com/kagura-ai/memory-cloud/issues/1258), implemented by #1274/#1275)
  for the agent/binding vocabulary; the session/run/trace correlation design
  (F4, [#1261](https://github.com/kagura-ai/memory-cloud/issues/1261), implemented by
  [#1277](https://github.com/kagura-ai/memory-cloud/issues/1277)) for the semantics of the
  correlation columns this table stores

`MemoryAccessEvent` (`memory_access_events`) is the append-only audit row for the fourteen
memory operations performed under verified agent identity: **recall / reference / remember /
update / forget / load_pinned / bootstrap / feedback / explore / load_guardrails / list /
changes_since / recall_upcoming / recall_nearby** (`explore` appended in #1401, migration
`e74_1401`; `load_guardrails` in `e84_1619`; `list` / `changes_since` / `recall_upcoming` /
`recall_nearby` in #2007, migration `e98_2007`). Rows store identifiers, outcome,
latency, policy decision, and keyed (HMAC) hashes — **never** raw prompts, retrieved
content, secrets, or PII. This document restates every RFC-0002 decision the schema depends
on (D20–D25, D29, D34) so it is self-contained, records the CSO review of the deny-logging
layer, and settles the one question RFC-0002 deferred to F3 (the deny-capture layer).

The v0.49.0 implementation emits bootstrap, load-pinned, feedback, recall, reference, and
remember events. The schema reserves all fourteen operations (appended by `e74_1401`, `e84_1619` and `e98_2007`);
`update`/`forget` emission plus denied/`would_deny` persistence remain in #1286.

## Scope and non-goals

**In scope**: the canonical DDL; the audited population; emission points; privacy rules;
append-only enforcement tier and its erasure carve-out; data-boundary classification and the
pseudonymize/scrub lane; the deny-logging layer (existence-oracle review, capture point,
attribution rule); writer failure posture; retention posture.

**Non-goals**:

- **Not a quota/billing lane.** `usage_stats` row-count consumers (quota, billing,
  analytics) never see this table and never need exclusion filters — the same structural
  invisibility rationale as `context_read_attributions`
  (`ContextReadAttribution`, `backend/src/models/auth.py`).
- **Not tamper-evident in P0.** The secret store's per-workspace HMAC hash chain
  (`SecretAccessLog`, `backend/src/models/secrets.py`) is the designated P1 upgrade if
  tamper evidence is demanded; its advisory-lock serialization is unacceptable on a path
  that fires on every `recall` and every `load_pinned` turn.
- **Not all-traffic logging.** Auditing unbound (non-agent) traffic — including
  all-principal deny logging for probe detection — is a P1 extension, setting-gated,
  **default off**, with its own CSO/privacy review (see the audited population below).
- **Not a ranking input.** Contrast `retrieval_feedback`
  (`backend/src/models/retrieval_feedback.py`), which stores truncated query text by design
  because the learning lane needs it; the audit lane must never feed ranking.

## Audited operations and emission points (normative)

**Events are emitted at service-layer chokepoints, not handlers** (RFC-0002 D20), so MCP
and REST are covered identically — the same reason `allowed_context_ids` and workspace
confinement apply uniformly to both surfaces today (shared `PermissionService`;
MCP resolves through `_resolve_context_for_read` in
`backend/src/mcp_server/tools/_helpers.py`, REST through
`PermissionService.resolve_context_for_workspace_read` / `check_context_access` in
`backend/src/services/permission_service.py`). The operation enum is closed and
append-only (extension = additive migration), following the append-only-tuple convention of
`memories.source_type` (`backend/src/models/memory.py`).

| `operation` | Emitting chokepoint (verified in-tree symbol) |
|---|---|
| `recall` | the recall hydration path — the same code that applies the trusted-tier filter (`MemoryService`, `backend/src/services/memory_service.py`) |
| `reference` | `MemoryService.reference` (the `reference_count` adoption-bump path) |
| `remember` | `MemoryService.remember` |
| `update` | `MemoryService.update_memory` / `_update_in_place` |
| `forget` | `MemoryService.forget` (soft-delete path) |
| `load_pinned` | `MemoryService.load_pinned` |
| `bootstrap` | `AgentBootstrapService` (P0-3, implemented by #1276; see `docs/design/agent-bootstrap-contract.md` — F2, [#1259](https://github.com/kagura-ai/memory-cloud/issues/1259)) |
| `feedback` | `FeedbackService.record_feedback` (`backend/src/services/feedback_service.py`) — the same service whose non-agent-callable `record_host_feedback` seam the gateway integration uses |

Composition semantics: because instrumentation lives in the chokepoints,
`get_agent_bootstrap`'s delegated `recall` emits its own `recall` row exactly as a direct
call would, plus one parent `bootstrap` row; all rows share the request's trace/span
context. Suppressing component events would create an unaudited retrieval path — precisely
what the bootstrap contract's pure-composition rule forbids. Non-audited component
delegations (`upcoming`, `state` — not in the P0 enum) have their outcomes summarized in
the `bootstrap` row's metadata.

## Audited population (fixed input 1, normative)

**P0 writes `memory_access_events` only for requests carrying verified agent identity**
(RFC-0002 D34). A request is in the audited population iff its agent identity is verified —
a credential-bound `agent_id` (from the verified API key) or a baggage claim verified
against the same member row — and this includes shadow-mode `would_deny` rows.

Auditing unbound traffic — including all-principal deny logging for probe detection — is a
**P1 extension gated behind a deployment setting, default off, with its own CSO/privacy
review**. Flipping it changes the table's volume class, its privacy/erasure exposure (all
human traffic vs agent traffic only), and adds a hot-path INSERT to every legacy client's
recall. The backward-compatibility contract of RFC-0002 (no behavior or performance change
for requests without `agent_id`) requires that unbound legacy traffic gain no hot-path
write in P0.

Rejected alternatives: all-traffic auditing from day one (an unreviewed privacy expansion
plus a performance change to today's clients); leaving the population phase-ambiguous (an
implementer could not determine the table's volume class, erasure exposure, or whether
probe detection exists at all).

## Canonical table

DDL as specified by RFC-0002 (canonical; the migration must derive CHECK constraints
byte-identically from module-level Python tuples per the house drift-pin convention):

```sql
CREATE TABLE memory_access_events (
    id                 BIGSERIAL PRIMARY KEY,        -- house pattern for append-only logs
                                                     -- (SecretAccessLog, backend/src/models/secrets.py);
                                                     -- doubles as keyset cursor
                                                     -- (backend/src/services/resource_events.py)
    occurred_at        TIMESTAMP NOT NULL DEFAULT now(),  -- naive UTC (repo convention)
    -- identifiers only; NO foreign keys (rows outlive agents/contexts/keys)
    workspace_id       UUID NOT NULL,
    context_id         UUID NULL,                    -- NULL for cross-context recalls; attributed ids in event_metadata
    user_id            VARCHAR(255) NOT NULL,        -- OAuth sub, non-FK convention; pseudonymized on erasure
    principal_type     VARCHAR(16)  NOT NULL,        -- duck-typing precedent backend/src/auth/programmatic_workspace_auth.py:67-79
    api_key_prefix     VARCHAR(16)  NULL,            -- credential attribution without secrets (auth.py key_prefix)
    agent_id           UUID NULL,                    -- verified only (D18); non-NULL on every P0 row (D34);
                                                     -- NULL reserved for the P1 unbound-traffic extension
    session_id         VARCHAR(128) NULL,            -- OTel gen_ai.conversation.id
    run_id             VARCHAR(128) NULL,            -- kagura.agent.run.id
    trace_id           VARCHAR(32)  NULL,            -- W3C trace-context hex; adopt OTel, do not invent
    span_id            VARCHAR(16)  NULL,
    surface            VARCHAR(10)  NOT NULL,        -- 'mcp' | 'rest'
    operation          VARCHAR(20)  NOT NULL,        -- CHECK from Python tuple, byte-identical in migration
                                                     -- (llm_call_log.py:105-127 pattern; drift-gate enforced)
    outcome            VARCHAR(10)  NOT NULL,        -- 'partial' = degraded bootstrap (Decision D15)
    policy_decision    VARCHAR(20)  NULL,            -- binding evaluation result; 'would_deny' = shadow mode
    policy_revision_id UUID NULL,                    -- P1 pointer; NULL in P0
    memory_id          UUID NULL,                    -- single-target ops (reference/remember/update/forget)
    result_count       INTEGER NULL,                 -- set-returning ops (recall/load_pinned/bootstrap)
    latency_ms         INTEGER NULL,
    query_hash         VARCHAR(64) NULL,             -- HMAC-SHA256 of query text (dedicated key, see Privacy rules);
                                                     -- raw query NEVER stored
    event_metadata     JSONB NULL,
    -- #3165 (f82_3165_mae_people): the person columns; nullable, no default
    credential_id      VARCHAR(64)  NULL,            -- api_keys.public_id of the verified key (agent and key rows)
    client_id          VARCHAR(48)  NULL,            -- registered OAuth client (history_client_id form)
    auth_session_ref   VARCHAR(32)  NULL,            -- keyed hash of the browser session, never the cookie
    context_private    BOOLEAN      NULL,            -- contexts.is_private when the row was written
    CONSTRAINT valid_mae_operation CHECK (operation IN
        ('recall','reference','remember','update','forget','load_pinned','bootstrap','feedback','explore',
         'load_guardrails','list','changes_since','recall_upcoming','recall_nearby','export')),
    CONSTRAINT valid_mae_outcome   CHECK (outcome IN ('success','denied','error','partial')),
    CONSTRAINT valid_mae_surface   CHECK (surface IN ('mcp','rest')),
    CONSTRAINT valid_mae_principal CHECK (principal_type IN ('api_key','oauth','session')),
    CONSTRAINT valid_mae_policy    CHECK (policy_decision IS NULL OR policy_decision IN
        ('allowed','binding_denied','rbac_denied','would_deny','unbound')),
    CONSTRAINT mae_metadata_size   CHECK (octet_length(event_metadata::text) <= 4096)
        -- canonical PII-sensitive JSONB cap (llm_call_log.py:134-140, 272-276)
);
CREATE INDEX idx_mae_occurred           ON memory_access_events (occurred_at);
CREATE INDEX idx_mae_workspace_occurred ON memory_access_events (workspace_id, occurred_at);  -- mirrors idx_llm_call_log_workspace_period
CREATE INDEX idx_mae_agent_occurred     ON memory_access_events (agent_id, occurred_at)
    WHERE agent_id IS NOT NULL;          -- partial: agent_id is non-NULL on every P0 row (D34); the partial form
                                         -- anticipates the P1 unbound-traffic extension, whose rows are agent-less
-- + BEFORE UPDATE OR DELETE trigger raising, per e50_1128 precedent
--   (UPDATE permitted only on user_id, session_id, run_id, event_metadata, auth_session_ref —
--    the erasure carve-out, D22; auth_session_ref added by f82_3165)
```

Schema notes:

- **No FKs to `contexts` / `workspaces` / `agents`; the trail survives entity deletion**
  (RFC-0002 D21). This is the audit-grade fork between the two in-repo precedents:
  `SecretAccessLog` (no-FK, survives — `backend/src/models/secrets.py`) vs
  `ContextReadAttribution` (CASCADE, telemetry-grade — `backend/src/models/auth.py`). An
  access-audit row for a deleted context is exactly the row an investigation needs.
  Consequence: the table must join the erasure story explicitly (below) instead of relying
  on cascades — avoiding the documented `llm_call_log` gap (plaintext `user_id`, no FK, no
  erasure step).
- **`policy_decision` semantics**: `allowed` / `binding_denied` / `rbac_denied` record the
  binding evaluation for credential-bound agent requests; `would_deny` is shadow mode;
  `unbound` is stamped when the row's agent identity comes from a verified baggage claim on
  a credential not itself bound to that agent — binding evaluation was skipped, and the
  attribution-without-containment state is explicit in the row, never implied. NULL is
  reserved for rows where binding evaluation is not applicable at all (the non-agent rows
  of the P1 unbound-traffic extension).
- For recall, up to 32 result `memory_ids` go in `event_metadata` under the 4 KB cap;
  identifiers are permitted payload, content is not.
- **Person columns (#3165, `f82_3165_mae_people`)**, written once access events for people
  are turned on (see "People (P1 extension, #3165)"):
  - `credential_id`: the verified key's `api_keys.public_id`, on agent rows too. A random
    public id, not personal data; kept on erasure.
  - `client_id`: the registered OAuth client, stored as operation history stores it
    (`services.public_mcp_text.history_client_id`: as is up to 48 characters, else a
    `sha256:` digest prefix).
  - `auth_session_ref`: `auth.session_ref.session_ref_for`, an HMAC of the browser session
    id under `audit_hmac_key` cut to 32 hex characters. Never the cookie. Joins the rows of
    one browser session; rotating the key breaks joins across the rotation. Set to NULL on
    erasure (carve-out column).
  - `context_private`: the context's `is_private` when the row was written, filled by the
    INSERT from `contexts` when the caller does not pass it (agent rows too). It keeps the
    private-context visibility rule applicable after a context is purged.
  - `operation = 'export'`: a completed or refused context export (appended to the
    vocabulary).
- **Migration reality**: RFC-0002's sketch names an older head. F1/P0-2 landed as
  `e63_1274_agents` → `e64_1275_agent_bindings` → `e65_1275_api_keys_agent`; P0-5 landed as
  `e66_1278_memory_access_events`, followed by the `e67_1281_agent_key_workspace` invariant.
  The P0-5 migration is additive-only (blue-green safe), has a symmetric downgrade, and
  the ORM model is imported in both `models/__init__.py` and `alembic/env.py` so it passes
  both integration gates (`backend/tests/integration/test_alembic_migrations.py` round-trip
  and `backend/tests/integration/test_create_all_vs_alembic_drift.py`).

## Privacy rules (normative)

- Events MUST store only: identifiers (UUIDs, key prefixes, opaque correlation tokens),
  operation, outcome, latency, policy decision, and keyed hashes. Events MUST NEVER store
  raw prompts, recall queries, memory summaries/content/details, secret material, emails,
  or IPs/user-agents (volume + minimization; the low-volume `audit_logs` security lane
  keeps IP/UA for its actions — `AuditLog`, `backend/src/models/auth.py`).
- `query_hash` uses **HMAC-SHA256 with a dedicated key** — the `audit_hmac_key` setting
  (`backend/src/config/settings.py`), introduced exactly for keyed hashing of audit
  identifiers with an independent-rotation rationale — never a bare salted hash. Same-query
  correlation across rows works, while recall queries (short, low-entropy natural language)
  stay resistant to offline dictionary attack without the HMAC key; a per-deployment salt
  alone would not survive a DB-plus-settings leak.
- The same keyed hash is applied to `event_metadata.unverified_agent_claim` (a baggage
  agent claim that failed verification is never stored verbatim, and never reaches the
  `agent_id` column).
- Hash columns are 64-hex-char `VARCHAR(64)` (SHA-256 / HMAC-SHA256), the `audit_logs`
  convention.
- `session_id` / `run_id` are contractually opaque correlation tokens (clients MUST NOT
  embed user identifiers, prompts, or other PII); they are stored verbatim after
  charset/length validation — and precisely because a contract is not a control, they are
  inside the erasure carve-out below.

## Append-only enforcement + erasure carve-out (normative)

**DB-trigger append-only with a narrow pseudonymization carve-out; no HMAC chain in P0**
(RFC-0002 D22). A `BEFORE UPDATE OR DELETE` trigger — precedent:
`secret_access_log_append_only` / `secret_access_log_no_mutate()` in
`backend/alembic/versions/e50_1128_secret_store.py`, whose stated rationale is that
application discipline alone is not trusted — blocks **all DELETEs** and blocks **any
UPDATE that changes a column other than `user_id`, `session_id`, `run_id`,
`event_metadata`, or `auth_session_ref`** (the fifth since `f82_3165_mae_people`, #3165). The e50 precedent also adds a `BEFORE TRUNCATE` statement trigger;
P0-5 mirrors that.

The carve-out is exactly those five columns, and exists solely so GDPR/APPI erasure can
pseudonymize and scrub:

- `user_id` is an OAuth sub (personal data) stored without FK;
- `auth_session_ref` links the rows of one browser session (#3165); erasure sets it to
  NULL. The other person columns (`credential_id`, `client_id`, `context_private`) are not
  personal and stay immutable;
- `session_id` / `run_id` are stored verbatim on the strength of a contractual MUST NOT
  (charset validation does not stop a client embedding a person's name);
- `event_metadata.unverified_agent_claim` originates from client-controlled input even
  though it is stored as a keyed hash.

Rejected alternatives: app-discipline only (the weakest tier; this is an audit lane, not a
feedback lane); the full secret-store HMAC chain with per-workspace anti-fork (its
advisory-lock serialization is unacceptable on a path that fires on every `recall` and
every `load_pinned` turn, and memory access does not carry secret-fetch threat levels —
the chain remains the designated P1 upgrade).

## People (P1 extension, #3165)

The P1 extension records people (session, OAuth and plain-key principals with no agent
binding) in this table. It lands in steps; this section grows with them.

**Levels.** `MEMORY_ACCESS_EVENTS_PEOPLE` (read through
`memory_access_event_writer.people_level()`) chooses what is written for people:

- `off` (default): nothing. An emit for a person costs one cached settings read and one
  contextvar read: no I/O, no HMAC, and no session ref is computed by the authentication
  adapters.
- `denies`: every refused operation (one row per refused request, below) and every
  completed context export (`operation="export"`, `result_count` = the exported memories).
  Successful reads and writes write nothing.
- `all`: every operation of the vocabulary, reads and writes alike (`remember`, `update`,
  `forget` and `feedback` included: operation history records changes only on plans that
  have it), plus the read-lane rows below. Needs the `idx_mae_user_occurred` index
  (`f86_3165`): the erasure UPDATE selects by account.

Any level other than `off` refuses startup while `AUDIT_HMAC_KEY` is a public placeholder,
in every environment: person rows store keyed query hashes and session refs that anyone
with row access could otherwise test against the public key. Values are matched exactly
(no case folding; an empty value refuses), so a level a build does not know refuses
startup rather than meaning `off`.

**One deny row per refused request (normative).** Every refused request writes exactly one
`denied` row, for agents and people, at the operation's raise or silent-return site:

| Operation (MAE op, access) | Site | Missing | Refused |
|---|---|---|---|
| reference, `reference(version=N)`, list_revisions (`reference`, read) | `MemoryService._load_readable_memory` | yes | yes; also a memory outside the named context |
| update (`update`, write) | `MemoryService._update_load_authorized` | yes | yes |
| PATCH (`update`, write) | `MemoryService._patch_load_authorized` | yes | yes; a tombstone the caller may write (410) is no refusal and writes nothing |
| forget by id (`forget`, write) | `MemoryService.forget` | yes (the silent `deleted_count=0`) | yes, and the guardrail refusal |
| forget_bulk (`forget`, write) | `MemoryService.forget_bulk` | n/a | one row if any group was refused, naming the context |
| session rollback (`update`, write) | `session_rollback._WriteCheck` | n/a | one row if any memory was refused, naming the context |
| explore (`explore`, read) | `MemoryService.explore` (the seed) | yes | yes |
| feedback (`feedback`, write) | `FeedbackService._stage_feedback` (agent provenance) | yes (missing, or another context) | context level |
| context reads | every deny branch of `PermissionService.resolve_context_for_workspace_read` and `check_context_access` when the caller threads `operation` | yes | yes |
| context writes and pinned reads | `MemoryService._get_context_isolation_params` (remember, forget, forget_bulk, load_pinned, load_guardrails) | yes | yes, the viewer write refusal included |
| MCP context writes (`remember`, `update`, `forget`; write) | the MCP write pre-gate `_resolve_context` (remember, remember_batch, update_memory, forget by id and by `memory_ids`), which refuses before the service site above runs | yes | yes: another workspace than the key's, the viewer write refusal |
| export (`export`, read) | the resolver of `ContextService.export_context` | yes | yes |

- **Same row for missing and refused.** `policy_decision="rbac_denied"`, `context_id` and
  `memory_id` NULL, and metadata holding only what the caller named:
  `{"requested_memory_id", "access"}` when a memory was named,
  `{"requested_context_id", "access"}` otherwise. No reason is stored (it stays on the log
  line), and a memory deny never stores the memory's own context, which would come from
  the database (this applies to agent rows too; rows written before v0.204.0 may still
  hold it).
- **The claim.** The first deny of a request claims it; later denies in the same request
  write nothing. A request is one REST request or one MCP tool call: the REST correlation
  middleware and the MCP authentication install a fresh claim per HTTP request, and
  `execute_tool_call` one per tool call, so each element of a 2025-03-26 JSON-RPC batch
  has its own. The contextvar holds a mutable claim that the request's child tasks share
  (each MCP service call runs under `asyncio.wait_for`, which copies the context), so a
  handler that makes several refused service calls (`forget` with `memory_ids`) writes
  one row. So the memory-level gate (`PermissionService.can_access_memory`,
  which writes agent denies) and the operation's raise site never both write, and a
  per-group gate (forget_bulk, session rollback) writes once.
- **Binding refusals of a memory.** An agent binding that refuses a named memory
  (context level or the per-memory type/source filter) writes the missing memory's row:
  `rbac_denied` with `{"requested_memory_id", "access"}`, without the memory's context or
  `filter_kind`, both read from the stored row. Context-level binding refusals keep
  `binding_denied` with the context the caller named, and shadow `would_deny` rows are
  unchanged. The export drops `requested_context_id` from any row that holds
  `requested_memory_id`.
- **Slot refusals write nothing.** `can_access_memory` answers `False` for a
  slot-suspended workspace after authorization passed; `last_refusal_was_slot` tells the
  operation sites, which then write no row.
- **The gate is silent for people.** `can_access_memory` also filters the candidates of
  successful reads (related memories of a recall, readable revisions), so a person's
  memory deny is written only at the operation sites above. Agents keep their gate rows,
  now one per request.
- **The cap.** Deny rows are permanent (the trigger refuses `DELETE`), so the caller would
  otherwise decide how fast the table grows: at most 60 deny rows per account (agents: per
  agent) per minute and process. When the cap is hit one more row is written with
  `{"deny_rows_capped": true}`; the marker takes a place in the window and no other marker
  is written while it is in it, so any 60 seconds hold at most 60 rows and one marker. The
  rest is dropped with a debug line `mae_deny_capped`. The effective cap is this times the
  worker count.
- **Export.** `GET /api/v1/contexts/{id}/export` writes its row after the export's own
  `audit_logs` row commits: always for agents, at `denies` for people.

**Read lanes (`all`; agents with `MEMORY_ACCESS_EVENTS_AGENT_READ_LANES`).** The lanes
that wrote only denies before v0.204.0 write one `success` row per read, through
`memory_access_event_writer.emit_read_success`:

| `operation` | Surface | Emit point | Row |
|---|---|---|---|
| `list` | MCP | `mcp_server/tools/listing.py` `handle_list` | the context; `result_count` = items returned; `latency_ms` |
| `changes_since` | MCP | `listing.py` `handle_changes_since` | the same |
| `recall_upcoming` | MCP | `mcp_server/tools/memory.py` `handle_recall_upcoming` | the same |
| `recall_nearby` | MCP | `memory.py` `handle_recall_nearby` | the same |
| `explore` | MCP and REST | `MemoryService.explore`, on every success return (the seed with no graph node included) | the seed's workspace and context; `memory_id` = the seed; `result_count` = related memories returned |
| `bootstrap` | MCP (session) | `mcp_server/tools/bootstrap.py` `handle_bootstrap` | `{"lane": "session_bootstrap", "pinned_count", "upcoming_count", "changes_count"}` (a component not asked for has no count); `outcome="partial"` when a component failed |
| `list` | REST, with `context_id` | `api/routes/memory.py` `list_memories` | `{"lane": "memory_list"}`, `{"has_q": true}` when `q` was given |
| `list` | REST, without `context_id` | the same | one row per context of the page, in that context's workspace, with its share of the page; `{"lane": "memory_list_all"}`, `has_q` as above. An empty page: one row with no context, no count and no `has_q`, in the caller's scope as for a deny row |
| `list` | REST | `api/routes/graph.py` `get_graph_data` | `{"lane": "graph"}`; `result_count` = nodes returned |

- **Handler-level emit points (the exception to "service chokepoints").** The low-level
  query functions (`memory_listing.changes_since`, `list_memories`,
  `time_memory.query_upcoming_time_memories`, `geo_memory.query_nearby_memories`) take no
  caller identity, so the narrowest place that knows the caller is the handler. Each lane
  has one handler, so MCP and REST are still covered once each.
- **Summaries, not ids.** List-shaped reads return summaries, so their rows carry counts
  and no id list. The REST list's `q` (a substring filter on summaries) is neither stored
  nor hashed: the row says only that it was given.
- **Session bootstrap.** One `bootstrap` row per session start. Its pinned component calls
  `MemoryService.load_pinned`, which writes its own `load_pinned` row as before; the
  upcoming and changes components are covered by the `bootstrap` row's counts and write
  no rows of their own, as the agent bootstrap summarizes its components.
- **Refused REST list and graph.** Both now pass `operation="list"` to the resolver, so a
  refused one writes the request's deny row (at `denies` and `all` for people, always for
  agents).
- **Cross-context recall: one row per searched context.** A recall over several contexts
  (`context_ids`, at most 20) writes one `recall` row per searched context, in one write
  (one transaction, one deadline). The rows share the trace id and the query hash; each
  carries that context's `result_count` and `content_memory_ids`, and
  `{"cross_context_count": n}`. Results are placed by their memory's context. So each row
  falls under the visibility rule of its own context. This applies to agents too, at
  every level.
- **A recall that finds nothing** (no search hits, or an empty `analysis_cluster`) writes
  its success row as well, with `result_count` 0 (one per searched context for a
  cross-context recall), so a probe that matched nothing is on the trail too.
- **REST list across contexts: one row per context of the page.** The list without
  `context_id` reads the caller's own memories in every context it reaches, private
  contexts and other workspaces included. One row with the page's count and `has_q` in
  the caller's current workspace would tell that workspace's owners and admins about all
  of them, so the page is split by its memories' contexts: each context gets a row with
  its share of the page, in its own workspace (one write per workspace), and falls under
  its own context's visibility rule, as a cross-context recall's rows do. An empty page
  names no context and writes one row in the caller's scope with neither count nor
  `has_q`.
- **Agents (D10).** The lane rows above are written for agent-bound keys only with
  `MEMORY_ACCESS_EVENTS_AGENT_READ_LANES=true` (default `false`): a polling agent would
  otherwise add a row per poll. The agent rows written before v0.204.0 (`recall`,
  `reference`, `load_pinned`, `load_guardrails`, `bootstrap` of `get_agent_bootstrap`,
  writes, exports and every deny) do not depend on it.

**Not recorded at any level** (counts and metadata, or content-delivering reads left for
later): graph, context and memory statistics, tag listings, duplicates and analyses, Sleep
reports, file and attachment downloads, the guardrail digest route, public endpoints and
share keys, and admin-console reads.

**Not recorded at `denies`:** a refusal raised where the caller passes no `operation`
(context metadata routes, statistics, and the MCP context pre-gate of the edge tools,
session rollback and sleep rollback), seat and slot refusals (`FEAT-001`,
`SLOT-001`, raised after membership is established), the capacity lock, and refusals on
the share-key and public surfaces, which never set a person principal.

**Privacy sign-off for `denies`.** Reviewed against D5/D6 of the #3165 design:

- Population: refused requests and exports by people join the trail. A refused request
  names only the ids the caller sent; an export names the context and the count.
- Existence oracle: rows are attributed to the caller's scope, look the same for a missing
  and a refused target, are written once per request, and carry no database-derived id.
  A multi-workspace account's refusal of an id in workspace B, made while its scope is A,
  lands in A; the reader rules (a later change) keep requested ids from workspace readers.
- Query text and memory content are never stored; deny rows carry no query hash.
- Residuals: the trail is detection, not prevention; lost rows are an ERROR line; the cap
  is per process; `local:` account ids are stored as issued.

**Privacy sign-off for `all`.** Reviewed against §5 of the #3165 design:

- Population: every memory operation of a person joins the trail, successful reads
  included. Workspace owners and admins will be able to see which member read which
  shared context and memory, and when (private contexts stay their creator's); the
  operator tells their users before enabling it.
- Stored per row: identifiers, the operation, outcome, time, latency and counts. A
  recall row also holds the per-account query hash and the ids of the memories whose
  content it returned (at most 32), as agent rows did. List-shaped rows hold counts only.
  Never stored: memory content, summaries, query text (the REST list's `q` included),
  secrets, addresses, IP addresses or user agents. A marker test runs recall, list,
  changes_since, bootstrap and the REST list with `q` as session, OAuth, plain-key and
  `local:` accounts and finds no marker in any row.
- Volume and load: one row per audited operation, written inline on a second pooled
  connection under the 0.5 s deadline; past it the row is dropped with the ERROR line.
  The sizing addendum of the retention plan applies before enabling.
- Erasure: unchanged (account id pseudonymized, session ref cleared); the new index keeps
  the erasure UPDATE off a table scan.
- Residuals: as for `denies`, plus rows dropped at the deadline when the pool is short,
  and a workspace owner remains all-powerful in their own workspace.

- **Principal.** The per-request `HistoryPrincipal` (`auth/history_principal.py`) carries
  the key's public prefix, the keyed session ref and the bound workspace
  (`scope_workspace_id`: a workspace-scoped key's workspace on REST and MCP, or the
  workspace of an MCP connection bound by URL, key or default context). Recorded kinds:
  `session`, `api_key`, `oauth`. Resource tokens, management grants, operators, system
  jobs and unknown principals write nothing.
- **Caller scope (deny rows, one success lane).** A deny row is attributed to the caller's
  scope, never the target's: the agent key's workspace; for a person the bound workspace,
  else the account's current workspace; with none of them no row is written. One success
  row is attributed the same way: the REST list without `context_id` (lane
  `memory_list_all`) whose page is empty, which has no context to be placed by, so its
  row (with `context_id` NULL, no count and no `has_q`) can land in the account's current
  workspace. Any other person row with no target workspace is dropped, as on the agent
  path, never written in the current workspace.
- **Query hash.** A person's row hashes the query per account
  (`HMAC("kagura-mae-q:v2:" + user_id + NUL + query)`), so hashes do not correlate across
  accounts. Agent rows keep the deployment-keyed hash.
- **Live-user guard.** A person row first locks the account row `FOR KEY SHARE`
  (`lock_timeout` 500 ms) in the writer's independent session. No row means the account is
  gone or being erased, and nothing is written, so no row with a raw account id lands after
  the erasure's UPDATE. The lock conflicts only with erasure's `FOR UPDATE` / `DELETE`.
- **Bounded, loud loss.** Every write (agent rows too) runs under a 0.5 s deadline around
  checkout, guard, insert and commit, because it holds a second pooled connection while
  the request holds its own. The write is a task of its own: past the deadline it is
  cancelled and unwinds (rollback, connection close) without the request waiting for
  it. A lost row is the ERROR line
  `memory_access_event_write_failed` (`error_type="deadline"` for the deadline) and
  increments `dropped_row_count()`; that line is the alert signal for lost rows. A durable
  marker in the same database would fail together with the write, so none is attempted.

## Readers (#3165, normative)

Two routes read this table, both through `services/memory_access_event_reader.py`, where
their visibility rule and answered fields live. The operator export of #3166
(`services/audit_envelope.py`, `services/audit_export.py`) does not use this module: it
builds its access-event lines itself, with its own metadata allow-list
(`models.memory_access_event.MAE_METADATA_KEYS`), no visibility rule, and `query_hash`
included ([Audit trails](../ops/audit-trails.md#export)). A new reader that is not
operator-only goes through this module or applies the same rules:

- `GET /api/v1/workspaces/{workspace_id}/access-events`: an owner or admin of the
  workspace, browser session only, no plan gate. Rows are filtered by the caller-attributed
  `workspace_id` column (the rule of the CSO review below), then by the operation-history
  rule for private contexts: a row is answered when it has no context; or its context
  still belongs to this workspace and is shared or created by the reader (or an account
  linked to the reader), and the row was not recorded private unless the reader created
  the context; or its context no longer exists and the row was recorded as shared
  (`context_private` false). A moved context's rows are hidden from the old workspace. A
  purged private context's rows, and rows of a purged context written before
  `context_private` existed, are hidden from every workspace reader, the context's
  creator included (the creator is not recorded on the row).
- `GET /api/v1/admin/access-events`: the system admin, every workspace (soft-deleted and
  purged ones included), no visibility condition.

What a row answers, on both routes:

- `query_hash` is never answered; `has_query` says whether the row holds one. A workspace
  admin could otherwise confirm a guessed query against a member's rows, and a system
  admin one account at a time. The column is for operators only (SQL and the export).
- `auth_session_ref`, `session_id` and `run_id` are not answered, the export's rule
  (`ACCESS_EVENT_COLUMNS_LEFT_OUT`): the session ref links one person's rows and erasure
  cannot reach a copy of it; the other two are client-supplied tokens. `auth_session_ref`
  remains a filter, for an operator who computes the ref of a known session.
- `event_metadata` passes the export's allow-list, `MAE_METADATA_KEYS` with the kind of
  each value (`audit_envelope.filtered`); a test keeps the reader on that list. The
  erasure marker (`{"redacted": "erased_subject"}`) is answered on both routes. The ids a
  refused caller named (`requested_context_id`, `requested_memory_id`) are answered on the
  system-admin route only, and `requested_context_id` is dropped whenever
  `requested_memory_id` is present: agent rows written before #3165 stored the memory's
  own context there, read from the database. On the workspace route the memory id lists
  (`content_memory_ids`, `memory_ids`) are answered only on rows that have a context: a
  row without one (a refused request, a shadow row-filter aggregate) can name memories of
  a context the reader does not see. On a row with a context, each listed id is answered
  only when its memory is, at read time, in the row's own context or in another context
  the reader may see (in the workspace, shared or created by the reader or a linked
  account): a cross-context recall records its first context but lists the content ids of
  every context it read, and a context can turn private, or a memory move, after the row
  was written. One query per page looks up the listed ids' memory rows (soft-deleted rows
  included). An id with no memory row left is dropped from a `recall` row, whose context
  cannot be established, and kept on the other writers' rows, which list memories of the
  row's own context only. A list left empty is left out. The `memory_id` filter follows
  the same rules, so a row is not found through an id it would not answer.
- Every read needs a time window (`since` defaults to `until` minus 7 days, `until` to
  now, at most 31 days) and runs under a 5 s transaction-local `statement_timeout` (503
  `access_events_query_timeout`), because the `credential_id`, `client_id`,
  `auth_session_ref` and metadata filters have no index of their own. `context_id` uses
  `idx_mae_context_occurred` (revision `f85_3165`).
- Each read writes one `audit_logs` row `access_events_read` (category `audit_read`),
  committed before the answer: the non-personal filter values, the window, the page size
  and the count, whether each of `user_id`, `credential_id`, `client_id` and
  `auth_session_ref` was given, and `user_id_filter_hash`, a keyed hash of the `user_id`
  filter (`HMAC("kagura-aer-user:v1:" + user_id)`, 32 hex characters) that the audit-log
  read and the audit export do not answer. A read whose row cannot be stored answers an
  error and no rows.

## Data-boundary classification + erasure lane (normative)

**Erasure = pseudonymize-and-keep, wired in from day one, for every new table**
(RFC-0002 D23):

- `memory_access_events` — and the sibling P0 tables `agents` and
  `agent_context_bindings` — are classified in `OPERATIONAL_TABLES` in
  `backend/src/models/data_boundary.py` **in the same PRs that create them**. This is
  CI-enforced: unclassified tables fail `backend/tests/test_derived_layer_boundary.py`.
- Account erasure (`backend/src/services/account_erasure_service.py`) adds, for the erased
  subject:
  - a `_pseudonymize_field` pass over `memory_access_events.user_id` (salted SHA-256 with
    the `audit_pseudo_salt` setting, `backend/src/config/settings.py` — same lane as
    `_pseudonymize_audit_logs`);
  - a pseudonymizing rewrite of `session_id` / `run_id` (salted-hash rewrite, matching
    `_pseudonymize_field`);
  - an `event_metadata` scrub for rows belonging to the erased subject — the "correlation
    tokens are opaque" contract is not trusted to keep PII out of client-controlled
    columns (trusting the contract there is precisely the `llm_call_log` lesson).
- The same two-sided closure covers the sibling tables: `agents.owner_user_id` and
  `agent_context_bindings.created_by` are OAuth subs with no FK and are pseudonymized via
  the same `_pseudonymize_field` lane; `agent_sessions` receives identical treatment when
  it materializes in P1.

Rejected alternative: hard-delete on erasure like `usage_stats`
(`account_erasure_service.py` deletes those rows outright) — correct for billing rows keyed
to a user, wrong for an access-audit trail whose remaining value is non-personal.

## Deny-logging layer — CSO review (existence-oracle concern)

**Concern under review.** A table of denied accesses is itself a reconnaissance surface if
mishandled: (a) if a deny row were attributed to the *probed* workspace, that workspace's
audit readers would learn about cross-tenant probes naming their identifiers — and,
symmetrically, a prober could confirm a target's existence by observing which of its
requests produce rows readable somewhere; (b) if the deny response itself were enriched,
the uniform-404 posture (CWE-639) would break; (c) if requested identifiers were stored in
authoritative columns, a NOT NULL `workspace_id` could not be satisfied for probes of
nonexistent targets without fabricating or leaking target data.

The review was conducted against two **fixed inputs** (both normative, from RFC-0002 D34
and the deny-attribution rule):

1. **P0 audited population = requests carrying verified agent identity only.**
   Unbound-traffic auditing (all-principal deny logging, the population that contains
   today's dominant cross-tenant probe traffic) is a **P1 extension, setting-gated,
   default off, separately CSO/privacy-reviewed**. P0 deny logging therefore observes
   exactly the population whose identity is already authenticated — it adds detection for
   that slice and changes nothing for anyone else.
2. **`workspace_id` on denied events is always the CALLER's credential workspace scope**
   (the key's workspace for workspace-scoped keys, the current workspace for session
   principals), **never the target's**. Requested context/workspace identifiers go only
   into `event_metadata` as unverified claims. Consequences: deny rows never surface in a
   probed workspace's audit reads (no cross-tenant existence oracle); probes of
   nonexistent contexts still satisfy the NOT NULL column; and the row's authoritative
   columns contain only caller-derived, credential-verified data.

**Review findings (accepted posture):**

- **External uniformity is preserved.** Denied accesses are logged internally with the real
  deny reason while the external response stays uniform (`context_not_found` /
  uniform 403/404 — RFC-0002 D29), mirroring the existing log-only private-reason pattern
  in `PermissionService` (`backend/src/services/permission_service.py`, CWE-639 posture).
  Audit rows are never returned to callers on any request path.
- **A deny row records** `outcome='denied'`, the true reason in `policy_decision`
  (`binding_denied` vs `rbac_denied`) or metadata, and the *requested* identifiers only in
  `event_metadata` as unverified claims — which is where probe attempts become visible to
  the workspace's own operators.
- **The audit read surface (P1 fleet dashboard) MUST be workspace-scoped** — filtered by
  the caller-attributed `workspace_id` column — so the table never becomes a cross-tenant
  existence oracle in the read direction either. This is a standing requirement on any
  future read/export surface over this table, including the P1 OTel export. The readers
  of #3165 meet it: the workspace route filters on that column and answers no requested
  id; only the system admin reads across workspaces ("Readers" above).
- **Deny-capture layer (deferred question, settled here): service-layer post-resolve
  capture in P0.** RFC-0002 left "MCP dispatch pre-resolve vs service post-resolve" to F3.
  Decision: capture denies at the same service-layer chokepoints as success events.
  Rationale: (i) chokepoint emission is already the mechanism that makes audit
  surface-invariant across MCP and REST — a dispatch-level capture would be MCP-only and
  need a parallel REST twin, two capture points to keep honest; (ii) the main advantage of
  dispatch-level capture is catching malformed-ID probes, but in P0 the audited population
  is verified-agent traffic, where a malformed identifier is an `invalid_arguments`
  client bug, not a meaningful probe signal — the probe population that motivates
  pre-resolve capture is unbound traffic, which is exactly the P1 extension; (iii)
  post-resolve capture has the caller's verified scope in hand, so fixed input 2 is
  trivially satisfiable. The dispatch-level option is re-examined as part of the P1
  unbound-traffic extension's own CSO review.
- **Residual (stated plainly):** audit is detection, not new prevention; a workspace owner
  remains all-powerful inside their own workspace; and P0 deny logging does not see probes
  from unbound principals — that visibility arrives only with the P1 extension.

## Writer posture (normative)

**Hot-path-safe and fail-open in P0** (RFC-0002 D24): the writer runs on an independent
session, swallows failures with a structured warning, and logs `error_type` — never
`str(exc)` (the credential-leak guard established in
`backend/src/services/llm_call_log_writer.py`; same posture as `log_usage` in
`backend/src/utils/usage_logger.py`, where logging must never break the main flow).
Validation errors always raise. Rationale: P0 policy decisions are advisory, so a dropped
event degrades observability, not security. Rejected alternative: synchronous fail-closed
writes (turns audit-DB latency into recall latency). When P1 PolicyRevision lands,
policy-bearing bootstrap/`load_pinned` responses upgrade to synchronous
audit-before-return; whether `denied` events must also be written synchronously is decided
with the P1 policy design.

## Retention and quota invisibility

- Separate table precisely so `usage_stats` row-count consumers never need exclusion
  filters (the `context_read_attributions` rationale).
- v1 ships with unlimited retention, no partitioning, and an explicit escalation trigger
  documented in the model docstring (the `llm_call_log` pattern,
  `backend/src/models/llm_call_log.py`): **100M rows or 12 months, whichever first**.
  Under the P0 population this is ≥1 row per recall plus per `load_pinned` per
  **agent-bound** turn, so volume scales with agent adoption rather than total traffic;
  the P1 unbound-traffic extension MUST re-open this sizing (F7) before it can flip on.
- Monthly range partitioning on `occurred_at` is the pre-designated, additive escalation
  response; partitioning-vs-TTL needs production data (F7 ops issue).
- **No sampling in P0**: an audit lane that samples is not an audit lane; revisit only at
  the escalation trigger.

## Relation to existing event lanes

| Lane (verified in-tree) | Role | Why `memory_access_events` does not replace it |
|---|---|---|
| `usage_stats` (`backend/src/models/auth.py`) | per-request quota/billing | billing rows must survive as billing; access events are audit-shaped and quota-invisible |
| `audit_logs` (`backend/src/models/auth.py`) | low-volume security mutations | different volume class and writer discipline; stays the security-mutation lane (agent/binding CRUD writes go here, not to this table) |
| `llm_call_log` (`backend/src/models/llm_call_log.py`) | LLM cost ledger | records provider spend, not memory access; different consumers |
| `retrieval_feedback` (`backend/src/models/retrieval_feedback.py`) | learning signal (DERIVED_MOAT lane, `data_boundary.py`) | stores query text by design for offline analysis; feeds ranking — audit must never feed ranking |
| `context_read_attributions` (`backend/src/models/auth.py`) | cross-context billing attribution | telemetry-grade CASCADE semantics, deliberately opposite to this table's no-FK posture |
| `secret_access_log` (`backend/src/models/secrets.py`) | tamper-evident secret-fetch audit | stronger regime (HMAC hash chain) justified by its threat model; remains separate |

## Sign-off checklist (maps to #1260)

- [x] Append-only audit for recall / reference / remember / update / forget / load_pinned /
      bootstrap / feedback — rows store identifiers, outcome, latency, policy decision, and
      keyed (HMAC) hashes; never raw prompts, retrieved content, secrets, or PII (canonical
      DDL above; privacy rules normative; enforcement via the `e50_1128` BEFORE
      UPDATE OR DELETE trigger precedent)
- [x] Data-boundary classification + erasure lane: `OPERATIONAL_TABLES` classification in
      the creating PRs (CI-enforced by `test_derived_layer_boundary.py`); append-only
      trigger carve-out limited to `(user_id, session_id, run_id, event_metadata,
      auth_session_ref)` (the fifth since `f82_3165`);
      pseudonymize/scrub pass for erased subjects via the existing
      `account_erasure_service` `_pseudonymize_field` lane
- [x] Deny-logging layer: CSO review of the existence-oracle concern completed against the
      two fixed inputs — (1) P0 audited population = requests carrying verified agent
      identity only, with unbound-traffic auditing a P1 setting-gated, default-off,
      separately reviewed extension; (2) `workspace_id` on denied events is always the
      caller's credential workspace scope, never the target's, with requested identifiers
      recorded only in `event_metadata` as unverified claims — and the deny-capture layer
      settled as service-layer post-resolve in P0
