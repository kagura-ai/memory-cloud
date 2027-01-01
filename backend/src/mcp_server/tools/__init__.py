"""MCP Tool registry and execution for Kagura Memory Cloud.

Issue #7: Split monolithic tools.py into focused modules with dict-based registry.

Public API (used by transport.py):
- execute_tool_call(tool_name, arguments, user_id, workspace_id)
- get_tool_definitions()

Handler re-exports (used by test_mcp_server_e2e.py):
- handle_remember, handle_recall, handle_forget, handle_reference, handle_explore
"""

import json
import logging
import time
from typing import Any
from uuid import UUID

from mcp.types import TextContent
from pydantic import ValidationError

from mcp_server.tools._arg_coercion import coerce_mcp_arguments, find_unknown_arguments
from mcp_server.tools._definitions import get_tool_definitions  # noqa: F401
from mcp_server.tools._errors import _tool_exception_response
from mcp_server.tools._helpers import (
    ToolErrorContent,
    _dumps,
    _error_response,
    _format_validation_error,
    _resolve_context_id,
    deferred_tool_usage,
    reset_mcp_capacity_policy,
    reset_mcp_charge_workspace,
    set_mcp_capacity_policy,
    set_mcp_charge_workspace,
)
from services.plan_headroom import (
    QuotaReading,
    close_plan_headroom_counts,
    mcp_calls_reading,
    open_plan_headroom_counts,
)

logger = logging.getLogger(__name__)

# Tools that do NOT require context_id in arguments
_TOOLS_WITHOUT_CONTEXT_ID = frozenset(
    {
        # Issue #629: binding introspection — list takes no args; describe takes
        # key_id XOR context_id (and its context_id is a *bound* context selector,
        # not a memory-context to resolve), so neither goes through the
        # context_id pre-dispatch.
        "list_my_bindings",
        "describe_binding",
        "guide",  # #1850: static manual text, no context
        "describe_tools",  # #1849: registry data, no context
        "list_contexts",
        "list_workspaces",  # #2972: the account's workspaces
        "create_context",
        "update_context",
        "merge_contexts",
        "get_usage",
        "get_sleep_report",  # Uses report_id, not context_id
        "rollback_sleep_run",  # Uses report_id, not context_id
        "setup_resource",  # Uses resource_id, not context_id
        "setup_connector",  # Uses resource_id, not context_id
        "ingest_events",  # Uses resource_id, not context_id
        "get_resource_impact",  # Uses resource_id, not context_id
        "get_resource_schema",  # Uses resource_id, not context_id
        "list_resource_tokens",  # Uses resource_id, not context_id
        "get_analysis",  # Issue #496: uses run_id, not context_id
        "get_cluster",  # Issue #496: uses run_id, not context_id
        "init_file_upload",  # Issue #485: uses workspace_id + sha256
        "complete_file_upload",  # Issue #485: uses file_id
        "get_file_download_url",  # Issue #485: uses file_id
        "delete_file",  # Issue #485: uses file_id
        "list_files",  # Issue #485: workspace-scoped listing
        # Issue #1128: secret store — workspace-scoped, not memory-context-scoped.
        "secret_register_pubkey",
        "secret_put",
        "secret_get",
        "secret_list",
        "secret_revoke_grant",
        # Issue #1274: Agent Registry — workspace-scoped, uses agent_id.
        "register_agent",
        "list_agents",
        "get_agent",
        "update_agent",
        "delete_agent",
        # Issue #1275: binding CRUD — bind's context_id is a binding TARGET
        # selector (like describe_binding), not a memory-context to resolve;
        # the handlers validate presence themselves.
        "bind_agent_context",
        "list_agent_bindings",
        "update_agent_binding",
        "unbind_agent_context",
        # Issue #1276: bootstrap — context_id is OPTIONAL (defaults to the
        # agent's default binding); resolution happens in the handler.
        "get_agent_bootstrap",
        # #3216: forget deletes by id in whichever context the memory is, so
        # the restore finds it there; a context_id the caller names is a
        # filter, the connection default never is.
        "restore_memory",
    }
)

# #2125: tools whose ``context_id`` names the context ROW being administered
# (or a binding target), never the context to work in. The connection default
# (``?context=``) is never written into their arguments: a bare
# ``delete_context()`` must not delete the default. ``delete_context`` and
# ``update_search_config`` go through the pre-dispatch check, so this set is
# what keeps them explicit; the rest are outside it already and listed so a
# later move cannot make them default silently. Pinned by
# ``tests/mcp_server/test_dispatch_default_context.py``.
_DEFAULT_CONTEXT_EXEMPT = frozenset(
    {
        "delete_context",
        "update_search_config",
        "update_context",
        "merge_contexts",
        "bind_agent_context",
        "describe_binding",
        "get_agent_bootstrap",
        "list_contexts",
        "create_context",
        "setup_connector",
        "init_file_upload",
    }
)

# Read-only info tools exempt from rate limiting
_RATE_LIMIT_EXEMPT_TOOLS = frozenset(
    {
        "list_my_bindings",  # Issue #629: read-only binding listing
        "describe_binding",  # Issue #629: read-only binding detail
        "get_usage",
        "list_contexts",
        "list_workspaces",  # #2972: read-only workspace directory
        "get_context_info",  # Must remain callable so agents can inspect context even when rate-limited
        "list_edges",  # Read-only edge listing
        "get_sleep_history",  # Read-only sleep report listing
        "get_sleep_report",  # Read-only sleep report detail
        "get_resource_impact",  # Read-only resource stats
        "get_resource_schema",  # Read-only schema fetch
        "list_resource_tokens",  # Read-only token listing
        "get_analysis",  # Issue #496: read-only analysis row fetch
        "list_analyses",  # Issue #496: read-only analysis list
        "get_active_analysis",  # Issue #496: read-only most-recent succeeded
        "get_cluster",  # Issue #496: read-only cluster drill-down
        "get_file_download_url",  # Issue #485: read-only presigned GET
        "list_files",  # Issue #485: read-only workspace listing
        "list_tags",  # Issue #614: read-only tag discovery
        "recall_upcoming",  # Issue #877: deterministic read-only Time Memory window query (no Hebbian write)
        "recall_nearby",  # Issue #1331: deterministic read-only WHERE-axis nearby query (no Hebbian write)
        "load_pinned",  # Issue #886: deterministic always-load read (must run every turn; no Hebbian write)
        # Tool guardrails: the session-start hook read — plain SQL, no
        # embedding, no Hebbian write; a rate-limited hook would fail open.
        "load_guardrails",
        # #1850: the tool manual is static text — no database, no embedding.
        "guide",
        # #1849: registry introspection — no database, no embedding.
        "describe_tools",
        # #1852: deterministic SQL reads, no embedding, no Hebbian write (like load_pinned).
        "list",
        "changes_since",
        # #2043: one memory's revision rows by index — no embedding, no Hebbian write.
        "list_revisions",
        # #1851: composes the deterministic lanes above — same exemption.
        "bootstrap",
        # Issue #1128: secret-store tools carry NO embedding/LLM cost (the memory
        # quota's cost driver) and must stay callable on EVERY plan — an agent has
        # to be able to fetch its deploy key even after heavy recall use. Available
        # on every plan tier; workspace-role gating + the append-only
        # audit log bound abuse, not the memory rate limit.
        "secret_register_pubkey",
        "secret_put",
        "secret_get",
        "secret_list",
        "secret_revoke_grant",
        # Issue #1274: read-only registry introspection (owner/admin-gated;
        # no embedding/LLM cost).
        "list_agents",
        "get_agent",
        # Issue #1275: read-only binding listing.
        "list_agent_bindings",
        # Issue #1276: bootstrap is a session-start read that MUST stay callable
        # when rate-limited (like get_context_info / load_pinned). Exempt at the
        # TOOL level; a query-CARRYING call still meters its recall component
        # under the normal accounting inside the handler (query-less = free).
        "get_agent_bootstrap",
    }
)

# #1850: the manual left the descriptions, so a caller error on a core tool
# names the topic in ``help`` — once, here, for every handler.
_CALLER_ERRORS = frozenset(
    {"validation_error", "missing_fields", "invalid_argument", "context_id_required"}
)


def _manual_help(tool_name: str) -> str | None:
    """``Manual: guide(["<tool>"])`` for a tool with a guide topic, else None.

    None on the google view (#2773): its replies point at no other tool.
    """
    from mcp_server.tools._google_profile import google_mode_active
    from mcp_server.tools.guide import GUIDE_INDEX

    if google_mode_active():
        return None
    return f'Manual: guide(["{tool_name}"])' if tool_name in GUIDE_INDEX else None


def _with_manual_help(tool_name: str, result: list[TextContent]) -> list[TextContent]:
    """Append the manual pointer to a caller-error envelope that has no ``help`` yet."""
    manual = _manual_help(tool_name)
    if manual is None or not isinstance(result, ToolErrorContent) or len(result) != 1:
        return result
    try:
        payload = json.loads(result[0].text)
    except (ValueError, AttributeError):
        return result
    if not isinstance(payload, dict) or payload.get("error") not in _CALLER_ERRORS:
        return result
    if "help" in payload:
        return result
    payload["help"] = manual
    return ToolErrorContent([TextContent(type="text", text=_dumps(payload))])


# ---------------------------------------------------------------------------
# #2125: connection default context
# ---------------------------------------------------------------------------

_CONTEXT_ID_REQUIRED_HELP = (
    "Pass context_id, or set a default for this connection with ?context=<uuid> on the "
    "MCP URL (or on the API key or app under Integrations). "
    "list_contexts() lists the contexts you can access."
)
_URL_CONTEXT_INVALID_MESSAGE = (
    "Invalid context_id format in the MCP URL's ?context= parameter. "
    "Expected a UUID (example: 'b3abeabe-7ab1-44bd-8e52-18a191bda66b'). "
    "Use list_contexts() to discover valid context IDs."
)
_DEFAULT_CONTEXT_DENIED_HELP = {
    "url": (
        "The connection default names a context you cannot use; fix ?context= on the "
        "MCP URL or pass context_id explicitly."
    ),
    "credential": (
        "The default context set on this API key or for this app is not readable; clear or "
        "change it under Integrations, or pass context_id explicitly."
    ),
    "binding": (
        "The agent's default binding names a context you cannot use; pass context_id explicitly."
    ),
}


def takes_default_context(tool_name: str) -> bool:
    """Whether a call without ``context_id`` may be filled from the connection default."""
    return tool_name not in _TOOLS_WITHOUT_CONTEXT_ID and tool_name not in _DEFAULT_CONTEXT_EXEMPT


def _names_a_context(args: dict[str, Any]) -> bool:
    """An explicit ``context_id`` (or recall's ``context_ids`` list) is in the arguments."""
    return args.get("context_id") is not None or isinstance(args.get("context_ids"), list)


def _call_context_id(tool_name: str, args: dict[str, Any]) -> UUID | None:
    """The context a call names, or the URL / credential default it will get (no I/O).

    An agent binding is not looked up: an agent-bound key is workspace-scoped,
    so its calls are charged to the key's workspace anyway.
    """
    from mcp_server.tools._helpers import (
        get_mcp_credential_default_context,
        get_mcp_default_context_selection,
    )
    from mcp_server.tools._workspace_binding import effective_default_context

    raw = args.get("context_id")
    if raw is not None:
        try:
            return UUID(str(raw))
        except ValueError:
            return None
    if not takes_default_context(tool_name) or isinstance(args.get("context_ids"), list):
        return None
    context_id, _source = effective_default_context(
        get_mcp_default_context_selection(), get_mcp_credential_default_context()
    )
    return context_id


async def _charge_workspace(
    tool_name: str, args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> UUID | None:
    """The workspace this call counts against (``_workspace_binding.charge_workspace``)."""
    from mcp_server.tools._helpers import get_mcp_key_workspace_scope
    from mcp_server.tools._workspace_binding import charge_workspace

    # #3002: create_context counts in the workspace it names. An unbound one
    # without workspace_id counts in the connection's workspace (picking the
    # creatable workspace is the handler's).
    target = None
    if tool_name == "create_context":
        try:
            target = UUID(str(args["workspace_id"])) if args.get("workspace_id") else None
        except ValueError:
            target = None
    return await charge_workspace(
        user_id,
        workspace_id,
        _call_context_id(tool_name, args),
        get_mcp_key_workspace_scope(),
        target_workspace_id=target,
    )


async def _apply_default_context(
    tool_name: str, args: dict[str, Any]
) -> tuple[dict[str, Any], str | None, ToolErrorContent | None]:
    """Fill a missing ``context_id`` from the connection default (#2125).

    Returns ``(args, context_source, refusal)``. Precedence: an explicit
    ``context_id`` > ``context_ids`` (recall) > ``?context=`` > the
    credential's default (a user API key's or the OAuth grant's, #2129) > the
    agent's default or sole binding (agent-bound keys) > none. The
    default is written into the arguments and nothing else: the capacity
    gate, the pre-dispatch check and the handler's own resolver then see
    exactly what an explicit call would send, so authorization cannot differ.
    A ``?context=`` that is not a UUID refuses the call here, naming the URL,
    instead of reading as "no default".
    """
    if not takes_default_context(tool_name) or _names_a_context(args):
        return args, None, None
    from mcp_server.tools._default_context import resolve_default_context
    from mcp_server.tools._helpers import get_mcp_default_context_selection

    # ``context_id: null`` from a client that sends every optional key is "absent".
    args = {k: v for k, v in args.items() if k != "context_id"}
    selection = get_mcp_default_context_selection()
    if selection is not None and selection.mode == "invalid":
        return (
            args,
            "url",
            _error_response(
                "invalid_context_id_format",
                _URL_CONTEXT_INVALID_MESSAGE,
                context_source="url",
                help="Fix ?context= on the MCP URL or pass context_id explicitly.",
            ),
        )
    default = await resolve_default_context(selection)
    if default is None:
        return args, None, None
    return {**args, "context_id": str(default.context_id)}, default.source, None


def _with_default_context_source(
    result: list[TextContent], context_source: str | None, context_id: Any = None
) -> list[TextContent]:
    """Mark a call that ran in the connection default (#2125).

    A refusal keeps ``error`` and ``message`` byte-identical to the
    explicit-id answer: ``context_not_found`` gains ``context_source`` and a
    ``help`` that points at the default, ``feature_not_available`` (a member
    without a seat) gains ``context_source``. A success that does not name its
    context already (``set_state``, ``feedback``, the edge tools, …) gains
    ``context_id``, so a defaulted call is never routed silently.
    """
    if context_source is None or len(result) != 1:
        return result
    try:
        payload = json.loads(result[0].text)
    except (ValueError, AttributeError, TypeError):
        return result
    if not isinstance(payload, dict):
        return result
    if isinstance(result, ToolErrorContent):
        error = payload.get("error")
        if error == "context_not_found":
            payload["context_source"] = context_source
            payload["help"] = _DEFAULT_CONTEXT_DENIED_HELP[context_source]
        elif error == "feature_not_available":
            payload["context_source"] = context_source
        else:
            return result
        return ToolErrorContent([TextContent(type="text", text=_dumps(payload))])
    if "context_id" in payload or context_id is None:
        return result
    payload["context_id"] = context_id
    return [TextContent(type="text", text=_dumps(payload))]


# Per-workspace rate limit cache {workspace_id: (allowed, used, limit, expires_at)}
_RATE_LIMIT_CACHE: dict[UUID, tuple[bool, int, int, float]] = {}
_RATE_LIMIT_CACHE_TTL = 60  # seconds
_RATE_LIMIT_CACHE_MAX_SIZE = 1000

# Lazy-initialized registry (avoids circular imports at module load time)
_TOOL_REGISTRY: dict[str, Any] | None = None


def _build_registry() -> dict[str, Any]:
    """Build tool name → handler mapping."""
    from mcp_server.tools.agent_bootstrap import handle_get_agent_bootstrap
    from mcp_server.tools.agent_registry import (
        handle_bind_agent_context,
        handle_delete_agent,
        handle_get_agent,
        handle_list_agent_bindings,
        handle_list_agents,
        handle_register_agent,
        handle_unbind_agent_context,
        handle_update_agent,
        handle_update_agent_binding,
    )
    from mcp_server.tools.analysis import (
        handle_analyze_context,
        handle_get_active_analysis,
        handle_get_analysis,
        handle_get_cluster,
        handle_list_analyses,
    )
    from mcp_server.tools.api_keys import handle_describe_binding, handle_list_my_bindings
    from mcp_server.tools.batch import handle_remember_batch
    from mcp_server.tools.bootstrap import handle_bootstrap
    from mcp_server.tools.context import (
        handle_create_context,
        handle_delete_context,
        handle_get_context_info,
        handle_list_contexts,
        handle_list_tags,
        handle_merge_contexts,
        handle_update_context,
    )
    from mcp_server.tools.describe import handle_describe_tools
    from mcp_server.tools.edge import (
        handle_create_edge,
        handle_delete_edge,
        handle_list_edges,
        handle_update_edge,
    )
    from mcp_server.tools.feedback import handle_feedback
    from mcp_server.tools.files import (
        handle_complete_file_upload,
        handle_delete_file,
        handle_get_file_download_url,
        handle_init_file_upload,
        handle_list_files,
    )
    from mcp_server.tools.guide import handle_guide
    from mcp_server.tools.listing import handle_changes_since, handle_list
    from mcp_server.tools.measurement import (
        handle_list_measurement_metrics,
        handle_list_measurements,
        handle_recall_series,
        handle_record_measurement,
    )
    from mcp_server.tools.resource import (
        handle_get_resource_impact,
        handle_get_resource_schema,
        handle_ingest_events,
        handle_list_resource_tokens,
        handle_setup_connector,
        handle_setup_resource,
    )
    from mcp_server.tools.revisions import handle_list_revisions
    from mcp_server.tools.search_config import handle_update_search_config
    from mcp_server.tools.secrets import (
        handle_secret_get,
        handle_secret_list,
        handle_secret_put,
        handle_secret_register_pubkey,
        handle_secret_revoke_grant,
    )
    from mcp_server.tools.session_rollback import handle_rollback_session
    from mcp_server.tools.sleep import (
        handle_get_sleep_history,
        handle_get_sleep_report,
        handle_lane_questions,
        handle_rollback_sleep_run,
    )
    from mcp_server.tools.state import handle_get_state, handle_set_state
    from mcp_server.tools.usage import handle_get_usage
    from mcp_server.tools.workspaces import handle_list_workspaces

    return {
        # Issue #629: read-only API-key binding introspection
        "list_my_bindings": handle_list_my_bindings,
        "describe_binding": handle_describe_binding,
        "remember": handle_remember,
        "update_memory": handle_update_memory,
        "recall": handle_recall,
        "recall_upcoming": handle_recall_upcoming,
        "recall_nearby": handle_recall_nearby,
        "load_pinned": handle_load_pinned,
        "load_guardrails": handle_load_guardrails,
        "forget": handle_forget,
        "restore_memory": handle_restore_memory,  # #3216
        "reference": handle_reference,
        "list_revisions": handle_list_revisions,  # #2043
        "explore": handle_explore,
        "guide": handle_guide,  # #1850
        "describe_tools": handle_describe_tools,  # #1849
        "list": handle_list,  # #1852
        "changes_since": handle_changes_since,  # #1852
        "bootstrap": handle_bootstrap,  # #1851
        "remember_batch": handle_remember_batch,  # #1853
        # Issue #889: agent session-state lane (TTL, recall-excluded)
        "set_state": handle_set_state,
        "get_state": handle_get_state,
        # Issue #1333: HOW-MUCH measurement lane (append-only, recall-excluded)
        "record_measurement": handle_record_measurement,
        "recall_series": handle_recall_series,
        "list_measurement_metrics": handle_list_measurement_metrics,  # #3344
        "list_measurements": handle_list_measurements,  # #3344
        # Issue #888: retrieval feedback signal (append-only, recall-excluded)
        "feedback": handle_feedback,
        "get_context_info": handle_get_context_info,
        "create_context": handle_create_context,
        "update_context": handle_update_context,
        "delete_context": handle_delete_context,
        "merge_contexts": handle_merge_contexts,
        "list_contexts": handle_list_contexts,
        "list_workspaces": handle_list_workspaces,  # #2972
        "list_tags": handle_list_tags,  # Issue #614
        "update_search_config": handle_update_search_config,
        "list_edges": handle_list_edges,
        "create_edge": handle_create_edge,
        "update_edge": handle_update_edge,
        "delete_edge": handle_delete_edge,
        "get_usage": handle_get_usage,
        "get_sleep_history": handle_get_sleep_history,
        "get_sleep_report": handle_get_sleep_report,
        "rollback_sleep_run": handle_rollback_sleep_run,
        "lane_questions": handle_lane_questions,  # #3245
        "rollback_session": handle_rollback_session,  # #2044
        "setup_resource": handle_setup_resource,
        "setup_connector": handle_setup_connector,
        "ingest_events": handle_ingest_events,
        "get_resource_impact": handle_get_resource_impact,
        "get_resource_schema": handle_get_resource_schema,
        "list_resource_tokens": handle_list_resource_tokens,
        # Issue #496: Memory Analysis — 5 tools sharing the same
        # 4-stage gate chain as REST /api/v1/contexts/{id}/analyses.
        "analyze_context": handle_analyze_context,
        "get_analysis": handle_get_analysis,
        "list_analyses": handle_list_analyses,
        "get_active_analysis": handle_get_active_analysis,
        "get_cluster": handle_get_cluster,
        # Issue #485: platform-managed file storage — 5 tools sharing
        # FileStorageService with REST /api/v1/files routes.
        "init_file_upload": handle_init_file_upload,
        "complete_file_upload": handle_complete_file_upload,
        "get_file_download_url": handle_get_file_download_url,
        "delete_file": handle_delete_file,
        "list_files": handle_list_files,
        # Issue #1128: zero-knowledge secret store (workspace-scoped).
        "secret_register_pubkey": handle_secret_register_pubkey,
        "secret_put": handle_secret_put,
        "secret_get": handle_secret_get,
        "secret_list": handle_secret_list,
        "secret_revoke_grant": handle_secret_revoke_grant,
        # Issue #1274 (RFC-0002 P0-1): Agent Registry — owner/admin-gated CRUD
        # sharing AgentRegistryService with REST /api/v1/agents.
        "register_agent": handle_register_agent,
        "list_agents": handle_list_agents,
        "get_agent": handle_get_agent,
        "update_agent": handle_update_agent,
        "delete_agent": handle_delete_agent,
        # Issue #1275 (RFC-0002 P0-2): subtractive context bindings.
        "bind_agent_context": handle_bind_agent_context,
        "list_agent_bindings": handle_list_agent_bindings,
        "update_agent_binding": handle_update_agent_binding,
        "unbind_agent_context": handle_unbind_agent_context,
        # Issue #1276 (RFC-0002 P0-3): session-start bootstrap composition.
        "get_agent_bootstrap": handle_get_agent_bootstrap,
    }


async def _check_rate_limit(workspace_id: UUID) -> tuple[bool, int, int]:
    """Check MCP rate limit with TTL cache and in-memory counter.

    On cache miss: queries DB for today's count and caches (used, limit, expires_at).
    On cache hit: increments in-memory used counter to track calls within the TTL window,
    preventing limit overshoot between DB refreshes.

    Args:
        workspace_id: Workspace ID

    Returns:
        Tuple of (allowed, used_today, daily_limit)
    """
    now = time.monotonic()
    cached = _RATE_LIMIT_CACHE.get(workspace_id)
    if cached is not None:
        allowed, used, limit, expires_at = cached
        if now < expires_at:
            # Increment in-memory counter to prevent overshoot within TTL
            used += 1
            new_allowed = used < limit
            _RATE_LIMIT_CACHE[workspace_id] = (new_allowed, used, limit, expires_at)
            return new_allowed, used, limit

    from db.base import get_db
    from services.quota_service import QuotaService

    async for db in get_db():
        allowed, used, limit = await QuotaService(db).check_mcp_rate_limit(workspace_id)
        # Evict expired entries when cache is full
        if len(_RATE_LIMIT_CACHE) >= _RATE_LIMIT_CACHE_MAX_SIZE:
            expired = [k for k, v in _RATE_LIMIT_CACHE.items() if v[3] <= now]
            for k in expired:
                del _RATE_LIMIT_CACHE[k]
            if len(_RATE_LIMIT_CACHE) >= _RATE_LIMIT_CACHE_MAX_SIZE:
                oldest_key = min(_RATE_LIMIT_CACHE, key=lambda wid: _RATE_LIMIT_CACHE[wid][3])
                del _RATE_LIMIT_CACHE[oldest_key]
        _RATE_LIMIT_CACHE[workspace_id] = (allowed, used, limit, now + _RATE_LIMIT_CACHE_TTL)
        return allowed, used, limit

    logger.warning("rate_limit_db_unavailable: allowing request as fallback")
    return True, 0, 0


def invalidate_rate_limit_cache(workspace_id: UUID | None = None) -> None:
    """Invalidate rate limit cache. For testing and admin use.

    Args:
        workspace_id: Specific workspace to invalidate, or None for all
    """
    if workspace_id is None:
        _RATE_LIMIT_CACHE.clear()
    else:
        _RATE_LIMIT_CACHE.pop(workspace_id, None)


async def execute_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
    user_id: str,
    workspace_id: UUID | None = None,
) -> list[TextContent]:
    """Execute MCP tool call directly (used by Streamable HTTP Transport).

    #2773: on the google view (``?profile=google``) the reply's static
    pointers to other tools are dropped last (``scrub_google_reply``).

    #3165: each call starts with its access-event deny row unclaimed.

    #3190: the usage rows its handler logs are written when the handler has
    returned (``deferred_tool_usage``).
    """
    from mcp_server.tools._google_profile import google_mode_active, scrub_google_reply
    from services.memory_access_event_writer import reset_request_deny_claim

    # #3165 (D6): one access-event deny row per tool call. A 2025-03-26
    # JSON-RPC batch runs several calls in one HTTP request and one task, so
    # the per-request reset in the MCP authentication is not enough.
    reset_request_deny_claim()
    # #3190: the usage rows the handler logs are written after it returns,
    # once its session has given its connection back, so a call never holds
    # one pooled connection while it waits for a second.
    async with deferred_tool_usage():
        result = await _execute_tool_call(tool_name, arguments, user_id, workspace_id)
    from mcp_server.tools.restricted import restricted_mode_active

    # #3417: for the fixed tool set the URL has no effect.
    if google_mode_active() and not restricted_mode_active():
        return scrub_google_reply(tool_name, result)
    return result


async def _execute_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
    user_id: str,
    workspace_id: UUID | None = None,
) -> list[TextContent]:
    """The dispatch behind ``execute_tool_call``.

    Issue #172: Refactored to extract common boilerplate into helpers.
    Issue #245: context_id is now obtained from arguments["context_id"] (required).
    Issue #7: Registry-based dispatch replaces if/elif chain.
    Issue #149: Rate limit check before dispatch.

    Args:
        tool_name: Tool name (remember, recall, forget, etc.)
        arguments: Tool arguments dict (must include context_id for most tools)
        user_id: User ID for this request
        workspace_id: Workspace ID (Issue #146)

    Returns:
        List of TextContent with execution result
    """
    global _TOOL_REGISTRY
    if _TOOL_REGISTRY is None:
        _TOOL_REGISTRY = _build_registry()

    # Whether this request may call this name at all: a connector key calls
    # only the connector worker's tools (#2929), a credential of an additional
    # host profile only its fixed set (#3417), and a ``?strict=1`` URL only
    # the tools it lists (#3363). First of every per-call step: a refused call
    # reaches no handler, charges no rate limit unit, reads no default context
    # and writes no usage row. An unknown name is refused the same way.
    from mcp_server.tools._call_gate import tool_call_refusal

    refusal = tool_call_refusal(tool_name)
    if refusal is not None:
        return refusal

    from mcp_server.tools.restricted import restricted_mode_active, run_restricted_tool

    if restricted_mode_active():
        # #3417: not registry tools; the same steps over a table of their own.
        return await run_restricted_tool(tool_name, arguments, user_id)

    # Validate tool exists before expensive checks (avoids DB query for unknown tools)
    handler = _TOOL_REGISTRY.get(tool_name)
    from mcp_server.tools._google_profile import UNKNOWN_TOOL_HELP, google_mode_active
    from mcp_server.tools._profiles import GOOGLE_EXCLUDED_TOOLS

    # #2773 / #2778: the google view leaves the discovery and manual tools
    # out of tools/list, and a tools/call naming one is refused the same way,
    # so their catalogue and manual text never reach that connection.
    if handler is None or (tool_name in GOOGLE_EXCLUDED_TOOLS and google_mode_active()):
        return _error_response(
            "unknown_tool",
            f"Unknown tool: {tool_name}",
            help=(
                UNKNOWN_TOOL_HELP
                if google_mode_active()
                else "Call tools/list to see the tools this URL lists; describe_tools() names "
                "the rest. ?add_tools=<name> on the URL adds one to the list, and "
                "?profile=full lists every tool."
            ),
        )

    # #1742: both transports check this too; a direct caller gets the same
    # refusal instead of a TypeError from the handler. ``null`` means no
    # arguments, as in the MCP SDK.
    if arguments is not None and not isinstance(arguments, dict):
        return _error_response(
            "invalid_argument",
            "'arguments' must be an object.",
            help='Send the tool arguments as a JSON object, for example {"context_id": "..."}.',
        )
    args = arguments or {}

    # #1742: every tool schema sets ``additionalProperties: false``, and a
    # misspelled argument used to be dropped silently (``importanc`` stored the
    # default importance). Refuse it, naming the accepted arguments.
    unknown = find_unknown_arguments(tool_name, args)
    if unknown is not None:
        message = unknown.pop("message")
        logger.warning(f"mcp_tool_{tool_name}_unknown_arguments: {unknown['unknown_arguments']!r}")
        return _error_response(
            "invalid_argument",
            message,
            **unknown,
            help=(
                "Remove the unknown arguments or rename them as suggested, then call the "
                "tool again. tools/list shows each tool's inputSchema."
            ),
        )

    # Issue #196 / #197: some MCP clients serialize arrays / objects / booleans
    # as JSON strings. Coerce them back to their declared types before the
    # handler constructs its pydantic request model.
    args = coerce_mcp_arguments(tool_name, args)

    # #3001: the workspace this call counts against — the context's workspace
    # when the call names a context of a workspace the caller is a member of,
    # else the connection's (always the key's under a workspace-scoped key).
    # The rate limit, the headroom figure and the usage row all use it.
    charge_workspace_id = await _charge_workspace(tool_name, args, user_id, workspace_id)

    # Rate limit check (exempt read-only info tools)
    mcp_calls: QuotaReading | None = None
    if charge_workspace_id and tool_name not in _RATE_LIMIT_EXEMPT_TOOLS:
        try:
            allowed, used, limit = await _check_rate_limit(charge_workspace_id)
            if not allowed:
                return _error_response(
                    "rate_limit_exceeded",
                    f"Daily MCP call limit reached ({used}/{limit}). Resets at midnight UTC.",
                    used_today=used,
                    daily_limit=limit,
                    help="Use get_usage() to check your current quota, and wait for the reset.",
                )
            # #2615: the count the plan headroom notice reuses.
            mcp_calls = mcp_calls_reading(charge_workspace_id, used, limit)
        except Exception as e:
            # Don't block tool execution if rate limit check fails
            logger.warning(f"rate_limit_check_failed: {e}")

    # #2125: fill a missing context_id from the connection default after the
    # rate limit (an agent key's binding lookup is a query) and BEFORE the
    # capacity gate (it reads args["context_id"] itself) and the pre-dispatch
    # check, so both — and the handler — see what an explicit call sends.
    args, context_source, default_refusal = await _apply_default_context(tool_name, args)
    if default_refusal is not None:
        return default_refusal

    # #2918: a call that names no target works on the session workspace; a
    # slot-suspended one refuses it (fail closed). A named target is checked
    # after authorization by its resolver, so a context in an active
    # workspace keeps working from a suspended session and the other way round.
    from mcp_server.tools._slot_gate import slot_suspension_refusal

    slot_refusal = await slot_suspension_refusal(tool_name, args, user_id, workspace_id)
    if slot_refusal is not None:
        return slot_refusal

    # #1941: a Free workspace over its capacity loses search and saving until
    # it is cleaned up; listing, deleting and usage stay callable. Every tool
    # is classified in ``_capacity_gate`` (a coverage test pins the split).
    # #1954: only the session workspace is checked here; a target named in the
    # arguments is checked after authorization (resolver or service).
    from mcp_server.tools._capacity_gate import capacity_lock_refusal, capacity_policy_for

    capacity_refusal = await capacity_lock_refusal(tool_name, args, workspace_id)
    if capacity_refusal is not None:
        return capacity_refusal

    # Pre-dispatch: validate context_id for tools that require it
    # Issue #81: Skip context_id check if context_ids is provided (cross-context recall)
    if tool_name not in _TOOLS_WITHOUT_CONTEXT_ID:
        has_context_ids = "context_ids" in args and isinstance(args.get("context_ids"), list)
        if "context_id" not in args and not has_context_ids:
            from mcp_server.tools._google_profile import (
                CONTEXT_ID_REQUIRED_HELP,
                google_mode_active,
            )

            manual = _manual_help(tool_name)
            # #2125: a tool that takes the connection default says how to set one;
            # an exempt tool (delete_context, …) always needs the explicit id.
            # #2773: the google view's help names no other tool.
            if google_mode_active():
                hint = (
                    CONTEXT_ID_REQUIRED_HELP
                    if takes_default_context(tool_name)
                    else "Pass context_id."
                )
            elif takes_default_context(tool_name):
                hint = _CONTEXT_ID_REQUIRED_HELP
            else:
                hint = "Use list_contexts() first to discover available context IDs."
            return _error_response(
                "context_id_required",
                f"{tool_name} requires context_id argument.",
                help=hint + (f" {manual}" if manual else ""),
                example=f'{tool_name}(..., context_id="<uuid-from-list_contexts>")',
                argument="context_id",  # #3246: logged on the mcp_tool_error line
            )
        if "context_id" in args:
            try:
                _resolve_context_id(args["context_id"])
            except ValueError as e:
                return _error_response("invalid_context_id_format", str(e))

    # #1954: the context resolvers check the capacity lock after authorization
    # for the tools ``_capacity_gate`` classifies as resolver-gated. Reset in
    # ``finally`` so the policy never outlives this call.
    capacity_token = set_mcp_capacity_policy(capacity_policy_for(tool_name))
    # #2615: the quota checks the handler's writes run record what they count
    # here, for the plan headroom notice; reset in ``finally`` with the policy.
    headroom_token = open_plan_headroom_counts(mcp_calls)
    charge_token = set_mcp_charge_workspace(charge_workspace_id)
    try:
        result = await handler(args, user_id, workspace_id)
        return _with_manual_help(
            tool_name,
            _with_default_context_source(result, context_source, args.get("context_id")),
        )
    except ValidationError as e:
        # #1323: expected client-input errors — return the structured envelope
        # (no pydantic model names / errors.pydantic.dev URLs) and log at
        # warning without a traceback instead of an error-level exc_info dump.
        #
        # Gate on the failing MODEL being a *Request* model: handlers also
        # build pydantic Response models from DB rows deep in the service
        # layer, and one of those failing is a SERVER data-integrity bug
        # (e.g. a row that no longer fits the response schema — see the
        # source_type Literal incident in models/schemas.py). Those must keep
        # the loud error-level traceback + generic envelope below, not be
        # misattributed to the caller as invalid_argument.
        title = getattr(e, "title", "") or ""
        if title.endswith("Request"):
            message = _format_validation_error(e)
            logger.warning(f"mcp_tool_{tool_name}_invalid_argument: {message}")
            manual = _manual_help(tool_name)
            if manual:
                return _error_response("invalid_argument", message, help=manual)
            return _error_response("invalid_argument", message)
        # #1684: a server fault — error-level log with the traceback and a
        # correlation_id; the caller gets ``internal_error``, never the dump.
        return _tool_exception_response(tool_name, e)
    except Exception as e:
        # #1684: stable code + help + correlation_id + retry advice instead of
        # ``{"error": str(e)}``; the exception text stays in the server log.
        return _tool_exception_response(tool_name, e)
    finally:
        reset_mcp_charge_workspace(charge_token)
        close_plan_headroom_counts(headroom_token)
        reset_mcp_capacity_policy(capacity_token)


# Backward-compat re-exports for test_mcp_server_e2e.py
from mcp_server.tools.explore import handle_explore  # noqa: E402, F401
from mcp_server.tools.memory import (  # noqa: E402, F401
    handle_forget,
    handle_load_guardrails,
    handle_load_pinned,
    handle_recall,
    handle_recall_nearby,
    handle_recall_upcoming,
    handle_reference,
    handle_remember,
    handle_restore_memory,
    handle_update_memory,
)
