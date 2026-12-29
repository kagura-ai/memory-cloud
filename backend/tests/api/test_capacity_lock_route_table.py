"""Every REST route is classified against the capacity-over lock (#1948).

The MCP dispatcher keeps a table of every tool (``_capacity_gate``) and a test
that the table covers the registry exactly. This is the REST twin, in two
layers so it stays maintainable at ~300 routes:

* a **router-module default** for routers that never touch memory content
  (auth, admin, billing, OAuth, …) — ``NOT_APPLICABLE`` — or whose whole
  surface is metadata (``ALLOWED``);
* an explicit **(method, path) row** for every route of a *content* router,
  with the policy the route must carry: ``BLOCKED`` (refused with
  ``CAPACITY-001`` once authorized) or ``ALLOWED`` (the cleanup / inspection
  surface that keeps working under the lock).

The test fails when a route is unclassified (a new route was added to a
content router without a decision), or when a row is stale (the route is gone),
or when a content router falls back to a default (every row must be explicit).
Behaviour per route group is pinned by ``test_capacity_lock_routes.py``; the
resolver gate itself by ``tests/services/test_permission_capacity_policy.py``.
"""

from __future__ import annotations

from tests.api._route_inventory import _registered_routes, _walk

BLOCKED = "blocked"
ALLOWED = "allowed"
NOT_APPLICABLE = "n/a"


# Layer 1 — routers whose whole surface shares one policy.
ROUTER_DEFAULTS: dict[str, str] = {
    "api.main": NOT_APPLICABLE,
    "fastapi.applications": NOT_APPLICABLE,  # /docs, /redoc
    "admin": NOT_APPLICABLE,
    "access_events": NOT_APPLICABLE,  # #3165: access-event rows (identifiers), no memory content
    "admin_access_events": NOT_APPLICABLE,  # #3165: access-event rows, no memory content
    "admin_audit_logs": NOT_APPLICABLE,  # #2835: audit rows, no memory content
    "admin_environment": NOT_APPLICABLE,  # #2837: process settings, no workspace data
    "admin_erasure_requests": NOT_APPLICABLE,  # #2834: request rows, no memory content
    "admin_mcp_notices": NOT_APPLICABLE,  # #2762: deployment-wide notices, no workspace data
    "admin_memory_health": NOT_APPLICABLE,
    "admin_neural": NOT_APPLICABLE,
    "admin_oauth_registration_clients": NOT_APPLICABLE,  # #3298: deployment-wide allowlist
    "admin_operations": NOT_APPLICABLE,  # #2768: aggregates only, no workspace data
    "admin_plans": NOT_APPLICABLE,
    "admin_referrals": NOT_APPLICABLE,
    "admin_signup_gate": NOT_APPLICABLE,
    "admin_sleep": NOT_APPLICABLE,
    "admin_user_activity": NOT_APPLICABLE,  # #3301: counts per user, no memory content
    "announcement_emails": NOT_APPLICABLE,  # #2761: the caller's own consent; public unsubscribe
    "api_keys": NOT_APPLICABLE,
    # #3166: deployment-wide audit export for operators (identifiers, no memory content)
    "audit_export": NOT_APPLICABLE,
    "auth": NOT_APPLICABLE,
    "beta_invites": NOT_APPLICABLE,
    "billing_handoff": NOT_APPLICABLE,
    "bm25_drift": NOT_APPLICABLE,
    "config": NOT_APPLICABLE,
    "connectors_slack": NOT_APPLICABLE,
    "cost_aggregation": NOT_APPLICABLE,
    "email_signup": NOT_APPLICABLE,
    "external_keys": NOT_APPLICABLE,
    "internal_billing": NOT_APPLICABLE,
    "internal_integrations": NOT_APPLICABLE,  # #2798: billing authority, no content operations
    # #2809: the proxy's certificate permission call; reads one domain row
    "internal_public_mcp_domains": NOT_APPLICABLE,
    "internal_sync_installations": NOT_APPLICABLE,  # #2802: provisioning applies its creation gates
    # #2802: control metadata; provisioning checks capacity.
    # #2921: domain commands touch no memory content.
    # #2995: the public text, like the owner's PATCH (ALLOWED): no memory content;
    # the public endpoint itself refuses a locked workspace.
    "sync_installations": NOT_APPLICABLE,
    "sync_worker": NOT_APPLICABLE,  # #2806: operational identity only; no memory content
    "invitations": NOT_APPLICABLE,
    "mcp": NOT_APPLICABLE,
    "mcp_notices": NOT_APPLICABLE,  # #2762: the caller's own opt-in, no memory content
    "me_account": NOT_APPLICABLE,
    "me_oauth": NOT_APPLICABLE,
    "me_oauth_grants": NOT_APPLICABLE,  # #2129: grant settings; names a context only
    "me_sign_ins": NOT_APPLICABLE,  # #3164: the caller's own sign-in rows
    "me_terms": NOT_APPLICABLE,
    # #2918: the owner's allowance and selection; the context list is names only
    "me_workspace_slots": NOT_APPLICABLE,
    "member_credentials": NOT_APPLICABLE,
    "memory_health": NOT_APPLICABLE,  # #2764: the caller's own health signals, no memory content
    "mfa_settings": NOT_APPLICABLE,
    "neural_config": NOT_APPLICABLE,
    "oauth": NOT_APPLICABLE,
    "oidc": NOT_APPLICABLE,  # #2781: account identity, no memory content access
    "passkeys": NOT_APPLICABLE,  # Personal sign-in credentials are independent of workspace capacity.
    "password": NOT_APPLICABLE,
    "provider_link_confirm": NOT_APPLICABLE,  # #2786: a sign-in method, no memory content
    "referrals": NOT_APPLICABLE,
    "secrets": NOT_APPLICABLE,
    "system": NOT_APPLICABLE,
    "system_admins": NOT_APPLICABLE,
    "users": NOT_APPLICABLE,
    "well_known": NOT_APPLICABLE,
    "worker_apps": NOT_APPLICABLE,
    "workers": NOT_APPLICABLE,
    "workspace_connectors": NOT_APPLICABLE,
    "workspace_plan": NOT_APPLICABLE,
}
# No router defaults to ALLOWED: a router that touches workspace data lists
# every route explicitly below, so a new content-reading route there cannot
# slip through on a default.

# Layer 2 — content routers: every route named, no default.
ROUTES: dict[tuple[str, str], str] = {
    # #2810: metadata observations and human intent do not read/write memory bodies.
    (
        "GET",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/activity/feeds",
    ): ALLOWED,
    (
        "GET",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/activity/feeds/{feed_id}",
    ): ALLOWED,
    (
        "GET",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/activity",
    ): ALLOWED,
    (
        "GET",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/activity/runs",
    ): ALLOWED,
    (
        "GET",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/activity/runs/{run_id}",
    ): ALLOWED,
    (
        "GET",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/activity/events",
    ): ALLOWED,
    (
        "POST",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/activity/requests",
    ): ALLOWED,
    (
        "POST",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/management/reconnect",
    ): ALLOWED,
    ("POST", "/api/v1/sync/installations/{installation_id}/resume-candidates"): BLOCKED,
    (
        "GET",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/management",
    ): ALLOWED,
    # #2873: current-human lifecycle metadata, not canonical data access.
    (
        "GET",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/management/access",
    ): ALLOWED,
    (
        "POST",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/management/stop",
    ): ALLOWED,
    (
        "POST",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/management/finalize",
    ): ALLOWED,
    (
        "POST",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/management/resume/preview",
    ): ALLOWED,
    (
        "GET",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/management/resume/diff",
    ): ALLOWED,
    (
        "POST",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/management/resume/confirm",
    ): BLOCKED,
    (
        "POST",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/management/resume/receipt",
    ): ALLOWED,
    ("GET", "/api/v1/sync/installations/{installation_id}/schema"): ALLOWED,
    ("POST", "/api/v1/sync/installations/{installation_id}/runs"): BLOCKED,
    (
        "PUT",
        "/api/v1/sync/installations/{installation_id}/runs/{run_id}/chunks/{chunk_index}",
    ): BLOCKED,
    ("POST", "/api/v1/sync/installations/{installation_id}/runs/{run_id}/prepare"): BLOCKED,
    ("GET", "/api/v1/sync/installations/{installation_id}/runs/{run_id}"): ALLOWED,
    ("GET", "/api/v1/sync/installations/{installation_id}/runs/{run_id}/diff"): ALLOWED,
    ("POST", "/api/v1/sync/installations/{installation_id}/runs/{run_id}/commit"): BLOCKED,
    ("POST", "/api/v1/sync/installations/{installation_id}/runs/{run_id}/abort"): ALLOWED,
    (
        "PUT",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/feeds/{feed_id}",
    ): BLOCKED,
    (
        "GET",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/records",
    ): BLOCKED,
    (
        "GET",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/runs/{run_id}/diff",
    ): BLOCKED,
    (
        "POST",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/runs/{run_id}/approvals",
    ): BLOCKED,
    # #3055: the record schema upgrade, under the same human feed boundary.
    (
        "POST",
        "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/schema/upgrade",
    ): BLOCKED,
    ("GET", "/api/v1/me/workspaces"): ALLOWED,
    ("GET", "/api/v1/me/workspaces/{workspace_id}/access"): ALLOWED,
    # Authorized mutation metadata remains available while capacity is locked.
    ("GET", "/api/v1/workspaces/{workspace_id}/operation-history"): ALLOWED,
    # memory — the MCP recall/remember family
    ("POST", "/api/v1/memory/recall"): BLOCKED,
    ("POST", "/api/v1/memory/reference"): BLOCKED,
    ("POST", "/api/v1/memory/explore"): BLOCKED,
    ("POST", "/api/v1/memory/pinned"): BLOCKED,
    ("POST", "/api/v1/memory/remember"): BLOCKED,
    ("PATCH", "/api/v1/memory/{memory_id}"): BLOCKED,
    ("GET", "/api/v1/memory/{memory_id}/revisions"): BLOCKED,  # #2043, parity with reference
    ("POST", "/api/v1/memory/guardrails"): ALLOWED,  # a safety rail, like MCP load_guardrails
    ("GET", "/api/v1/memory/guardrails/digest"): ALLOWED,  # MCP load_guardrails
    ("POST", "/api/v1/memory/forget"): ALLOWED,
    ("POST", "/api/v1/memory/{memory_id}/restore"): BLOCKED,  # #3216, a write
    ("POST", "/api/v1/memory/forget-bulk"): ALLOWED,
    ("GET", "/api/v1/memory/list"): ALLOWED,
    ("GET", "/api/v1/memory/stats"): ALLOWED,
    ("GET", "/api/v1/memory/access-patterns"): ALLOWED,
    # contexts — creation is blocked (MCP create_context); the rest is the
    # cleanup / inspection surface
    ("POST", "/api/v1/contexts"): BLOCKED,
    ("GET", "/api/v1/contexts"): ALLOWED,
    ("GET", "/api/v1/contexts/current"): ALLOWED,
    ("GET", "/api/v1/contexts/{context_id}"): ALLOWED,
    ("PUT", "/api/v1/contexts/{context_id}"): ALLOWED,
    ("DELETE", "/api/v1/contexts/{context_id}"): ALLOWED,
    ("DELETE", "/api/v1/contexts/{context_id}/files"): ALLOWED,
    ("GET", "/api/v1/contexts/{context_id}/duplicates"): ALLOWED,
    ("GET", "/api/v1/contexts/{context_id}/export"): ALLOWED,
    ("GET", "/api/v1/contexts/{context_id}/members"): ALLOWED,
    ("POST", "/api/v1/contexts/{context_id}/members"): ALLOWED,
    ("PUT", "/api/v1/contexts/{context_id}/members/{user_id}"): ALLOWED,
    ("DELETE", "/api/v1/contexts/{context_id}/members/{user_id}"): ALLOWED,
    ("GET", "/api/v1/contexts/{context_id}/memory-stats"): ALLOWED,
    ("GET", "/api/v1/contexts/{context_id}/never-delivered-count"): ALLOWED,
    ("GET", "/api/v1/contexts/{context_id}/stats"): ALLOWED,
    ("GET", "/api/v1/contexts/{context_id}/tags"): ALLOWED,
    # graph — memory content (MCP list_edges / create_edge)
    ("GET", "/api/v1/graph/data"): BLOCKED,
    ("GET", "/api/v1/graph/stats"): BLOCKED,
    ("POST", "/api/v1/graph/edges"): BLOCKED,
    # agent state — MCP set_state / get_state; delete is cleanup
    ("PUT", "/api/v1/contexts/{context_id}/state/{key}"): BLOCKED,
    ("GET", "/api/v1/contexts/{context_id}/state"): BLOCKED,
    ("GET", "/api/v1/contexts/{context_id}/state/{key}"): BLOCKED,
    ("DELETE", "/api/v1/contexts/{context_id}/state/{key}"): ALLOWED,
    # measurement reads — MCP list_measurement_metrics / list_measurements (#3344),
    # and recall_series (#3380)
    ("GET", "/api/v1/contexts/{context_id}/measurements/metrics"): BLOCKED,
    ("GET", "/api/v1/contexts/{context_id}/measurements"): BLOCKED,
    ("GET", "/api/v1/contexts/{context_id}/measurements/series"): BLOCKED,
    # feedback — MCP feedback
    ("POST", "/api/v1/contexts/{context_id}/feedback"): BLOCKED,
    ("POST", "/api/v1/contexts/{context_id}/host-feedback"): BLOCKED,
    # search settings — MCP update_search_config; reading them is metadata
    ("GET", "/api/v1/contexts/{context_id}/search-config"): ALLOWED,
    # #3101: the search diagnosis — counts of the context, read-only metadata
    ("GET", "/api/v1/contexts/{context_id}/search-config/diagnosis"): ALLOWED,
    ("PUT", "/api/v1/contexts/{context_id}/search-config"): BLOCKED,
    ("POST", "/api/v1/contexts/{context_id}/search-config/reset"): BLOCKED,
    # #3245: shows memory text (the caller's topic bundles).
    ("GET", "/api/v1/contexts/{context_id}/topic-bundles"): BLOCKED,
    # #3091: the store_turns setting — reading it is metadata; changing it is
    # refused on a capacity-locked workspace like the search settings
    ("GET", "/api/v1/contexts/{context_id}/store-turns"): ALLOWED,
    ("PUT", "/api/v1/contexts/{context_id}/store-turns"): BLOCKED,
    # #3245: the lane picker's ledger (no memory text) and its revert (a write)
    ("GET", "/api/v1/contexts/{context_id}/lane-decisions"): ALLOWED,
    ("POST", "/api/v1/contexts/{context_id}/lane-decisions/revert"): BLOCKED,
    # #3245: Sleep's questions show memory text; an answer retypes a memory
    # (the MCP twin lane_questions is in CAPACITY_LOCK_BLOCKED_TOOLS)
    ("GET", "/api/v1/contexts/{context_id}/lane-questions"): BLOCKED,
    ("POST", "/api/v1/contexts/{context_id}/lane-questions/answers"): BLOCKED,
    # analyses — derive from memory content; cancelling only stops work
    ("POST", "/api/v1/contexts/{context_id}/analyses"): BLOCKED,
    ("POST", "/api/v1/contexts/{context_id}/analyses/preview"): BLOCKED,
    ("GET", "/api/v1/contexts/{context_id}/analyses"): BLOCKED,
    ("GET", "/api/v1/contexts/{context_id}/analyses/active"): BLOCKED,
    ("GET", "/api/v1/contexts/{context_id}/analyses/{run_id}"): BLOCKED,
    ("GET", "/api/v1/contexts/{context_id}/analyses/{run_id}/clusters"): BLOCKED,
    ("GET", "/api/v1/contexts/{context_id}/analyses/{run_id}/positions"): BLOCKED,
    ("DELETE", "/api/v1/contexts/{context_id}/analyses/{run_id}"): ALLOWED,
    # sleep reports — a workspace's reports are memory-derived (MCP
    # get_sleep_history / get_sleep_report); the admin surface is cross-workspace
    ("GET", "/api/v1/workspaces/{workspace_id}/sleep-reports"): BLOCKED,
    ("GET", "/api/v1/workspaces/{workspace_id}/sleep-reports/{report_id}"): BLOCKED,
    ("GET", "/api/v1/admin/sleep-reports"): ALLOWED,
    ("GET", "/api/v1/admin/sleep-reports/{report_id}"): ALLOWED,
    ("GET", "/api/v1/admin/sleep-reports/{report_id}/actions"): ALLOWED,
    # share keys — outsiders read content (redacted refusal); key management is metadata
    ("POST", "/api/v1/share/recall"): BLOCKED,
    ("GET", "/api/v1/share/sessions"): BLOCKED,
    ("GET", "/api/v1/config/share-keys"): ALLOWED,
    ("POST", "/api/v1/config/share-keys"): ALLOWED,
    ("POST", "/api/v1/config/share-keys/{key_id}/revoke"): ALLOWED,
    # public search — anonymous readers are outsiders; info is metadata
    ("POST", "/api/v1/public/{context_id}/search"): BLOCKED,
    ("GET", "/api/v1/public/{context_id}/info"): ALLOWED,
    # agents — bootstrap rehydrates memory content; the registry is metadata
    ("POST", "/api/v1/agents/{agent_id}/bootstrap"): BLOCKED,
    ("GET", "/api/v1/agents"): ALLOWED,
    ("POST", "/api/v1/agents"): ALLOWED,
    ("GET", "/api/v1/agents/{agent_id}"): ALLOWED,
    ("PATCH", "/api/v1/agents/{agent_id}"): ALLOWED,
    ("DELETE", "/api/v1/agents/{agent_id}"): ALLOWED,
    ("GET", "/api/v1/agents/{agent_id}/bindings"): ALLOWED,
    ("POST", "/api/v1/agents/{agent_id}/bindings"): ALLOWED,
    ("PATCH", "/api/v1/agents/{agent_id}/bindings/{binding_id}"): ALLOWED,
    ("DELETE", "/api/v1/agents/{agent_id}/bindings/{binding_id}"): ALLOWED,
    # files — uploads are new bytes; download / list / delete are the way out
    ("POST", "/api/v1/files/reserve"): BLOCKED,
    ("POST", "/api/v1/files/{file_id}/confirm"): BLOCKED,
    ("GET", "/api/v1/files"): ALLOWED,
    ("GET", "/api/v1/files/{file_id}/download-url"): ALLOWED,
    ("DELETE", "/api/v1/files/{file_id}"): ALLOWED,
    # workspace / workspaces — counts, usage, members, settings: the way back
    # under the cap. Content-derived analytics (timelines, activity) stay
    # readable as #1941 decided.
    ("GET", "/api/v1/workspace/embedding-status"): ALLOWED,
    ("GET", "/api/v1/workspace/stats"): ALLOWED,
    ("GET", "/api/v1/workspace/usage/breakdown"): ALLOWED,
    ("GET", "/api/v1/workspace/usage/current"): ALLOWED,
    ("GET", "/api/v1/workspace/usage/history"): ALLOWED,
    ("GET", "/api/v1/workspace/usage/members"): ALLOWED,
    ("GET", "/api/v1/workspaces"): ALLOWED,
    ("POST", "/api/v1/workspaces"): ALLOWED,
    ("GET", "/api/v1/workspaces/{workspace_id}"): ALLOWED,
    ("PUT", "/api/v1/workspaces/{workspace_id}"): ALLOWED,
    ("DELETE", "/api/v1/workspaces/{workspace_id}"): ALLOWED,
    ("GET", "/api/v1/workspaces/{workspace_id}/contexts/stats"): ALLOWED,
    ("GET", "/api/v1/workspaces/{workspace_id}/contexts/{context_id}/public-api-stats"): ALLOWED,
    ("GET", "/api/v1/workspaces/{workspace_id}/contexts/{context_id}/usage-timeline"): ALLOWED,
    ("GET", "/api/v1/workspaces/{workspace_id}/contexts/{context_id}/user-activity"): ALLOWED,
    ("GET", "/api/v1/workspaces/{workspace_id}/members"): ALLOWED,
    ("POST", "/api/v1/workspaces/{workspace_id}/members"): ALLOWED,
    ("PUT", "/api/v1/workspaces/{workspace_id}/members/{user_id}"): ALLOWED,
    ("DELETE", "/api/v1/workspaces/{workspace_id}/members/{user_id}"): ALLOWED,
    ("GET", "/api/v1/workspaces/{workspace_id}/members/{user_id}/context-access"): ALLOWED,
    ("PUT", "/api/v1/workspaces/{workspace_id}/members/{user_id}/context-access"): ALLOWED,
    ("GET", "/api/v1/workspaces/{workspace_id}/memory-timeline"): ALLOWED,
    ("GET", "/api/v1/workspaces/{workspace_id}/openai-key-status"): ALLOWED,
    ("GET", "/api/v1/workspaces/{workspace_id}/stats"): ALLOWED,
    ("POST", "/api/v1/workspaces/{workspace_id}/transfer-ownership"): ALLOWED,
    ("PUT", "/api/v1/workspaces/{workspace_id}/switch"): ALLOWED,
    # resources — tokens, schemas, impact and the indexer status are metadata
    ("GET", "/api/v1/resources"): ALLOWED,
    ("GET", "/api/v1/resources/{resource_id}/events"): ALLOWED,
    ("GET", "/api/v1/resources/{resource_id}/indexer-status"): ALLOWED,
    ("GET", "/api/v1/resources/{resource_id}/impact"): ALLOWED,
    ("GET", "/api/v1/resources/{resource_id}/schema"): ALLOWED,
    ("POST", "/api/v1/resources/{resource_id}/schema"): ALLOWED,
    # #2675: publication metadata of the anonymous public MCP endpoint; the
    # public endpoint itself refuses to serve a capacity-locked workspace
    ("POST", "/api/v1/resources/{resource_id}/public-mcp"): ALLOWED,
    ("GET", "/api/v1/resources/{resource_id}/public-mcp"): ALLOWED,
    ("PATCH", "/api/v1/resources/{resource_id}/public-mcp"): ALLOWED,
    ("DELETE", "/api/v1/resources/{resource_id}/public-mcp"): ALLOWED,
    # #2678: usage event counts and recording health, no memory content
    ("GET", "/api/v1/resources/{resource_id}/public-mcp/usage-health"): ALLOWED,
    # #3035: usage event counts; document titles and URLs only while the
    # endpoint itself serves (serving_paused covers the capacity lock)
    ("GET", "/api/v1/resources/{resource_id}/public-mcp/usage-stats"): ALLOWED,
    # #2809: custom domain metadata of the publication (owner only); the alias
    # itself refuses to serve a capacity-locked workspace like the fixed address
    ("GET", "/api/v1/resources/{resource_id}/public-mcp/domains"): ALLOWED,
    ("POST", "/api/v1/resources/{resource_id}/public-mcp/domains"): ALLOWED,
    ("POST", "/api/v1/resources/{resource_id}/public-mcp/domains/{domain_id}/verify"): ALLOWED,
    ("DELETE", "/api/v1/resources/{resource_id}/public-mcp/domains/{domain_id}"): ALLOWED,
    # #2679: observation credential management (metadata, no memory content)
    ("POST", "/api/v1/observation-credentials"): ALLOWED,
    ("GET", "/api/v1/observation-credentials"): ALLOWED,
    ("POST", "/api/v1/observation-credentials/{credential_id}/rotate"): ALLOWED,
    ("DELETE", "/api/v1/observation-credentials/{credential_id}"): ALLOWED,
    # #2679: the observability API — metadata, sanitised indexer state and
    # payload-free event summaries; documents/resolve reads memory summaries
    ("GET", "/api/v1/observability/capabilities"): ALLOWED,
    ("GET", "/api/v1/observability/resources"): ALLOWED,
    ("GET", "/api/v1/observability/snapshots"): ALLOWED,
    ("GET", "/api/v1/observability/ingestion-events"): ALLOWED,
    ("GET", "/api/v1/observability/events"): ALLOWED,
    # reads public memory summaries: refused under a capacity lock or plan
    # pause with 503 like the public endpoint (pinned by its DB test)
    ("POST", "/api/v1/observability/documents/resolve"): BLOCKED,
    ("GET", "/api/v1/resource-tokens"): ALLOWED,
    ("POST", "/api/v1/resource-tokens"): ALLOWED,
    ("GET", "/api/v1/resource-management-grants"): ALLOWED,
    ("POST", "/api/v1/resource-management-grants"): ALLOWED,
    ("DELETE", "/api/v1/resource-management-grants/{grant_id}"): ALLOWED,
    ("GET", "/api/v1/resource-management/capabilities"): ALLOWED,
    ("GET", "/api/v1/resource-management/schema"): ALLOWED,
    ("GET", "/api/v1/resource-management/tokens"): ALLOWED,
    ("POST", "/api/v1/resource-management/tokens"): ALLOWED,
    ("PATCH", "/api/v1/resource-management/tokens/{token_id}"): ALLOWED,
    ("DELETE", "/api/v1/resource-management/tokens/{token_id}"): ALLOWED,
    ("POST", "/api/v1/resource-management/events"): BLOCKED,
    ("PATCH", "/api/v1/resource-tokens/{token_id}"): ALLOWED,
    ("DELETE", "/api/v1/resource-tokens/{token_id}"): ALLOWED,
    # attachments — not gated by #1941 (bytes count toward the storage limit
    # when confirmed); kept as they are
    ("GET", "/api/v1/attachments/memories/{memory_id}"): ALLOWED,
    ("POST", "/api/v1/attachments/memories/{memory_id}"): ALLOWED,
    ("GET", "/api/v1/attachments/{attachment_id}"): ALLOWED,
    ("DELETE", "/api/v1/attachments/{attachment_id}"): ALLOWED,
    # resource ingest — MCP ingest_events
    ("POST", "/api/v1/resources/{resource_id}/events"): BLOCKED,
    ("POST", "/api/v1/resources/{resource_id}/events/batch"): BLOCKED,
    # #3260: a daily limit reset only serves writes, which a locked workspace
    # cannot make: refused, so it is not spent for nothing.
    ("POST", "/api/v1/workspaces/{workspace_id}/daily-limit-resets"): BLOCKED,
}

CONTENT_ROUTERS = {
    "daily_limit_resets",  # #3260
    "sync_activity",
    "sync_management",
    "sync_feeds",
    "sync_records",
    "me_workspaces",
    "operation_history",
    "memory",
    "contexts",
    "graph",
    "agent_state",
    "measurements",  # #3344
    "feedback",
    "context_search_config",
    "context_store_turns",
    "context_lane",
    "context_topic_bundles",  # #3245
    "analyses",
    "sleep_reports",
    "share_keys",
    "public_search",
    "agents",
    "files",
    "resource_ingest",
    "workspace",
    "workspaces",
    "resources",
    "public_mcp_domains",
    "public_mcp_endpoints",
    "public_mcp_usage",
    "observation_credentials",
    "management_grants",
    "resource_management",
    "observability",
    "resource_indexer",
    "resource_schema",
    "resource_tokens",
    "attachments",
}


# BLOCKED rows whose gate is the service's own second line, not a resolver call
# in the handler (the REST twin of ``CAPACITY_LOCK_SERVICE_GATED_TOOLS``):
# MemoryService._ensure_capacity, FileStorageService.reserve/confirm,
# ContextService.create_context, AgentBootstrapService.resolve_context (#1954).
SERVICE_GATED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/v1/sync/installations/{installation_id}/resume-candidates"),
        (
            "POST",
            "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/management/resume/confirm",
        ),
        # #2807: worker_target gates writes; human_feed_boundary gates human data access.
        ("POST", "/api/v1/sync/installations/{installation_id}/runs"),
        ("PUT", "/api/v1/sync/installations/{installation_id}/runs/{run_id}/chunks/{chunk_index}"),
        ("POST", "/api/v1/sync/installations/{installation_id}/runs/{run_id}/prepare"),
        ("POST", "/api/v1/sync/installations/{installation_id}/runs/{run_id}/commit"),
        (
            "PUT",
            "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/feeds/{feed_id}",
        ),
        ("GET", "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/records"),
        (
            "GET",
            "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/runs/{run_id}/diff",
        ),
        (
            "POST",
            "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/runs/{run_id}/approvals",
        ),
        (
            "POST",
            "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/schema/upgrade",
        ),
        ("POST", "/api/v1/memory/recall"),
        ("POST", "/api/v1/memory/reference"),
        ("POST", "/api/v1/memory/explore"),
        ("POST", "/api/v1/memory/pinned"),
        ("POST", "/api/v1/memory/remember"),
        ("PATCH", "/api/v1/memory/{memory_id}"),
        ("GET", "/api/v1/memory/{memory_id}/revisions"),  # MemoryService.list_revisions
        ("POST", "/api/v1/memory/{memory_id}/restore"),  # MemoryService.restore_forgotten
        ("POST", "/api/v1/contexts"),
        ("POST", "/api/v1/files/reserve"),
        ("POST", "/api/v1/files/{file_id}/confirm"),
        ("POST", "/api/v1/agents/{agent_id}/bootstrap"),
    }
)


def _gates_in(func) -> bool:
    """Whether ``func``'s body reaches a capacity gate (AST, so comments do not count).

    A gate is a call carrying ``capacity=CapacityPolicy.BLOCKED``, a call to one
    of the ``ensure_*_capacity_locked`` helpers, or the analyses wrapper
    ``_verify_context_in_workspace`` without ``capacity_gate=False``.
    """
    import ast
    import inspect
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(inspect.unwrap(func))))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = (
            node.func.id
            if isinstance(node.func, ast.Name)
            else node.func.attr
            if isinstance(node.func, ast.Attribute)
            else ""
        )
        if name.endswith("capacity_locked"):
            return True
        if name == "_verify_context_in_workspace" and not any(
            kw.arg == "capacity_gate"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value is False
            for kw in node.keywords
        ):
            return True
        for kw in node.keywords:
            v = kw.value
            if (
                kw.arg == "capacity"
                and isinstance(v, ast.Attribute)
                and v.attr == "BLOCKED"
                and isinstance(v.value, ast.Name)
                and v.value.id == "CapacityPolicy"
            ):
                return True
    return False


def test_every_blocked_row_is_visibly_gated() -> None:
    """A BLOCKED row names a gate the handler (or one of its ``Depends``) reaches,
    or sits in the explicit service-gated set — a row cannot promise a
    protection nothing implements."""
    import inspect

    handlers = {(method, path): endpoint for method, path, endpoint in _walk()}
    ungated = []
    for key, policy in ROUTES.items():
        if policy != BLOCKED or key in SERVICE_GATED_ROUTES:
            continue
        handler = handlers[key]
        dependencies = [
            dependency
            for param in inspect.signature(handler).parameters.values()
            if callable(dependency := getattr(param.default, "dependency", None))
        ]
        if not (_gates_in(handler) or any(_gates_in(d) for d in dependencies)):
            ungated.append(key)
    assert not ungated, f"BLOCKED rows whose handler reaches no gate: {ungated}"
    assert SERVICE_GATED_ROUTES <= {k for k, v in ROUTES.items() if v == BLOCKED}


def test_every_route_is_classified_exactly_once() -> None:
    registered = _registered_routes()
    assert registered, "no routes found — the enumeration broke"

    unclassified = sorted(
        key
        for key, module in registered.items()
        if key not in ROUTES and module not in ROUTER_DEFAULTS
    )
    stale = sorted(key for key in ROUTES if key not in registered)
    # A content router must not lean on a default: every route is a decision.
    leaking = sorted(
        key for key, module in registered.items() if module in CONTENT_ROUTERS and key not in ROUTES
    )
    # And a default must not also carry explicit rows (one layer per router).
    double = sorted(
        key for key, module in registered.items() if key in ROUTES and module in ROUTER_DEFAULTS
    )
    assert not unclassified, f"unclassified routes (add a row or a router default): {unclassified}"
    assert not stale, f"stale rows (route no longer exists): {stale}"
    assert not leaking, f"content-router routes without an explicit row: {leaking}"
    assert not double, f"routes classified in both layers: {double}"
    assert CONTENT_ROUTERS == {registered[key] for key in ROUTES}


def test_the_blocked_set_matches_the_mcp_decisions() -> None:
    """The REST rows and the MCP table say the same thing about shared surfaces."""
    from mcp_server.tools._capacity_gate import (
        CAPACITY_LOCK_ALLOWED_TOOLS,
        CAPACITY_LOCK_BLOCKED_TOOLS,
    )

    twins = {
        ("POST", "/api/v1/memory/recall"): "recall",
        ("POST", "/api/v1/memory/reference"): "reference",
        ("POST", "/api/v1/memory/explore"): "explore",
        ("POST", "/api/v1/memory/pinned"): "load_pinned",
        ("POST", "/api/v1/memory/remember"): "remember",
        ("PATCH", "/api/v1/memory/{memory_id}"): "update_memory",
        ("GET", "/api/v1/memory/guardrails/digest"): "load_guardrails",
        ("POST", "/api/v1/memory/guardrails"): "load_guardrails",
        ("POST", "/api/v1/memory/forget"): "forget",
        ("POST", "/api/v1/memory/{memory_id}/restore"): "restore_memory",
        ("GET", "/api/v1/memory/list"): "list",
        ("POST", "/api/v1/contexts"): "create_context",
        ("DELETE", "/api/v1/contexts/{context_id}"): "delete_context",
        ("PUT", "/api/v1/contexts/{context_id}"): "update_context",
        ("GET", "/api/v1/contexts/{context_id}"): "get_context_info",
        ("GET", "/api/v1/graph/data"): "list_edges",
        ("POST", "/api/v1/graph/edges"): "create_edge",
        ("PUT", "/api/v1/contexts/{context_id}/state/{key}"): "set_state",
        ("GET", "/api/v1/contexts/{context_id}/state/{key}"): "get_state",
        (
            "GET",
            "/api/v1/contexts/{context_id}/measurements/metrics",
        ): "list_measurement_metrics",
        ("GET", "/api/v1/contexts/{context_id}/measurements"): "list_measurements",
        ("GET", "/api/v1/contexts/{context_id}/measurements/series"): "recall_series",
        ("POST", "/api/v1/contexts/{context_id}/feedback"): "feedback",
        ("PUT", "/api/v1/contexts/{context_id}/search-config"): "update_search_config",
        ("POST", "/api/v1/contexts/{context_id}/analyses"): "analyze_context",
        ("GET", "/api/v1/contexts/{context_id}/analyses/{run_id}"): "get_analysis",
        ("GET", "/api/v1/contexts/{context_id}/analyses"): "list_analyses",
        ("GET", "/api/v1/workspaces/{workspace_id}/sleep-reports"): "get_sleep_history",
        ("POST", "/api/v1/agents/{agent_id}/bootstrap"): "get_agent_bootstrap",
        ("POST", "/api/v1/files/reserve"): "init_file_upload",
        ("POST", "/api/v1/files/{file_id}/confirm"): "complete_file_upload",
        ("GET", "/api/v1/files/{file_id}/download-url"): "get_file_download_url",
        ("DELETE", "/api/v1/files/{file_id}"): "delete_file",
        ("POST", "/api/v1/resources/{resource_id}/events"): "ingest_events",
        ("GET", "/api/v1/agents"): "list_agents",
        ("DELETE", "/api/v1/agents/{agent_id}"): "delete_agent",
    }
    for route, tool in twins.items():
        expected = BLOCKED if tool in CAPACITY_LOCK_BLOCKED_TOOLS else ALLOWED
        assert tool in CAPACITY_LOCK_BLOCKED_TOOLS | CAPACITY_LOCK_ALLOWED_TOOLS, tool
        assert ROUTES[route] == expected, f"{route} disagrees with MCP {tool}"
