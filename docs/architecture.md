# Architecture Overview

Kagura Memory Cloud is built with a modern, scalable architecture designed for production use. It implements the **LLM Knowledge Base** pattern (Karpathy's [LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)) at team scale — see [LLM Knowledge Base — 5-Layer Mapping](#llm-knowledge-base--5-layer-mapping) below.

## LLM Knowledge Base — 5-Layer Mapping

Karpathy's pattern describes any "living knowledge base" as 5 layers. Kagura's implementation:

| Layer | Karpathy's intent | Kagura implementation | Code location |
|---|---|---|---|
| **Ingest** | Raw source intake | REST `/api/v1/memory`, MCP `remember`, R2 file storage (binary blobs), resource tokens for external feeds | `backend/src/api/routes/memory.py`, `backend/src/api/routes/files.py`, `backend/src/services/resource_indexer.py` |
| **Compile** | LLM rewrites raw → structured wiki pages | **MCP-as-compile-API**: chat agent emits structured `remember(summary, content, type, tags, importance)` per fact (continuous micro-compile). Sleep Maintenance phases (consolidation, deduplication, edge formation) handle batch consolidation. | `backend/src/mcp_server/tools/memory.py`, `backend/src/services/sleep/orchestrator.py` |
| **Index** | Page-level TOC for navigation | **Triple-index, all auto-maintained**: BM25 (keyword) + Qdrant vector (semantic) + Hebbian graph (relational). Context-level TOC via `list_contexts` / `get_context_info`. | `backend/src/services/search_service.py`, `backend/src/services/graph_service.py`, Qdrant collection |
| **Query** | Read pages directly, retrieve when needed | Hybrid Search (60% semantic + 40% BM25), AI Reranker (Voyage / Cohere / Self-hosted (Ollama, vLLM)), `explore` graph traversal for serendipity | `backend/src/services/search_service.py`, `backend/src/services/reranker_service.py` |
| **Enhance** | Compounding loop — answers feed back as new pages | **Hebbian learning** (opt-in, `RECALL_ASSOCIATION_LEARNING_ENABLED`): a `recall()` strengthens edges between co-retrieved memories (zero LLM cost background graph evolution). Sleep Maintenance phases reorganize periodically. **Explicit write-back**: `/kagura-memory:session-summary` skill encourages user/agent to file synthesized answers as new memories — opt-in to avoid noise. | `backend/src/neural/`, `backend/src/services/sleep/`, `plugins/kagura-memory-claude/skills/session-summary/SKILL.md` |

**Difference from Karpathy's pattern**: Kagura targets team/org scale (multi-tenant DB) and treats each `remember()` as a micro-compile (continuous), where the LLM Wiki pattern targets personal scale (~100 markdown pages) with batch wiki rewrites. The compile interface is schema-enforced (Pydantic `MemoryCreate`) rather than free-form prose.

## System Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                     Client Applications                      │
│  (Claude Desktop, Claude Code, ChatGPT, Codex, Google       │
│   connected apps, Microsoft 365 Copilot, Web UI, Custom)    │
└─────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────┐
│                    Authentication Layer                      │
│  Sign-in: Google / GitHub OAuth, email + password,          │
│           passkeys, TOTP MFA                                │
│  MCP / API: OAuth2 server (incl. device code), API keys,    │
│           share keys, resource tokens, sync service tokens  │
└─────────────────────────────────────────────────────────────┘
                              ↓
┌──────────────────────┬──────────────────────────────────────┐
│   MCP Server (HTTP)  │          REST API (FastAPI)          │
│  - 77 MCP Tools      │  - Memory CRUD                       │
│    (22 listed by     │                                      │
│     default: `core`) │                                      │
│    (memory / agent   │  - OAuth2 endpoints                  │
│     substrate/control│  - API Key + Agent management        │
│     / edges / context│  - Agent state + feedback lanes      │
│     / files / analysis│ - Resource Ingest API               │
│     / resources /    │  - Admin: sleep-reports, neural cfg  │
│     sleep / usage)   │                                      │
│  - Session Mgmt      │  - Sync platform, erasure, public    │
│  - JSON-RPC          │    MCP endpoints, operator console   │
└──────────────────────┴──────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────┐
│                      Service Layer                           │
│  MemoryService │ SearchService │ EmbeddingService           │
│  GraphService │ HebbianLearner │ WorkspaceService           │
│  PermissionService │ SleepOrchestrator │ LLMService         │
│  ResourceIndexer │ ContextService │ QuotaService            │
│  AgentRegistryService │ AgentBindingService │               │
│  AgentBootstrapService                                      │
└─────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────┐
│                     Data Access Layer                        │
│  SQLAlchemy async models (backend/src/models/)              │
│  + repositories for memories, edges, graph, config, users   │
│    (backend/src/repositories/); other queries live in       │
│    their services                                           │
└─────────────────────────────────────────────────────────────┘
                              ↓
┌──────────────┬──────────────┬──────────────┬───────────────┐
│  PostgreSQL  │   Qdrant     │    Redis     │  External API │
│  - Memories  │  - Vectors   │  - Sessions  │  - Embedding: │
│  - Workspace │  - BM25      │  - Cache     │    OpenAI or  │
│  - Resources │  (single     │  - Rate Lmt  │    self-hosted│
│  - Graph     │   collection)│              │  - Rerank:    │
│              │  or LanceDB  │              │    Voyage /   │
│              │  (lite)      │              │    Cohere     │
│              │              │              │  - LLM lanes  │
│              │              │              │  - Resend,    │
│              │              │              │    R2 / S3    │
└──────────────┴──────────────┴──────────────┴───────────────┘
```

Billing is not in this repository: in-process Stripe billing was removed in #1096, and plan entitlements arrive through the internal billing API.

## 3-Layer Memory Architecture

### Layer 1: Summary
- **Purpose**: Quick search and retrieval
- **Content**: Concise summary (10-500 characters)
- **Storage**: PostgreSQL + Qdrant vector
- **Use case**: Initial search results

### Layer 2: Context Summary
- **Purpose**: Understanding context
- **Content**: Medium explanation (max 2000 characters)
- **Storage**: PostgreSQL
- **Use case**: Showing search result previews

### Layer 3: Details
- **Purpose**: Complete information
- **Content**: Full content + structured metadata (JSON)
- **Storage**: PostgreSQL
- **Use case**: Detailed view after selection

## Hybrid Search System

```
User Query
    ↓
┌─────────────────────────────┐
│  Query Processing           │
│  - Tokenization (Sudachi    │
│    for Japanese)            │
│  - Embedding (configured    │
│    provider)                │
└─────────────────────────────┘
    ↓
┌──────────────┬──────────────┐
│  Semantic    │   BM25       │
│  (Vector)    │  (Sparse)    │
│  60% weight  │  40% weight  │
└──────────────┴──────────────┘
    ↓               ↓
Results A       Results B
    └───────┬───────┘
            ↓
    ┌───────────────┐
    │  Fusion       │
    │  (weighted,   │
    │  max-normed)  │
    └───────────────┘
            ↓
    ┌───────────────┐
    │  Optional AI  │
    │  Reranking    │
    └───────────────┘
            ↓
    ┌───────────────┐
    │  Reinforce    │
    │  re-rank      │
    │  (per context)│
    └───────────────┘
            ↓
      Final Results
```

### Search Weights
- **Semantic Search**: 60% (better for meaning) — per-context default (`context_search_configs.semantic_weight`)
- **BM25 Full-text**: 40% (better for exact keywords) — a Qdrant sparse vector with IDF (`bm25_weight`); the document side carries the BM25 term saturation and length normalisation per field, with per-context average lengths (`backend/src/utils/sparse_vector.py`, `backend/src/services/keyword_stats.py`, #2984)
- **Fusion**: each lane's scores are normalised by its maximum, then summed with the weights, unless the context's `fusion` setting (`auto` follows `HYBRID_FUSION` while the weights are the defaults) picks reciprocal rank fusion or the keyword floor (`resolve_fusion` in `backend/src/services/search_service.py`)
- **Modes**: `search_mode` = `hybrid` (default), `semantic` or `keyword`; a context can opt into the deterministic query router (`routing_mode`)
- **Reranking**: off by default (`use_rerank`); when on, Voyage `rerank-3-lite` by default, or Cohere or a self-hosted reranker (`backend/src/services/reranker_service.py`); plan-gated
- **Embedding**: OpenAI by default; Cohere, Hugging Face and self-hosted (Ollama / vLLM) providers are supported (`EMBEDDING_PROVIDER`)

## Neural Memory Engine

### Edge Origins

Neural Memory edges carry an `origin` discriminator (`neural_memory_edges.origin`, `VARCHAR(20)`, CHECK constraint `valid_edge_origin`) that controls their lifetime. Three values exist:

| | **`hebbian`** | **`semantic`** | **`declared`** |
|---|---|---|---|
| Source | runtime co-activation in `HebbianLearner` (write side of `recall()` — see Issue #120) | sleep `edge_discovery` (cosine sim ≥ 0.5) | user-asserted via MCP `create_edge` |
| Weight rule | see [§ Formulas](#formulas) — `Δw_ij ← η · (a_i · C_i) · (a_j · C_j) − λ · w_ij`, clamped 0.0–3.0 | `cosine_sim` at creation (0.5–1.0); never modified by decay | user-supplied (default 1.0) |
| Decays | yes — nightly `DecayManager.bulk_decay_weights(only_origin='hebbian')` | no | no |
| Pruned | yes — `DecayManager.prune_weak_edges(only_origin='hebbian')` below `prune_threshold` | no | no |
| Re-verified | n/a | monthly `semantic_edge_reverify` cron drops rows whose endpoint memory has been soft-deleted | n/a |

**Sticky-upsert invariant**: the `create_or_update_edge` upsert path is one-way — a runtime Hebbian co-recall write (which always carries `origin='hebbian'`) **cannot demote** an existing `semantic` or `declared` edge back to `hebbian`. The origin is set by the caller, not derived inside the upsert, so promotion happens only when a non-Hebbian writer chooses a non-Hebbian origin. At runtime, non-Hebbian origins are produced by exactly two writers: the Sleep maintenance `edge_discovery` phase (`backend/src/services/sleep/edge_discovery.py`) writes `origin='semantic'`, and the MCP `create_edge` tool (`backend/src/mcp_server/tools/edge.py`) writes `origin='declared'`. (The one-shot `backend/scripts/backfill_semantic_edges.py` migration script also writes `origin='semantic'` but is not part of the runtime write path.) Runtime Hebbian co-recall never picks a non-Hebbian origin, so it can only leave existing non-Hebbian edges alone — the invariant is "no demotion", not "bidirectional promotion".

**Hebbian writes leave other producers' edges alone (#3018)**: co-recall writes through its own upsert, `NeuralEdgeRepository.upsert_hebbian_edge`, whose `ON CONFLICT` clause decides by the existing row. An edge Sleep `edge_discovery` confirmed (`origin='semantic'` with a type other than `neural_association`, or `metadata.source='sleep_edge_discovery'`) and a `supersedes` edge whatever its origin keep every column: type, weight, confidence, metadata and `created_at`. A `declared` edge only takes the new weight. Seeds stay reinforceable: a k-NN seed (`origin='semantic'`, `neural_association`) and a tag co-occurrence seed (`origin='hebbian'`, `metadata.source='tag_cooccurrence'`) get the new weight and keep their metadata, so the tag seed keeps the marker its seeding guard looks for. The learner's prune (`prune_hebbian_edge`) deletes only hebbian rows and seeds; a declared edge below the threshold keeps its row and takes the low weight. Rows retyped by co-recall before v0.185.0 are not repaired.

**MCP duplicate contract (#1321)**: the sticky-upsert above protects `origin`, but not a declared edge's *values* — so the MCP `create_edge` handler adds its own layer. On an existing (source, target) pair: an auto edge (`hebbian`/`semantic`) gets the asserted values and the response reports `operation: "updated"` with a `previous` pre-image (a hebbian row is promoted to `origin='declared'`; a semantic row keeps `origin='semantic'` per the sticky-origin CASE — the response's `edge.origin` field exposes which happened); a `declared` edge with identical values is a no-op (`operation: "unchanged"`, keeps retries idempotent); a `declared` edge with different values is rejected with `edge_exists` unless the caller passes `overwrite=true` — declared links are provenance and are never silently clobbered. This contract is MCP-only: the repository upsert stays unconditional because SDK/worker replay paths depend on it.

**Background jobs maintaining `neural_memory_edges`**:

- **`DecayManager`** (nightly) — applies exponential decay and prune-below-threshold to `origin='hebbian'` rows only. `semantic` and `declared` rows are skipped.
- **`semantic_edge_reverify`** (monthly, 04:15 UTC on the 1st) — walks `origin='semantic'` rows and deletes any whose endpoint memory has been soft-deleted. Cost is O(edges), not O(memory²), so it stays cheap as contexts grow.

#### Formulas

**Hebbian update** (`backend/src/neural/hebbian.py` — applied per `recall()` for co-activated pairs that pass the semantic-gating threshold `min_similarity_for_edge`, when `RECALL_ASSOCIATION_LEARNING_ENABLED=true`; off by default since #3023):

```
Δw_ij ← η · (a_i · C_i) · (a_j · C_j) − λ · w_ij
```

- `η` — learning rate (`config.learning_rate`)
- `a_i, a_j` — activation strengths of the co-activated nodes
- `C_i, C_j` — confidence / trust scores of each node (poisoning defense — low-trust nodes contribute less)
- `λ` — L2 decay coefficient applied per update (prevents weight explosion; separate from the nightly time-based decay below)
- `w_ij` — current edge weight, clamped to `[0.0, 3.0]`

**Time-based decay** (`backend/src/neural/decay.py` — applied nightly to `origin='hebbian'` only):

```
w_ij(t + Δt) = w_ij(t) · exp(−decay_rate · Δt)
```

After decay, any row with `w_ij < prune_threshold` is removed by `prune_weak_edges`. `semantic` and `declared` rows are decay-exempt by construction (`only_origin='hebbian'` filter), so they survive arbitrarily long Δt — which is the load-bearing property for content-based edge survival as N grows.

#### Edge lifecycle

```
hebbian
  recall() co-activation                 reinforced by next co-recall
  + semantic gating passed         ┌─► weight rises (Δw_ij update)
       │                           │
       ▼                           │
  create_or_update_edge ───────────┘
  (origin='hebbian')               not reinforced
       │                          ┌─► nightly DecayManager
       ▼                          │   weight *= exp(−decay_rate · Δt)
  edge exists ────────────────────┘
       │                          weight < prune_threshold
       └──────────────────────────► prune_weak_edges() removes row

semantic
  sleep edge_discovery
  + cosine_sim ≥ min_similarity_for_edge
       │
       ▼
  create_or_update_edge ──► edge exists (origin='semantic')
  (origin='semantic',           │
   weight=cosine_sim)           │   endpoint memory soft-deleted
                                └─► monthly semantic_edge_reverify removes row
                                    (never touched by DecayManager)

declared
  MCP create_edge tool
       │
       ▼
  create_or_update_edge ──► edge exists (origin='declared')
  (origin='declared')           │
                                │   MCP delete_edge / update_edge
                                └─► row removed or weight updated
                                    (never touched by DecayManager or reverify)
```

**Sticky-upsert detail**: when a co-recall touches a pair that already has a `semantic` or `declared` edge, the existing row's `origin` is **preserved** (no demotion), and the row stays exempt from the nightly decay loop. Only a `declared` edge's weight and a k-NN seed's weight move with the Hebbian formula; an edge Sleep wrote (`edge_discovery`, dedup `supersedes`) keeps its values (see above).

For the reader-friendly framing (hippocampus / cortex analogy and the `1/N²` motivation), see [Neural Memory § Edge Origins](concepts.md#edge-origins) in the concepts doc. For the migration history, deploy runbook, and backfill procedure, see [`docs/operations/semantic-edge-rollout.md`](operations/semantic-edge-rollout.md). For the `Memory.scope` (`working` / `persistent`) lifecycle — which is **orthogonal** to edge origin and managed by Sleep Consolidation — see [Sleep Maintenance](sleep-maintenance.md).

> **Note**: `origin` is one axis. Each edge also carries an `edge_type` (the relation): `neural_association`, `related_to`, `depends_on`, `learned_from`, `continues_from`, `references_file`, and since #1208 `supersedes` and `contradicts` (see [Fact Succession](concepts.md#fact-succession-supersedes--contradicts)). The list is in `backend/src/models/memory.py`.

### Activation Spreading
Graph-based exploration from seed memory:

```
Seed Memory
    ↓
  [depth=1]
    ├── Related Memory 1 (weight=0.9)
    ├── Related Memory 2 (weight=0.7)
    └── Related Memory 3 (weight=0.5)
         ↓
       [depth=2]
         ├── Sub-related 1 (weight=0.8)
         └── Sub-related 2 (weight=0.6)
```

**Parameters**:
- `depth`: Max hops (default: 2, max: 5)
- `min_weight`: Minimum edge weight (default: 0.05)
- `relation_types`: Filter by relation types

### Unified Scoring
`UnifiedScorer` (`backend/src/neural/`) combines several signals with the defaults in `backend/src/neural/config.py`:

```python
score = (
    0.55 * semantic_score +
    0.20 * graph_score +
    0.10 * recency_score +
    0.10 * importance_score +
    0.05 * trust_score
    - 0.25 * redundancy_penalty
)
```

`recall()` does not use it: recall ranks on the hybrid-search scores, then the optional reranker and the reinforce re-rank.

## Agent Memory Substrate Lanes

Beyond the human-facing knowledge base, Kagura is an **agent memory substrate** (epic #885, v0.24.0 / v0.25.0). An autonomous agent loop needs three things a semantic memory store must *not* provide directly: durable exact-match scratch state, an explicit usefulness signal, and a provenance/trust boundary on what may influence behaviour. These ship as **dedicated lanes that sit beside `memories`** — deliberately separate tables so they are **structurally excluded from `recall()`** rather than filtered out at query time. For the reader-facing concept model (the four primitives — delivery / trust / state / feedback — and the "primitives, not new types" decision), see [Concepts › Agent Memory Substrate](concepts.md#agent-memory-substrate).

### Lane separation

| Lane | Table | In `recall()`? | Why a separate lane |
|---|---|---|---|
| Knowledge | `memories` | Yes (Hybrid Search) | The searchable corpus |
| Agent state | `agent_states` | **No** | Exact-match key→value scratch (task, plan step, cursor); semantic search over it is meaningless and would poison results |
| Feedback | `retrieval_feedback` | **No** | Append-only signal *about* recall quality; embedding it would create a feedback-of-feedback loop |

`agent_states` is read by `set_state` / `get_state` (MCP) and `/api/v1/contexts/{id}/state*` (REST); `retrieval_feedback` by `feedback` (MCP) and `POST /api/v1/contexts/{id}/feedback` (REST). Both FK to `contexts` with `ON DELETE CASCADE`, so an agent's state and feedback are erased with their context (GDPR/APPI erasure follows automatically).

### Trust boundary (provenance & behaviour-influencing reads)

The substrate adds a server-enforced trust boundary so that **untrusted external content cannot be silently treated as instructions** (indirect prompt injection — [OWASP LLM01 / LLM03](https://owasp.org/www-project-top-10-for-large-language-model-applications/)):

- **`memories.source_type`** (`VARCHAR(20)`, NOT NULL, CHECK) — **server-stamped** provenance, never client-supplied: `manual` / `file` / `url` / `vault` / `api` / `connector`. Backfilled to `manual` for pre-existing rows by migration `e35_887`.
- **`contexts.trust_tier`** (`VARCHAR(20)`, NOT NULL, default `trusted`, CHECK) — `trusted` or `external`. Connector-fed contexts are `external`.
- **Trust filter** — `recall(filters={"trust_tier": "trusted"})` excludes memories whose context is `external`-tier **and** any `source_type="connector"` memory (defence-in-depth). Applied inside `MemoryService` recall (`backend/src/services/memory_service.py`). Opt-in; intended for any read whose results are fed back to the model as context.

### Feedback eval gate — no self-update loop

The feedback signal is the prerequisite for a future Eval→Skill self-update loop, but **closing that loop is gated**: no mechanism that promotes, demotes, re-ranks, or rewrites memories from feedback ships before the golden retrieval eval gate (#344) is green. The deterministic layer of the eval harness ([`backend/tests/eval/`](../backend/tests/eval/README.md) — leakage check, corpus-schema, stratification, metrics) runs in normal CI; the live P@5 / MRR measurement (`make eval-retrieval`) is the numeric regression gate, not yet wired into CI (#336). Full policy: [Retrieval Feedback & Eval Gate](eval/retrieval-feedback-and-eval-gate.md).

### Connector canonical chat schema

Connectors provisioned via `setup_connector` (#910 / #911) seed a canonical chat **resource schema** at registration: a single `text` field (fulltext+vector indexed) holding the ai-worker's per-message LLM summary. Lineage (`source_uri` / memory details) stays in `event_metadata`, not the payload. Defined in `ConnectorProvisioningService` (`backend/src/services/connector_provisioning.py`).

## Agent Memory & Context Control Plane (v0.49.0 preview)

The control plane extends workspace RBAC rather than creating a second principal system:

1. `agents` registers a workload inside one workspace. The row is a resource, not a credential.
2. An owner-provisioned member key may point to the agent through nullable `api_keys.agent_id`. Verification rejects keys for `suspended` or `retired` agents.
3. `agent_context_bindings` narrows the underlying member/RBAC decision. In `enforce` mode, only bound contexts survive the intersection; in `shadow` mode the legacy permission result remains active while violations are observed.
4. `get_agent_bootstrap` resolves the agent and binding, then composes existing context/pinned/recall/upcoming/state services. It does not introduce a parallel retrieval or ranking path.

Registry, context-level bindings, bootstrap, transport correlation, and the append-only `memory_access_events` audit foundation are implemented. REST middleware and the MCP authentication seam parse W3C `traceparent`/baggage into a request-local correlation context; credential-bound identity has precedence, and missing trace/span IDs are generated server-side. This is observability plumbing, not an authorization input or server-side span exporter. Per-memory type/source filters are enforced on the memory-read lanes (recall, reference, forget, explore, load_pinned, upcoming) for enforce-mode agents as of [#1299](https://github.com/kagura-ai/memory-cloud/issues/1299) — `null` = all, `[]` = deny-all; shadow records `would_deny` without filtering. The audit writer covers bootstrap, load-pinned, feedback, recall, reference, remember, update, and forget with binding deny persistence.

## Database Design

### PostgreSQL Tables

Tables are grouped by domain. The authoritative list lives in `backend/src/models/`.

**Identity & access**
- **users** — User accounts
- **api_keys** — API key management (SHA256 hashed); optional `agent_id` binds an owner-provisioned member key to a registered agent; optional `default_context_id` is the key's MCP default context (#2129)
- **external_api_keys** — OpenAI/Cohere keys (Fernet encrypted)
- **reranker_key_notices** — Acknowledged notices of the reranker key providers (account, workspace, provider, notice version, time); append-only, kept when the key is deleted (#3393)
- **oauth_clients** / **oauth_authorization_codes** / **oauth_tokens** — OAuth2 server; access and refresh token columns hold SHA-256 digests after the staged storage migration is finalized (#2399)
- **oauth_token_storage** — Singleton OAuth token storage mode (`bridge` / `hashed`), read on every issuance; see [OAuth token storage rollout](ops/oauth-token-hash-rollout.md)
- **oauth_grant_settings** — Per-user, per-client grant settings (the app's MCP default context, #2129)
- **audit_logs** — Security-relevant audit trail
- **agents** — Workspace-scoped agent registry with lifecycle (`active | suspended | retired`) and binding enforcement mode (`shadow | enforce`)
- **agent_context_bindings** — Purely subtractive per-agent context read/write/default policy; `allowed_memory_types` / `allowed_source_types` enforce per-memory read filtering (`null` = all, `[]` = deny-all) as of #1299

**Workspaces & contexts** (top-level tenancy)
- **workspaces** — Top-level organizational unit (team / project owner)
- **workspace_members** — Role assignments (Owner / Admin / Member / Viewer)
- **workspace_invitations** — Pending invitations
- **workspace_addons** — Per-workspace addon entitlements
- **contexts** — Memory namespaces scoped to a workspace
- **context_members** — Per-context access (private / shared)
- **context_search_configs** — Per-context hybrid search weights, fusion and reranker tuning

**Memories & graph**
- **memories** — 3-layer memory storage. Carries server-stamped `source_type` (provenance) and `delivery_mode` (`on_recall` / `always` / `on_trigger`)
- **attachments** — Legacy small-file rows (≤5 MB) stored inline as PostgreSQL `BYTEA`. The public `/api/v1/attachments/*` routes are deprecated and return `410 Gone`; new uploads use `file_objects` in R2
- **neural_memory_edges** — Primary Hebbian edge storage (workspace + context scoped)
- **graph_memory** — Legacy per-user row, still written on each Hebbian pass for decay bookkeeping; edges themselves live in `neural_memory_edges`
- **memory_revisions** / **memory_session_rollbacks** — The revision log behind `list_revisions` / `reference(version=N)` and the record of `rollback_session` runs
- **memory_access_events** — Append-only access audit for the agent control plane
- **measurements** — The numeric time series behind `record_measurement`, `recall_series`, `list_measurement_metrics` and `list_measurements`; `memory_id` names the memory an observation was stored with
- **memory_write_receipts** — What a `remember` with observations, or an append, wrote under its idempotency key, so that a retry returns the same ids; the key is scoped to the account, the context and the calling client; deleted with the memory
- **memory_sources** — One row per client registration (OAuth client, API key or agent) and workspace that created a memory, with the opaque id `memories.source_ref` carries; a row goes with its deleted credential, the references on the memories stay. Memory reads return the stored reference and do not join the table; only the connected apps list maps an app to its reference
- **memory_analyses** / **memory_analysis_clusters** / **memory_analysis_assignments** — Memory Analysis runs and their clusters

**Agent memory substrate** (epic #885, v0.24.0 / v0.25.0 — see [Agent Memory Substrate Lanes](#agent-memory-substrate-lanes))
- **agent_states** — Per-context key→value JSON scratch state with optional TTL (`expires_at`); unique on `(context_id, key)`. Structurally excluded from `recall()`
- **retrieval_feedback** — Append-only `helpful` signal per `(context_id, memory_id)`, attributed to `user_id`. Structurally excluded from `recall()`
- (`contexts.trust_tier` + `memories.source_type` add the provenance/trust boundary — see column notes above)

**Resource ingest** (v0.12.0 Resource Foundation)
- **resources** — Normalized Resource entity (UUID PK); satellite tables FK via `resource_pk`
- **resource_events** — Append-only event log (upsert / delete events)
- **resource_schemas** — Versioned schemas declared per Resource
- **indexer_state** — Per-(resource, context) indexer cursor + error metrics
- **resource_tokens** — Per-Resource ingest tokens (workspace-scoped)

Since v0.48.0, REST and MCP batch ingest are thin adapters over `ResourceIngestService`. Quota, identity resolution, UTF-8 byte-size validation, per-event SAVEPOINT handling, partial-success semantics, commit behavior, and post-commit scheduling therefore have one implementation on both surfaces.

**File storage (R2 object storage)** (Issue #485 — see [Object Storage (R2)](#object-storage-r2))
- **file_objects** — One row per uploaded file held in Cloudflare R2. `status` ∈ `reserved | uploaded | failed` (`CHECK`); `storage_backend` is `r2`-only (`CHECK valid_file_storage_backend`); `storage_key` = `{workspace_id}/{sha256[:2]}/{sha256}`. A partial-unique index dedups *active* files per `(workspace_id, lower(sha256))` (excludes soft-deleted and `failed` rows). **This — not `attachments` — is the R2-backed path**; `attachments` is inline Postgres BYTEA.
- **workspace_storage_usage** — Denormalized per-workspace `(used_bytes, file_count)` counter, maintained atomically with `file_objects` inserts/soft-deletes so the quota path reads one row instead of an online `SUM`.

**Plans, quotas & sleep**
- **plan_changes** — Plan history; the current plan is `workspaces.plan_name` (the old `user_plans` table was dropped)
- **usage_stats** — Rate-limit and quota counters
- **sleep_reports** — Per-run Sleep Maintenance summaries (the only record of Sleep's LLM cost)
- **llm_call_log** — Per-call cost ledger for LLM / embedding calls made outside a run (recall embeddings, the write-time supersede check); see [deployment.md](deployment.md#where-cost-is-recorded-sleep_reports-vs-llm_call_log)
- **sleep_actions** — Reversible action audit log (used by `rollback_sleep_run`)

**Configuration**
- **neural_config** — Neural engine per-workspace config
- **config_overrides** — Legacy for configuration: nothing reads it as settings at runtime and the `/config` write routes refuse (#1580). Configuration is env-only; rows are ignored, except the one-time marker `marker:content_chunks_gap_seed` (#2107), whose removal makes the next scheduler leader re-stamp every flag-on context once (with `CONTENT_CHUNKS_REQUIRE_PLAN` on)
- **mcp_tool_descriptions** — Admin-editable MCP tool description overrides

**Other domains** (not detailed here; see `backend/src/models/`)
- **Sign-in & identity** — `webauthn_credentials` (passkeys), `oauth_device_codes`, `oauth_registration_clients` / `oauth_registration_client_uris` (clients an operator allows to register), `oidc_*` (identity-only OIDC provider), `email_signup_requests`, `account_host_profiles` (host profiles an account may use), `share_keys`, `signup_allowlist` / `signup_gate_config`
- **Sync platform** — `sync_*` (services, installations, feeds, runs, records, signing keys and access tokens) and `workspace_integration_*`
- **Erasure** — `erasure_requests`, `vector_erasure_jobs`, `deferred_point_deletes`
- **Public MCP endpoints** — `public_mcp_*` and `public_usage_budgets`
- **Secret store** — `secrets`, `secret_versions`, `secret_grants`, `secret_access_log`, `recipient_pubkeys`
- **Operations** — `scheduled_job_status`, `workspace_operation_history`, `mcp_notices*`, `referral_grants`

### Qdrant Collections

**Design**: single shared collection per embedding model, scoped via payload filters.

- Default collection: `kagura_memories` (OpenAI `text-embedding-3-small`, 512 dims)
- Non-default models: `kagura_memories_{model_slug}_{dim}` (e.g. `kagura_memories_qwen3_embedding_8b_4096`)
- Name resolution: `get_collection_name(model, dimensions)` in `backend/src/db/qdrant.py`
- Isolation: every point carries `workspace_id` + `context_id` in its payload; searches add these as Qdrant filters
- Named vectors: `dense` (VectorParams) + `bm25` (SparseVectorParams) — anonymous vectors are rejected
- Distance metric: Cosine
- Tokenizer: Multilingual (auto Japanese support)

**Features**:
- Semantic vector search
- Full-text BM25 search (sparse vector with IDF; the documents' values are BM25-weighted per field with the context's average lengths; Sudachi tokens for Japanese)
- Metadata filtering (workspace / context / tags / importance)

Prior "1 user = 1 collection" design (`kagura_user_{user_id}`) was replaced by the single-collection migration; no per-user collections remain in new deployments.

For a single-process "lite" setup, `vector_backend=lance` replaces Qdrant with an embedded LanceDB store (the `lite` extra).

### Redis Storage

1. **Sessions**: Session-based authentication (7 days TTL)
2. **Cache**: Embedding cache (24 h TTL), search results
3. **Rate Limiting**: Per-key request counters

### Object Storage (R2)

Binary file uploads are stored in S3-compatible object storage — **Cloudflare R2**
by default — not in Postgres. `storage_backend_type` selects the endpoint
(`r2`, `s3`, `minio`, `s3-compatible`, `aws`; all use the same S3 client,
`backend/src/storage/factory.py`), and the local docker-compose runs MinIO. The
`file_objects.storage_backend` column is still pinned to `r2` by a `CHECK`. R2
access is configured via the `R2_*` environment variables. The canonical schema lives in
`backend/src/models/file_objects.py` + alembic `e03_485_file_objects`; this section
is the conceptual overview (Issue #485). Bucket keys are
`{workspace_id}/{sha256[:2]}/{sha256}` — the `sha256[:2]` sub-prefix spreads objects
to avoid an R2 hot partition.

**Three-step presigned upload** (`backend/src/services/file_storage_service.py`,
route `backend/src/api/routes/files.py`). The server never streams the bytes — the
client PUTs directly to R2, so this flow is **not** usable from the MCP protocol alone:

1. **reserve** — `reserve_upload` validates size / sha256 / content_type, reserves
   workspace quota, inserts a row with `status='reserved'`, and returns a short-lived
   **presigned PUT URL**. `storage_key` may be `NULL` in flight (the
   `valid_file_storage_shape` CHECK exempts `reserved` rows).
2. **PUT** — the client uploads the bytes directly to R2 via the presigned URL.
3. **confirm** — `confirm_upload` verifies the object with `head_object`, then
   transitions `reserved → uploaded`. Idempotent on retry (re-confirming an already
   `uploaded` row with a matching sha256 is a no-op).

**Integrity** — when `R2_CHECKSUM_BINDING_ENABLED` is on (Issues #556 / #574), the
presigned URL is bound to the expected sha256 storage-side so R2 itself rejects a
mismatched body; the caller's claimed-sha256 check is defense-in-depth.

**Lifecycle sweepers** (`backend/src/tasks/file_tasks.py`):
- **Orphan sweeper** (`sweep_orphan_files`, 15-minute interval) — `reserved` rows past
  `expires_at + 1h` are marked `status='failed'` (which frees the active-dedup index),
  their reserved quota is released, and any dangling R2 object is best-effort deleted.
- **Soft-delete GC** (`sweep_soft_deleted_files`, nightly, Issue #552) — hard-deletes
  rows that are `status='uploaded' AND deleted_at IS NOT NULL` and older than the 7-day
  retention window (`_GC_RETENTION_SECONDS`), along with their R2 binaries. Each sweep
  loads candidates against a dedicated partial index.

**Quota** — `backend/src/services/storage_quota_service.py` enforces the per-workspace
byte quota by reading the single `workspace_storage_usage` row (no online `SUM`).

## Security Architecture

### Authentication Flow

```
User → OAuth2 Login → Session Cookie → Access Token
                                    ↓
                            API Key Creation
                                    ↓
                        External API Access
```

### Authorization Model

Authorization is **workspace-scoped RBAC**. Every authenticated request is resolved to a `(user, workspace, context)` triple before any data access.

**System roles** (flag on `users`):
- **System admin**: Operator-level access (user management, system config, admin API endpoints)
- **Standard user**: Default — scoped by workspace membership

**Workspace roles** (per `workspace_members` row):
- **Owner**: Billing, members, contexts, memories, settings
- **Admin**: Manage members and shared contexts, read/write memories
- **Member**: Read/write memories in assigned contexts
- **Viewer**: Read-only access to assigned contexts

**Context-level privacy**:
- **Private** (`is_private=true`): Only the creator can access
- **Shared** (`is_private=false`): All workspace members with the appropriate role

**Agent-bound credentials** add a subtractive layer after the existing RBAC decision. `enforce` mode intersects access with `agent_context_bindings`; `shadow` mode records the would-deny result without narrowing access. Requests made with keys that have no `agent_id` are unchanged.

All checks funnel through `PermissionService` in `backend/src/services/permission_service.py`; clients never supply a raw `workspace_id` without server-side verification.

### Encryption

- **API Keys**: SHA256 hash storage
- **External API Keys**: Fernet symmetric encryption
- **OAuth access tokens**: opaque random strings, not JWTs (1 hour lifetime); signed tokens use asymmetric keys — RS256 for the OIDC provider and the sync service JWTs, EdDSA for the billing handoff
- **OAuth2 client secrets**: SHA-256 hash storage for confidential clients; public clients authenticate without a client secret
- **OAuth / MCP access and refresh tokens**: `sha256$`-prefixed SHA-256 digests in `oauth_tokens.access_token` and `oauth_tokens.refresh_token` after explicit finalization. The additive migration starts in `bridge` mode, retaining raw writes while old binaries are drained. Compatible readers accept existing raw rows and hashed rows, but a stored digest is never accepted as a bearer credential. Finalization hashes all rows, including revoked and expired tokens, validates a hash-only database constraint, and changes the durable mode to `hashed` in one transaction. Token values returned to clients, lifetimes, scopes, rotation, revocation and introspection rules are unchanged. Operators must complete the [staged rollout](ops/oauth-token-hash-rollout.md); applying the schema migration alone does not finish it.

### Signup Gate

The admin-configurable signup gate (`backend/src/services/signup_gate_service.py`) sits in front of the OAuth callback's user-creation step. It applies **uniformly to both GitHub and Google** (since #655 — the original #358 Phase 1 design trusted Google's Consent Screen test-user list, but that list is only strictly enforced for sensitive scopes and is click-through for basic profile scopes).

**Match key**: `(provider, subject_id)` in `signup_allowlist`. `subject_id` is the immutable IdP identity (GitHub numeric ID for github rows, OIDC `sub` claim for google rows). Allowlist grants never match on an email address — that would re-open email-change attacks at the IdP. The one address match (#2785) writes no grant: a pending workspace invitation addressed to the applicant's address admits a new account, in both gate states, only when the provider reports the address verified (`check_signup_access(email_verified=...)`; Google `email_verified is True`, GitHub's verified primary, the email sign-up's followed link). The same eligibility (`SignupGateService._addressed_invitations`) serves OAuth, email sign-up and the invitation preview's `email_signup_available`. A pending Google entry (`pending:<email>`) is promoted only for a verified address. On the accepting side, `GET /invitations/pending` and accept handle an addressed invitation only for an account with `users.email_verified_at` set.

**Modes** (singleton `signup_gate_config.mode`):
- `manual`: signup allowed iff `(provider, subject_id)` is on the allowlist with `state='active'`.
- `github_sponsors` / `both`: Phase 2 (NotImplemented for GitHub today; for Google, falls back to `manual` since sponsorship is GitHub-specific).

**Blocked signup observability**: every blocked attempt writes to `audit_logs` (action=`signup_blocked`) with the email HMAC'd (never plaintext), plus IP / User-Agent for triage. An admission by workspace invitation writes `signup_admitted` (the invitations' public ids, workspaces and inviters; the email HMAC'd), committed with the admission. The blocked redirect to `/signup-blocked?provider=<p>&sub=<first8>` lets the frontend render an admin-contact prompt without leaking the full identity.

**Admin API**: `GET /api/v1/admin/signup-gate/allowlist` answers the allowlist one page at a time (`{items, total, limit, offset}`, newest first), with a `search` on `subject_label` and exact `provider` / `source` / `state` filters (#2831; [API reference](api-reference.md#signup-allowlist)). `POST /api/v1/admin/signup-gate/allowlist` accepts either `{github_username}` (legacy GitHub shape) or `{provider: "google", email}`. Google adds resolve the OIDC `sub` from a pre-existing `users` row — the invitee must complete Google OAuth at least once before they can be allowlisted (pre-OAuth invitation by email is a Phase 2 follow-up).

**Email sign-up** (#1734, `ENABLE_EMAIL_SIGNUP`): `services/email_signup_service.py` creates a password account (`user_id` `email:<uuid>`, no login id) for a verified address under the same controls, through `SignupGateService.email_signup_admissible` (request, non-consuming) and `admit_email_signup` (completion, consuming, staged in the account-creating transaction; a beta invite writes an `email` allowlist row keyed on the new `user_id`). The `email` provider value never admits an OAuth identity. A later Google sign-in with the same address links to such an account inside `RoleManager.ensure_user` only when Google is authoritative for the mailbox (`provider_authoritative_for_address`), under the per-address advisory lock (`lock_address`) every account creation takes; otherwise `email_in_use`. A GitHub sign-in (or a Google one without that authority) may then be connected after an email confirmation (#2786, `services/provider_link_confirmation_service.py`): `ensure_user` raises `ProviderLinkConfirmable` once every other refusal passed, the callback answers `email_in_use` unchanged and a detached task mails a single-use link; completion needs that token and the nonce cookie `/auth/{provider}/login` bound to the sign-in (`auth/oauth_browser.py`), and re-checks the account under its row lock.
Every Google / GitHub callback requires that cookie too (#2791): without it the sign-in ends at `/login?error=oauth_other_browser` before the provider exchange, and no session is opened without it.

## Scalability Considerations

### Horizontal Scaling
- **Backend**: Stateless FastAPI (scale with replicas)
- **Frontend**: Next.js `standalone` server build (`frontend/next.config.ts`)
- **Database**: PostgreSQL connection pooling (asyncpg)
- **Redis**: Cluster mode support
- **Scheduled jobs**: with several backend replicas, one leader process runs the scheduler (`backend/src/tasks/scheduler_leader.py`, #1980)

### Performance Optimizations
- **Async I/O**: All database operations async
- **Connection Pooling**: PostgreSQL `DB_POOL_SIZE` 5 + `DB_MAX_OVERFLOW` 10 per engine (two engines per process); Redis 50 connections per worker
- **Caching**: Redis cache for embeddings (24 h TTL)
- **Batch Processing**: Background tasks with APScheduler

### Resource Usage (per instance)
- **CPU**: 2-4 cores (recommended)
- **Memory**: 4-8 GB (recommended)
- **Storage**: ~100 MB per 1000 memories (PostgreSQL + Qdrant)

## Deployment Architecture

The reference self-hosted deployment (`terraform/single-server/`) is one VM running Docker Compose behind Cloudflare:

```
┌──────────────────────────────────────┐
│        Cloudflare (DNS / proxy)      │
└──────────────────────────────────────┘
              ↓
┌──────────────────────────────────────┐
│     VM (Docker Compose)              │
│  - Caddy (TLS, routing)              │
│  - API (FastAPI) + Web (Next.js)     │
│  - PostgreSQL, Qdrant, Redis         │
│  - optional: ClamAV, Ollama          │
└──────────────────────────────────────┘
              ↓
┌──────────────────────────────────────┐
│  External: object storage (R2 / S3), │
│  embedding / rerank / LLM providers, │
│  email (Resend)                      │
└──────────────────────────────────────┘
```

For local development, `docker-compose.yml` runs the same services with MinIO in place of R2 (API on `localhost:8080`).

## Technology Stack

| Layer | Technology | Version |
|-------|-----------|---------|
| **Backend** | FastAPI | 0.133+ |
| **Database** | PostgreSQL | 18+ |
| **Vector DB** | Qdrant | 1.19 (the client accepts 1.17–1.19) |
| **Vector DB (lite)** | LanceDB | optional `lite` extra |
| **Cache** | Redis | 7+ |
| **Frontend** | Next.js | 16 |
| **ORM** | SQLAlchemy | 2.1 (async) |
| **Auth** | Authlib | 1.9 |
| **Embedding** | OpenAI API or self-hosted (Ollama / vLLM) | Latest |
| **Reranking** | Voyage, Cohere or self-hosted (optional) | Latest |
| **Graph** | PostgreSQL (`neural_memory_edges`) | — |

## Monitoring & Observability

### Logging
- **Format**: Structured JSON logs (structlog)
- **Levels**: DEBUG, INFO, WARNING, ERROR
- **Destinations**: stdout as JSON; the hosting platform's log collector picks it up

### Operations views
- `GET /api/v1/admin/operations/status` — system-admin view, in aggregates, of each scheduled job's last run, each work queue's size and oldest item, and each platform LLM lane's usage (#2768)
- Sync activity and observability endpoints for sync-managed contexts (#2679, #2810)

### Metrics (Future)
There is no Prometheus or OpenTelemetry metrics exporter yet. Candidates:
- Request latency (p50, p95, p99)
- Error rates
- Database query performance
- Memory usage per user

### Health Checks
- `/health` — liveness
- `/readiness` — checks PostgreSQL, Qdrant and Redis connections
- `/api/v1/system/info` — version and deployment feature flags (public)

## Future Enhancements

1. **Multi-region Deployment**: Global CDN + regional databases
2. **Real-time Collaboration**: WebSocket support for shared memories
3. **Advanced Analytics**: User behavior insights, usage patterns
4. **Custom Embeddings**: Fine-tuned models for specific domains
5. **GraphQL API**: Alternative to REST for complex queries
