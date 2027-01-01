"""Global constants for Kagura Memory Cloud.

Issue #273: Extract magic numbers to centralized configuration for maintainability.
All constants are grouped by category with clear documentation.
"""

import re
from datetime import timedelta
from typing import Literal, get_args

# ============================================================================
# Application Version (single source of truth for runtime)
# ============================================================================

APP_VERSION = "0.237.0"

# ============================================================================
# Blue-green deploy colors (#1482)
# ============================================================================
# The only values the active-color marker and DEPLOY_COLOR may take. The
# Literal is the single definition: the settings field, the marker reader and
# the response model all type against it, and the frozenset is DERIVED from it
# (the WORKER_LOCALES pattern) so the runtime check and the OpenAPI contract
# cannot disagree — a color that is not here is refused, never guessed.
DeployColor = Literal["blue", "green"]
DEPLOY_COLORS: frozenset[str] = frozenset(get_args(DeployColor))

# ============================================================================
# Rerank prompt formats (#2020)
# ============================================================================
# RERANK_PROMPT_FORMAT values for the /v1/rerank path (VLLMReranker): auto =
# qwen3 when the served model name contains "qwen3-reranker", else raw; qwen3 =
# the Qwen3-Reranker prompt template; raw = text verbatim (non-Qwen3 cross-
# encoders, or a server that applies the template itself, e.g. vLLM
# --chat-template). The Literal types the settings field; the frozenset is
# derived from it for the runtime check.
RerankPromptFormat = Literal["auto", "qwen3", "raw"]
RERANK_PROMPT_FORMATS: frozenset[str] = frozenset(get_args(RerankPromptFormat))

# ============================================================================
# Context Field Limits (#1193)
# ============================================================================
# Single source of truth for context metadata length caps — enforced
# IDENTICALLY on the REST surface (api/routes/contexts.py ContextCreate/
# ContextUpdate) and the MCP surface (mcp_server tools create_context/
# update_context). Before #1193 the MCP path only documented caps without
# enforcing them, so MCP-written data could exceed the REST cap and brick
# every subsequent save from the web settings UI (422 on untouched fields).
# summary is 2000 (not 500): it is an LLM-oriented field and MCP-written
# summaries beyond 500 chars already exist in production.
CONTEXT_DESCRIPTION_MAX_LENGTH = 500
CONTEXT_SUMMARY_MAX_LENGTH = 2000
CONTEXT_USAGE_GUIDE_MAX_LENGTH = 2000

# #3306: how much of a memory's content its keyword (BM25) fields hold, in
# characters (code points). The indexer (memory_service.memory_keyword_tokens)
# cuts there and the ``content_long`` write lint compares with it. Changing it
# needs a keyword vector rebuild (src.cli.rebuild_keyword_vectors).
CONTENT_KEYWORD_INDEX_CHARS = 2000

# #1743: get_context_info returns the workspace description on every call, and
# it had no cap. New writes are held to this; a longer description stored
# before the cap is served as a preview of this length (description_truncated)
# and may be saved back unchanged.
WORKSPACE_DESCRIPTION_MAX_LENGTH = 1000

# ============================================================================
# Resource ID format (#2284)
# ============================================================================
# The one ``resource_id`` slug format, shared by the REST context update
# (ContextUpdate + ContextService.update_context), the MCP tools
# (update_context, setup_resource, setup_connector, ingest/stat tools) and the
# connector provisioning service. Hyphens are allowed: the MCP tools and the
# connector flow have always accepted them, so stored slugs may contain them,
# and a slug is only ever a URL path segment, a Redis key part or a uuid5 seed
# — none of which treats "-" specially. Python callers use
# ``is_valid_resource_id`` (a ``fullmatch``: ``match`` with ``$`` would let a
# trailing newline through); Pydantic takes ``RESOURCE_ID_PATTERN`` as is.
RESOURCE_ID_PATTERN = r"^[a-z0-9_-]+$"
RESOURCE_ID_RE = re.compile(RESOURCE_ID_PATTERN)
RESOURCE_ID_MAX_LENGTH = 255


def is_valid_resource_id(value: object) -> bool:
    """Whether ``value`` is a ``resource_id`` slug every surface accepts (#2284)."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= RESOURCE_ID_MAX_LENGTH
        and RESOURCE_ID_RE.fullmatch(value) is not None
    )


# ============================================================================
# Memory Content Limits
# ============================================================================

# Maximum size for a single memory (1MB)
# Rationale: Without per-workspace storage quotas, we enforce per-memory limits
#            to prevent DoS attacks and ensure reasonable memory sizes.
#            1MB is sufficient for most use cases while preventing abuse.
MAX_CONTENT_SIZE = 1_000_000  # bytes (1MB)

# Observations one remember call stores with its memory (#3345).
MAX_OBSERVATIONS_PER_MEMORY = 50

# ============================================================================
# Neural Memory / Graph Parameters
# ============================================================================

# Activation spread decay factor (0.0 - 1.0)
# Controls how much activation energy decreases as it spreads through the graph.
# Formula: new_weight = current_weight * edge_weight * SPREAD_DECAY
# - 0.6: Moderate decay (default) - balances exploration vs relevance
# - Higher (0.8-0.9): More exploration, weaker decay
# - Lower (0.3-0.5): Stronger decay, more focused results
SPREAD_DECAY = 0.6

# Maximum graph traversal depth (hops)
# Prevents infinite loops and memory exhaustion in graph traversal.
# - Max recommended: 10 hops (covers most real-world use cases)
# - Typical usage: 1-3 hops for explore() API
MAX_GRAPH_DEPTH = 10

# Minimum edge weight threshold for pruning weak connections
# Edges below this weight are considered noise and can be pruned.
MIN_EDGE_WEIGHT_THRESHOLD = 0.01

# Hebbian weight decay factor for temporal forgetting
# Applied periodically to all edges to simulate memory decay.
# Formula: w_new = w_old * HEBBIAN_DECAY_FACTOR
HEBBIAN_DECAY_FACTOR = 0.95  # 5% decay per application

# Edge weight bounds [min, max]
# All edge weights are clamped to this range.
MIN_EDGE_WEIGHT = 0.0
MAX_EDGE_WEIGHT = 3.0

# ============================================================================
# Search & Retrieval Parameters
# ============================================================================

# Default number of results for recall() API
DEFAULT_RECALL_LIMIT = 5

# Maximum number of results for recall() API
MAX_RECALL_LIMIT = 100

# Default number of neighbors for explore() API
DEFAULT_EXPLORE_LIMIT = 10

# Maximum number of neighbors for explore() API
MAX_EXPLORE_LIMIT = 100

# ============================================================================
# Database & Performance
# ============================================================================

# Maximum queue size for BFS graph traversal
# Prevents memory exhaustion during large graph traversals.
MAX_BFS_QUEUE_SIZE = 10_000

# ============================================================================
# Migration & Validation
# ============================================================================

# Legacy migration dependency map (historical reference).
# Migrations are now managed by Alembic. See backend/alembic/.
MIGRATION_DEPENDENCIES = {
    "067": [
        "062",
        "063",
    ],  # 067 (drop collection_name) requires 062/063 (add workspace_id/context_id)
}

# ============================================================================
# Error Messages (Standardized)
# ============================================================================

# 3-level isolation error message (used across all services)
ERROR_MSG_3_LEVEL_ISOLATION = (
    "3-level isolation requires workspace_id, context_id, and user_id. "
    "Got workspace_id={workspace_id}, context_id={context_id}, user_id={user_id}"
)

# 2-level isolation error message (workspace + context required)
ERROR_MSG_2_LEVEL_ISOLATION = (
    "2-level isolation requires workspace_id and context_id. "
    "Got workspace_id={workspace_id}, context_id={context_id}"
)

# Invalid UUID format error
ERROR_MSG_INVALID_UUID = (
    "Invalid UUID format for {field}: {value}. "
    "Expected valid UUID v4 format (e.g., '123e4567-e89b-12d3-a456-426614174000')"
)

# ============================================================================
# Qdrant Constants
# ============================================================================

# Minimum weight for Qdrant search filters
QDRANT_MIN_WEIGHT_FILTER = 0.0

# Vector dimension for embeddings (OpenAI text-embedding-3-small)
EMBEDDING_DIMENSION = 512

# Supported embedding models: model_name → (dimensions, provider)
EMBEDDING_MODEL_REGISTRY: dict[str, tuple[int, str]] = {
    # OpenAI
    "text-embedding-3-small": (512, "openai"),
    "text-embedding-3-large": (3072, "openai"),
    # Self-hosted (qwen3-embedding, Ollama/vLLM-served)
    "qwen3-embedding:0.6b": (1024, "self_hosted"),
    "qwen3-embedding:4b": (2560, "self_hosted"),
    "qwen3-embedding:8b": (4096, "self_hosted"),
    # Self-hosted (other)
    "nomic-embed-text": (768, "self_hosted"),
    "mxbai-embed-large": (1024, "self_hosted"),
}

# ============================================================================
# Session & Cache TTL
# ============================================================================

# Session cookie expiration (7 days)
SESSION_TTL_SECONDS = 7 * 24 * 60 * 60  # 604800 seconds

# Redis cache TTL for context metadata (1 hour)
CONTEXT_CACHE_TTL_SECONDS = 60 * 60  # 3600 seconds

# Redis cache TTL for workspace metadata (1 hour)
ORG_CACHE_TTL_SECONDS = 60 * 60  # 3600 seconds

# Embedding auto-requeue (#979): the periodic sweep re-claims memories stuck in
# embedding_status='failed' so a transient embedding/Qdrant blip self-heals
# instead of needing the manual admin retry endpoint. Bounded by a retry counter
# so a permanently-poison row (bad input, oversized text) cannot loop forever.
MAX_EMBEDDING_RETRIES = 3
# Backoff before a failed embedding is eligible for auto-retry — gives a
# transient condition time to clear and spaces retries across sweep ticks.
EMBEDDING_RETRY_BACKOFF_SECONDS = 60
# #2363 / #2393: the ``embedding_error`` of every erased author's surviving
# memory, including one already embedded when erasure committed. The erasure
# marks it ``failed`` with the retry budget spent, so
# no sweep recreates its points; the admin retry-failed endpoint (or an
# embedding-model switch of the context) brings it back, and it then embeds
# under the pseudonym. A context merge copies it still terminal. Here so the erasure and the sweep's backlog count
# share it without importing each other.
ERASED_AUTHOR_EMBEDDING_ERROR = (
    "erased_author: the author's account was erased; its vector points are "
    "deleted by design (explicit include_erased retry restores the scrubbed pseudonym)"
)

# =============================================================================
# Tombstone sweep (#1521)
# =============================================================================
# The platform-wide sweep (tasks/neural_tasks.cleanup_deleted_memories_task)
# hard-deletes EVERY soft-deleted memory older than this window, regardless of
# who tombstoned it. It runs whether or not Sleep maintenance is on, so it is
# the outer bound on undo/rollback for merge losers, consolidation archives and
# forget() rows alike; the Sleep retention windows can only make that shorter.
CLEANUP_TOMBSTONE_RETENTION_DAYS_ENV = "CLEANUP_DELETED_MEMORIES_RETENTION_DAYS"
CLEANUP_TOMBSTONE_RETENTION_DAYS_DEFAULT = 30
# One clause, referenced by every message that explains a missing tombstone,
# so the two purgers are always named together and the default is never
# hand-copied.
TOMBSTONE_PURGER_CLAUSE = (
    "purged by the Sleep retention window (sleep_merge_retention_days) or the "
    f"platform cleanup sweep ({CLEANUP_TOMBSTONE_RETENTION_DAYS_ENV}, default "
    f"{CLEANUP_TOMBSTONE_RETENTION_DAYS_DEFAULT} days)"
)

# =============================================================================
# Deferred point deletes (#2476)
# =============================================================================
# forget queues the points it could not delete after its commit (a point
# writer held the lock); tasks/neural_tasks.drain_deferred_point_deletes_task
# retries them every INTERVAL seconds (0 turns the job off) and waits up to
# WAIT seconds for the point writers each time (0: does not wait). Independent
# of ORPHAN_VECTOR_SWEEP_ENABLED.
DEFERRED_POINT_DRAIN_INTERVAL_ENV = "DEFERRED_POINT_DRAIN_INTERVAL_SECONDS"
DEFERRED_POINT_DRAIN_INTERVAL_DEFAULT = 300
DEFERRED_POINT_DRAIN_WAIT_ENV = "DEFERRED_POINT_DRAIN_WAIT_SECONDS"
DEFERRED_POINT_DRAIN_WAIT_DEFAULT = 30.0
# Above this the wait is a typo (or milliseconds): it falls back to the default.
DEFERRED_POINT_DRAIN_WAIT_MAX = 600.0
# A queued point older than this is logged as a warning on every run.
DEFERRED_POINT_BACKLOG_WARN_SECONDS = 24 * 3600

# =============================================================================
# Pending referral grants (#2563)
# =============================================================================
# A referral grant whose workspace row stayed busy past the NOWAIT tries
# (#2443) stays pending; tasks/referral_tasks.apply_pending_referral_grants_task
# applies the pending grants of up to BATCH users (oldest grant first) every
# INTERVAL seconds (0 turns the job off).
REFERRAL_PENDING_GRANT_SWEEP_INTERVAL_ENV = "REFERRAL_PENDING_GRANT_SWEEP_INTERVAL_SECONDS"
REFERRAL_PENDING_GRANT_SWEEP_INTERVAL_DEFAULT = 300
REFERRAL_PENDING_GRANT_SWEEP_BATCH = 100

# ============================================================================
# Gate contract (#1644)
# ============================================================================
# The refusal KIND, carried in ``details.gate`` on every plan/quota refusal.
# ``DEPLOY_COLORS`` above is the precedent for a frozen vocabulary here.
#
# ``gate`` is an ADDITIVE annotation, orthogonal to ``error`` and ``status``:
# it says WHY a request was refused where the error code only said that it
# was. A client that ignores it sees the same status, the same message and
# the same pre-existing detail fields as before.
#
# Mirrors the terminal subset of the frontend's ``FeatureGate.state``;
# "pending" and "allowed" are client-only states and never appear on the wire.
GATE_PLAN = "plan"
GATE_QUOTA = "quota"
GATE_DEPLOYMENT = "deployment"
GATE_ALLOWLIST = "allowlist"
# #1941: a Free workspace that holds more memories or file bytes than the Free
# plan allows (it came back from a subscription over the cap). Not an upsell
# for one feature: search and saving pause until the workspace is cleaned up
# or re-subscribed, while listing, deleting and export keep working.
GATE_CAPACITY = "capacity"
# #2918: the workspace is suspended because its owner owns more workspaces
# than their allowance (a subscription ended). Every member and every
# credential is refused until the owner resumes it within the allowance or
# slots return; the data is kept. ``SLOT-001`` carries it.
GATE_WORKSPACE_SLOT = "workspace_slot"
# ``GATE_ROLE`` is a vocabulary member only — never serialized. Role refusals
# (``AUTH-101``) have their ``details`` stripped by
# ``api.main.memory_cloud_exception_handler`` as CWE-639 defence in depth, and
# #1644 does not touch that; a client identifies them by the error code.
GATE_ROLE = "role"
GATE_KINDS: frozenset[str] = frozenset(
    {
        GATE_PLAN,
        GATE_QUOTA,
        GATE_DEPLOYMENT,
        GATE_ALLOWLIST,
        GATE_CAPACITY,
        GATE_WORKSPACE_SLOT,
        GATE_ROLE,
    }
)

# Every ``details.quota_type`` a quota refusal may carry. Frozen: a later
# issue adding a refusal must add its key here or the contract test
# (``tests/api/test_gate_error_contract.py``) fails.
#
# ``workspace_limit_reached`` reads like prose but is kept verbatim — it is
# already on the wire and an older client matches on it; renaming it would
# break that client.
QUOTA_TYPES: frozenset[str] = frozenset(
    {
        "contexts",
        "members",
        "workspace_limit_reached",
        "memories",  # #3022: the workspace's total (live) memory cap
        "memories_per_day",
        "turn_memories",  # #3091: the workspace's live stored conversation turns
        "turns_per_day",  # #3091: stored turns created per UTC day
        "memory_analysis",
        "sleep_enabled_contexts",
        "storage_bytes",
        "agents",
        "resource_tokens",
        "connectors",
        "content_chunk_contexts",  # #2103: contexts with active content chunk vectors
        "embedding_spend_daily",
        "embedding_spend_monthly",
        "api_mcp_daily",
        "api_rest_daily",
        "api_public_daily",
    }
)

# How recently each account of an identity link must have proved its credential
# on this browser (#1803, #1818). Read by the identity-links routes and by the
# OAuth callback that reports a stale Google ``auth_time`` (#1833).
#
# An account stays in a session for as long as the session lives (7 rolling
# days), so holding it proves only that it signed in at some point; the link
# asks for a sign-in now, as the provider link does with its OAuth round trip
# (5 minutes there). Ten minutes leaves room for two sign-ins, MFA included.
# What counts is the time the credential was proved (#1818): a password
# sign-in, or Google's ``auth_time`` — not an OAuth round trip that a live
# provider session completes without asking (see ``SessionManager.proven_at``).
#
# The same window is how long a newly attached sign-in provider must wait
# before a sign-in through it proves its account (#1875): attaching one needs
# fresh proof of the account in the attaching browser session (the current
# password, a passkey or a verified sign-in within the last five minutes), so a
# proof through it inside the window would rest on that session's proof.
IDENTITY_LINK_SIGN_IN_WINDOW = timedelta(minutes=10)

# #3022: a memory older than this, never delivered and never used, is listed
# by the never-delivered review filter and counted on the context Overview tab.
# A fixed server default, not a setting; age counts from ``created_at``.
NEVER_DELIVERED_AGE_DAYS = 180


# Models a context can name for each API-key reranker (#130, #3393), the
# provider's default first. Ids of earlier models stay: contexts store them.
RERANKER_PROVIDER_MODELS: dict[str, tuple[str, ...]] = {
    "voyage": (
        "rerank-3-lite",
        "rerank-3",
        "rerank-2.5",
        "rerank-2.5-lite",
        "rerank-2",
        "rerank-2-lite",
    ),
    "cohere": (
        "rerank-v5.0-fast",
        "rerank-v5.0-pro",
        "rerank-multilingual-v3.0",
        "rerank-english-v3.0",
    ),
}

# Issue #3393: the kinds of stored external API keys, in canonical order
# (``BYOK_KEY_KINDS``).
BYOK_KEY_KINDS: tuple[str, ...] = ("llm", "embedding", "reranker")
