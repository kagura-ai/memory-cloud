"""Raw-vs-derived data boundary registry (Issue #968, moat lever M2).

The rule: **raw memories are exportable; the derived/learned layer is the
moat and is what compounds with use.** Raw artifacts (user-authored text,
tags, provenance) must be fully portable — GDPR/JSON export (#950) covers
them. Derived artifacts (Hebbian edge weights, embedding calibration,
Sleep-consolidated structure) are platform-learned and must never move onto
the raw-export surface.

This module is the machine-readable half of that rule; the prose half lives
in ``docs/derived-layer-boundary.md``. ``tests/test_derived_layer_boundary.py``
enforces both: every ORM table must appear in exactly one of the three sets
below, and the export-surface schemas must never grow a derived-only field.

When you add a table, classify it here deliberately:

- ``RAW_EXPORTABLE_TABLES`` — user-authored or user-ingested content and its
  provenance. The user can take this with them; losing it loses nothing the
  platform learned.
- ``DERIVED_MOAT_TABLES`` — structure the platform computed or learned from
  usage. Cannot be reconstructed from a raw export; accrues value with use.
- ``OPERATIONAL_TABLES`` — platform plumbing (auth, billing, quotas, audit,
  infra state). Neither raw content nor learned structure; governed by its
  own regimes (auth/security, GDPR erasure, cost accounting).
"""

from __future__ import annotations

RAW_EXPORTABLE_TABLES: frozenset[str] = frozenset(
    {
        "memories",  # L1/L2/L3 text, tags, importance, source provenance
        # #2043: the memory's own earlier values (overwritten fields) and who
        # wrote each event — user-authored history, not learned structure.
        "memory_revisions",
        "attachments",  # user file metadata (blobs in R2)
        "file_objects",  # R2 object records for user uploads (#485)
        "agent_states",  # user-set key/value run state (#889)
        "measurements",  # user-recorded numeric time series (#1333)
        "contexts",  # user-authored container name/description
        "resources",  # connected source-of-truth resources
        "resource_events",  # ingested raw source events
        "resource_schemas",  # user-registered resource schemas
        "sync_records",  # approved canonical feed record fields
        # Raw staging: the records are cleared on commit, abort and expiry; the
        # receipt rows (digest, sizes) stay with their run and are deleted with
        # a run that never committed, 30 days after its upload window (#2916).
        "sync_chunks",
        "sync_resume_candidates",  # finite strict source snapshots; purged on expiry/replacement
        "sync_resume_previews",  # finite diff with public fields and authored summaries
    }
)

DERIVED_MOAT_TABLES: frozenset[str] = frozenset(
    {
        "neural_memory_edges",  # Hebbian/semantic edge weights + origin
        "graph_memory",  # legacy NetworkX graph JSON storage
        "embedding_calibrations",  # similarity percentile calibration (p25–p99)
        "router_calibrations",  # per-bucket router arm performance (#1220)
        "neural_config",  # neural tuning parameters
        "sleep_reports",  # Sleep consolidation phase results
        "sleep_actions",  # individual consolidation decisions
        "sleep_related_indexes",  # Sleep-built one-hop recall links (#2728)
        "sleep_lane_decisions",  # Sleep's lane picker judgements (#3245)
        # Sleep-built topic bundles: ids, digests and similarities, no memory
        # text; deleted with their seed or member memory (#3245).
        "sleep_topic_bundles",
        "sleep_topic_bundle_members",
        "hub_tag_cache",  # computed tag co-occurrence hubs
        "memory_analyses",  # Memory Analysis runs
        "memory_analysis_assignments",  # memory→cluster assignments
        "memory_analysis_clusters",  # computed cluster structure
        "retrieval_feedback",  # learning signal (content-reuse policy: feedback only)
        "bm25_idf_drift_log",  # corpus-derived index statistics
    }
)

OPERATIONAL_TABLES: frozenset[str] = frozenset(
    {
        # Billing-owned finite integration authority and immutable delivery
        # receipts. Opaque references only; no user content or payment PII.
        # Workspace cascade covers erasure; ownership transfer preserves rights.
        "workspace_integration_states",
        "workspace_integration_licenses",
        "workspace_integration_events",
        # Workspace synchronization consent and retained target identity (#2802).
        "sync_services",
        "sync_authorizations",
        "sync_installations",
        "sync_credential_clients",
        "sync_signing_keys",
        "sync_assertion_uses",
        "sync_access_tokens",
        "sync_feeds",
        "sync_runs",
        "sync_index_outbox",
        "sync_managed_targets",
        "sync_mode_operations",
        "sync_manual_retirements",
        "sync_manual_requests",
        "sync_manual_runs",
        # Workspace slot suspension (#2918): an owner's ordered keep-selection
        # (workspace ids) and which owned workspaces are suspended for the
        # allowance, stamped with the owner. Ids and timestamps only, no
        # content; no foreign keys (inert once the owner or workspace is gone,
        # pruned by the sweep). Erasure and user deletion delete the subject's
        # rows. Never exported.
        "workspace_slot_states",
        "workspace_slot_suspensions",
        # Agent Registry (#1274, RFC-0002 P0-1) — control-plane metadata about
        # agent deployments (kill switch, enforcement mode); no user knowledge
        # content, no learned structure. Governed by the auth/security regime +
        # GDPR erasure (workspace cascade + owner_user_id pseudonymization).
        "agents",
        # Subtractive agent scoping rows (#1275, RFC-0002 P0-2) — authorization
        # plumbing like context_members; cascades with agent/context, created_by
        # pseudonymized on erasure.
        "agent_context_bindings",
        # Append-only agent memory-access audit (#1278, RFC-0002 P0-5) — audit
        # plumbing (no user knowledge, no learned structure); no FK (survives
        # entity deletion); user_id/session_id/run_id/event_metadata
        # pseudonymized+scrubbed on erasure via the append-only carve-out.
        "memory_access_events",
        # #2739: safe workspace mutation metadata, without memory contents or
        # learned structure. Actor/subject identities are pseudonymized on erasure.
        "workspace_operation_history",
        # rollback_session records (#2044) — control plumbing (which session
        # was rolled back, by whom, running counts); no memory text. Goes with
        # its context; principal/requester pseudonymized on erasure.
        "memory_session_rollbacks",
        "users",
        "user_oauth_providers",
        "webauthn_credentials",
        # Anonymous public MCP endpoint publications (#2675) — which resource
        # context is served at which opaque address, the owner-approved public
        # text and who published / unpublished it. Publication plumbing.
        "public_mcp_endpoints",
        # Verified custom domains of public MCP endpoints (#2809): a host name,
        # its workspace and publication ids, the proof token and the check and
        # lease state. No person column, no foreign key (released by the
        # maintenance job after a workspace's hard delete). Never exported.
        "public_mcp_domains",
        # Edge certificate reports of those domains (#2941): one row per claim id,
        # the host name and endpoint id it names, a status and four times. No
        # person column, no foreign key; deleted by the maintenance pass once
        # past its valid_until. Never exported, nothing for erasure.
        "public_mcp_domain_tls_reports",
        # Public MCP usage telemetry (#2678): one row per anonymous public
        # tools/call plus gap rows, keyed by endpoint identity and opaque HMAC
        # doc keys; no user id, no content. The doc-key map resolves a key to
        # the resource's own document id (cascades with the resource); the
        # retention row is the singleton purge mark.
        "public_mcp_usage_events",
        "public_mcp_doc_keys",
        "public_mcp_usage_retention",
        # Per-day distinct visitor keys of a public endpoint (#3035): an HMAC
        # of a value a server reported with a key bound to the context, the
        # UTC day and the endpoint. No person, call, time or key column; no
        # foreign key; aged out with the usage events.
        "public_mcp_daily_visitors",
        # Per-day counts of those usage events (#3053): endpoint, workspace,
        # UTC day, tool, outcome, route, caller and a number; the closed-day
        # marks say which days are complete. No person, content or key; no
        # foreign key; aged out with the usage events.
        "public_mcp_usage_day_counts",
        "public_mcp_usage_closed_days",
        # Workspace-wide seven-day budget of anonymous public calls (#2805):
        # the workspace id, the running period's start, count and number. No
        # person, no address, no content; cascades with the workspace.
        "public_usage_budgets",
        # Read-only observability credentials (#2679) — SHA-256 verifiers,
        # their workspace / resource binding, expiry and revocation. Auth
        # plumbing like share_keys.
        "observation_credentials",
        "resource_management_grants",
        "resource_management_operations",
        # Known browsers for new-device sign-in alerts (#1769): keyed hashes of
        # device cookies, deleted with the account.
        "user_known_devices",
        # Which accounts belong to one person (#1784). Deleted with the account.
        "identity_links",
        "oauth_authorization_codes",
        "oauth_clients",
        "oauth_device_codes",
        "oauth_tokens",
        "oauth_token_storage",  # #2399: global credential-storage rollout state
        "oauth_grant_settings",  # #2129: per-grant default context
        # Operator-managed registration allowlist (#3298): client names and
        # exact redirect URIs, no memory content, nothing learned.
        "oauth_registration_clients",
        "oauth_registration_client_uris",
        # Identity-only OIDC (#2781): client registration, login grants and
        # credential verifiers; no memory content or learned structure.
        "oidc_authorization_codes",
        "oidc_clients",
        "oidc_grants",
        "oidc_tokens",
        "api_keys",
        "share_keys",  # context-scoped read-only TTL share credential (#1027)
        "external_api_keys",
        "workspaces",
        "workspace_members",
        "workspace_invitations",
        "workspace_addons",
        # Referral payout ledger (#1470) — entitlement plumbing in the same
        # family as workspace_addons / plan_changes: it records how much quota
        # was granted and why, not anything the user authored and nothing the
        # system learned. Erasure NULLs its user FKs (ON DELETE SET NULL) so the
        # row survives as an anonymous accounting record; that is deliberate, and
        # it is why the table needs no entry in account_erasure_service's sweep.
        "referral_grants",
        "workspace_connectors",
        # Per-channel destinations of a connector (#1759): channel ids and
        # context ids an admin configured, no memory content, nothing learned.
        "workspace_connector_channel_routes",
        # Global external-app verification control plane (#1315). Contains
        # Fernet ciphertext and lifecycle metadata, never user-authored memory.
        "worker_app_identities",
        "workspace_storage_usage",
        # Durable object-delete work survives workspace cascades until storage
        # deletion succeeds; exact object key and timestamps, no account FK.
        "storage_object_deletions",
        # break-glass dual-control approval workflow (#1113) — governance plumbing,
        # like erasure_requests/audit_logs; no user content, no learned structure
        "workspace_ownership_force_transfer_requests",
        "context_members",
        "context_search_configs",
        "plan_changes",
        "usage_stats",
        # #1228: diagnostic read-attribution for cross-context recall —
        # usage telemetry like usage_stats (no user content, no learned
        # structure; erased with the user, cascades with the context).
        "context_read_attributions",
        "audit_logs",
        "erasure_requests",
        "vector_erasure_jobs",
        # #2476: vector point deletes forget deferred behind a point writer;
        # opaque memory/point UUIDs and a collection name, no content.
        "deferred_point_deletes",
        # #3345: receipts of combined writes and appends (a memory with its
        # observations): the ids made under a caller's idempotency key, a
        # request digest and an opaque caller scope, no content. Go with their
        # memory; erasure and user deletion delete the subject's rows.
        "memory_write_receipts",
        # #3346: which verified client registration wrote in which workspace,
        # behind the opaque memories.source_ref: ids of OAuth clients, API keys
        # and agents, no secret and no content. Cascades with the workspace;
        # erasure and user deletion delete the rows of deleted credentials.
        "memory_sources",
        # #2768: operations status — the latest run of each scheduled job
        # (code-defined job ids, times, integer counts, exception class names)
        # and the platform LLM lanes as the scheduler leader sees them
        # (provider/model names, credential presence, probe results). No user,
        # workspace or context identifier, no content, nothing learned.
        "scheduled_job_status",
        "operations_llm_lanes",
        "signup_allowlist",
        "signup_gate_config",
        # Closed-beta invite links (#1581) — signup-gate plumbing like the two
        # tables above: a token hash + lifecycle timestamps and no learned
        # structure. The optional ``label`` (#1595) is a short inviter-private
        # bookkeeping note (like an API key's name), not knowledge content.
        # Cascades with the inviter on erasure.
        "beta_invites",
        # Terms-of-service acceptance history (#1665) — who accepted which
        # terms version and when. Legal/auth bookkeeping, no user content and
        # no learned structure. Cascades with the user on erasure.
        "terms_acceptances",
        # Acknowledged notices of reranker key providers (#3393): which account
        # confirmed which version for which workspace, and when. Consent
        # bookkeeping, no user content, no key material and no learned
        # structure. Cascades with the user and with the workspace.
        "reranker_key_notices",
        # Host profiles an account may use (#3385): one row per account and
        # profile with a state and how it started. Auth bookkeeping, no user
        # content and no learned structure. Cascades with the user on erasure.
        "account_host_profiles",
        # Announcement-email consent history (#2761) — whether the user wants
        # announcement emails, which copy they saw, where and when they
        # answered. Consent bookkeeping, no user content and no learned
        # structure. Cascades with the user on erasure.
        "announcement_email_consents",
        # Service notices over MCP (#2762): the notices an administrator
        # wrote (text, window and target plans (#2800), no actor column), one
        # delivery row per (user, notice), and the per-user opt-in history
        # (the #2761 shape in a table of its own). Platform messaging and
        # consent bookkeeping, no user content and no learned structure.
        # Deliveries and consents cascade with the user on erasure.
        "mcp_notices",
        "mcp_notice_deliveries",
        "mcp_notice_consents",
        # #1678: hashed, single-use email links (password reset / set-up).
        # Auth plumbing — no user content; cascades with the user on erasure.
        "email_action_tokens",
        # #1734: pending email sign-ups — normalized address, hashed token,
        # hashed beta invite, locale/time zone. Auth plumbing, no user content;
        # deleted on completion, on a newer request and by the hourly cleanup.
        "email_signup_requests",
        "config_overrides",
        "llm_call_log",
        "llm_pricing",
        "mcp_tool_descriptions",
        "indexer_state",
        "resource_tokens",
        "sleep_report_llm_usage",  # cost telemetry, not consolidation output
        # Zero-knowledge secret store (#1128) — security plumbing, governed by
        # the auth/security regime + GDPR erasure (cascade on workspace delete).
        # The server holds only opaque age ciphertext + public keys (never
        # plaintext); these are operational credentials, not raw user knowledge
        # (not on the memory export surface) and not learned/derived structure.
        "recipient_pubkeys",
        "secrets",
        "secret_versions",
        "secret_grants",
        "secret_access_log",  # append-only, tamper-evident audit (own regime)
    }
)

# Field names that exist only on derived-layer artifacts. They must never
# appear on an export-surface schema — exporting them would leak the learned
# structure (edge weights/decay behavior, calibration thresholds, Sleep
# decisions) into the portable layer.
DERIVED_ONLY_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "weight",  # edge co-activation strength (see exception below)
        "activation",  # spreading-activation strength (serving-only)
        "origin",  # hebbian/semantic/declared discriminator → leaks decay rules
        "edge_metadata",
        "p25",
        "p50",
        "p75",
        "p90",
        "p95",
        "p99",
        "edge_discovery_result",
        "dedup_result",
        "importance_result",
        "consolidation_result",
        "reindex_result",
        "hub_tags",
        "threshold_used",
        # #3019: Sleep's own bookkeeping — the re-evaluation marker on
        # memories and the coverage positions on sleep_reports.
        "importance_reevaluated_at",
        "coverage_state",
        # #3068: the server's user-fact judgement on memories (it decides the
        # user facts lane; the row's ``type`` stays the writer's).
        "user_fact",
        "user_fact_digest",
    }
)

# Pydantic schemas in models/schemas.py that form the raw-export surface:
# the user-facing memory read/write shapes a portability export (#950) would
# be built from. The serving surfaces (explore()'s RelatedMemoryResponse,
# ExploreResponse) are deliberately NOT listed — derived signal is allowed
# to annotate per-query serving responses; it is bulk export that is banned.
# See docs/derived-layer-boundary.md.
EXPORT_SURFACE_SCHEMA_NAMES: frozenset[str] = frozenset(
    {
        "MemoryResponse",
        "RecallResponse",
        "ReferenceResponse",
        "LinkedMemoryRef",
        "PinnedMemoryItem",
        "RelatedTagItem",
        "RememberResponse",
        "UpdateMemoryResponse",
    }
)

# Documented exceptions to the derived-field ban, schema name → field names.
# LinkedMemoryRef.weight: reference() surfaces declared (user-authored) links
# only, and the user set the initial weight at create_edge. The live value
# can carry a Hebbian-strengthened component (the edge row is shared per
# ordered pair), which is accepted for declared links — but new export
# surfaces must not copy this exception without the same justification.
EXPORT_SURFACE_FIELD_EXCEPTIONS: dict[str, frozenset[str]] = {
    "LinkedMemoryRef": frozenset({"weight"}),
    # #3288: another ``origin`` than the edge column: who wrote the memory.
    # Server-side only (``exclude=True``), so no serialized response has it.
    "MemoryResponse": frozenset({"origin"}),
}
