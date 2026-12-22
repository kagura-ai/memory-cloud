# Design sign-off: `get_agent_bootstrap` composed contract (RFC-0002 F2)

- **Status**: Implemented by [#1276](https://github.com/kagura-ai/memory-cloud/issues/1276) / PR #1282; pinned-cap, REST validation, and MCP error-mapping hardening shipped in [#1281](https://github.com/kagura-ai/memory-cloud/issues/1281)
- **Issue**: [#1259](https://github.com/kagura-ai/memory-cloud/issues/1259) — gating item F2 of RFC-0002
  (Agent Memory & Context Control Plane; RFC text maintained locally, lands in
  `docs/rfc/0002-agent-memory-context-control-plane.md` when published)
- **Consumers**: maintainers and integrators of P0-3 (`get_agent_bootstrap` MCP tool + REST companion),
  SDK maintainers (parity follow-up)
- **Depends on**: [Agent Registry & Context Bindings](agent-registry-and-bindings.md)
  (F1, [#1258](https://github.com/kagura-ai/memory-cloud/issues/1258), implemented by
  [#1274](https://github.com/kagura-ai/memory-cloud/issues/1274) and
  [#1275](https://github.com/kagura-ai/memory-cloud/issues/1275)) for agent/binding resolution

`get_agent_bootstrap` is the single session-start call that rehydrates an agent's cognitive
state: context metadata and usage guide, always-load pinned memories, a trusted-only semantic
recall, upcoming time memories, and the agent-state lane (plus a P1 policy-revision pointer).
It is modeled on the existing composed-read precedent `get_context_info`
(`backend/src/mcp_server/tools/context.py`): resolve context, gather from N services, return
one envelope with embedded instructions.

## Design invariants (normative)

1. **Pure composition at the service layer — no parallel retrieval path.** Every component
   delegates to the exact service chokepoint the standalone primitive uses, so bounds,
   ordering, trust filtering, ranking (including reinforcement re-rank), and IDOR posture are
   **inherited, not re-specified**. A precomputed "bootstrap bundle" table and a new batched
   query engine were both rejected (parallel path, staleness, second scoring surface).
2. **`agent_id` is REQUIRED; agent-less clients are untouched.** Existing MCP/REST clients
   keep using `get_context_info`, `load_pinned`, `recall`, etc. unchanged. Making `agent_id`
   optional was rejected — it would invite "anonymous bootstrap" flows that bypass binding
   narrowing.
3. **The recall component is trusted-tier-only and not configurable in v1.** Bootstrap output
   is behaviour-establishing by definition — exactly the read class the trust filter was built
   for (OWASP LLM01/LLM03). An `include_external` flag and a per-binding override column were
   rejected; an agent that wants unfiltered recall calls `recall()` directly, which is
   separately audited.
4. **The bundle is advisory model-visible context.** It does not and cannot enforce anything;
   hard action allow/deny belongs to an external gateway/runtime. The `instructions` block
   carries the advisory rule that agents MUST NOT store credentials or secret material as
   memory content.

## Component composition table

| Component | Delegated primitive (chokepoint) | Inherited bounds / invariants |
|---|---|---|
| `context` + `instructions` | `_resolve_context_for_read` + context row + search-config fallback, as in `tools/context.py`; `instructions` is the static constant in `tools/_constants.py` alone — the string `get_context_info` returns; the context's `usage_guide` stays in the `context` block as data (before v0.79.0 it was prefixed to `instructions`, [#1682](https://github.com/kagura-ai/memory-cloud/issues/1682)) | uniform `context_not_found` on any deny (CWE-639); API-key workspace confinement via contextvar |
| `pinned` | `MemoryService.load_pinned` | `pinned_cap` default 20 here (load_pinned's own default is `pinned_load_cap`, 100; [#1743](https://github.com/kagura-ai/memory-cloud/issues/1743)), clamp [1, 1000]; deterministic `importance DESC, created_at ASC, id ASC`; `truncated` + `total_available` never silent; partial columns (no `content`/`details`) |
| `recall` | `MemoryService` recall with `filters={"trust_tier": "trusted"}` | trusted-context subquery + `source_type != 'connector'` defence-in-depth; normal recall semantics incl. reinforcement re-rank and access counters — unchanged by design |
| `upcoming` | the `recall_upcoming` window-overlap query | `k` default 20, clamp [1, 100]; `from` is always `"now"`; rows are `recall_upcoming`'s default shape `{memory_id, summary, type, trigger}` — never the full `details` (bootstrap has no `include_details`; fetch one memory with `reference`) |
| `state` | `AgentStateService.list_state_page` | the first keyless `get_state` page: 50 entries in key order within a quarter of `max_chars`, with `has_more` / `next_cursor` (continue with `get_state(cursor=...)`) and `omitted_keys` for a value too large for the page ([#1743](https://github.com/kagura-ai/memory-cloud/issues/1743)); expired rows reaped before return |
| `policy` | P1 pointer only | `null`/skipped in P0; reserved shape `{bundle_id, revision_id, revision, content_sha256}` |

Implementation note (descriptive): the `upcoming` query currently lives in the MCP handler;
composition hoists it into a shared service helper consumed by both the existing tool and the
bootstrap service — the `AgentStateService` dual-surface pattern (`tools/state.py` +
`routes/agent_state.py`). Same predicate, same clamps, no second implementation.

## Request contract

MCP tool (destructive, not read-only, since #1683: a `query` runs recall, whose Hebbian
learning reweights and prunes graph edges — see [Tool annotations](../mcp-tools.md#tool-annotations); strict schema — `additionalProperties: false` is centrally
stamped, and every read param must be declared per the schema policy test
`backend/tests/mcp_server/test_tool_schema_policy.py`):

```jsonc
{
  "agent_id": "uuid",            // REQUIRED. From the Agent Registry.
  "context_id": "uuid",          // optional; default = agent's default binding
  "session_id": "string",        // optional, opaque, <=128 chars, [A-Za-z0-9._-]; correlation only
  "query": "string",             // optional, <=1024; enables the recall component
  "recall_k": 10,                // optional; forwarded verbatim to recall's existing k validation
  "pinned_cap": 20,              // optional (default 20); clamped by the load_pinned clamp to [1, 1000]
  "upcoming_until": "ISO|null",  // optional; "from" is always "now"
  "include": ["pinned","recall","upcoming","state","policy"], // optional selector; default all
  "max_chars": 20000,            // optional reply budget in characters, 10000..100000 (#1743)
  "recall_evaluation": {        // optional #1306 evaluation-only selection evidence
    "seed": 188,                // signed 64-bit deterministic replay seed
    "exploration_floor": 0.05, // exact marginal inclusion-probability floor
    "candidate_pool_k": 100    // authorized trusted pool bound, 1..100 and >= recall_k
  }
}
```

Schema-audit requirement (from #990): before freezing the schema, audit the handler's
top-level `args.get()` keys against the declared `properties` — a read-but-undeclared param
under `additionalProperties: false` freezes a wrong contract.

**When `query` is absent, the `recall` component reports `"status": "skipped"`** — the server
never fabricates a recall query. This holds even when `include` explicitly names `recall`:
an `include=["recall"]` call without `query` returns a skipped recall component, not an
error.

**Evaluation selection evidence.** `recall_evaluation` requires both `query` and the
`recall` component. It over-fetches only through the existing authorized production recall
pipeline; trusted-tier, binding-row, deletion, cluster, and supersession filters run before
candidate identities become eligible. The selector mixes deterministic production top-k
with a seeded uniform subset of the same size, so every reported marginal probability is
exact. A zero floor truthfully reports `1` for deterministic top-k and `0` for every other
eligible candidate. The mode never exposes unselected summaries or content, and the normal
`/memory/recall` response never serializes this internal evidence.

**Default-context resolution.** If `context_id` is omitted, the server resolves the agent's
default binding — the row with `is_default = true`, or the agent's sole binding when exactly
one exists. If the agent has multiple bindings and no default, the call fails with
`context_id_required` — **without enumerating bindings in the error** (no existence oracle).

**REST companion.** `POST /api/v1/agents/{agent_id}/bootstrap` (body = the same fields minus
`agent_id`); router mounted bare with its own prefix per the epic-#885 style; auth is
`APIKeyOrSessionUser`; response models inherit `TZAwareBaseModel`. POST-for-read follows the
`POST /api/v1/memory/pinned` precedent.

## Response contract

```jsonc
{
  "status": "success",
  "degraded": false,                       // true if any component reports "error"
  "agent": {
    "agent_id": "…", "name": "…",
    "binding": { "context_id": "…", "is_default": true }
  },
  "context": { /* byte-compatible with get_context_info's context block */ },
  "instructions": "<the static instructions constant — byte-identical to get_context_info's
                    instructions; the owner-written usage_guide is context.usage_guide, not here>",
  "components": {
    "pinned":   { "status": "ok", "memories": [ /* load_pinned rows */ ],
                  "total_available": 12, "truncated": false, "cap": 100 },
    "recall":   { "status": "ok", "query_hash": "<hmac-sha256>",   // never the raw query
                  "results": [ /* recall verbosity="full" rows */ ], "k": 10, "trust_filter": "trusted",
                  // present only when recall_evaluation was requested
                  "selection_probabilities": { "<actual memory UUID>": 0.05 },
                  "selection_policy": { "name": "deterministic_uniform_mixture_v1",
                    "evaluation_seed": 188, "exploration_floor": 0.05,
                    "candidate_pool_k": 100, "minimum_selection_probability": 0.05,
                    "ranking_policy": { "name": "production_hybrid_recall_v1",
                      "reinforce_enabled": true, "trust_filter": "trusted" } } },
    "upcoming": { "status": "ok", "results": [ /* recall_upcoming default rows: {memory_id, summary, type, trigger} */ ], "from": "…", "until": "…" },
    "state":    { "status": "ok", "states": { "…": {} }, "count": 3,
                  "has_more": false, "next_cursor": null },
    "policy":   { "status": "skipped", "reason": "no_policy_bundle" }
  },
  "correlation": { "agent_id": "…", "session_id": "…", "trace_id": "…", "span_id": "…" },
  "generated_at": "<ISO-8601>"
}
```

**Component sub-envelopes are byte-compatible with the standalone primitives' response
shapes, plus additive bootstrap metadata.** The primitive's response fields appear unchanged
inside the sub-envelope (`load_pinned` → `{memories, total_available, truncated, cap}`;
`recall_upcoming` → its handler's response fields including `results`, in the tool's default
item shape (`trigger`, not `details`); `recall` → `results` in the `recall` tool's
`verbosity="full"` item shape, built by the same projection (#2013: an empty
`context_summary`, `tags`, `superseded_by` or `contradicts` is absent, never `null` / `[]`,
and `score` is rounded to 4 decimals). Two exceptions: a bootstrap row never carries
`supersede_candidate`, which `recall` returns when a live suggestion exists — an agent does
not act on a suggestion in this session-start lane, the `max_chars` fit cannot drop it, and
it would put another memory's summary in the trusted lane; nor `observed_weekday` (#2689),
which follows `observed_at` on `recall` rows — REST `/agents/{id}/bootstrap` serves these
rows too, and the REST responses stay as they were. `folded` (#2123: ids and a count of
the judge-verified older versions folded under the row, no other memory's text) is carried
like in `recall`, and so is `origin` (#3288: who wrote the row, when it is not the
principal's own manual write; one word, no user named); keyless `get_state` →
`{states, count, has_more, next_cursor}`), so clients reuse one parser per primitive whether they call it directly
or via bootstrap. Bootstrap-only fields (`status`, `query_hash`, `k`, `trust_filter`, `from`,
`until`, `selection_probabilities`, `selection_policy`) are additive metadata alongside the
primitive fields, never replacements. Selection probabilities cover the full eligible
trusted evaluation pool, not just returned top-k rows; degraded/error components contain no
positivity evidence. The
component-level `status` vocabulary is `ok | error | skipped` (per-component health); the
**top-level** `status` stays `"success"` per the house envelope convention — the two fields
are different layers, not an inconsistency. A flattened bespoke bundle schema was rejected
(dual maintenance on every primitive change).

## Identity rule (normative)

- For **agent-bound keys**: the requested `agent_id` MUST equal the key's `agent_id`. Any
  mismatch returns uniform `agent_not_found` (nonexistent and not-yours are
  indistinguishable).
- For **credentials not bound to any agent**: only a workspace owner/admin MAY bootstrap an
  agent of their workspace (e.g. for testing), and such calls MUST record
  `event_metadata.on_behalf_of` with the acting `principal_type`, so audit rows minted by
  non-agent operators are distinguishable from agent activity and cannot masquerade as it.
- Authorization layering is strictly additive on the existing chain: first
  `PermissionService.resolve_context_for_workspace_read` with `key_workspace_id` forwarding
  (uniform 404) including `allowed_context_ids` semantics; only then the AgentContextBinding
  check, which MAY narrow and MUST NOT widen access.

## Error and partial-failure envelope

- Identity/authorization failures are **total and fail-closed**: `agent_not_found` (uniform),
  `context_not_found` (uniform, CWE-639), `context_id_required`, `invalid_arguments` — via
  the `_error_response` snake_case codes.
- **Component failures are fail-soft.** If context resolution and binding checks succeed, a
  failing component yields `{"status": "error", "error": "<code>"}` for that component only,
  `degraded: true` at the top level, generic message to the caller, full detail to
  `logger.error(..., exc_info=True)`. All-or-nothing was rejected: a transient vector-store
  error must not deny the agent its pinned memories and state, which are Postgres-only.
- The whole call runs under `execute_with_timeout` with a `TOOL_TIMEOUTS` entry
  (~15 s, `get_context_info` precedent).
- Error-path hygiene: the handler must `await db.rollback()` before returning an error
  envelope (the `get_db()` auto-commit trap; established review finding pattern).

## Rate limiting, side effects, registration (normative)

- **Rate-limit exemption is scoped to query-less calls only.** The tool joins
  `_RATE_LIMIT_EXEMPT_TOOLS` with a justification comment that MUST state the query-scoped
  condition. Rationale: the cited exemption precedents (`get_context_info`, `load_pinned`)
  are exempt precisely because they carry no embedding/LLM cost; a query-less bootstrap
  matches them (Postgres-only deterministic reads). A query-carrying bootstrap runs its
  recall component under the **normal recall rate accounting**; on limit, that component
  degrades to `{"status": "error", "error": "rate_limited"}` while the cheap components
  still return. A session-start tool must remain callable when rate-limited; an unmetered
  recall bypass must not exist.
- The tool is a read: no rows are written except audit/usage. Side-effect semantics are
  inherited per component — `load_pinned` stays Hebbian-free (the "recall()-vs-list" rule);
  the `recall` component keeps its normal counter and reinforcement side effects,
  deliberately (bootstrap reads influence behavior and should reinforce).
- Exactly **one** billable `usage_stats` row per call (`mcp:get_agent_bootstrap`); delegated
  components add none because usage logging is handler-layer, not service-layer.
- Registration conformance: registry entry in `_build_registry()`; membership in
  `_TOOLS_WITHOUT_CONTEXT_ID` (context is optional).
- **Whole-envelope budget** ([#1743](https://github.com/kagura-ai/memory-cloud/issues/1743)).
  The reply is held to `max_chars` characters of compact JSON (default 20,000, range
  10,000–100,000; the unit of `reference`'s #1685 budget) on both surfaces. When the composed
  envelope does not fit, `context_summary` is left out of every pinned and recall item first
  (top-level `context_summary_omitted: true`), then the ok components' item lists are cut from
  the end in priority order — pinned, recall, upcoming — and each cut component carries
  `truncated: true` (pinned keeps its real `total_available`). The state component is budgeted
  up front as a `get_state` page. Truncation is never silent.

## Cross-repo follow-up (implementation checklist)

- `kagura-memory-python-sdk`: the `kagura-mcp` proxy forwards `/mcp` transparently (new tool
  auto-exposed, no change needed), but `client.py`/`cli.py` are per-tool explicit. The SDK
  parity follow-up for `get_agent_bootstrap` is still pending and must be filed separately.

## Sign-off checklist (maps to #1259)

- [x] Response envelope composing context info + trusted recall + pinned + upcoming +
      state with per-component fail-soft status
- [x] Pure composition of existing primitives — no parallel retrieval path, no separate
      scoring; caps/bounds inherited from the composed primitives
- [x] Rate-limit exemption scoped to query-less calls only; query-carrying recall metered
      under normal accounting, degrading to a component-level `rate_limited` error
- [x] Identity rule: agent-bound key equality with uniform `agent_not_found`; owner/admin
      test bootstraps recorded with `on_behalf_of` + `principal_type` metadata
