"""MCP tool handlers: context operations.

Handles get_context_info, create_context, update_context, delete_context, list_contexts.
Extracted from tools.py for modularity (Issue #7).
"""

import base64
import binascii
import logging
import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from mcp.types import TextContent

from config.constants import RESOURCE_ID_MAX_LENGTH, is_valid_resource_id
from mcp_server.tools._constants import KAGURA_MEMORY_INSTRUCTIONS
from mcp_server.tools._errors import (
    _tool_exception_response,
    is_caller_value_error,
    paused_help,
)
from mcp_server.tools._helpers import (
    CONTEXT_CAP_HELP,
    _context_cap_error_response,
    _context_response_fields,
    _ContextNotFoundError,
    _dumps,
    _error_response,
    _format_validation_error,
    _get_workspace_member_role,
    _log_tool_usage,
    _resolve_context_for_read,
    _resolve_context_id,
    execute_with_timeout,
    get_mcp_key_workspace_scope,
    mcp_capacity_policy,
)
from mcp_server.tools._workspace_binding import connection_is_unbound
from utils.exceptions import (
    ConflictError,
    FeatureNotAvailableError,
    FixedSettingError,
    ManagedDataLockedError,
    QuotaExceededError,
)
from utils.response_budget import DEFAULT_MAX_CHARS, MAX_CHARS_LIMIT, fit_items

logger = logging.getLogger(__name__)


# #1750: memory ``type`` is free text, so ``stats.details.by_type`` could list
# any number of types. The reply keeps the largest ones and folds the rest into
# ``other``.
_BY_TYPE_TOP = 20
_BY_TYPE_OTHER = "other"


def _cap_by_type(by_type: dict[str, int]) -> tuple[dict[str, int], bool, int]:
    """Keep the ``_BY_TYPE_TOP`` largest types; fold the rest into ``other``.

    Largest count first, ties by name, so the result is stable. A stored type
    that is itself named ``other`` keeps its place and absorbs the folded
    count; the sum of the counts is unchanged either way.

    Returns:
        ``(by_type, truncated, total_types)`` — ``truncated`` is whether any
        type was folded, ``total_types`` the number of distinct types stored.
    """
    total_types = len(by_type)
    if total_types <= _BY_TYPE_TOP:
        return by_type, False, total_types
    ranked = sorted(by_type.items(), key=lambda kv: (-kv[1], kv[0]))
    kept = dict(ranked[:_BY_TYPE_TOP])
    folded = sum(count for _, count in ranked[_BY_TYPE_TOP:])
    kept[_BY_TYPE_OTHER] = kept.get(_BY_TYPE_OTHER, 0) + folded
    return kept, True, total_types


def _lane_cap_fields(search_config: Any) -> dict[str, int]:
    """``user_facts_lane_rows`` / ``user_facts_lane_chars`` for
    ``context.search_config``, each only when set (#3245)."""
    from services.user_facts_lane import stored_lane_caps

    caps = stored_lane_caps(search_config)
    return {
        **({"user_facts_lane_rows": caps.rows} if caps.rows is not None else {}),
        **({"user_facts_lane_chars": caps.chars} if caps.chars is not None else {}),
    }


async def _user_facts_lane_stats(
    db: Any, user_id: str, context: Any, search_config: Any
) -> dict[str, Any] | None:
    """``stats.user_facts_lane`` of ``get_context_info`` (#3245), or ``None``.

    Present only while the context's lane is on and a cap is set, and never
    for an agent-bound credential. ``rows`` / ``chars`` are what the lane can
    return (``services.memory_counts.lane_size``): its ``fact`` rows
    (``fact_rows``, in a private context the caller's and linked accounts'
    only) and, only where the lane reads marks for this context, the caller's
    validly marked rows (``marked_rows``). ``max_rows`` is the row cap (two
    without one), ``max_chars`` the character cap when set, ``over_cap`` true
    when either is passed. ``picked`` / ``confirmed`` (what Sleep's lane
    picker wrote) only for the person's own credential
    (``get_mcp_notice_eligible``), like every other read of the picker's
    output. ``questions_open`` (job 2: the open questions about the caller's
    memories here, ``services.lane_questions.open_count``) while the
    questions job is on, for the person's own credential too
    (``get_mcp_notice_eligible`` and ``own_credential``), when there are any.
    A failed read leaves the key out.
    """
    if getattr(search_config, "user_facts_lane", False) is not True:
        return None
    from services.sleep_jobs_policy import (
        SLEEP_LANE_PICKER,
        SLEEP_LANE_QUESTIONS,
        jobs_enabled,
        own_credential,
        stored_switch,
    )
    from services.user_facts_lane import USER_FACTS_ROWS, stored_lane_caps

    caps = stored_lane_caps(search_config)
    # #3245: also while the lane picker or the questions are on (their picks,
    # answers and questions are counted below). The questions only while the
    # deployment runs the jobs: with it off they add no statement.
    picker = stored_switch(search_config, SLEEP_LANE_PICKER) is True
    questions = jobs_enabled() and stored_switch(search_config, SLEEP_LANE_QUESTIONS) is True
    if caps.rows is None and caps.chars is None and not picker and not questions:
        return None
    from auth.agent_scope import get_agent_scope
    from mcp_server.auth import get_mcp_notice_eligible

    if get_agent_scope() is not None:
        return None
    eligible = get_mcp_notice_eligible()
    ledger_counts = (picker or questions) and eligible
    count_questions = questions and eligible and own_credential()
    from services.memory_counts import lane_size
    from services.search_service import own_author_ids
    from services.user_fact_mark_policy import MARK_SETTING_OFF, stored_mark_setting
    from services.user_facts_lane import marked_arm_authors

    try:
        async with db.begin_nested():
            fact_authors = (
                await own_author_ids(
                    db, user_id, workspace_id=context.workspace_id, context_ids=[context.id]
                )
                if context.is_private
                else None
            )
            mark_authors = await marked_arm_authors(
                db,
                user_id=user_id,
                workspace_id=context.workspace_id,
                context_id=context.id,
                context_mark_off=stored_mark_setting(search_config) == MARK_SETTING_OFF,
            )
            size = await lane_size(
                db, context.id, fact_authors=fact_authors, mark_authors=mark_authors
            )
            sleep_typed = (
                await _sleep_typed_counts(db, user_id, context.id) if ledger_counts else {}
            )
            questions_open = 0
            if count_questions:
                from services.lane_questions import open_count

                questions_open = await open_count(db, user_id=user_id, context_id=context.id)
    except Exception as exc:  # noqa: BLE001 — informational only
        logger.warning(
            "user_facts_lane_size_failed context_id=%s error_class=%s",
            context.id,
            type(exc).__name__,
        )
        return None
    max_rows = caps.rows if caps.rows is not None else USER_FACTS_ROWS
    out: dict[str, Any] = {"rows": size.rows, "chars": size.chars, "fact_rows": size.fact_rows}
    if size.marked_rows is not None:
        out["marked_rows"] = size.marked_rows
    out["max_rows"] = max_rows
    if caps.chars is not None:
        out["max_chars"] = caps.chars
    if size.rows > max_rows or (caps.chars is not None and size.chars > caps.chars):
        out["over_cap"] = True
    # #3245: the caller's rows Sleep's lane picker typed fact, when there are any.
    out.update({key: count for key, count in sleep_typed.items() if count})
    # #3245 job 2: the open questions about the caller's memories, when any.
    if questions_open:
        out["questions_open"] = questions_open
    return out


async def _sleep_typed_counts(db: Any, user_id: str, context_id: Any) -> dict[str, int]:
    """``picked`` / ``confirmed``: the caller's live ``fact`` rows of the
    context that Sleep picked or that a yes confirmed (#3245). One indexed read."""
    from sqlalchemy import func, select

    from models.memory import Memory
    from models.sleep import SleepLaneDecision

    rows = await db.execute(
        select(SleepLaneDecision.state, func.count())
        .join(Memory, Memory.id == SleepLaneDecision.memory_id)
        .where(
            SleepLaneDecision.context_id == context_id,
            SleepLaneDecision.state.in_(("picked", "confirmed")),
            Memory.user_id == user_id,
            Memory.deleted_at.is_(None),
            Memory.type == "fact",
        )
        .group_by(SleepLaneDecision.state)
    )
    return {state: int(count) for state, count in rows.all()}


async def _sleep_jobs_fields(db: Any, context: Any, search_config: Any) -> dict[str, Any]:
    """``context.search_config.sleep_jobs`` (#3245): why each lane job switch
    (the picker, the questions) does or does not take effect, each only while
    it is on; nothing on a failed read. With the deployment switch off each
    reads ``deployment_off`` and nothing is read."""
    from services.sleep_jobs_policy import (
        SLEEP_LANE_PICKER,
        SLEEP_LANE_QUESTIONS,
        STATE_DEPLOYMENT_OFF,
        job_states,
        jobs_enabled,
        stored_switch,
    )

    shown = [
        name
        for name in (SLEEP_LANE_PICKER, SLEEP_LANE_QUESTIONS)
        if stored_switch(search_config, name) is True
    ]
    if not shown:
        return {}
    if not jobs_enabled():
        return {"sleep_jobs": dict.fromkeys(shown, STATE_DEPLOYMENT_OFF)}
    from models.auth import Workspace

    try:
        async with db.begin_nested():
            workspace = await db.get(Workspace, context.workspace_id)
            states = await job_states(db, context, workspace, search_config)
    except Exception as exc:  # noqa: BLE001 — informational only
        logger.warning(
            "sleep_jobs_state_failed context_id=%s error_class=%s",
            context.id,
            type(exc).__name__,
        )
        return {}
    return {"sleep_jobs": {name: states[name] for name in shown}}


async def _topic_bundle_stats(
    db: Any, user_id: str, context: Any, search_config: Any
) -> dict[str, int] | None:
    """``stats.topic_bundles`` / ``stats.topic_bundles_stale`` (#3245), or ``None``.

    Present only while the deployment runs the experimental jobs and the
    context's ``sleep_topic_bundles`` is on, and only for the person's own
    credential: ``get_mcp_notice_eligible`` and ``own_credential``, the
    second also refusing a key that carries only the reserved ``connector:``
    name (``connector_scoped`` without a connector link), as recall's
    ``bundle_applies`` does. Counts the bundles whose seed the caller or a
    linked account wrote; a failed read leaves the keys out.
    """
    from services.sleep_jobs_policy import (
        SLEEP_TOPIC_BUNDLES,
        jobs_enabled,
        own_credential,
        stored_switch,
    )

    if not jobs_enabled() or stored_switch(search_config, SLEEP_TOPIC_BUNDLES) == "off":
        return None
    from mcp_server.auth import get_mcp_notice_eligible

    if not get_mcp_notice_eligible() or not own_credential():
        return None
    from services.search_service import own_author_ids
    from services.topic_bundles import bundle_stats

    try:
        async with db.begin_nested():
            authors = await own_author_ids(
                db, user_id, workspace_id=context.workspace_id, context_ids=[context.id]
            )
            return await bundle_stats(db, authors=authors, context_id=context.id)
    except Exception as exc:  # noqa: BLE001 — informational only
        logger.warning(
            "topic_bundle_stats_failed context_id=%s error_class=%s",
            context.id,
            type(exc).__name__,
        )
        return None


async def _topic_bundle_job_state(db: Any, context: Any, search_config: Any) -> str | None:
    """``context.search_config.sleep_jobs.sleep_topic_bundles`` (#3245), or ``None``.

    Why the topic bundle job does or does not run (``sleep_jobs_policy.job_states``),
    only while its stored switch is on; a failed read leaves it out.
    """
    from services.sleep_jobs_policy import SLEEP_TOPIC_BUNDLES, job_states, stored_switch

    if stored_switch(search_config, SLEEP_TOPIC_BUNDLES) == "off":
        return None
    from models.auth import Workspace

    try:
        async with db.begin_nested():
            workspace = await db.get(Workspace, context.workspace_id)
            states = await job_states(db, context, workspace, search_config)
    except Exception as exc:  # noqa: BLE001 — informational only
        logger.warning(
            "topic_bundle_job_state_failed context_id=%s error_class=%s",
            context.id,
            type(exc).__name__,
        )
        return None
    return states[SLEEP_TOPIC_BUNDLES]


async def handle_get_context_info(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Retrieve context information and memory statistics.

    Visibility: shared context → stats aggregate across all workspace members;
    private context → creator-only. Non-creators get uniform ``context_not_found``.
    The workspace returned by the resolver is authoritative; the MCP-session
    ``workspace_id`` is informational only.
    """
    include_details = args.get("include_details", True)

    # #1684: parsed before the catch-all, which no longer echoes a ValueError.
    # Same refusal as the dispatch pre-check, for direct callers.
    try:
        current_context_id = _resolve_context_id(args.get("context_id"))
    except ValueError as e:
        return _error_response("invalid_context_id_format", str(e))

    from db.base import get_db

    start_time = time.time()
    async for db in get_db():
        try:
            from services.memory_service import MemoryService

            current_context = None
            is_shared = False
            effective_workspace_id = workspace_id

            if current_context_id:
                current_context = await _resolve_context_for_read(db, user_id, current_context_id)
                # Past this gate the caller is either the private-context creator
                # or an authorized shared-context reader, so is_private alone
                # picks the correct scope for MemoryService.get_stats.
                is_shared = not current_context.is_private
                effective_workspace_id = current_context.workspace_id

            workspace = None
            if effective_workspace_id:
                from sqlalchemy import select

                from models.auth import Workspace

                workspace_result = await db.execute(
                    select(Workspace).where(Workspace.id == effective_workspace_id)
                )
                workspace = workspace_result.scalar_one_or_none()

            service = MemoryService(db)
            result = await execute_with_timeout(
                service.get_stats(
                    user_id=user_id,
                    workspace_id=str(effective_workspace_id) if effective_workspace_id else None,
                    context_id=str(current_context_id) if current_context_id else None,
                    include_details=include_details,
                    time_window_hours=168,
                    is_shared_context=is_shared,
                ),
                operation_name="get_context_info",
            )

            context_data = None
            search_config: Any = None
            if current_context:
                # Get embedding model info from search config
                from sqlalchemy import select as _ctx_select

                from config.settings import get_settings as _get_settings
                from models.config import ContextSearchConfig

                _settings = _get_settings()

                config_result = await db.execute(
                    _ctx_select(ContextSearchConfig).where(
                        ContextSearchConfig.context_id == current_context.id
                    )
                )
                search_config = config_result.scalar_one_or_none()
                from services.search_service import resolve_fusion, stored_fusion

                # #3076: whether the user-fact mark runs for the context's
                # workspace; the key is left out when the plan read failed.
                from services.user_fact_mark_policy import (
                    reported_mark_state,
                    stored_mark_setting,
                )

                mark_state = await reported_mark_state(
                    db, current_context.id, setting=stored_mark_setting(search_config)
                )

                context_data = {
                    "id": str(current_context.id),
                    "name": current_context.name,
                    "display_name": current_context.display_name,
                    "summary": current_context.summary
                    or "No summary provided. Please add a summary in the context settings.",
                    "usage_guide": current_context.usage_guide
                    or "No usage guide provided. Please add usage guidelines in the context settings.",
                    "is_private": current_context.is_private,
                    "is_locked": current_context.is_locked,
                    "embedding_model": search_config.embedding_model
                    if search_config
                    else _settings.embedding_model,
                    "embedding_dimensions": search_config.embedding_dimensions
                    if search_config
                    else _settings.embedding_dimensions,
                    "search_config": {
                        "semantic_weight": float(search_config.semantic_weight)
                        if search_config
                        else 0.60,
                        "bm25_weight": float(search_config.bm25_weight) if search_config else 0.40,
                        "fetch_factor": search_config.fetch_factor if search_config else 3,
                        "use_rerank": search_config.use_rerank if search_config else False,
                        "reranker_provider": (
                            search_config.reranker_provider if search_config else None
                        )
                        or "voyage",
                        "reranker_model": (search_config.reranker_model if search_config else None)
                        or "rerank-3-lite",
                        # #2980: stored, and the one a hybrid search uses.
                        "fusion": stored_fusion(search_config),
                        "fusion_effective": resolve_fusion(search_config, _settings.hybrid_fusion),
                        # #3014: the user facts lane switch.
                        "user_facts_lane": getattr(search_config, "user_facts_lane", False) is True,
                        # #3095: the stored setting (no row reads auto).
                        "user_fact_mark": stored_mark_setting(search_config),
                        **({"user_fact_mark_state": mark_state} if mark_state is not None else {}),
                        # #3245: the lane caps, only when set.
                        **_lane_cap_fields(search_config),
                        # #3245: the job states, only while a switch is on.
                        **await _sleep_jobs_fields(db, current_context, search_config),
                    },
                }
                # #3091: present only while the context stores turns.
                from services.turn_store import store_turns_block

                turns_block = await store_turns_block(db, current_context)
                if turns_block is not None:
                    context_data["store_turns"] = turns_block
                # #3245: the topic bundle job's state, only while its switch
                # is on, beside any other job's under search_config.sleep_jobs.
                bundle_job = await _topic_bundle_job_state(db, current_context, search_config)
                if bundle_job is not None:
                    context_data["search_config"].setdefault("sleep_jobs", {})[
                        "sleep_topic_bundles"
                    ] = bundle_job

            workspace_data = None
            if workspace:
                workspace_data = {
                    "id": str(workspace.id),
                    "name": workspace.name,
                    **_workspace_description(workspace.description),
                }

            stats_data: dict[str, Any] = {
                "total_memories": result.total_count,
                "working_memories": result.working_count,
                "persistent_memories": result.persistent_count,
            }
            if current_context:
                # #3091: the context's live stored turns (in total_memories
                # too), when there are any; #3098: of those, the ones the
                # user-fact mark has not judged yet, when there are any.
                from services.memory_counts import count_turns_in_context

                turn_count, unjudged_count = await count_turns_in_context(
                    db, current_context.workspace_id, current_context.id
                )
                if turn_count > 0:
                    stats_data["turn_memories"] = turn_count
                if unjudged_count > 0:
                    stats_data["turns_unjudged"] = unjudged_count
                # #3245: the lane's size against its caps, only when a cap is set.
                lane_stats = await _user_facts_lane_stats(
                    db, user_id, current_context, search_config
                )
                if lane_stats is not None:
                    stats_data["user_facts_lane"] = lane_stats
                # #3245: the topic bundles, only while the job is on.
                bundle_stats = await _topic_bundle_stats(
                    db, user_id, current_context, search_config
                )
                if bundle_stats is not None:
                    stats_data.update(bundle_stats)
            if include_details:
                by_type, by_type_truncated, total_types = _cap_by_type(result.by_type)
                details: dict[str, Any] = {
                    "by_type": by_type,
                    "by_importance": result.by_importance,
                    "recent_7days": result.recent_activity,
                }
                if by_type_truncated:
                    details["by_type_truncated"] = True
                    details["by_type_total_types"] = total_types
                stats_data["details"] = details

            guardrails_field = await _guardrails_field(db, user_id, current_context)

            await _log_tool_usage(
                db,
                user_id,
                "get_context_info",
                start_time,
                200,
                current_context_id,
                workspace_id,
            )
            await db.commit()

            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "context": context_data,
                            "workspace": workspace_data,
                            "stats": stats_data,
                            **guardrails_field,
                            "instructions": KAGURA_MEMORY_INSTRUCTIONS,
                        }
                    ),
                )
            ]
        except _ContextNotFoundError as e:
            await db.rollback()
            await _log_tool_usage(
                db,
                user_id,
                "get_context_info",
                start_time,
                404,
                # #1318: the requested context_id failed resolution — it must
                # not be stamped as the usage_stats FK (nonexistent UUIDs
                # violate the constraint and drop the whole usage row).
                None,
                workspace_id,
            )
            return e.to_response()
        except Exception as e:
            await db.rollback()
            await _log_tool_usage(
                db,
                user_id,
                "get_context_info",
                start_time,
                500,
                # #1318: resolved-or-None — never the raw request value.
                current_context_id,
                workspace_id,
            )
            # #1684: the ``error`` code used to be ``str(e)`` itself. The
            # message was always fixed, so a ValueError here is not echoed.
            return _tool_exception_response("get_context_info", e, echo_value_error=False)

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")


async def _guardrails_field(db: Any, user_id: str, context: Any) -> dict[str, Any]:
    """The ``guardrails`` block of ``get_context_info`` (#1621) — the session-start
    guardrail lane for MCP clients without tool hooks.

    Three states, told apart by the skill text: the key is **absent** when the
    endpoint URL carries ``?guardrails=off`` (a hook client that already gets
    guardrails at the call); it is **``null``** when no context resolved or the
    read failed (``get_context_info_guardrails_failed`` warning); otherwise it
    is the object ``{provenance, items, total_available, truncated,
    tool_triggered_version}`` — the context's trusted-only, binding-filtered
    tool-triggered set, 10 entries × 300 characters, ≤ 4,000 characters of
    compact JSON; ``provenance`` labels the items as notes context editors
    stored, not operator instructions (#1682). The block is per call (the
    ``context_id`` argument), never per URL.

    Reuses the resolved ``Context`` (no second permission read) and one
    indexed SQL read; never the embedding client or the vector store. Fails
    open: the shared session is rolled back so the rest of the result — which
    is already assembled — still goes out.
    """
    from mcp_server.tools._helpers import get_mcp_guardrails_selection

    selection = get_mcp_guardrails_selection()
    if selection is not None and selection.mode == "off":
        return {}
    if context is None:
        return {"guardrails": None}
    try:
        from services.guardrail_digest import (
            CONTEXT_INFO_CAPS,
            fetch_entries_for_context,
            render_context_info_block,
        )

        entries = await fetch_entries_for_context(
            db, user_id=user_id, context=context, limit=CONTEXT_INFO_CAPS.entries
        )
        return {"guardrails": render_context_info_block(entries)}
    except Exception as e:
        logger.warning(
            "get_context_info_guardrails_failed: context_id=%s reason=%s",
            str(context.id),
            type(e).__name__,
        )
        try:
            await db.rollback()
        except Exception:  # pragma: no cover - the session is already unusable
            logger.debug("get_context_info_guardrails_rollback_failed", exc_info=True)
        return {"guardrails": None}


def _validate_context_field_lengths(args: dict[str, Any]) -> list[TextContent] | None:
    """Enforce the shared context metadata caps on the MCP write path (#1193).

    The REST surface has always enforced these via Pydantic; the MCP tools
    only DOCUMENTED them, so connector-written values could exceed the REST
    cap — after which every save from the web settings UI 422'd on a field
    the user never touched. One source of truth: config.constants.
    """
    from config.constants import (
        CONTEXT_DESCRIPTION_MAX_LENGTH,
        CONTEXT_SUMMARY_MAX_LENGTH,
        CONTEXT_USAGE_GUIDE_MAX_LENGTH,
    )

    limits = {
        "description": CONTEXT_DESCRIPTION_MAX_LENGTH,
        "summary": CONTEXT_SUMMARY_MAX_LENGTH,
        "usage_guide": CONTEXT_USAGE_GUIDE_MAX_LENGTH,
    }
    for field_name, cap in limits.items():
        value = args.get(field_name)
        if isinstance(value, str) and len(value) > cap:
            return _error_response(
                "field_too_long",
                f"{field_name} exceeds the {cap}-character limit (got {len(value)}).",
                help=f"Shorten {field_name} to at most {cap} characters.",
            )
    return None


def _not_a_boolean(argument: str, help_text: str) -> list[TextContent]:
    """The refusal of a boolean argument that holds another type (#3395).

    The dispatcher has turned ``"true"`` / ``"false"`` into booleans before.
    """
    return _error_response(
        "invalid_argument",
        f"{argument} must be true or false.",
        argument=argument,
        help=help_text,
    )


def _workspace_id_argument(
    args: dict[str, Any],
) -> tuple[UUID | None, list[TextContent] | None]:
    """The ``workspace_id`` argument (``null`` / ``""`` = omitted), or its refusal."""
    raw = args.get("workspace_id")
    if raw is None or raw == "":
        return None, None
    try:
        if not isinstance(raw, str):
            raise ValueError(raw)
        return UUID(raw), None
    except ValueError:
        return None, _error_response(
            "invalid_argument",
            "'workspace_id' must be a workspace UUID.",
            received=raw,
            help="list_workspaces() returns the ids of your workspaces.",
        )


def _may_create(role: str, *, is_private: bool) -> bool:
    """The role rule of ``ContextService.create_context``: owners create private and
    shared contexts, admins shared ones only."""
    if is_private:
        return role == "owner"
    return role in ("owner", "admin")


async def _create_context_workspace(
    db: Any,
    args: dict[str, Any],
    user_id: str,
    connection_workspace_id: UUID | None,
    *,
    is_private: bool,
) -> tuple[UUID | None, list[TextContent] | None]:
    """``(workspace_id, refusal)``: the workspace create_context creates in (#3002).

    * ``workspace_id`` argument: that workspace. Under a workspace-scoped key
      or a URL workspace only that one (the key: the non-member answer, #963;
      the URL: ``workspace_mismatch``). Membership, role, slot, seat, plan and
      quota are checked there by the steps that follow, as for the
      connection's workspace.
    * Otherwise a bound connection (or an undecided request) creates in its
      workspace, as before.
    * An unbound one creates in the only workspace where the caller's role
      allows this kind of context; with two or more it is refused with
      ``workspace_required`` and the candidates (current workspace first);
      with none the steps that follow refuse on the current workspace, as
      before.
    """
    from mcp_server.tools._helpers import _outside_key_workspace, _workspace_not_accessible
    from mcp_server.tools._workspace_binding import get_mcp_workspace_binding

    target, arg_error = _workspace_id_argument(args)
    if arg_error:
        return None, arg_error
    binding = get_mcp_workspace_binding()
    if target is not None:
        if _outside_key_workspace(target):
            return None, _workspace_not_accessible("create context", "member")
        if binding == "url" and target != connection_workspace_id:
            return None, _error_response(
                "workspace_mismatch",
                "This connection's URL names another workspace; create_context creates there only.",
                help="Omit workspace_id, or connect with that workspace's MCP URL.",
            )
        return target, None
    if binding != "unbound":
        return connection_workspace_id, None

    from sqlalchemy import select

    from models.auth import Workspace, WorkspaceMember
    from services.workspace_side import in_scope_clause

    rows = (
        await db.execute(
            select(Workspace.id, Workspace.name, WorkspaceMember.role)
            .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
            .where(
                WorkspaceMember.user_id == user_id,
                Workspace.deleted_at.is_(None),
                *in_scope_clause(),
            )
            .order_by(Workspace.name, Workspace.id)
        )
    ).all()
    candidates = [
        (workspace_id, name, str(role))
        for workspace_id, name, role in rows
        if _may_create(str(role), is_private=is_private)
    ]
    if not candidates:
        return connection_workspace_id, None
    if len(candidates) == 1:
        return candidates[0][0], None
    candidates.sort(key=lambda c: c[0] != connection_workspace_id)  # current first, stable
    return None, _error_response(
        "workspace_required",
        "You can create this context in more than one workspace; pass workspace_id to choose one.",
        candidates=[
            {"id": str(workspace_id), "name": name, "role": role}
            for workspace_id, name, role in candidates
        ],
        help="Call create_context again with workspace_id set to one of the candidates.",
    )


async def _workspace_ref(db: Any, workspace_id: UUID) -> dict[str, Any]:
    """``{id, name}`` of the workspace a context is created in (#3002).

    Advisory: a failed read leaves the name ``None`` (logged) and never fails
    the call.
    """
    from models.auth import Workspace

    try:
        workspace = await db.get(Workspace, workspace_id)
        name = workspace.name if workspace else None
    except Exception as e:  # noqa: BLE001 - the name is advisory
        logger.warning("create_context_workspace_name_failed: %s", type(e).__name__)
        name = None
    return {"id": str(workspace_id), "name": name}


async def handle_create_context(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Create a new context in the workspace."""
    if "name" not in args:
        return _error_response(
            "missing_fields",
            "Missing required field: name",
            help="Provide a context name (lowercase alphanumeric + hyphen/underscore).",
        )

    length_error = _validate_context_field_lengths(args)
    if length_error:
        return length_error

    # Before the workspace is chosen: the choice depends on it. A null is an
    # argument left out (#3395).
    is_private = args.get("is_private")
    if is_private is None:
        is_private = True
    elif not isinstance(is_private, bool):
        return _not_a_boolean("is_private", "Leave is_private out for a private context.")

    from db.base import get_db

    start_time = time.time()
    async for db in get_db():
        try:
            from services.context_service import ContextService
            from services.quota_service import QuotaService

            # #3002: where the context is created — the workspace_id argument,
            # else the connection's workspace, else (unbound) the one workspace
            # where the caller may create this kind of context.
            workspace_id, target_refusal = await _create_context_workspace(
                db, args, user_id, workspace_id, is_private=is_private
            )
            if target_refusal:
                return target_refusal

            # Check workspace_id is available
            if not workspace_id:
                return _error_response(
                    "workspace_required",
                    "Workspace ID is required to create a context.",
                    help="Ensure your MCP connection is configured with a workspace.",
                )

            # Check role: only owner/admin can create contexts
            user_role = await _get_workspace_member_role(db, user_id, workspace_id)
            if user_role not in ("owner", "admin"):
                return _error_response(
                    "permission_denied",
                    "Only workspace owners and admins can create contexts.",
                    your_role=user_role or "not_a_member",
                    required_role="owner or admin",
                )

            # Check context creation quota. #1644: the raising form, so the cap
            # reaches the MCP envelope with the same details block (``gate``,
            # ``quota_type``, ``current`` / ``limit``, ``required_plan``) the
            # REST 429 carries — the non-raising form returns prose only.
            quota_service = QuotaService(db)
            try:
                can_create, error_msg = await quota_service.check_context_creation_allowed(
                    workspace_id, raise_on_denied=True
                )
            except QuotaExceededError as quota_exc:
                return _context_cap_error_response(quota_exc)
            if not can_create:
                return _error_response(
                    "quota_exceeded",
                    error_msg or "Context creation limit reached.",
                    help=CONTEXT_CAP_HELP,
                )

            # Validate embedding_model if provided.
            # #1517: mirrors the REST check in api/routes/contexts.py — both
            # test against what the deployment OFFERS, not the whole registry,
            # so neither surface advertises a model the service will refuse.
            # Keeping the two structurally paired is the #332 lesson.
            requested_model = args.get("embedding_model")
            if requested_model:
                from config.embedding_policy import allowed_embedding_models
                from config.settings import get_settings

                offered = allowed_embedding_models(get_settings().embedding_model_allowlist)
                if requested_model not in offered:
                    return _error_response(
                        "invalid_embedding_model",
                        f"Unknown embedding model: {requested_model}",
                        help=f"Supported models: {', '.join(offered)}",
                    )

            # #3002: the workspace's name for the reply, read before the
            # context is created so nothing after the commit can fail the reply.
            workspace_ref = await _workspace_ref(db, workspace_id)

            # Create context
            context_service = ContextService(db)
            context = await execute_with_timeout(
                context_service.create_context(
                    workspace_id=workspace_id,
                    name=args["name"],
                    display_name=args.get("display_name"),
                    description=args.get("description"),
                    summary=args.get("summary"),
                    usage_guide=args.get("usage_guide"),
                    created_by=user_id,
                    is_private=is_private,
                    embedding_model=requested_model,
                ),
                operation_name="create_context",
            )

            await _log_tool_usage(
                db,
                user_id,
                "create_context",
                start_time,
                200,
                str(context.id),
                workspace_id,
            )

            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "message": f"Context '{args['name']}' created successfully.",
                            **_context_response_fields(context),
                            "workspace": workspace_ref,
                        }
                    ),
                )
            ]
        except _ContextNotFoundError as e:
            await db.rollback()
            return e.to_response()
        except FeatureNotAvailableError as e:
            # #1644 S11: the shared-context gate now raises
            # ``FeatureNotAvailableError`` instead of ``ValidationError``. The
            # catch-all below matches on the exception class NAME
            # (``"ValidationError" in type(e).__name__``), so without this
            # branch a plan refusal would be reported as
            # ``create_context_error`` — a generic failure the caller cannot
            # act on. Same ``plan_required`` envelope (and the same
            # ``**exc.details`` splat) ``setup_resource`` / ``setup_connector``
            # already use, so MCP clients see one vocabulary for "not part
            # of the plan".
            await db.rollback()
            return _error_response("plan_required", e.message, **e.details, **paused_help(e))
        except Exception as e:
            await db.rollback()
            # Surface validation errors clearly
            if "ValidationError" in type(e).__name__:
                return _error_response(
                    "validation_error",
                    _format_validation_error(e),
                    help="Check the context name and try again.",
                )
            if "already exists" in str(e):
                # A unique-constraint race past the service's own name check:
                # the driver's text (SQL, parameters) is never echoed (#1684).
                return _error_response(
                    "validation_error",
                    "A context with this name already exists in this workspace.",
                    help="Check the context name and try again.",
                )
            return _tool_exception_response("create_context", e, error="create_context_error")

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")


# Fields ``update_context`` accepts, and the subset that requires OWNER rather
# than editor access. Kept as module constants so the permission split is one
# readable line instead of two inline set literals (#1456).
_UPDATABLE_CONTEXT_FIELDS = (
    "summary",
    "usage_guide",
    "display_name",
    "description",
    "resource_id",
    "is_public",
    "is_locked",
    "store_turns",  # #3091
)
_OWNER_ONLY_CONTEXT_FIELDS = frozenset(
    {"summary", "usage_guide", "resource_id", "is_public", "is_locked", "store_turns"}
)
# #3091: the success message of a store_turns=false call.
_STORE_TURNS_OFF_MESSAGE = (
    " New conversation turns are refused from now on. Stored turns that are kept (judged "
    "to state a fact about the user, pinned, guardrails, Time Memories, declared or "
    "supersedes links) stay until you delete them; the others are removed at the end of "
    "their retention period. Any of them can be deleted."
)


async def _apply_public_flag(
    db: Any, context: Any, is_public: Any, user_id: str | None = None
) -> list[TextContent] | None:
    """Set ``is_public``, enforcing the plan gate.

    Unpublishing a context with a ``resource_id`` clears the ID and revokes
    every token of it, in this transaction, as the REST update does.

    Returns:
        An error response to send instead of continuing, or ``None`` on success.
    """
    if is_public and not context.is_public:
        # Making public: check the plan allows it. Issue #1551: "public" is
        # its own feature (XL-only), separate from "shared" (L) — an already
        # public context on L is never re-gated here (block-new-only).
        from config.plan_tiers import (
            feature_denied_message,
            feature_gate_details,
            has_feature,
        )
        from models.auth import Workspace

        ws = await db.get(Workspace, context.workspace_id)
        # Fail closed: no workspace row → no plan → no feature.
        plan_name = ws.plan_name if ws else None
        if not has_feature(plan_name or "", "public_contexts"):
            # #1644: the same gate block the REST ``FEAT-001`` carries
            # (``gate`` / ``feature`` / ``required_plan`` /
            # ``required_plan_display`` / ``current_plan``), built by the same
            # registry helper. ``required_plan`` keeps its key and value — the
            # builder derives it through ``required_plan_name`` too — and is
            # ``None`` when an env override (#1559) dropped the feature from
            # every tier, so the refusal still never raises into the catch-all.
            return _error_response(
                "plan_required",
                feature_denied_message(plan_name, "public_contexts"),
                **feature_gate_details(plan_name, "public_contexts"),
            )
    if not is_public and context.is_public and context.resource_id:
        from auth.resource_tokens import ResourceTokenManager

        await ResourceTokenManager(db).revoke_tokens_of_unheld_resource(
            context.workspace_id,
            context.resource_id,
            context_id=context.id,
            actor_user_id=user_id,
        )
        context.resource_id = None
    context.is_public = is_public
    return None


async def _apply_resource_id(
    db: Any, context: Any, rid: str, user_id: str
) -> list[TextContent] | None:
    """Set ``resource_id`` and its ``resources`` row, revoking the tokens of the previous one.

    A resource_id change orphans every token minted under the old slug, whoever
    minted it, so they are revoked here rather than left live for the next
    context given the ID. Tokens an earlier holder left active on the new ID's
    row are revoked too.

    Returns:
        An error response to send instead of continuing, or ``None`` on success.
    """
    from services.resource_lookup import upsert_resource

    old_rid = context.resource_id
    if rid == old_rid:
        # #2284: re-sending the stored slug is never re-validated and revokes
        # nothing. #3118: it still gets its ``resources`` row, so saving the
        # context again repairs one that was given its ID without the row.
        if rid:
            await upsert_resource(
                db,
                context.workspace_id,
                rid,
                name=context.display_name or context.name,
                created_by=user_id,
            )
        return None

    if not is_valid_resource_id(rid):
        return _error_response(
            "invalid_resource_id",
            "resource_id must be lowercase alphanumeric, underscores, and hyphens only "
            f"(max {RESOURCE_ID_MAX_LENGTH} chars).",
        )

    from auth.resource_tokens import ResourceTokenManager
    from services.resource_lookup import connector_owns_resource_id

    # #3118: the ``resources`` row of the new slug, in this transaction (as in
    # ContextService.update_context; before the assignment for the same reason).
    await upsert_resource(
        db,
        context.workspace_id,
        rid,
        name=context.display_name or context.name,
        created_by=user_id,
    )
    # A connector's slug is taken in this workspace like a context's. After
    # the upsert, which waits for a concurrent provisioning of the same row
    # (as in ContextService.update_context).
    if await connector_owns_resource_id(db, context.workspace_id, rid):
        return _error_response(
            "resource_id_conflict",
            f"Resource ID '{rid}' is already used by a connector in this workspace.",
            help="Choose a different resource_id.",
        )
    # #1877: scoped to this context's workspace and ``resources`` row — the
    # slug alone also matches a same-slug resource of another workspace.
    manager = ResourceTokenManager(db)
    for slug in (old_rid, rid) if old_rid else (rid,):
        await manager.revoke_tokens_of_unheld_resource(
            context.workspace_id, slug, context_id=context.id, actor_user_id=user_id
        )
    context.resource_id = rid
    return None


async def _apply_context_updates(
    db: Any, context: Any, args: dict[str, Any], user_id: str
) -> list[TextContent] | None:
    """Write the requested fields onto the context row (#1456 extract).

    Only keys PRESENT in ``args`` are touched — absence means "leave alone", so
    a caller updating one field cannot blank the rest.

    Returns:
        An error response to send instead of committing, or ``None`` on success.
    """
    if "display_name" in args:
        context.display_name = args["display_name"]
    if "description" in args:
        context.description = args["description"]
    if "summary" in args:
        context.summary = args["summary"]
    if "usage_guide" in args:
        context.usage_guide = args["usage_guide"]
    if "is_public" in args:
        error = await _apply_public_flag(db, context, args["is_public"], user_id)
        if error:
            return error
    if "resource_id" in args:
        error = await _apply_resource_id(db, context, args["resource_id"], user_id)
        if error:
            return error
    # Issue #85: lock/unlock context.
    if "is_locked" in args:
        context.is_locked = args["is_locked"]
    return None


async def handle_update_context(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Update an existing context's metadata.

    Field application lives in :func:`_apply_context_updates` (#1456); the two
    fields with their own gates — ``is_public`` (plan tier) and ``resource_id``
    (format + token revocation) — have helpers of their own.
    """
    if "context_id" not in args:
        return _error_response(
            "missing_fields",
            "Missing required field: context_id",
            help="Use list_contexts() to find context IDs.",
        )

    length_error = _validate_context_field_lengths(args)
    if length_error:
        return length_error

    from db.base import get_db

    start_time = time.time()
    async for db in get_db():
        try:
            from uuid import UUID as _UUID

            from services.permission_service import PermissionService
            from utils.exceptions import AuthorizationError, NotFoundException

            ctx_uuid = _UUID(args["context_id"])

            perm_service = PermissionService(db)
            # #3091: before the no_changes test.
            if "store_turns" in args and not isinstance(args["store_turns"], bool):
                return _error_response("validation_error", "store_turns must be a boolean.")
            requested_fields = {k for k in _UPDATABLE_CONTEXT_FIELDS if k in args}

            if not requested_fields:
                return _error_response(
                    "no_changes",
                    "No fields to update. Provide at least one of: summary, usage_guide, display_name, description, resource_id, is_public, is_locked, store_turns.",
                )

            # Mirrors handle_delete_context. Uses exc.message (not str(exc))
            # so AuthorizationError's CWE-639 uniform-message contract holds.
            try:
                # #963: a workspace-scoped key stays in its own workspace.
                key_workspace_id = get_mcp_key_workspace_scope()
                if requested_fields == {"store_turns"} and args["store_turns"] is False:
                    # #3104: withdrawal always works, for the person whose
                    # private context it is whatever their workspace role.
                    from services.turn_store import authorize_turn_off

                    context = await authorize_turn_off(
                        perm_service, user_id, ctx_uuid, key_workspace_id=key_workspace_id
                    )
                elif requested_fields & _OWNER_ONLY_CONTEXT_FIELDS:
                    # Owner-only fields → require context owner
                    context = await perm_service.check_context_owner(
                        user_id,
                        ctx_uuid,
                        capacity=mcp_capacity_policy(),
                        key_workspace_id=key_workspace_id,
                    )
                else:
                    # display_name/description → require editor access
                    context, _ = await perm_service.check_context_access(
                        user_id,
                        ctx_uuid,
                        required_role="editor",
                        capacity=mcp_capacity_policy(),
                        key_workspace_id=key_workspace_id,
                    )
            except NotFoundException:
                await db.rollback()
                return _error_response(
                    "context_not_found",
                    f"Context {ctx_uuid} not found or access denied.",
                )
            except AuthorizationError as perm_err:
                await db.rollback()
                return _error_response(
                    "permission_denied",
                    perm_err.message,
                    help="You need owner access for summary/usage_guide/resource_id/is_public/is_locked/store_turns, or editor access for display_name/description.",
                )

            # #3367: the feed-management fence ContextService.update_context
            # applies, before the first write or side effect of this call.
            from services.sync_managed_guard import assert_context_mutable

            await assert_context_mutable(db, context.id)

            # #3395: a null or a string failed at the commit, and the number 1
            # published past the guards below, which look for ``True``. Here, so
            # that a caller without access keeps the answer about the context.
            for flag in ("is_public", "is_locked"):
                if flag in args and not isinstance(args[flag], bool):
                    await db.rollback()
                    return _not_a_boolean(flag, f"Leave {flag} out to keep its value.")

            # A fixed setting of a profile workspace keeps its value (#3395):
            # nothing in the call is applied, so this comes before the guard
            # below, the lane withdrawal, store_turns and every assignment. A
            # null resource_id is its fixed value.
            from services.fixed_settings import assert_fixed_settings

            await assert_fixed_settings(
                db, context.workspace_id, {name: args[name] for name in requested_fields}
            )

            from services import turn_store

            # #3091: the creator the owner check saw (the change is refused
            # under its locks when the context was handed over since).
            authorised_creator = context.created_by
            # #3091: a context that stores turns (or still holds them) is not
            # made public or given a resource_id. Here, before any attribute
            # is written: the guard's workspace row lock comes first.
            if (args.get("is_public") is True and not context.is_public) or (
                args.get("resource_id") and args.get("resource_id") != context.resource_id
            ):
                await turn_store.refuse_if_turns(db, context.id)
                # #3245: Sleep's lane picks go back in this transaction.
                from services import lane_picks

                await lane_picks.withdraw(db, context.id, cause=lane_picks.CAUSE_NOT_PRIVATE)
            previous = {
                name: getattr(context, name) for name in requested_fields if name != "store_turns"
            }
            if "is_public" in previous:
                # Unpublishing clears the resource ID too (``_apply_public_flag``).
                previous.setdefault("resource_id", context.resource_id)
            private_before = context.is_private
            if "store_turns" in args:
                from mcp_server.tools._google_profile import google_mode_active

                if google_mode_active():
                    await db.rollback()
                    return _error_response(
                        "validation_error", "store_turns cannot be changed on this connection."
                    )
                turn_store.require_user_credential()
                # #3104: turning it on needs a web session (refused here with
                # store_turns_web_session; nothing in the call is applied).
                await turn_store.set_store_turns(
                    db,
                    context.id,
                    user_id=user_id,
                    enabled=args["store_turns"],
                    ack=None,
                    via="mcp",
                    authorised_creator=authorised_creator,
                    web_session=False,
                )
            error = await _apply_context_updates(db, context, args, user_id)
            if error:
                return error

            changed_fields = [
                name for name, value in previous.items() if getattr(context, name) != value
            ]
            if changed_fields:
                from services.operation_history_writer import record_operation

                record_operation(
                    db,
                    operation="context.updated",
                    actor_user_id=user_id,
                    context=context,
                    target_id=context.id,
                    changed_fields=changed_fields,
                    private_before=private_before,
                    surface="mcp",
                )

            try:
                await db.commit()
            except Exception as commit_err:
                await db.rollback()
                if "unique_context_resource_id" in str(commit_err) or "resource_id" in str(
                    commit_err
                ):
                    return _error_response(
                        "resource_id_conflict",
                        f"Resource ID '{args.get('resource_id', '')}' is already used by another context on this server (it may belong to another workspace).",
                    )
                raise
            await db.refresh(context)

            await _log_tool_usage(
                db,
                user_id,
                "update_context",
                start_time,
                200,
                str(context.id),
                workspace_id,
            )

            message = f"Context '{context.name}' updated successfully."
            turns_fields: dict[str, Any] = {}
            if "store_turns" in args:
                # #3091: the block while on; what turning off leaves.
                if args["store_turns"] is False:
                    message += _STORE_TURNS_OFF_MESSAGE
                block = await turn_store.store_turns_block(db, context)
                if block is not None:
                    turns_fields["store_turns"] = block
            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "message": message,
                            "updated_fields": list(requested_fields),
                            **turns_fields,
                            **_context_response_fields(context),
                        }
                    ),
                )
            ]
        except ValueError as e:
            if not is_caller_value_error(e):
                # #1742: a pydantic / JSON / Unicode error from server code is
                # not a malformed context_id.
                await db.rollback()
                return _tool_exception_response("update_context", e, error="update_context_error")
            return _error_response(
                "invalid_context_id",
                f"Invalid context_id format: {args['context_id']}",
                help="Context ID must be a valid UUID.",
            )
        except (
            ConflictError,
            FeatureNotAvailableError,
            AuthorizationError,
            ManagedDataLockedError,
            FixedSettingError,
        ) as e:
            # #3091: the store_turns refusals and the guard of a context that
            # stores turns: conflict (with its reason), feature_not_available,
            # permission_denied (an agent credential). #3367: a feed-managed
            # context: conflict with its management_mode. A fixed setting of a
            # profile workspace: conflict with the setting's name.
            await db.rollback()
            return _tool_exception_response("update_context", e)
        except Exception as e:
            await db.rollback()
            return _tool_exception_response("update_context", e, error="update_context_error")

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")


# list_contexts (#1600): a name→id directory by default. Free text is opt-in and
# previews are capped, so a many-context workspace stays inside MCP clients'
# tool-result limits.
_LIST_CONTEXTS_FLAGS = ("include_stats", "include_summary", "include_details")
_LIST_CONTEXTS_NAME_FILTER_MAX_LENGTH = 100
_LIST_CONTEXTS_SUMMARY_PREVIEW_LENGTH = 300
# #1743: a workspace near the largest plan's context limit made even the slim
# default call ~165k characters. The directory is paged (offset cursor over
# the most-recently-used order) and each page is held to the shared response
# budget, so an include_summary / include_details page stops early with
# has_more rather than growing past it. include_details without name_contains
# is limited to small pages: the full summaries are get_context_info's job.
_LIST_TAGS_MAX_PAGE = 200
_LIST_CONTEXTS_DEFAULT_LIMIT = 100
_LIST_CONTEXTS_MAX_LIMIT = 200
_LIST_CONTEXTS_DETAILS_MAX_LIMIT = 20
# Room kept for the quota fields and the hint next to the items.
_LIST_CONTEXTS_ENVELOPE_RESERVE = 1_500

# #1658: a new account has a workspace but no context, and every memory tool
# needs a context_id. Sent only when the caller can see no context at all
# (``name_contains`` matching nothing is not that case). Static text — the URL
# query is not passed into the handler — so it also covers a ``?tools=``
# allowlist (#1849) that left create_context out; the default core profile
# lists it since #1973. Worded for a member with no access as well as for an
# owner of an empty workspace.
# create_context defaults to is_private=true, which only an owner may create
# (ContextService.create_context), so an admin is told to pass
# is_private=false. A failed access lookup gets no hint (see
# handle_list_contexts).
_EMPTY_CONTEXTS_HINT = (
    "No contexts are visible to you yet. A workspace owner can create one with "
    'create_context(name="my-project"); an admin must add is_private=false. '
    "Otherwise ask an owner or admin to create a context or give you access. If "
    "create_context is not in your tool list (a ?tools= allowlist on the MCP URL "
    "left it out), create the context in the web UI, or reconnect with ?profile=core, "
    "?add_tools=create_context or ?profile=full on the MCP URL (describe_tools() names "
    "the tools the URL left out)."
)
# Without a workspace create_context refuses with ``workspace_required``, so
# this variant never suggests calling it. The workspace is resolved on every
# request, so the next list_contexts call sees a newly selected one.
_NO_WORKSPACE_HINT = (
    "No contexts are visible to you and you have no current workspace, so "
    "create_context cannot run yet. Create or select a workspace in the web UI, "
    "then call list_contexts again."
)
# #2891: ``count`` is what the caller can see, while ``limit`` / ``can_create``
# count every context of the workspace. When the workspace is full although
# ``count`` is below ``limit``, this says why ``can_create`` is false. Static
# text: it carries no number of the contexts the caller cannot see. A caller who
# sees nothing in such a workspace gets the second text instead of the
# empty-account hint, which would tell them to create a context that cannot fit.
_WORKSPACE_FULL_HINT = (
    "This workspace has reached its context limit, so no context can be created. "
    "Contexts you cannot see here (for example ones private to other members or "
    "not shared with you) count toward limit as well."
)
_EMPTY_FULL_WORKSPACE_HINT = (
    f"No contexts are visible to you yet. {_WORKSPACE_FULL_HINT} Ask an owner or "
    "admin to give you access to a context, or to make room for a new one."
)


# #2972: an account in several workspaces is told of the others, so a ``core``
# client (list_workspaces is in ``full`` only) finds them from this reply.
def _workspaces_hint(other_workspaces: int) -> str:
    noun = "workspace" if other_workspaces == 1 else "workspaces"
    return (
        f"You are a member of {other_workspaces} other {noun}: list_workspaces() lists "
        "them (outside the core profile but callable here; "
        'describe_tools(["list_workspaces"]) has its schema), and '
        "list_contexts(workspace_id=...) lists one's contexts."
    )


# #2972: a listing of another workspace carries no quota figures; an empty one
# says how a context gets there. #3002: create_context(workspace_id=) creates
# in it directly. The tool is named in its own sentence, so the google view's
# scrub drops that sentence and keeps the first.
def _other_workspace_empty_hint(workspace_id: UUID) -> str:
    return (
        "No contexts of that workspace are visible to you; ask its owner or an admin "
        f'for access. create_context(workspace_id="{workspace_id}") creates one there.'
    )


def _list_contexts_target(
    args: dict[str, Any], connection_workspace_id: UUID | None
) -> tuple[UUID | None, bool, list[TextContent] | None]:
    """The workspace ``list_contexts`` lists (#2972).

    Returns ``(workspace_id, named, error)``: the ``workspace_id`` argument when
    it is given (``named``), else the connection's workspace. ``null`` and ``""``
    are an omitted argument; anything else that is not a UUID is refused.
    """
    raw = args.get("workspace_id")
    if raw is None or raw == "":
        return connection_workspace_id, False, None
    try:
        if not isinstance(raw, str):
            raise ValueError(raw)
        return UUID(raw), True, None
    except ValueError:
        return (
            None,
            True,
            _error_response(
                "invalid_argument",
                "'workspace_id' must be a workspace UUID.",
                received=raw,
                help="list_workspaces() returns the ids of your workspaces.",
            ),
        )


def _validate_list_contexts_args(
    args: dict[str, Any], *, across_workspaces: bool = False
) -> list[TextContent] | None:
    """Validate list_contexts arguments (#1600).

    ``type(x) is bool`` rather than truthiness: the dispatcher has already
    coerced string forms ("true") from the declared schema type, so anything
    still non-boolean is a caller mistake — and a silently truthy
    ``include_details="no"`` would return the expensive shape.

    An explicit ``None`` (JSON ``null``) is an omitted argument, not a mistake:
    some clients serialise every unset optional that way, and this tool is the
    first call of every skill.
    """
    for flag in _LIST_CONTEXTS_FLAGS:
        value = args.get(flag)
        if value is not None and type(value) is not bool:
            return _error_response("validation_error", f"'{flag}' must be a boolean.")

    limit = args.get("limit")
    if limit is not None and type(limit) is not int:
        return _error_response("validation_error", "'limit' must be an integer.", received=limit)
    cursor = args.get("cursor")
    # #3001: the two listings page differently (an offset inside one
    # workspace, a keyset over every member workspace); a cursor of one is
    # refused by the other.
    if (
        cursor is not None
        and cursor != ""
        and not (
            _decode_cross_cursor(cursor) is not None
            if across_workspaces
            else isinstance(cursor, str) and cursor.isascii() and cursor.isdigit()
        )
    ):
        return _error_response(
            "validation_error",
            "'cursor' must be the next_cursor of a previous list_contexts response.",
            received=cursor,
        )

    name_contains = args.get("name_contains")
    if (
        args.get("include_details") is True
        and not (isinstance(name_contains, str) and name_contains.strip())
        and limit is not None
        and limit > _LIST_CONTEXTS_DETAILS_MAX_LIMIT
    ):
        return _error_response(
            "validation_error",
            f"include_details returns full summaries; pass name_contains or a limit of at "
            f"most {_LIST_CONTEXTS_DETAILS_MAX_LIMIT}.",
            received=limit,
            help=(
                "Narrow with name_contains, lower limit, or use include_summary for "
                "previews; get_context_info(context_id) returns one context in full."
            ),
        )
    if name_contains is None:
        return None
    if type(name_contains) is not str:
        return _error_response("validation_error", "'name_contains' must be a string.")
    if len(name_contains.strip()) > _LIST_CONTEXTS_NAME_FILTER_MAX_LENGTH:
        return _error_response(
            "validation_error",
            f"'name_contains' must be at most {_LIST_CONTEXTS_NAME_FILTER_MAX_LENGTH} characters.",
        )
    return None


def _summary_preview(summary: str | None) -> dict[str, Any]:
    """Build the ``include_summary`` fields: a capped summary preview (#1600).

    Slices by code point, so a multi-byte character is never split.
    ``summary_truncated`` is only present on items that were actually cut.
    """
    if summary is None or len(summary) <= _LIST_CONTEXTS_SUMMARY_PREVIEW_LENGTH:
        return {"summary": summary}
    preview = summary[:_LIST_CONTEXTS_SUMMARY_PREVIEW_LENGTH].rstrip()
    return {"summary": preview + "…", "summary_truncated": True}


def _workspace_description(description: str | None) -> dict[str, Any]:
    """The workspace description for get_context_info, capped (#1743).

    New descriptions are held to ``WORKSPACE_DESCRIPTION_MAX_LENGTH``; one
    stored before the cap comes back cut to it with ``description_truncated``.
    """
    from config.constants import WORKSPACE_DESCRIPTION_MAX_LENGTH

    if description is None or len(description) <= WORKSPACE_DESCRIPTION_MAX_LENGTH:
        return {"description": description}
    return {
        "description": description[:WORKSPACE_DESCRIPTION_MAX_LENGTH].rstrip() + "…",
        "description_truncated": True,
    }


def _list_contexts_page_args(args: dict[str, Any]) -> tuple[str, int]:
    """``(name_filter, limit)`` of a list_contexts call (validated arguments)."""
    name_filter = (args.get("name_contains") or "").strip().casefold()
    default_limit = (
        _LIST_CONTEXTS_DETAILS_MAX_LIMIT
        if args.get("include_details", False) and not name_filter
        else _LIST_CONTEXTS_DEFAULT_LIMIT
    )
    raw_limit = args.get("limit")
    limit = max(1, min(default_limit if raw_limit is None else raw_limit, _LIST_CONTEXTS_MAX_LIMIT))
    return name_filter, limit


def _name_matches(ctx: Any, name_filter: str) -> bool:
    """``name_contains`` (#1600): the name or the display name, case-folded."""
    return name_filter in ctx.name.casefold() or name_filter in (ctx.display_name or "").casefold()


async def _context_items(
    db: Any, context_service: Any, user_id: str, contexts: list[Any], args: dict[str, Any]
) -> list[dict[str, Any]]:
    """The ``contexts`` items of one list_contexts page (#1600 shapes)."""
    from utils.datetime import to_utc_iso

    include_stats = args.get("include_stats", False)
    include_details = args.get("include_details", False)
    include_summary = args.get("include_summary", False)
    # Batch-fetch embedding configs to avoid N+1 — only the
    # include_details shape reports embedding_model (#1600).
    config_by_ctx: dict[Any, Any] = {}
    default_embedding_model = None
    if include_details and contexts:
        from sqlalchemy import select as _select

        from config.settings import get_settings as _get_settings2
        from models.config import ContextSearchConfig

        default_embedding_model = _get_settings2().embedding_model

        context_ids = [ctx.id for ctx in contexts]
        config_results = await db.execute(
            _select(ContextSearchConfig).where(ContextSearchConfig.context_id.in_(context_ids))
        )
        config_by_ctx = {c.context_id: c for c in config_results.scalars().all()}

    context_list = []
    for ctx in contexts:
        ctx_data: dict[str, Any] = {
            "id": str(ctx.id),
            "name": ctx.name,
            "is_private": ctx.is_private,
            "is_locked": ctx.is_locked,
            # #1257 made this live data; Z-suffix per backend.md (raw
            # .isoformat() rendered '+00:00', unlike every other
            # timestamp on the MCP surface, e.g. tags[].last_used_at).
            "last_used_at": to_utc_iso(ctx.last_used_at),
        }
        if include_details:
            cfg = config_by_ctx.get(ctx.id)
            ctx_data["summary"] = ctx.summary
            ctx_data["embedding_model"] = cfg.embedding_model if cfg else default_embedding_model
        elif include_summary:
            ctx_data.update(_summary_preview(ctx.summary))
        if include_stats:
            try:
                stats = await context_service.get_context_stats(user_id, ctx.id)
                ctx_data["memory_count"] = stats.get("memory_count", 0)
            except Exception:
                ctx_data["memory_count"] = 0
        context_list.append(ctx_data)
    return context_list


# #3001: the cross-workspace listing pages with a keyset over (last_used_at,
# id), most recently used first; the cursor is opaque to the caller and
# carries a prefix, so neither listing accepts the other's cursor.
_CROSS_CURSOR_PREFIX = "w1."
_UTC_MIN_SORT = datetime.min.replace(tzinfo=UTC)


def _cross_sort_key(ctx: Any) -> tuple[datetime, UUID]:
    last = ctx.last_used_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    return (last or _UTC_MIN_SORT, ctx.id)


def _encode_cross_cursor(key: tuple[datetime, UUID]) -> str:
    raw = f"{key[0].isoformat()}|{key[1]}"
    return _CROSS_CURSOR_PREFIX + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cross_cursor(cursor: Any) -> tuple[datetime, UUID] | None:
    """The keyset position a cross-workspace cursor names; ``None`` if it names none."""
    if not isinstance(cursor, str) or not cursor.startswith(_CROSS_CURSOR_PREFIX):
        return None
    body = cursor[len(_CROSS_CURSOR_PREFIX) :]
    if len(body) > 200:
        return None
    try:
        decoded = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode()
        stamp, context_id = decoded.split("|", 1)
        when = datetime.fromisoformat(stamp)
        if when.tzinfo is None:
            return None
        return when, UUID(context_id)
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error):
        return None


async def _list_contexts_across_workspaces(
    args: dict[str, Any], user_id: str, connection_workspace_id: UUID | None
) -> list[TextContent]:
    """list_contexts of an unbound connection: every member workspace (#3001).

    One listing per usable member workspace (the same permission-scoped
    listing a bound connection gets, so the same contexts of each), merged
    most recently used first. Items carry ``workspace: {id, name}``.
    ``count`` is what the caller can see across the listed workspaces;
    ``limit`` / ``can_create`` (per-workspace plan figures) are left out. A
    workspace the caller cannot use is left out and named in
    ``skipped_workspaces`` with the error code ``list_contexts(workspace_id=)``
    would answer for it; one such workspace never fails the listing.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from db.base import get_db
    from mcp_server.tools.workspaces import account_workspaces
    from services.context_service import ContextListingFailedError, ContextService
    from utils.exceptions import WorkspaceSlotSuspendedError

    name_filter, limit = _list_contexts_page_args(args)
    position = _decode_cross_cursor(args.get("cursor") or None)

    start_time = time.time()
    async for db in get_db():
        try:
            context_service = ContextService(db)
            # A workspace-scoped key binds its connection, so it never gets
            # here; confine to the key's workspace all the same.
            workspaces = await account_workspaces(db, user_id, only=get_mcp_key_workspace_scope())
            skipped: list[dict[str, Any]] = []
            listed: list[tuple[Any, Any]] = []  # (context, workspace)
            for workspace in workspaces:
                refusal = workspace.refusal
                if refusal is None:
                    # One SAVEPOINT per workspace: a failure in one rolls back
                    # to it, so the next workspaces and the usage row still
                    # run on a usable session.
                    try:
                        async with db.begin_nested():
                            contexts = await execute_with_timeout(
                                context_service.list_contexts(
                                    user_id, workspace_id=workspace.id, raise_on_lookup_error=True
                                ),
                                operation_name="list_contexts",
                            )
                    except WorkspaceSlotSuspendedError:
                        refusal = "workspace_suspended"
                    except FeatureNotAvailableError:
                        refusal = "feature_not_available"
                    except TimeoutError:
                        refusal = "timeout"
                    except (ContextListingFailedError, SQLAlchemyError) as e:
                        logger.warning("list_contexts_lookup_failed: %s", type(e).__name__)
                        refusal = "internal_error"
                    else:
                        listed.extend((ctx, workspace) for ctx in contexts)
                if refusal is not None:
                    skipped.append(
                        {"id": str(workspace.id), "name": workspace.name, "reason": refusal}
                    )

            listed.sort(key=lambda pair: _cross_sort_key(pair[0]), reverse=True)
            visible_count = len(listed)
            if name_filter:
                listed = [pair for pair in listed if _name_matches(pair[0], name_filter)]
            # #3211: the matches across every page (before the cursor).
            matched = {"matched": len(listed)} if name_filter else {}
            if position is not None:
                listed = [pair for pair in listed if _cross_sort_key(pair[0]) < position]
            page = listed[:limit]

            items = await _context_items(
                db, context_service, user_id, [ctx for ctx, _ in page], args
            )
            for item, (_, workspace) in zip(items, page, strict=True):
                item["workspace"] = {"id": str(workspace.id), "name": workspace.name}
            placed = fit_items(items, DEFAULT_MAX_CHARS - _LIST_CONTEXTS_ENVELOPE_RESERVE)
            if items and placed == 0:
                placed = 1  # a page always advances
            items = items[:placed]
            has_more = placed < len(listed)
            next_cursor = (
                _encode_cross_cursor(_cross_sort_key(page[placed - 1][0])) if has_more else None
            )

            hint = None
            if visible_count == 0 and not skipped:
                hint = _EMPTY_CONTEXTS_HINT if workspaces else _NO_WORKSPACE_HINT

            await _log_tool_usage(
                db, user_id, "list_contexts", start_time, 200, None, connection_workspace_id
            )
            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "contexts": items,
                            "count": visible_count,
                            **matched,
                            "total": len(items),
                            "has_more": has_more,
                            "next_cursor": next_cursor,
                            **({"hint": hint} if hint else {}),
                            **({"skipped_workspaces": skipped} if skipped else {}),
                        }
                    ),
                )
            ]
        except Exception as e:
            await db.rollback()
            return _tool_exception_response("list_contexts", e)

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")


async def handle_list_contexts(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """List the contexts accessible to the user as a slim name→id directory.

    #1600: items carry ``id`` / ``name`` / ``is_private`` / ``is_locked`` /
    ``last_used_at`` only. ``include_summary`` adds a capped preview and
    ``include_details`` the full ``summary`` + ``embedding_model`` (it wins over
    ``include_summary``); ``name_contains`` narrows the list. One context's full
    details live in ``get_context_info``.
    """
    # #3001: an unbound connection without workspace_id lists every member workspace.
    across_workspaces = args.get("workspace_id") in (None, "") and connection_is_unbound()
    arg_error = _validate_list_contexts_args(args, across_workspaces=across_workspaces)
    if arg_error:
        return arg_error
    if across_workspaces:
        return await _list_contexts_across_workspaces(args, user_id, workspace_id)
    # #2972: the connection's workspace is still the one usage is logged under.
    connection_workspace_id = workspace_id
    workspace_id, named_workspace, target_error = _list_contexts_target(args, workspace_id)
    if target_error:
        return target_error
    other_workspace = named_workspace and workspace_id != connection_workspace_id

    name_filter, limit = _list_contexts_page_args(args)
    offset = int(args.get("cursor") or 0)

    from db.base import get_db

    start_time = time.time()
    async for db in get_db():
        try:
            from services.context_service import ContextListingFailedError, ContextService

            context_service = ContextService(db)
            if named_workspace:
                # #2972: a named workspace is listed only for a member (the
                # WorkspaceMember row the transport reads for a /mcp/w/{id}
                # URL); under a workspace-scoped key, only the key's own. The
                # listing below then applies the caller's role there.
                from mcp_server.tools._helpers import _check_workspace_membership

                refusal = await _check_workspace_membership(
                    db, user_id, workspace_id, "list contexts"
                )
                if refusal:
                    return refusal
            # #1658: a failed access lookup (not a member of the current
            # workspace, a database error) still answers the empty success it
            # always has, but it is not an empty account, so it gets no hint.
            lookup_failed = False
            try:
                # #2884: the workspace the request is bound to (the key's scope,
                # else the URL's workspace, else the current one), the same one
                # count / limit below describe — never the web UI's selection.
                contexts = await execute_with_timeout(
                    context_service.list_contexts(
                        user_id, workspace_id=workspace_id, raise_on_lookup_error=True
                    ),
                    operation_name="list_contexts",
                )
            except ContextListingFailedError as e:
                logger.warning("list_contexts_lookup_failed: %s", str(e))
                contexts = []
                lookup_failed = True

            # ``Context.last_used_at`` is declared as ``DateTime(timezone=True)``
            # (see models/auth.py) — populated values are aware. Use an aware
            # UTC sentinel so the ``None`` branch sorts consistently; mixing a
            # naive ``datetime.min`` with aware values raises ``TypeError`` at
            # comparison time.
            _UTC_MIN = datetime.min.replace(tzinfo=UTC)
            contexts_sorted = sorted(
                contexts,
                key=lambda c: c.last_used_at or _UTC_MIN,
                reverse=True,
            )

            # #1600: narrow AFTER the permission-scoped listing above — the filter
            # only ever removes rows the caller could already see.
            visible_count = len(contexts_sorted)
            if name_filter:
                contexts_sorted = [
                    ctx for ctx in contexts_sorted if _name_matches(ctx, name_filter)
                ]

            # #1743: one page of the directory. Everything below (config
            # batch, stats) runs for the page only.
            matched_count = len(contexts_sorted)
            contexts_sorted = contexts_sorted[offset : offset + limit]

            context_list = await _context_items(db, context_service, user_id, contexts_sorted, args)

            # #1743: the page stops where the shared response budget runs out
            # (include_summary / include_details items are large); the cursor
            # resumes after the last item returned.
            placed = fit_items(context_list, DEFAULT_MAX_CHARS - _LIST_CONTEXTS_ENVELOPE_RESERVE)
            if context_list and placed == 0:
                placed = 1  # a page always advances
            context_list = context_list[:placed]
            next_offset = offset + placed
            has_more = next_offset < matched_count
            page_info: dict[str, Any] = {
                "has_more": has_more,
                "next_cursor": str(next_offset) if has_more else None,
            }

            # #2891: ``count`` is the number of contexts the caller can see in
            # this workspace, counted before name_contains so it never tracks
            # the filter; the number of items actually returned is ``total``
            # (#1600). ``limit`` / ``can_create`` are the workspace's quota,
            # decided on every non-deleted context in it (private ones of
            # other members included).
            # #3211: with name_contains, ``matched`` is the number of matches
            # across every page; absent without a filter.
            quota_info: dict[str, Any] = {"count": visible_count}
            if name_filter:
                quota_info["matched"] = matched_count
            quota_info["total"] = len(context_list)
            full_with_unseen_contexts = False
            # #2884: no quota figures for a workspace the caller could not list.
            # #2972: nor for another workspace, where create_context does not create.
            if workspace_id and not lookup_failed and not other_workspace:
                try:
                    from sqlalchemy import func as sql_func
                    from sqlalchemy import select as sql_select

                    from models.auth import Context as ContextModel
                    from services.effective_quota_service import EffectiveQuotaService

                    # Count all non-deleted contexts in workspace
                    ws_count_result = await db.execute(
                        sql_select(sql_func.count())
                        .select_from(ContextModel)
                        .where(
                            ContextModel.workspace_id == workspace_id,
                            ContextModel.deleted_at.is_(None),
                        )
                    )
                    ws_context_count = ws_count_result.scalar_one() or 0

                    effective = await EffectiveQuotaService(db).get_effective_quotas(workspace_id)
                    max_contexts = effective.get("max_contexts", 0)
                    quota_info["limit"] = max_contexts
                    quota_info["can_create"] = ws_context_count < max_contexts
                    # Set only once both figures are read: the lookup-failure
                    # branch below (limit 0) never sends the cap hint.
                    full_with_unseen_contexts = (
                        ws_context_count >= max_contexts and visible_count < max_contexts
                    )
                except Exception as e:
                    logger.warning("list_contexts_quota_failed: %s", str(e))
                    quota_info["limit"] = 0
                    quota_info["can_create"] = False

            # #1658: counted before name_contains, so an empty filter match on a
            # non-empty list gets no hint.
            hint = None
            if visible_count == 0 and not lookup_failed:
                if other_workspace and workspace_id is not None:
                    hint = _other_workspace_empty_hint(workspace_id)
                else:
                    hint = _EMPTY_CONTEXTS_HINT if workspace_id else _NO_WORKSPACE_HINT
            if full_with_unseen_contexts:
                hint = _EMPTY_FULL_WORKSPACE_HINT if visible_count == 0 else _WORKSPACE_FULL_HINT

            # #2972: the account's other workspaces. The google view names no
            # other tool, so it gets the count alone.
            from mcp_server.tools._google_profile import google_mode_active
            from mcp_server.tools.workspaces import other_workspace_count

            pointer: dict[str, Any] = {}
            try:
                other_workspaces = await other_workspace_count(db, user_id, workspace_id)
            except Exception as e:
                # Advisory: a failed lookup leaves the pointer out, not the listing.
                logger.warning("list_contexts_workspace_count_failed: %s", type(e).__name__)
                await db.rollback()
                other_workspaces = 0
            if other_workspaces:
                pointer["other_workspaces"] = other_workspaces
                if not google_mode_active():
                    pointer["workspaces_hint"] = _workspaces_hint(other_workspaces)

            await _log_tool_usage(
                db, user_id, "list_contexts", start_time, 200, None, connection_workspace_id
            )

            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "contexts": context_list,
                            **quota_info,
                            **page_info,
                            **({"hint": hint} if hint else {}),
                            **pointer,
                        }
                    ),
                )
            ]
        except Exception as e:
            await db.rollback()
            # #1684: this used to be ``{"error": str(e)}``.
            return _tool_exception_response("list_contexts", e)

    # Safety: should never reach here (get_db always yields)
    return _error_response("internal_error", "Database session unavailable")


async def handle_delete_context(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Soft-delete a context and its memories."""
    if "context_id" not in args:
        return _error_response("missing_fields", "Missing required field: context_id")

    try:
        context_id = _resolve_context_id(args["context_id"])
    except ValueError:
        return _error_response("invalid_context_id", f"Invalid UUID: {args['context_id']}")

    from db.base import get_db
    from services.context_service import ContextService
    from services.permission_service import PermissionService
    from utils.exceptions import AuthorizationError, NotFoundException, ValidationError

    start_time = time.time()

    async for db in get_db():
        try:
            # Owner-only: verify before delete. #963: a workspace-scoped key
            # stays in its own workspace.
            perm_service = PermissionService(db)
            await perm_service.check_context_owner(
                user_id,
                context_id,
                capacity=mcp_capacity_policy(),
                key_workspace_id=get_mcp_key_workspace_scope(),
            )

            service = ContextService(db)
            context = await service.delete_context(user_id, context_id)

            await _log_tool_usage(
                db,
                user_id,
                "delete_context",
                start_time,
                200,
                str(context_id),
                workspace_id,
            )

            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "message": f"Context '{context.name}' has been soft-deleted.",
                            "context_id": str(context_id),
                            "context_name": context.name,
                        }
                    ),
                )
            ]
        except (NotFoundException, _ContextNotFoundError):
            await db.rollback()
            return _error_response(
                "context_not_found",
                f"Context {context_id} not found or access denied.",
            )
        except (AuthorizationError, Exception) as e:
            await db.rollback()
            if isinstance(e, AuthorizationError):
                return _error_response("permission_denied", str(e))
            if isinstance(e, ValidationError):
                # #1742: a business-rule refusal ("Cannot delete default
                # context"), not a role problem.
                return _error_response(
                    "validation_error",
                    e.message,
                    help="Nothing was deleted. The message says why this context cannot be deleted.",
                )
            await _log_tool_usage(
                db,
                user_id,
                "delete_context",
                start_time,
                500,
                args.get("context_id"),
                workspace_id,
            )
            return _tool_exception_response("delete_context", e, error="delete_context_error")

    return _error_response("internal_error", "Database session unavailable")


async def handle_merge_contexts(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Merge memories from source context into target context (Issue #90)."""
    # #990: params renamed source_id/target_id → source_context_id/
    # target_context_id (they are CONTEXT UUIDs; edge tools use source_id/
    # target_id for MEMORY UUIDs). Accept the old names for one release as a
    # deprecated alias so the current SDK (kagura-memory-python-sdk#196) keeps
    # working until it updates; the schema advertises only the new names.
    source_raw = args.get("source_context_id", args.get("source_id"))
    target_raw = args.get("target_context_id", args.get("target_id"))
    if source_raw is None or target_raw is None:
        return _error_response(
            "missing_fields",
            "Missing required fields: source_context_id and target_context_id",
        )
    if "source_id" in args or "target_id" in args:
        logger.warning(
            "merge_contexts called with deprecated params source_id/target_id; "
            "use source_context_id/target_context_id (#990)"
        )

    from db.base import get_db

    start_time = time.time()
    async for db in get_db():
        try:
            from services.context_service import ContextService

            source_id = _resolve_context_id(source_raw)
            target_id = _resolve_context_id(target_raw)
            delete_source_raw = args.get("delete_source", False)
            if isinstance(delete_source_raw, str):
                delete_source = delete_source_raw.lower() == "true"
            else:
                delete_source = bool(delete_source_raw)

            # Workspace-boundary guard at the MCP boundary (Issue #966), mirror
            # of handle_recall's cross-context guard. Resolve both contexts via
            # _resolve_context_for_read so an unreadable context (not found /
            # private non-creator / non-member) surfaces a uniform
            # context_not_found (CWE-639) instead of leaking through the generic
            # merge_contexts_error path, and reject a cross-workspace merge
            # before ContextService.merge_contexts is invoked. The service still
            # enforces owner-only access as the authorization gate.
            source_ctx = await _resolve_context_for_read(db, user_id, source_id)
            target_ctx = await _resolve_context_for_read(db, user_id, target_id)
            if source_ctx.workspace_id != target_ctx.workspace_id:
                return _error_response(
                    "workspace_mismatch",
                    "Source and target contexts must belong to the same workspace.",
                )

            service = ContextService(db)
            result = await execute_with_timeout(
                service.merge_contexts(
                    user_id=user_id,
                    source_context_id=source_id,
                    target_context_id=target_id,
                    delete_source=delete_source,
                ),
                operation_name="merge_contexts",
            )

            await _log_tool_usage(
                db,
                user_id,
                "merge_contexts",
                start_time,
                200,
                str(source_id),
                workspace_id,
            )
            await db.commit()

            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "message": f"Merged {result['merged']} memories from source to target.",
                            **result,
                            "delete_source": delete_source,
                        }
                    ),
                )
            ]
        except _ContextNotFoundError as e:
            await db.rollback()
            return e.to_response()
        except Exception as e:
            await db.rollback()
            await _log_tool_usage(
                db,
                user_id,
                "merge_contexts",
                start_time,
                500,
                # source_raw (the raw input) is always bound after the
                # missing-fields check and is correct for either param name
                # (#990); args.get("source_id") would be None for the new
                # canonical source_context_id calls, losing the audit trail.
                source_raw,
                workspace_id,
            )
            from services.turn_store import is_guard_refusal

            if is_guard_refusal(e):
                # #3091: a party that stores turns: conflict with its reason.
                return _tool_exception_response("merge_contexts", e)
            return _tool_exception_response("merge_contexts", e, error="merge_contexts_error")

    return _error_response("internal_error", "Database session unavailable")


async def handle_list_tags(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """List tag vocabulary in a context (Issue #614).

    Read-only tag-discovery tool that helps callers reuse existing tag
    spellings before remember()/recall(), mitigating tag drift. Access is
    gated inside ``ContextService.aggregate_tags`` via the read resolver,
    which raises ``NotFoundException`` for not-found / private-non-creator /
    non-member / whitelist-miss / another workspace under a workspace-scoped
    key (#963) / an agent binding deny (#1275) — all caught here and
    reshaped into the uniform ``context_not_found`` MCP error (CWE-639).
    """
    from db.base import get_db
    from utils.datetime import to_utc_iso
    from utils.exceptions import NotFoundException, ValidationError

    start_time = time.time()

    if "context_id" not in args:
        return _error_response(
            "context_id_required",
            "list_tags requires context_id.",
            help="Use list_contexts() to discover available context IDs.",
        )
    try:
        context_id = _resolve_context_id(args["context_id"])
    except ValueError as e:
        return _error_response("invalid_context_id_format", str(e))

    # ``type(x) is T`` (not ``isinstance``) so bool — which subclasses int — is
    # rejected here. Service validates the same bounds defensively; the handler
    # check stays so the MCP error code is ``invalid_argument`` rather than
    # the generic 422-equivalent path. ``sort`` is service-validated.
    limit = args.get("limit", 50)
    if type(limit) is not int or limit < 1 or limit > 500:
        return _error_response(
            "invalid_argument",
            "limit must be an integer between 1 and 500.",
            received=limit,
        )

    min_count = args.get("min_count", 1)
    if type(min_count) is not int or min_count < 1 or min_count > 10_000:
        return _error_response(
            "invalid_argument",
            "min_count must be an integer between 1 and 10000.",
            received=min_count,
        )

    # Treat absent / None as empty; reject any non-string up-front (without the
    # ``or ""`` shorthand, which would silently coerce 0 / False to "").
    prefix = args.get("prefix")
    if prefix is None:
        prefix = ""
    if type(prefix) is not str or len(prefix) > 200:
        return _error_response(
            "invalid_argument",
            "prefix must be a string up to 200 characters.",
        )

    # #1743: limit=500 measured 40k characters. 1-500 is still accepted, but a
    # page holds at most 200 tags; has_more says more matched (narrow with
    # prefix / min_count).
    page_limit = min(limit, _LIST_TAGS_MAX_PAGE)

    sort = args.get("sort", "count")

    # #1669: multi-tag AND drill-down, same as REST ``?with_tags=``. Only the
    # shape is checked here; the service trims, drops blanks and enforces the
    # 50-tag / 200-char caps (ValidationError → invalid_argument below), so the
    # MCP and REST paths share one set of rules.
    with_tags = args.get("with_tags")
    if with_tags is None:
        with_tags = []
    if type(with_tags) is not list or any(type(t) is not str for t in with_tags):
        return _error_response(
            "invalid_argument",
            "with_tags must be an array of strings.",
        )

    async for db in get_db():
        try:
            from services.context_service import ContextService

            service = ContextService(db)
            result = await execute_with_timeout(
                service.aggregate_tags(
                    user_id,
                    context_id,
                    # One extra row tells whether more tags matched.
                    limit=page_limit + 1,
                    min_count=min_count,
                    sort=sort,
                    prefix=prefix,
                    with_tags=with_tags,
                    key_workspace_id=get_mcp_key_workspace_scope(),
                ),
                operation_name="list_tags",
            )

            tags_payload = [
                {
                    "tag": row["tag"],
                    "count": row["count"],
                    "last_used_at": to_utc_iso(row["last_used_at"]),
                }
                for row in result["rows"]
            ]
            has_more = len(tags_payload) > page_limit
            tags_payload = tags_payload[:page_limit]
            # Tags stored before the #1743 write cap can be long; the page
            # stops at the largest response budget either way.
            placed = fit_items(tags_payload, MAX_CHARS_LIMIT - 1_000)
            if placed < len(tags_payload):
                tags_payload, has_more = tags_payload[:placed], True

            await _log_tool_usage(
                db,
                user_id,
                "list_tags",
                start_time,
                200,
                context_id,
                workspace_id,
            )

            return [
                TextContent(
                    type="text",
                    text=_dumps(
                        {
                            "status": "success",
                            "context_id": str(context_id),
                            "context_name": result["context_name"],
                            "tags": tags_payload,
                            "total": len(tags_payload),
                            "has_more": has_more,
                        }
                    ),
                )
            ]
        except NotFoundException:
            # CWE-639: never leak the deny reason. Surface shape matches
            # `_ContextNotFoundError.to_response()` used by sibling handlers.
            await db.rollback()
            await _log_tool_usage(
                db,
                user_id,
                "list_tags",
                start_time,
                404,
                context_id,
                workspace_id,
            )
            return _error_response(
                "context_not_found",
                "Context not found or you don't have access to it.",
                context_id=str(context_id),
                help="Use list_contexts() to see contexts you have access to.",
            )
        except ValidationError as e:
            await db.rollback()
            await _log_tool_usage(
                db,
                user_id,
                "list_tags",
                start_time,
                422,
                context_id,
                workspace_id,
            )
            return _error_response("invalid_argument", str(e))
        except Exception as e:
            await db.rollback()
            await _log_tool_usage(
                db,
                user_id,
                "list_tags",
                start_time,
                500,
                context_id,
                workspace_id,
            )
            return _tool_exception_response("list_tags", e, error="list_tags_error")

    return _error_response("internal_error", "Database session unavailable")
