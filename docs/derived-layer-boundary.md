# Derived-Layer Boundary: raw is exportable, derived is the moat

- **Issue**: [#968](https://github.com/kagura-ai/memory-cloud/issues/968) (moat lever M2)
- **Status**: Adopted
- **Enforced by**: `backend/src/models/data_boundary.py` + `backend/tests/test_derived_layer_boundary.py`
- **Last updated**: 2026-06-11

## The rule

> **Raw memories are exportable; the derived/learned layer is the moat and is
> what compounds with use.**

Raw memories are commodity text. Users own them, and they are (rightly)
portable via the GDPR/JSON export work (#950). The defensible asset is the
**derived layer**: per-context Hebbian edge weights, embedding/importance
calibration, neural co-recall tuning, and Sleep-consolidated structure. That
layer cannot be reproduced by exporting raw text, and it gets better the
longer a context is used.

Every feature touching storage, export, Sleep, or edges must keep these two
properties simultaneously true:

1. **No leakage**: derived signal never moves onto the raw-export surface.
2. **Genuine accrual**: derived signal actually compounds with use — a
   "derived" artifact that is a pure function of the raw data at rest is not
   a moat, it is a cache.

## Layer definitions

| Layer | Definition | Portability |
|-------|------------|-------------|
| **Raw** | Content the user authored or ingested, plus its provenance. Recomputable by nobody — it *is* the user's data. | Fully exportable (#950). Erasable under GDPR (#360). |
| **Derived** | Structure the platform computed or learned **from usage**: co-activation, recall patterns, consolidation decisions, calibration. | Never exported. Erased with the account, but not portable. |
| **Operational** | Platform plumbing: auth, billing, quotas, audit, infra state. | Neither; governed by its own regimes (security, GDPR erasure, cost accounting). |

The machine-readable classification of **every** database table lives in
`backend/src/models/data_boundary.py`. A CI guard
(`backend/tests/test_derived_layer_boundary.py`) fails when a new table is
added without a classification, so the boundary decision is forced at
feature-development time, not discovered at export time.

## Artifact enumeration

### Raw (exportable)

| Table | What it holds |
|-------|---------------|
| `memories` | L1 `summary`, L2 `context_summary`, L3 `content`/`details`, `tags`, `type`, `scope`, user-set `importance`/`confidence`, provenance (`source`, `source_type`, `source_uri`, the creating client's `source_ref`, the last writer's `agent_id` / `session_id`), timestamps, `version` |
| `memory_revisions` | A memory's write events (#2043): the overwritten values of each edit's changed fields, the version, and who wrote it (caller, agent, session — #2044) |
| `attachments` | User file metadata (filename, content type, size) |
| `file_objects` | R2 object records for user uploads (#485) |
| `agent_states` | User-set key/value run state (#889) |
| `measurements` | User-recorded numeric time series — metric, value, unit, observation time (#1333), and the memory an observation was stored with, if any (#3345) |
| `contexts` | User-authored container name/description |
| `resources` | Connected source-of-truth resources |
| `resource_events` | Ingested raw source events |
| `sync_records` | Canonical approved feed record fields (products, FAQ, page sections, reviews) and their feed provenance |
| `sync_chunks` | Temporary raw staging; bodies are cleared on commit, abort and expiry; the receipt rows of a run that never committed are deleted with it 30 days after its upload window |
| `sync_resume_candidates` | Strict source snapshots for explicit manual-to-feed resume; finite lifetime |
| `sync_resume_previews` | Finite human diff: authored summaries, exact hashes and approved public fields |
| `resource_schemas` | User-registered resource schemas |

Also raw: **declared edges** — links the user explicitly created via
`create_edge` (rows in `neural_memory_edges` with `origin='declared'`). The
link topology and its user-set initial weight are user-authored data.

### Derived (the moat — never exported)

| Table | What it holds | Why it compounds |
|-------|---------------|------------------|
| `neural_memory_edges` | Hebbian (`origin='hebbian'`) and semantic (`origin='semantic'`) edge `weight`, `origin`, `confidence`, `edge_metadata` | Strengthened by co-recall, decayed nightly; encodes how *this* context is actually used |
| `graph_memory` | Legacy NetworkX graph JSON | Same learned graph, earlier storage format |
| `embedding_calibrations` | Top-k similarity percentiles (`p25`–`p99`), sample size, TTL | Recalibrated as the corpus grows; tunes seeding thresholds per workspace |
| `router_calibrations` | Per-bucket router arm performance (P@5, MRR@10 per lane × strategy, #1220) | Re-measured per gate run / live traffic; lets per-context routing tuning diverge from fleet defaults |
| `neural_config` | Neural tuning parameters | Operator/learned tuning of the learning loop itself |
| `sleep_reports` | Per-phase Sleep results (`edge_discovery_result`, `dedup_result`, `importance_result`, `consolidation_result`, `reindex_result`), and the coverage positions a run leaves for the next (`coverage_state`: memory ids and timestamps, no text) | Consolidation history; each run builds on prior structure |
| `sleep_actions` | Individual consolidation decisions (merges, promotions, flags) | Same |
| `sleep_related_indexes` | Sleep-built one-hop links over semantic edges: source/target ids, content fingerprints and summary offsets as `evidence`, `checked_at` (#2728) | Rebuilt by Sleep from the learned edges; feeds bounded recall expansion |
| `sleep_lane_decisions` | Sleep's lane picker judgements, one row per judged memory: the model's probability, a closed reason code, the decision's state and the type a pick replaced; ids and a text digest, no memory text (#3245) | Written by the experimental `lane_select` phase; deleted with its memory; erasure deletes the subject's rows |
| `sleep_topic_bundles` | Sleep-built topic bundles (experimental, off by default): the seed memory id, member count, similarity threshold and the report that wrote it; no memory text and no author column (the author is the seed's) (#3245) | Rebuilt by Sleep from the vector neighbours of a seed; a recall renders a current bundle from the live rows |
| `sleep_topic_bundle_members` | The members of a topic bundle: memory ids, each member's text digest, superseded flag and similarity to the seed when the bundle was written; an optional question (question-and-answer form) (#3245) | Deleted with the member memory; a bundle whose members changed is not served until the next run repairs it |
| `hub_tag_cache` | Computed tag co-occurrence hubs (`hub_tags`, `threshold_used`) | Recomputed nightly from observed tag usage |
| `memory_analyses` / `memory_analysis_assignments` / `memory_analysis_clusters` | Memory Analysis cluster structure | Computed structure over the corpus |
| `retrieval_feedback` | Recall feedback signal (#888) | The only sanctioned learning input under the content-reuse policy |
| `bm25_idf_drift_log` | Corpus-derived index statistics | Tracks how the lexical index adapts to the corpus |

Ephemeral derived state also exists outside the DB: Redis
`co_activations:{user_id}` keys (in-flight Hebbian co-activation sums). Same
rule applies — serving-only, never exported.

Some derived tables have an operator read behind the system-admin gate
(`GET /api/v1/admin/sleep-reports`, `GET /api/v1/admin/bm25-drift`,
`GET /api/v1/admin/neural/calibrations`). These are not export surfaces: no
customer credential reaches them, and their response models stay out of
`EXPORT_SURFACE_SCHEMA_NAMES`.

### Why exporting derived fields leaks the moat

- `weight` + `origin` together let a client replay the Hebbian decay schedule
  and reconstruct the learned graph offline.
- Calibration percentiles (`p25`–`p99`) reverse-engineer the similarity
  thresholds that make seeding precise per-corpus.
- Sleep phase results expose consolidation decisions (what was merged,
  promoted, re-weighted) — the distilled output of the maintenance loop.

## Export surface vs serving surface

Paid-integration state (`workspace_integration_states`), service licenses
(`workspace_integration_licenses`) and applied-delivery receipts
(`workspace_integration_events`) are operational billing/authorization data.
They contain bounded access intervals, revisions and opaque billing references,
never memory content, learned signals, payment details or personal identifiers.
They are excluded from raw-memory export, cascade with workspace deletion and
survive ownership transfer. Expiring or replacing rights never deletes content.

Synchronization service registration (`sync_services`), bounded owner consent
(`sync_authorizations`) and retained workspace target bindings
(`sync_installations`) are operational control-plane data. They contain no
worker credentials, feed record bodies or learned signal and do not enter raw
exports. Historical approver identity is nullable and cleared on account
deletion; workspace deletion cascades consent and installation records.

Managed-target ownership/barriers (`sync_managed_targets`), immutable mode
operation receipts (`sync_mode_operations`) and exact approved tombstone proofs
(`sync_manual_retirements`) are operational state. Ownership rows survive feature
disablement and physical target loss, matching retained installation bindings;
historical actor FKs become NULL on account erasure and installation/workspace
deletion cascades the metadata. Resume bodies are raw, expire within 24 hours
(candidates) or 15 minutes (previews), and are purged on replacement/consumption.

Authenticated manual intent (`sync_manual_requests`) is operational attribution,
not content or worker authority. It is valid for at most 15 minutes (bounded by
the original human login) and retained for 90 days; user/token deletion sets its
foreign keys to NULL. Workspace/installation deletion cascades it. A run keeps
its non-sensitive request UUID in its immutable manifest after retention; no
human credentials or raw user IDs are copied there. Versioned sync activity in
`audit_logs` uses existing erasure-aware actor columns, never nested raw human
identifiers, and has a 90-day protocol-specific retention window.

Service credential clients/public signing keys, hashed access-token verifiers
and assertion replay receipts (`sync_credential_clients`, `sync_signing_keys`,
`sync_access_tokens`, `sync_assertion_uses`, #2806) are operational auth state.
They contain no private signing keys or plaintext access credentials and never
enter memory exports. Workspace/installation erasure cascades token verifiers;
global service keys/clients and short-lived replay receipts follow their own
operator revocation and expiry cleanup policy.

The creation sources of memories (`memory_sources`, #3346) are operational
attribution: one row per client registration and workspace, mapping its client,
key or agent id to the opaque reference `memories.source_ref` carries. It holds
no credential, display name or content and never enters exports. The rows
cascade with workspace deletion, and account erasure and user deletion remove
those of credentials that no longer exist.

The workspace-wide seven-day budget of anonymous public calls
(`public_usage_budgets`, #2805) is operational quota state: one row per
workspace with the running period's start, count and number. It contains no
person, address, client identifier or content, never enters exports and
cascades with workspace deletion.

The daily visitors of a public endpoint (`public_mcp_daily_visitors`, #3035)
are operational usage state: one row per endpoint, UTC day and visitor key,
where the key is an HMAC of a value a server reported with a key bound to the
context, the day and the endpoint (the value itself is never stored), plus the
workspace id. No person, call, time-of-day or API-key column and no foreign
key; never exported. The rows age out with the usage events
(`MCP_PUBLIC_TELEMETRY_RETENTION_DAYS`); account erasure has nothing to remove
from them, and on a workspace's hard delete they age out the same way.

The per-day counts of public usage events (`public_mcp_usage_day_counts`,
#3053) and the closed-day marks (`public_mcp_usage_closed_days`) are
operational usage state as well: one row per endpoint, UTC day, workspace,
tool, outcome, route (`mcp` or `rest`) and caller kind (`anonymous` or
`bound_key`) with the number of calls, and one row per UTC day whose counts
are complete. No person, content, document, API-key or visitor column and no
foreign key; never exported. The 04:50 UTC usage purge deletes the counts and
marks of the days past `MCP_PUBLIC_TELEMETRY_RETENTION_DAYS` with the events;
account erasure has nothing to remove from them, and on a workspace's hard
delete they age out the same way.

Derived signal is *supposed* to act on every query — that is its value. The
ban is on **bulk portability**, not on serving:

- **Export surface** (raw): `MemoryResponse`, `RecallResponse`,
  `ReferenceResponse`, `LinkedMemoryRef`, `PinnedMemoryItem`,
  `RelatedTagItem`, `RememberResponse`, `UpdateMemoryResponse` — and any
  future #950 export format. These must never grow a derived-only field.
  Enforced by `test_no_derived_fields_on_export_schemas`.
- **Serving surface** (derived-annotated): `explore()`'s
  `RelatedMemoryResponse` exposes per-query `activation` and `weight`;
  `recall()` exposes a transient `score`. These are query-scoped, ranked
  annotations — acceptable. A new endpoint that returns derived values
  *in bulk* (e.g. "list all edges with weights") is an export in disguise
  and crosses the boundary.

**Documented exception**: `LinkedMemoryRef.weight`. `reference()` surfaces
declared (user-authored) links only, and the user set the initial weight at
`create_edge`. Because edge rows are unique per ordered pair, the live value
can carry a Hebbian-strengthened component; this is accepted for declared
links. New surfaces must not copy this exception without the same
justification (registered in `EXPORT_SURFACE_FIELD_EXCEPTIONS`).
`MemoryResponse.origin` (#3288) is registered there too: it says who wrote the
memory, not where an edge came from, and it is never serialized.

## Feature-review checklist

For any feature touching **storage, export, Sleep, or edges**, answer both
in the PR (this doc is the canonical checklist — reviewers, including
`/kagura-code-reviewer` and `/gh-issue-driven:ship` gate2, should recall and
apply it):

- [ ] **(a) No leakage** — the change does not move derived signal
  (edge weights/origins, calibration values, Sleep results, computed
  clusters/hubs) onto the raw-export surface. New tables are classified in
  `backend/src/models/data_boundary.py`; new export-shaped schemas are added
  to `EXPORT_SURFACE_SCHEMA_NAMES` so the leak guard covers them.
- [ ] **(b) Genuine accrual** — if the change adds derived state, that state
  actually compounds with use (strengthened/recalibrated/consolidated by
  usage over time), rather than being a static cache of the raw data.

## Why now

Pre-1.0 API freeze (#622) and export (#950) are both in flight. This boundary
is set deliberately before either solidifies, so export ships maximally
portable raw data without ever shipping the learned layer, and so new
derived features are designed to compound rather than to cache.
