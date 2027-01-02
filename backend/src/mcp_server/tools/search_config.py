"""MCP tool handler: update_search_config.

Extracted from tools.py for modularity (Issue #7).
"""

import time
from typing import Any
from uuid import UUID

from mcp.types import TextContent

from mcp_server.tools._errors import _tool_exception_response
from mcp_server.tools._helpers import (
    _dumps,
    _error_response,
    _format_validation_error,
    _log_tool_usage,
    get_mcp_key_workspace_scope,
    mcp_capacity_policy,
)
from utils.exceptions import ConflictError


async def handle_update_search_config(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Update search configuration for a context."""
    if "context_id" not in args:
        return _error_response("missing_fields", "Missing required field: context_id")

    start_time = time.time()

    from db.base import get_db

    async for db in get_db():
        try:
            from uuid import UUID as _UUID

            from config.settings import get_settings
            from models.schemas import ContextSearchConfigUpdate
            from repositories.config_repository import (
                ContextSearchConfigRepository,
                search_config_defaults,
            )
            from services.content_chunk_policy import content_chunks_effective
            from services.permission_service import (
                PermissionService,
                gate_content_chunks_change,
                gate_user_fact_mark_change,
                gate_user_facts_lane_change,
                log_user_fact_mark_change,
            )
            from services.reranker_service import default_reranker_model_for
            from services.search_service import resolve_fusion, stored_fusion
            from services.user_fact_mark_policy import reported_mark_state, stored_mark_setting
            from utils.exceptions import (
                AuthorizationError,
                FeatureNotAvailableError,
                NotFoundException,
                QuotaExceededError,
                ValidationError,
            )

            # Parse context_id
            try:
                ctx_uuid = _UUID(args["context_id"])
            except ValueError:
                return _error_response(
                    "invalid_context_id",
                    f"Invalid context_id: {args['context_id']}",
                )

            # Permission check (owner/editor)
            perm_service = PermissionService(db)
            try:
                # #1954: BLOCKED (a resolver-gated tool) checks the capacity
                # lock after the role, then the #1943 writable slot — search
                # settings change how the context's content is searched, a
                # content write like the REST twin.
                await perm_service.check_context_write(
                    user_id,
                    ctx_uuid,
                    capacity=mcp_capacity_policy(),
                    # #963: a workspace-scoped key stays in its own workspace.
                    key_workspace_id=get_mcp_key_workspace_scope(),
                )
            except NotFoundException:
                # A missing context and one the caller cannot reach answer
                # alike (#383).
                return _error_response(
                    "context_not_found",
                    f"Context {ctx_uuid} not found or access denied.",
                )
            except AuthorizationError as perm_err:
                # The designed denials only (#1684): a database failure
                # here reaches the catch-all below instead of being reported
                # as permission_denied with the driver's text.
                return _error_response("permission_denied", str(perm_err))

            repo = ContextSearchConfigRepository(db)
            config = await repo.get_by_context(ctx_uuid)

            if not config:
                return _error_response(
                    "not_found",
                    f"No search config for context {args['context_id']}",
                )

            # Build update with current values as defaults. A row with a NULL
            # provider/model falls back to the deployment default (#1572), the
            # model derived for whichever provider is in effect.
            settings = get_settings()
            defaults = search_config_defaults(settings)
            provider = args.get(
                "reranker_provider", config.reranker_provider or defaults["reranker_provider"]
            )
            update_fields = {
                "semantic_weight": args.get("semantic_weight", float(config.semantic_weight)),
                "bm25_weight": args.get("bm25_weight", float(config.bm25_weight)),
                "fetch_factor": args.get("fetch_factor", config.fetch_factor),
                "use_rerank": args.get("use_rerank", config.use_rerank),
                "reranker_provider": provider,
                "reranker_model": args.get(
                    "reranker_model",
                    config.reranker_model or default_reranker_model_for(provider, settings),
                ),
                # Issue #1048: reinforce re-rank knobs (round-trip current values).
                "reinforce_enabled": args.get("reinforce_enabled", config.reinforce_enabled),
                "reinforce_max_boost": args.get(
                    "reinforce_max_boost", float(config.reinforce_max_boost)
                ),
                # Issue #1065: forge-resistant mode (round-trip current value).
                "reinforce_require_host_arbitration": args.get(
                    "reinforce_require_host_arbitration",
                    config.reinforce_require_host_arbitration,
                ),
                # Issue #1212: query-intent router gate (round-trip current value).
                "routing_mode": args.get("routing_mode", config.routing_mode),
            }
            # Issue #2015: content chunk vectors opt-in. Not round-tripped: an
            # omitted flag stays out of the update (the repository applies
            # exclude_unset), and changing it is gated below.
            if "content_chunks_enabled" in args:
                update_fields["content_chunks_enabled"] = args["content_chunks_enabled"]
            # Issue #2980: the context's fusion, sent only when the caller sends it
            # (an omitted one keeps the stored value).
            if "fusion" in args:
                update_fields["fusion"] = args["fusion"]
            # Issue #3014: the user facts lane switch, sent only when the caller
            # sends it (an omitted one keeps the stored value).
            if "user_facts_lane" in args:
                update_fields["user_facts_lane"] = args["user_facts_lane"]
            # Issue #3095: the user-fact mark setting, sent only when the caller sends it.
            if "user_fact_mark" in args:
                update_fields["user_fact_mark"] = args["user_fact_mark"]

            # Validate via Pydantic (same as REST API)
            try:
                update_data = ContextSearchConfigUpdate(**update_fields)
            except Exception as validation_err:
                # #1323: don't leak the raw pydantic dump into the envelope.
                return _error_response(
                    "invalid_search_config", _format_validation_error(validation_err)
                )

            # #3068: while the deployment's user-fact mark is on, changing
            # user_facts_lane takes the context owner (or a workspace
            # owner/admin), like the REST twin. First: it takes no lock.
            try:
                update_data = await gate_user_facts_lane_change(
                    perm_service,
                    user_id,
                    ctx_uuid,
                    update_data,
                    current_enabled=getattr(config, "user_facts_lane", False) is True,
                )
            except AuthorizationError as perm_err:
                await db.rollback()
                return _error_response(
                    "permission_denied",
                    str(perm_err),
                    required_role="owner",
                    help=(
                        "Ask the context owner or a workspace owner/admin to change "
                        "user_facts_lane. Other search settings need only editor access."
                    ),
                )

            # #3095: changing user_fact_mark takes the context owner (or a
            # workspace owner/admin) in every deployment state, like the REST
            # twin. Before the chunk gate: it takes no lock.
            try:
                update_data = await gate_user_fact_mark_change(
                    perm_service,
                    user_id,
                    ctx_uuid,
                    update_data,
                    current=stored_mark_setting(config),
                )
            except AuthorizationError as perm_err:
                await db.rollback()
                return _error_response(
                    "permission_denied",
                    str(perm_err),
                    required_role="owner",
                    help=(
                        "Ask the context owner or a workspace owner/admin to change "
                        "user_fact_mark. Other search settings need only editor access."
                    ),
                )

            # #2015: changing content_chunks_enabled takes the context owner (or
            # a workspace owner/admin), like the REST twin; the stored value is
            # a no-op and not written.
            try:
                update_data = await gate_content_chunks_change(
                    perm_service,
                    user_id,
                    ctx_uuid,
                    update_data,
                    current_enabled=config.content_chunks_enabled,
                )
            except AuthorizationError as perm_err:
                return _error_response(
                    "permission_denied",
                    str(perm_err),
                    required_role="owner",
                    help=(
                        "Ask the context owner or a workspace owner/admin to change "
                        "content_chunks_enabled. Other search settings need only "
                        "editor access."
                    ),
                )
            except ValidationError as config_err:
                # #2072: the vector store has no content chunk points (LanceDB).
                if config_err.details.get("field") != "content_chunks_enabled":
                    raise
                return _error_response("invalid_search_config", config_err.message)
            except (FeatureNotAvailableError, QuotaExceededError) as gate_err:
                # #2103: the plan lacks content chunks, or the workspace is at
                # its cap — the vocabulary code (feature_not_available /
                # quota_exceeded) with the REST gate details, not this tool's
                # catch-all code.
                await db.rollback()
                return _tool_exception_response("update_search_config", gate_err)

            # Apply via repository (same as REST API)
            try:
                config = await repo.update(ctx_uuid, update_data)
            except ValidationError as config_err:
                # The self-hosted reranker on a deployment without one.
                if config_err.details.get("field") != "reranker_provider":
                    raise
                await db.rollback()
                return _error_response("invalid_search_config", config_err.message)
            # #3095: written and committed; nothing is logged when a gate
            # above or the write raised.
            log_user_fact_mark_change(update_data, user_id=user_id, context_id=ctx_uuid)

            await _log_tool_usage(
                db,
                user_id,
                "update_search_config",
                start_time,
                200,
                str(ctx_uuid),
                workspace_id,
            )
            # #3076: whether the mark runs for the context's workspace; the
            # key is left out when the plan read failed.
            # #3095: config is the updated row, so the state follows its
            # user_fact_mark.
            mark_state = await reported_mark_state(
                db, ctx_uuid, setting=stored_mark_setting(config)
            )

            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "message": "Search configuration updated.",
                            "context_id": str(ctx_uuid),
                            "config": {
                                "semantic_weight": float(config.semantic_weight),
                                "bm25_weight": float(config.bm25_weight),
                                "fetch_factor": config.fetch_factor,
                                "use_rerank": config.use_rerank,
                                "reranker_provider": config.reranker_provider,
                                "reranker_model": config.reranker_model,
                                "reinforce_enabled": config.reinforce_enabled,
                                "reinforce_max_boost": float(config.reinforce_max_boost),
                                "reinforce_require_host_arbitration": (
                                    config.reinforce_require_host_arbitration
                                ),
                                "routing_mode": config.routing_mode,
                                # #2980: stored, and the one a hybrid search uses.
                                "fusion": stored_fusion(config),
                                "fusion_effective": resolve_fusion(config, settings.hybrid_fusion),
                                "content_chunks_enabled": config.content_chunks_enabled,
                                # #2103 / #2080: whether the stored flag is acted
                                # on (store, and the plan where gated).
                                "content_chunks_effective": await content_chunks_effective(
                                    db,
                                    ctx_uuid,
                                    stored=config.content_chunks_enabled is True,
                                ),
                                # #3014: the user facts lane switch.
                                "user_facts_lane": getattr(config, "user_facts_lane", False)
                                is True,
                                # #3095: the stored user-fact mark setting.
                                "user_fact_mark": stored_mark_setting(config),
                                **(
                                    {"user_fact_mark_state": mark_state}
                                    if mark_state is not None
                                    else {}
                                ),
                            },
                        }
                    ),
                )
            ]
        except ConflictError as e:
            # #3091: turning the lane off or the mark off on a context that
            # stores turns: conflict with its reason, as update_context.
            await db.rollback()
            return _tool_exception_response("update_search_config", e)
        except Exception as e:
            await db.rollback()
            return _tool_exception_response(
                "update_search_config", e, error="update_search_config_error"
            )

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")
