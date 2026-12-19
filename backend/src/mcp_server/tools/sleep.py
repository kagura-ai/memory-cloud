"""MCP tool handlers: Sleep Maintenance observability + rollback.

Issue #164: get_sleep_history, get_sleep_report, rollback_sleep_run.
"""

import time
from typing import Any, NamedTuple, cast
from uuid import UUID

from mcp.types import TextContent
from sqlalchemy import func, select
from sqlalchemy.engine import CursorResult

from config.constants import TOMBSTONE_PURGER_CLAUSE
from db.point_writer_lock import hold_point_writer_lock
from mcp_server.tools._errors import classify_cause, new_correlation_id
from mcp_server.tools._helpers import (
    _check_viewer_permission,
    _ContextNotFoundError,
    _error_response,
    _log_tool_usage,
    _resolve_context,
    _resolve_context_for_read,
    _resolve_context_id,
    _success_response,
)
from models.memory import DELETED_BY_SLEEP_ARCHIVE, DELETED_BY_SLEEP_MERGE
from models.sleep import budget_limited_phases
from services.sleep.merge_retention import restore_sleep_tombstone_stmt
from services.sleep.related_index import undo_related_index
from services.sleep.supersede_apply import undo_apply_supersede
from utils.logger import get_logger
from utils.response_budget import (
    BudgetArgumentError,
    json_chars,
    parse_limit,
    parse_max_chars,
    parse_offset_cursor,
)

# #1440: bind through ``utils.logger.get_logger`` (structlog) like the rest of
# the project. This module previously used stdlib ``logging.getLogger``, whose
# ``Logger._log()`` rejects unknown kwargs — so the structlog-style
# ``logger.warning("event", key=value)`` call in the shadow-merge rollback path
# raised TypeError and was swallowed into ``rollback_summary["errors"]``,
# turning an edge mismatch into a reported ``partial_rollback``. Identical
# bug class to the one fixed in ``api/routes/auth.py`` (PR #522).
#
# #1450 follow-up: that mismatch was never one situation. Only "already undone"
# is benign; "a later writer changed or removed the edge" means the action was
# not reversed at all, and #1440's fix made THAT case silent. The helper now
# returns a tri-state and the two are handled apart, below.
logger = get_logger(__name__)

# #1684: the next step after ``partial_rollback``. The report is marked
# 'failed', which the status check in ``handle_rollback_sleep_run`` refuses, so
# a repeat cannot undo an already-reversed action twice; the outcome itself is
# known — ``rollback_summary`` lists it.
_PARTIAL_ROLLBACK_HELP = (
    "Every action not listed in rollback_summary.errors was handled and saved. "
    "The report is now 'failed', so calling rollback_sleep_run on it again is refused. "
    "get_sleep_report lists the run's recorded actions; quote the correlation_id, "
    "if present, when reporting a failed action."
)

# #2547: since #2088 a Memory Analysis run writes a ``sleep_reports`` row with
# ``source='analysis'`` that carries its LLM spend. No Sleep phase ran under
# it, so it records no Sleep actions: ``get_sleep_report`` says so and
# ``rollback_sleep_run`` refuses it (the web UI's note on these rows is #2219).
_SOURCE_ANALYSIS = "analysis"

# #3245: the lane picker's actions (a probability and a reason code about the
# person's memories, the type a pick replaced) and its report blob
# (``importance_result.lane_select``) are for the person's own credential
# only, as the REST lane routes (``sleep_jobs_policy.require_own_credential``):
# for an agent-bound, delegated or connector credential ``get_sleep_report``
# leaves them out and says how many, and ``rollback_sleep_run`` leaves them
# as they are.
_LANE_PHASE = "lane_select"
_LANE_WITHHELD_REASON = "own_credential_required"
_LANE_WITHHELD_HELP = (
    "The lane picker's actions are shown and undone only with the person's own "
    "credential (not an agent-bound, delegated or connector key)."
)


def _lane_details_allowed() -> bool:
    """Whether this MCP request may see and undo the lane picker's actions:
    the person's own credential (``get_mcp_notice_eligible``, the MCP twin of
    ``sleep_jobs_policy.own_credential``)."""
    from mcp_server.auth import get_mcp_notice_eligible

    return get_mcp_notice_eligible()


def _ran_lane_select(report: Any) -> bool:
    """Whether the run's report carries the lane picker's blob (the phase ran)."""
    result = report.importance_result
    return isinstance(result, dict) and _LANE_PHASE in result


_ANALYSIS_REPORT_NOTE = (
    "This is an analysis report (source 'analysis'): it records the LLM spend of a "
    "Memory Analysis run (cluster labeling). No Sleep phase ran and it has no Sleep "
    "actions, so rollback_sleep_run has nothing to roll back. The clusters are on the "
    "analysis run itself (list_analyses)."
)


def _report_to_summary(report: Any) -> dict[str, Any]:
    """Convert SleepReport to summary dict for history listing."""
    return {
        "report_id": str(report.id),
        "context_id": str(report.context_id) if report.context_id else None,
        "status": report.status,
        # #2219: 'sleep' (Sleep Maintenance run) or 'analysis' (analysis spend row).
        "source": report.source,
        "started_at": report.started_at.isoformat() if report.started_at else None,
        "completed_at": report.completed_at.isoformat() if report.completed_at else None,
        "memories_processed": report.memories_processed,
        "edges_created": report.edges_created,
        "memories_merged": report.memories_merged,
        "memories_promoted": report.memories_promoted,
        "llm_calls_made": report.llm_calls_made,
        "llm_tokens_used": report.llm_tokens_used,
        # #1183: magnitude behind a 'degraded'/'failed' grading.
        "llm_call_failures": report.llm_call_failures,
        # #3019: {phase: "skipped" | "cut"}, from the stored phase results.
        "budget_limited_phases": budget_limited_phases(report),
    }


def _report_to_detail(report: Any) -> dict[str, Any]:
    """Convert SleepReport to full detail dict."""
    summary = _report_to_summary(report)
    summary.update(
        {
            "memories_flagged": report.memories_flagged,
            "embedding_calls_made": report.embedding_calls_made,
            "error_message": report.error_message,
            "edge_discovery_result": report.edge_discovery_result,
            "dedup_result": report.dedup_result,
            "importance_result": report.importance_result,
            "consolidation_result": report.consolidation_result,
            "reindex_result": report.reindex_result,
            "merge_retention_result": report.merge_retention_result,
        }
    )
    return summary


def _action_to_dict(action: Any) -> dict[str, Any]:
    """Convert SleepAction to dict."""
    return {
        "id": str(action.id),
        "phase": action.phase,
        "action_type": action.action_type,
        "memory_id": str(action.memory_id) if action.memory_id else None,
        "target_id": str(action.target_id) if action.target_id else None,
        "details": action.details,
        "created_at": action.created_at.isoformat() if action.created_at else None,
    }


def _validate_report_id(
    args: dict[str, Any],
) -> tuple[UUID | None, list[TextContent] | None]:
    """Parse and validate report_id from args."""
    report_id_str = args.get("report_id")
    if not report_id_str:
        return None, _error_response("missing_required_fields", "report_id is required.")
    try:
        return UUID(str(report_id_str)), None
    except ValueError:
        return None, _error_response("invalid_report_id", "report_id must be a valid UUID.")


def _report_not_found(report_uuid: UUID) -> list[TextContent]:
    """The one reply for a report the caller cannot reach.

    A missing report, another user's report and a report whose context the
    caller can no longer reach all answer the same, so a refusal does not
    confirm that the report exists.
    """
    return _error_response(
        "report_not_found",
        f"Sleep report {report_uuid} not found or not owned by you.",
    )


async def _row_filtered_for_agent(db: Any, user_id: str, context_id: UUID, tool: str) -> bool:
    """Whether an agent binding's type/source filter on the context refuses the tool.

    A Sleep run's actions span memories of every type and source of the
    context, so a binding that limits either one cannot be honoured action
    by action — a partial undo would leave half-reversed merges. An
    enforce-mode binding with such a filter refuses the whole report; in
    shadow mode the would-deny is logged and the request proceeds, like the
    other row-filter lanes. No agent credential, or a binding without a
    filter, is never refused here.
    """
    from auth.agent_scope import get_agent_scope
    from models.agent import AGENT_ENFORCEMENT_SHADOW
    from services.agent_binding_service import binding_row_filters_for_contexts

    scope = get_agent_scope()
    if scope is None or not await binding_row_filters_for_contexts(db, scope, [context_id]):
        return False
    shadow = scope.enforcement_mode == AGENT_ENFORCEMENT_SHADOW
    logger.warning(
        "agent_binding_row_filter_would_deny" if shadow else "agent_binding_row_filter_denied",
        agent_id=str(scope.agent_id),
        operation=tool,
        context_id=str(context_id),
        user_id=user_id,
    )
    return not shadow


async def _authorize_report_read(db: Any, user_id: str, report: Any) -> bool:
    """Whether the caller can still read the context the report belongs to.

    Owning the report is not enough: a run's report and actions describe
    memories of the report's context, so reading them authorizes against
    that context like any other read — workspace membership, the context's
    member list, a workspace-scoped key, the agent-binding read gate and the
    binding's type/source filter (``_row_filtered_for_agent``). A report
    with no context has nothing to authorize against and is refused.

    The resolver also applies the capacity lock of the context's workspace,
    after authorization (``CapacityLockedError``, #1954).
    """
    if report.context_id is None:
        return False
    try:
        await _resolve_context_for_read(db, user_id, report.context_id)
    except _ContextNotFoundError:
        return False
    return not await _row_filtered_for_agent(db, user_id, report.context_id, "get_sleep_report")


async def _authorize_report_rollback(
    db: Any, user_id: str, report: Any
) -> list[TextContent] | None:
    """Refusal for rolling back the report's run, or None when allowed.

    Everything the read needs (``_authorize_report_read``'s read resolver:
    a live workspace, membership, the context's access list), then the
    write path (workspace-scoped key, agent-binding write gate) and the
    binding's type/source filter. Then the gate ``rollback_session``
    applies, against the report's context: the editor or owner role there,
    and not a viewer of the context's workspace (a creator who is a
    workspace viewer has the viewer role on its private context). The
    session's workspace plays no part — a rollback writes to the report's
    context wherever the session points.

    A context the caller cannot reach answers like a missing report; a
    context they can read but not edit is ``permission_denied``. The
    resolvers also apply the capacity lock of the context's workspace, after
    authorization (``CapacityLockedError``, #1954).
    """
    from auth.workspace_roles import ContextRole
    from services.session_rollback import context_role

    if report.context_id is None:
        return _report_not_found(report.id)
    try:
        await _resolve_context_for_read(db, user_id, report.context_id)
        context = await _resolve_context(db, user_id, report.context_id)
    except _ContextNotFoundError:
        return _report_not_found(report.id)
    if await _row_filtered_for_agent(db, user_id, report.context_id, "rollback_sleep_run"):
        return _report_not_found(report.id)
    role = await context_role(db, user_id, report.context_id)
    if role not in (ContextRole.OWNER, ContextRole.EDITOR):
        return _error_response(
            "permission_denied",
            "Cannot roll back sleep runs: you need the editor or owner role on this context.",
            your_role=role.value if role is not None else None,
            required_role="editor",
            help="Ask a context owner for the editor role.",
        )
    # The context's workspace, never None: this check is not skipped.
    viewer_refusal = await _check_viewer_permission(
        db, user_id, context.workspace_id, "roll back sleep runs"
    )
    if viewer_refusal:
        return viewer_refusal
    return None


async def _re_embed_to_qdrant(
    memory: Any,
    user_id: str,
    embedding_svc: Any,
    workspace_id: str,
    context_id: str,
    collection_name: str,
    *,
    db: Any = None,
) -> str | None:
    """Re-embed a restored memory back into Qdrant.

    #1209: thin wrapper over the shared restore helper in
    ``services.sleep.undo`` so run-level rollback and per-merge undo cannot
    drift in how they rebuild the vector. Returns ``"chunks"`` (#2061) or
    ``"point"`` (#2065) when that write failed and the memory was re-queued
    for the embedding sweep, else None.
    """
    from services.sleep.undo import re_embed_memory_to_qdrant

    return await re_embed_memory_to_qdrant(
        memory,
        user_id,
        embedding_svc,
        workspace_id,
        context_id,
        collection_name,
        db=db,
    )


async def handle_get_sleep_history(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """List recent sleep maintenance runs for a context.

    ``source`` (#2219) picks Sleep runs (default), analysis rows or both,
    through the same filter as the REST list endpoints.
    """
    from db.base import get_db
    from models.sleep import SleepReport
    from services.sleep_reporter_service import sleep_report_source_condition

    raw_limit = args.get("limit", 10)
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return _error_response(
            "validation_error", "Invalid 'limit': expected an integer between 1 and 50."
        )
    limit = max(1, min(limit, 50))

    source = args.get("source") or "sleep"
    try:
        source_condition = sleep_report_source_condition(source)
    except ValueError as e:
        return _error_response("validation_error", str(e), received=source)

    start_time = time.time()
    async for db in get_db():
        try:
            current_context_id = _resolve_context_id(args["context_id"])
            await _resolve_context_for_read(db, user_id, current_context_id)

            conditions = [
                SleepReport.user_id == user_id,
                SleepReport.context_id == current_context_id,
            ]
            if source_condition is not None:
                conditions.append(source_condition)
            stmt = (
                select(SleepReport)
                .where(*conditions)
                .order_by(SleepReport.started_at.desc())
                .limit(limit)
            )
            result = await db.execute(stmt)
            reports = list(result.scalars().all())

            await _log_tool_usage(
                db,
                user_id,
                "get_sleep_history",
                start_time,
                200,
                current_context_id,
                workspace_id,
            )
            await db.commit()

            return _success_response(
                reports=[_report_to_summary(r) for r in reports],
                count=len(reports),
            )
        except _ContextNotFoundError as e:
            await db.rollback()
            return e.to_response()
        except Exception:
            await db.rollback()
            raise

    return _error_response("db_error", "Database unavailable.")


# #1743: a run can record hundreds of actions (measured 47 actions = 17k
# characters; far more with the sleep LLM off), so the report pages them.
SLEEP_REPORT_ACTIONS_DEFAULT_LIMIT = 50
SLEEP_REPORT_ACTIONS_MAX_LIMIT = 200
# Room kept for the paging fields next to ``report`` and ``actions``.
_SLEEP_REPORT_ENVELOPE_RESERVE = 300


def _page_actions(actions: list[dict[str, Any]], budget: int) -> tuple[list[dict[str, Any]], bool]:
    """Place ``actions`` in order while they fit ``budget`` characters.

    Returns the placed actions and whether any were left for the next page.
    The first action always makes the page, so paging progresses: when it does
    not fit, its ``details`` is left out with ``details_omitted`` /
    ``details_total_chars`` (the #1685 marker).
    """
    placed: list[dict[str, Any]] = []
    used = 0
    for action in actions:
        size = json_chars(action) + 1
        if used + size > budget:
            if placed:
                return placed, True
            details_chars = json_chars(action.get("details"))
            action = {
                **{k: v for k, v in action.items() if k != "details"},
                "details_omitted": True,
                "details_total_chars": details_chars,
            }
            size = json_chars(action) + 1
        placed.append(action)
        used += size
    return placed, False


async def handle_get_sleep_report(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Get a sleep report with one page of its actions (#1743).

    Actions come in id order, ``actions_limit`` at a time (default 50, 1-200)
    within ``max_chars``; ``actions_next_cursor`` resumes the list and
    ``action_count`` is the run's total.
    """
    from db.base import get_db
    from models.sleep import SleepAction, SleepReport

    report_uuid, error = _validate_report_id(args)
    if error or report_uuid is None:
        return error or _error_response("invalid_report_id", "Invalid report_id")
    try:
        actions_limit = parse_limit(
            args.get("actions_limit"),
            default=SLEEP_REPORT_ACTIONS_DEFAULT_LIMIT,
            maximum=SLEEP_REPORT_ACTIONS_MAX_LIMIT,
            name="actions_limit",
        )
        after_id = parse_offset_cursor(args.get("actions_cursor"), name="actions_cursor")
        max_chars = parse_max_chars(args.get("max_chars"))
    except BudgetArgumentError as e:
        return _error_response("validation_error", e.message, received=e.received)

    start_time = time.time()
    async for db in get_db():
        try:
            stmt = select(SleepReport).where(
                SleepReport.id == report_uuid,
                SleepReport.user_id == user_id,
            )
            result = await db.execute(stmt)
            report = result.scalar_one_or_none()

            if not report or not await _authorize_report_read(db, user_id, report):
                return _report_not_found(report_uuid)

            # #3245: without the person's own credential the lane picker's
            # actions and blob are left out (counted, never shown). Decided
            # by the credential alone, so lane actions under a report without
            # the blob are never shown either; the filter adds no statement,
            # the count runs only where the phase ran (its blob is there).
            withhold = not _lane_details_allowed()
            shown = [SleepAction.phase != _LANE_PHASE] if withhold else []
            actions_stmt = (
                select(SleepAction)
                .where(SleepAction.report_id == report_uuid, SleepAction.id > after_id, *shown)
                .order_by(SleepAction.id)
                # One extra row tells whether more exist past the page.
                .limit(actions_limit + 1)
            )
            actions_result = await db.execute(actions_stmt)
            rows = list(actions_result.scalars().all())
            more_rows = len(rows) > actions_limit
            rows = rows[:actions_limit]

            detail = _report_to_detail(report)
            note = {"note": _ANALYSIS_REPORT_NOTE} if report.source == _SOURCE_ANALYSIS else {}
            if withhold and isinstance(detail.get("importance_result"), dict):
                detail["importance_result"] = {
                    key: value
                    for key, value in detail["importance_result"].items()
                    if key != _LANE_PHASE
                }
            if withhold and _ran_lane_select(report):
                withheld = (
                    await db.execute(
                        select(func.count())
                        .select_from(SleepAction)
                        .where(
                            SleepAction.report_id == report_uuid,
                            SleepAction.phase == _LANE_PHASE,
                        )
                    )
                ).scalar_one()
                note["withheld"] = {
                    "lane_select_actions": withheld,
                    "reason": _LANE_WITHHELD_REASON,
                    "help": _LANE_WITHHELD_HELP,
                }
            budget = (
                max_chars
                - json_chars({"status": "success", "report": detail, **note})
                - _SLEEP_REPORT_ENVELOPE_RESERVE
            )
            actions, cut = _page_actions([_action_to_dict(a) for a in rows], budget)
            has_more = cut or more_rows
            if after_id == 0 and not has_more:
                # The page is the whole run: no count query needed.
                action_count = len(actions)
            else:
                action_count = (
                    await db.execute(
                        select(func.count())
                        .select_from(SleepAction)
                        .where(SleepAction.report_id == report_uuid, *shown)
                    )
                ).scalar_one()

            # Resolve context_id from report for log_tool_usage
            ctx_id = report.context_id

            await _log_tool_usage(
                db,
                user_id,
                "get_sleep_report",
                start_time,
                200,
                ctx_id,
                workspace_id,
            )
            await db.commit()

            return _success_response(
                report=detail,
                actions=actions,
                action_count=action_count,
                actions_has_more=has_more,
                actions_next_cursor=actions[-1]["id"] if has_more and actions else None,
                **note,
            )
        except Exception:
            await db.rollback()
            raise

    return _error_response("db_error", "Database unavailable.")


class _RollbackCtx(NamedTuple):
    """Per-run values every action handler needs (#1456).

    Bundled so the handlers take ``(db, action, ctx, summary)`` instead of eight
    positional arguments each. Everything here is resolved once, before the
    dispatch loop.
    """

    user_id: str
    ws_id: str
    ctx_id_str: str
    collection_name: str
    embedding_svc: Any
    # Rows pre-fetched for re-embedding, keyed by id. A miss means the row is
    # gone (retention purge) — the merge handler treats that as an error rather
    # than reporting a restore that never happened.
    memory_cache: dict[UUID, Any]
    edge_repo: Any
    # #3245: the rows the lane undos retyped, for the payload patch after
    # the rollback's commit (``lane_picks.sync_types_after_commit``). None:
    # nothing is queued (a handler called alone).
    lane_type_syncs: list[Any] | None = None


async def _undo_create_edge(
    db: Any, action: Any, ctx: _RollbackCtx, summary: dict[str, Any]
) -> None:
    """Delete an edge the run created."""
    if not (action.memory_id and action.target_id):
        return
    await ctx.edge_repo.delete_edge(
        user_id=ctx.user_id,
        src_id=action.memory_id,
        dst_id=action.target_id,
        workspace_id=ctx.ws_id or None,
        context_id=ctx.ctx_id_str or None,
    )
    summary["edges_deleted"] += 1


async def _undo_shadow_merge(
    db: Any, action: Any, ctx: _RollbackCtx, summary: dict[str, Any]
) -> None:
    """Revert a #1208 shadow merge's supersedes edge.

    The loser was never deleted, so undoing the merge means reverting the edge
    (winner=memory_id → loser=target_id): restore the pre-merge edge from the
    ``prior_edge`` snapshot, or verified-delete it when the merge created the
    edge. Shared helper with per-merge undo so the two paths cannot drift.
    """
    from services.sleep.undo import ShadowEdgeRevert, revert_shadow_merge_edge

    if not action.memory_id:
        return

    reverted = await revert_shadow_merge_edge(
        db,
        user_id=ctx.user_id,
        winner_id=action.memory_id,
        loser_id=action.target_id,
        prior_edge=(action.details or {}).get("prior_edge"),
    )
    if reverted is ShadowEdgeRevert.RESTORED:
        summary["merges_reversed"] += 1
    elif reverted is ShadowEdgeRevert.ALREADY_UNDONE:
        # Benign: the edge is already in its post-undo state. Nothing to
        # reverse, nothing to report (#1441).
        logger.warning(
            "shadow_merge_rollback_already_undone",
            src_id=str(action.memory_id),
            dst_id=str(action.target_id),
        )
    else:
        # #1450: a later writer changed or removed the edge, so this action was
        # NOT reversed. Both zero-row causes used to land in the branch above,
        # which made an unreversed merge indistinguishable from a clean rollback
        # outside of a stdout warning. Same treatment as the hard-merge sibling
        # below (a loser that could not be restored): an error, so the run
        # reports partial_rollback rather than success.
        summary["merges_unreversible"] += 1
        summary["errors"].append(
            f"shadow merge {action.memory_id} → {action.target_id} not reversed — "
            "the edge was changed or removed by a later writer, so the pre-merge "
            "state could not be restored"
        )
        logger.warning(
            "shadow_merge_rollback_blocked_by_newer_state",
            src_id=str(action.memory_id),
            dst_id=str(action.target_id),
        )


async def _restore_sleep_tombstone(
    db: Any,
    memory_id: UUID,
    ctx: _RollbackCtx,
    summary: dict[str, Any],
    *,
    deleted_by: str,
    counter_key: str,
    not_restorable: str,
) -> None:
    """Un-tombstone one sleep-maintained row and rebuild its vector (#1209/#1520).

    Shared by the merge and archive undoers so the restore contract lives once:
    the UPDATE only matches a tombstone of the named class in a live context
    (``restore_sleep_tombstone_stmt``); a 0-row match — hard-deleted, purged,
    re-tombstoned by the user, or context deleted — is reported under
    ``errors`` and never counted. Result[Any] at type level, CursorResult at
    runtime — .rowcount lives on the latter (#1442).
    """
    # #1798: the vector is rebuilt before this UPDATE commits; until then the
    # row still reads as a tombstone to the orphan sweep.
    await hold_point_writer_lock(db)
    restore_result = await db.execute(
        restore_sleep_tombstone_stmt(memory_id, ctx.user_id, deleted_by=deleted_by)
    )
    mem = ctx.memory_cache.get(memory_id)
    restore_rows = cast(CursorResult[Any], restore_result).rowcount
    if restore_rows == 0 or mem is None:
        summary["errors"].append(not_restorable)
        return
    requeued = await _re_embed_to_qdrant(
        mem,
        ctx.user_id,
        ctx.embedding_svc,
        ctx.ws_id,
        ctx.ctx_id_str,
        ctx.collection_name,
        db=db,
    )
    summary[counter_key] += 1
    if requeued == "chunks":
        summary["chunks_requeued"] += 1
    elif requeued == "point":
        summary["points_requeued"] += 1


async def _undo_merge(db: Any, action: Any, ctx: _RollbackCtx, summary: dict[str, Any]) -> None:
    """Restore a merge loser (row + vector), or revert a shadow merge's edge."""
    if not action.target_id:
        return
    if _shadow_merge(action):
        await _undo_shadow_merge(db, action, ctx, summary)
        return
    await _restore_sleep_tombstone(
        db,
        action.target_id,
        ctx,
        summary,
        deleted_by=DELETED_BY_SLEEP_MERGE,
        counter_key="merges_reversed",
        not_restorable=(
            f"merge loser {action.target_id} not restorable — {TOMBSTONE_PURGER_CLAUSE}, "
            "or no longer a merge tombstone"
        ),
    )


async def _undo_update_importance(
    db: Any, action: Any, ctx: _RollbackCtx, summary: dict[str, Any]
) -> None:
    """Restore the pre-run importance, best-effort syncing the Qdrant payload."""
    from sqlalchemy import update as sa_update

    from db.qdrant import update_memory_payload_in_qdrant
    from models.memory import Memory
    from utils.datetime import utcnow

    old_importance = (action.details or {}).get("old_importance")
    if not (action.memory_id and old_importance is not None):
        return

    # #1523: a row pinned since the run keeps the importance its owner set
    # (load_pinned() orders by it); a forgotten row is left alone. The refusal
    # is the UPDATE's own predicate, and a skip is not an error — the run's
    # other actions still reverse and the report stays rolled back. A row
    # marked as a tool guardrail since the run is kept for the same reason:
    # load_guardrails orders by the importance its author set, and the
    # re-evaluation write it would undo never touches a guardrail either.
    from models.memory import not_pinned_predicate, not_tool_triggered_predicate

    restored = await db.execute(
        sa_update(Memory)
        .where(
            Memory.id == action.memory_id,
            Memory.user_id == ctx.user_id,
            Memory.deleted_at.is_(None),
            not_pinned_predicate(),
            not_tool_triggered_predicate(),
        )
        # #3019: a rollback of a re-evaluation is not an edit either: it
        # writes the re-evaluation marker, not ``updated_at``, so the row is
        # left alone for the next STALENESS_DAYS as before.
        .values(importance=old_importance, importance_reevaluated_at=utcnow())
        # #2065: what tells a resource-indexer row apart, read by the UPDATE.
        .returning(
            Memory.summary_embedding_id,
            Memory.resource_id,
            Memory.resource_doc_id,
            Memory.resource_version,
        )
    )
    row = restored.one_or_none()
    if row is None:
        logger.info("importance_rollback_kept", memory_id=str(action.memory_id))
        summary["importance_kept"] += 1
        return
    from services.resource_indexer import names_own_resource_point

    if names_own_resource_point(
        row.summary_embedding_id, row.resource_id, row.resource_doc_id, row.resource_version
    ):
        # #2065: a resource-indexer row's point is the indexer's, whose
        # payload carries no importance; its id names no point of its own.
        summary["importance_restored"] += 1
        return
    try:
        from services.content_chunk_writer import chunk_cascade_needed

        await update_memory_payload_in_qdrant(
            memory_id=action.memory_id,
            payload_updates={"importance": old_importance},
            collection_name=ctx.collection_name,
            # #2015: a context with content_chunks_enabled off has no chunks.
            cascade_chunks=(
                await chunk_cascade_needed(db, UUID(ctx.ctx_id_str)) if ctx.ctx_id_str else True
            ),
        )
    except Exception as exc:
        # Non-fatal: Postgres holds the restored value.
        logger.warning(
            "importance_rollback_qdrant_sync_failed",
            memory_id=str(action.memory_id),
            error_type=type(exc).__name__,
        )
    summary["importance_restored"] += 1


async def _undo_promote(db: Any, action: Any, ctx: _RollbackCtx, summary: dict[str, Any]) -> None:
    """Send a promoted memory back to the working scope.

    #1523: a row pinned after the promotion is refused. Pin-on-write made it
    persistent for the deterministic ``load_pinned()`` lane; demoting it would
    put it back where consolidation's archive branch could later remove it.
    The refusal is the UPDATE's own predicate (``not_pinned_predicate``), so a
    pin that lands between read and write still wins. A 0-row match (pinned,
    forgotten, or gone) is a by-design skip counted under
    ``promotions_kept`` — not an ``errors`` entry, which would flip the whole
    report to ``failed`` and make it unretryable.
    """
    from sqlalchemy import update as sa_update

    from models.memory import Memory, not_pinned_predicate
    from utils.datetime import utcnow

    if not action.memory_id:
        return
    demote_result = await db.execute(
        sa_update(Memory)
        .where(
            Memory.id == action.memory_id,
            Memory.user_id == ctx.user_id,
            Memory.deleted_at.is_(None),
            not_pinned_predicate(),
        )
        .values(scope="working", promoted_at=None, updated_at=utcnow())
    )
    if cast(CursorResult[Any], demote_result).rowcount == 0:
        logger.info("promotion_rollback_kept", memory_id=str(action.memory_id))
        summary["promotions_kept"] += 1
        return
    summary["promotions_reversed"] += 1


async def _undo_archive(db: Any, action: Any, ctx: _RollbackCtx, summary: dict[str, Any]) -> None:
    """Un-delete an archived memory and rebuild its vector.

    #1520: archives are tombstones (``details.mode == "tombstone"``). An action
    without that mode was recorded when archive was a hard DELETE — nothing to
    restore, and the message says so instead of guessing.
    """
    if not action.memory_id:
        return
    if not _archive_restore(action):
        summary["errors"].append(
            f"archived memory {action.memory_id} not restorable — recorded before "
            "tombstone archives (hard-deleted at archive time)"
        )
        return
    await _restore_sleep_tombstone(
        db,
        action.memory_id,
        ctx,
        summary,
        deleted_by=DELETED_BY_SLEEP_ARCHIVE,
        counter_key="archives_restored",
        not_restorable=(
            f"archived memory {action.memory_id} not restorable — {TOMBSTONE_PURGER_CLAUSE}, "
            "or no longer a sleep tombstone"
        ),
    )


def _queue_lane_type(ctx: _RollbackCtx, memory_id: UUID, version: int, new_type: str) -> None:
    """Queue a retyped row's vector payload patch for after the rollback's
    commit (#3245): patched before it, a rollback that then failed would
    leave the payload saying a type Postgres does not hold. The lane reads
    the type from Postgres (``user_facts_lane.row_in_lane``) meanwhile."""
    from services import lane_picks

    if ctx.lane_type_syncs is None or not ctx.ctx_id_str:
        return
    ctx.lane_type_syncs.append(
        lane_picks.TypeSync(memory_id, UUID(ctx.ctx_id_str), version, new_type)
    )


def _bump(summary: dict[str, Any], key: str) -> None:
    """Add a counter only when it is used, so older runs keep their shape."""
    summary[key] = summary.get(key, 0) + 1


async def _undo_lane_pick(db: Any, action: Any, ctx: _RollbackCtx, summary: dict[str, Any]) -> None:
    """#3245: give a row Sleep picked for the user facts lane its old type back.

    Only while the ledger row is still ``picked`` by this run and the memory
    is the caller's, live and still ``fact``; the ledger row becomes
    ``withdrawn`` (not picked again until its text changes). Otherwise the
    pick is kept (a person's answer or edit since stands): ``lane_picks_kept``.

    Locks the memory row, then the ledger row (``lane_picks``' lock order,
    the lane phase's own): the other way round, a run evicting the same
    pick waits on this rollback while it waits on the run.
    """
    from sqlalchemy import update

    from models.memory import Memory
    from models.sleep import SleepLaneDecision
    from services import lane_picks

    details = action.details or {}
    old_type = details.get("old_type")
    decision_id = details.get("decision_id")
    if not (action.memory_id and isinstance(old_type, str) and decision_id):
        return
    if (
        await db.scalar(
            select(Memory.id)
            .where(Memory.id == action.memory_id, Memory.user_id == ctx.user_id)
            .with_for_update(key_share=True)
        )
        is None
    ):
        _bump(summary, "lane_picks_kept")
        return
    held = await db.scalar(
        select(SleepLaneDecision.id)
        .where(
            SleepLaneDecision.id == UUID(str(decision_id)),
            SleepLaneDecision.memory_id == action.memory_id,
            SleepLaneDecision.state == lane_picks.STATE_PICKED,
            SleepLaneDecision.applied_report_id == action.report_id,
        )
        .with_for_update()
    )
    restored = None
    if held is not None and not await lane_picks.typed_by_person(db, [action.memory_id]):
        restored = await lane_picks.put_back(
            db,
            memory_id=action.memory_id,
            prior_type=old_type,
            user_id=ctx.user_id,
            report_id=action.report_id,
        )
    if restored is None:
        # A pick taken back since, answered, a row a person retyped (the
        # next pass records that as declined), or a ``fact`` the person typed
        # themself after retyping the pick away (``typed_by_person``) stands.
        _bump(summary, "lane_picks_kept")
        return
    await db.execute(
        update(SleepLaneDecision)
        .where(SleepLaneDecision.id == held)
        .values(state=lane_picks.STATE_WITHDRAWN, updated_at=func.now())
    )
    _queue_lane_type(ctx, action.memory_id, restored.version, old_type)
    _bump(summary, "lane_picks_reversed")


async def _undo_lane_evict(
    db: Any, action: Any, ctx: _RollbackCtx, summary: dict[str, Any]
) -> None:
    """#3245: put back a pick the run evicted because the lane was over its caps.

    Only an ``over_cap`` eviction, only while the row is at the version the
    eviction left, the context is still private to its creator with the lane
    on, no binding's type filter answers differently and the lane has room
    under its caps; the row is retyped to ``fact`` again and its ledger row is
    ``picked``. Any other cause (the text changed, a binding, the context left
    private) is kept: putting the row back would deliver it where it must not
    be, or restore a judgement about other text. ``lane_evictions_kept``.
    Kept as well while the deployment switch is off: with it off no Sleep
    write makes a row ``fact``, which lets ``lane_picks.withdraw`` skip its
    lock when the ledger holds no pick.
    """
    from types import SimpleNamespace

    from sqlalchemy import update

    from models.config import ContextSearchConfig
    from models.memory import Memory
    from models.sleep import SleepLaneDecision
    from services import lane_picks
    from services.sleep.lane_select import preflight, row_chars
    from services.sleep_jobs_policy import ALL_OFF, jobs_enabled

    details = action.details or {}
    restored_type = details.get("restored_type")
    version_to = details.get("version_to")
    decision_id = details.get("decision_id")
    if (
        not jobs_enabled()
        or details.get("cause") != lane_picks.CAUSE_OVER_CAP
        or not (action.memory_id and isinstance(restored_type, str) and decision_id)
        or not isinstance(version_to, int)
        or not ctx.ctx_id_str
    ):
        _bump(summary, "lane_evictions_kept")
        return
    context_id = UUID(ctx.ctx_id_str)
    # The pick lock first, so the checks below see a privacy change that
    # committed, and one that starts later waits for this rollback's commit
    # and withdraws the row again (``lane_picks.hold_pick_writes``).
    if not await lane_picks.hold_pick_writes(db, context_id):
        _bump(summary, "lane_evictions_kept")
        return
    search_config = await db.scalar(
        select(ContextSearchConfig)
        .where(ContextSearchConfig.context_id == context_id)
        .execution_options(populate_existing=True)
    )
    pf = await preflight(
        db,
        config=cast(Any, SimpleNamespace(sleep_llm_provider="")),
        user_id=ctx.user_id,
        context_id=context_id,
        jobs=ALL_OFF,
        search_config=search_config,
        requested=False,
    )
    # The memory row is locked before the ledger row is written
    # (``lane_picks``' lock order).
    row = (
        await db.execute(
            select(
                Memory.version,
                Memory.embedded_text_digest,
                func.length(func.coalesce(Memory.summary, "")).label("summary_len"),
                func.length(func.coalesce(Memory.content, "")).label("content_len"),
            )
            .where(Memory.id == action.memory_id, Memory.user_id == ctx.user_id)
            .with_for_update(of=Memory, key_share=True)
        )
    ).one_or_none()
    if (
        row is None
        or row.version != version_to
        or not (pf.lane_ready and pf.owner and pf.writable)
        or lane_picks.binding_conflict(pf.filters, restored_type)
        or lane_select_room(pf, row_chars(row.summary_len, row.content_len)) is not None
    ):
        _bump(summary, "lane_evictions_kept")
        return
    version = await lane_picks.pick(
        db,
        memory_id=action.memory_id,
        user_id=ctx.user_id,
        version=version_to,
        old_type=restored_type,
        digest=row.embedded_text_digest or "",
        report_id=action.report_id,
    )
    if version is None:
        _bump(summary, "lane_evictions_kept")
        return
    await db.execute(
        update(SleepLaneDecision)
        .where(SleepLaneDecision.id == UUID(str(decision_id)))
        # ``applied_report_id`` keeps naming the run that picked the row (an
        # over-cap eviction leaves it), so rolling that run back still takes
        # the pick back.
        .values(
            state=lane_picks.STATE_PICKED,
            prior_type=restored_type,
            updated_at=func.now(),
        )
    )
    _queue_lane_type(ctx, action.memory_id, version, "fact")
    _bump(summary, "lane_evictions_reversed")


def lane_select_room(pf: Any, chars: int) -> str | None:
    """``None`` when one more lane row of ``chars`` fits the caps (#3245)."""
    from services.sleep.lane_select import Room

    return Room(pf.rows, pf.chars, pf.max_rows, pf.max_chars).fits(chars)


# Action type → undoer. An action type absent from this table is skipped
# silently, which is the pre-existing behaviour of the if/elif chain this
# replaces — ``undo_merge`` rows (written by the per-merge undo onto the same
# report) rely on it. Every action type a Sleep phase writes is either here
# or in ``NOT_UNDONE_ACTION_TYPES`` (tests/services/sleep/test_undo_coverage.py).
_UNDO_HANDLERS = {
    "index_related": undo_related_index,
    "create_edge": _undo_create_edge,
    "merge": _undo_merge,
    "update_importance": _undo_update_importance,
    "promote": _undo_promote,
    "archive": _undo_archive,
    # #3020: the links the supersede-apply phase wrote.
    "apply_supersede": undo_apply_supersede,
    # #3245: the lane picker's picks and evictions.
    "lane_pick": _undo_lane_pick,
    "lane_evict": _undo_lane_evict,
}

# #3245: the action types a rollback leaves as they are, by design: a purge
# deleted a tombstone past its retention window (nothing to restore), and
# ``undo_merge`` records a per-merge undo already done.
NOT_UNDONE_ACTION_TYPES: frozenset[str] = frozenset({"purge", "undo_merge"})


# The one definition of "this undo restores a tombstone" (#2157):
# handle_rollback_sleep_run takes the point-writer lock and
# _prefetch_rollback_memories loads the rows by _restores_tombstone /
# _merge_restore / _archive_restore, and the undoers branch on the same
# helpers (_undo_merge on _shadow_merge — its action is a merge with a
# target_id by then — and _undo_archive on _archive_restore).
def _shadow_merge(action: Any) -> bool:
    """A shadow merge (#1208): the loser was never deleted, only linked."""
    return (action.details or {}).get("mode") == "shadow"


def _merge_restore(action: Any) -> bool:
    """A merge whose loser row + vector the rollback restores (not a shadow merge)."""
    return action.action_type == "merge" and bool(action.target_id) and not _shadow_merge(action)


def _archive_restore(action: Any) -> bool:
    """A tombstone archive the rollback un-deletes (#1520); older archives hard-deleted."""
    return (
        action.action_type == "archive"
        and bool(action.memory_id)
        and (action.details or {}).get("mode") == "tombstone"
    )


def _restores_tombstone(action: Any) -> bool:
    """Whether undoing ``action`` writes a point before its row commits (point-writer lock)."""
    return _merge_restore(action) or _archive_restore(action)


async def _resolve_rollback_workspace_id(db: Any, report: Any) -> str:
    """Report's workspace id, falling back to its context's (#1456 extract)."""
    if report.workspace_id:
        return str(report.workspace_id)
    if not report.context_id:
        return ""
    from models.auth import Context

    ctx_result = await db.execute(
        select(Context.workspace_id).where(Context.id == report.context_id)
    )
    ctx_ws = ctx_result.scalar_one_or_none()
    return str(ctx_ws) if ctx_ws else ""


async def _prefetch_rollback_memories(db: Any, actions: list[Any], user_id: str) -> dict[UUID, Any]:
    """Rows the rollback will re-embed, fetched in one query.

    #1208: shadow-mode merges never deleted the loser's vector, so they need no
    re-embed — their undo is reverting the edge.

    Scoped to ``user_id`` (Copilot review on #1460). ``SleepAction.memory_id`` /
    ``target_id`` are plain UUID columns, not foreign keys, so a corrupted or
    tampered action can name any row. Every rollback WRITE is already
    user-scoped, but the archive undo re-embeds from THIS cache without
    re-checking, which would push another user's summary and content into the
    caller's Qdrant space. Every sleep phase selects with
    ``Memory.user_id == user_id``, so a legitimate action can only ever name the
    report owner's rows — the predicate costs nothing and closes the gap.
    """
    from models.memory import Memory

    re_embed_ids: set[UUID] = set()
    for a in actions:
        if _merge_restore(a):
            re_embed_ids.add(a.target_id)
        elif _archive_restore(a):
            # A legacy (hard-deleted) archive has no row to re-embed.
            re_embed_ids.add(a.memory_id)
    if not re_embed_ids:
        return {}
    mem_result = await db.execute(
        select(Memory).where(Memory.id.in_(list(re_embed_ids)), Memory.user_id == user_id)
    )
    return {m.id: m for m in mem_result.scalars().all()}


async def handle_rollback_sleep_run(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Rollback all actions from a completed sleep maintenance run."""
    from db.base import get_db
    from db.qdrant import get_collection_name
    from models.config import ContextSearchConfig
    from models.sleep import SleepAction, SleepReport
    from repositories.neural_edge import NeuralEdgeRepository
    from services.embedding_service import EmbeddingService
    from utils.datetime import utcnow

    report_uuid, error = _validate_report_id(args)
    if error or report_uuid is None:
        return error or _error_response("invalid_report_id", "Invalid report_id")

    start_time = time.time()
    async for db in get_db():
        try:
            stmt = select(SleepReport).where(
                SleepReport.id == report_uuid,
                SleepReport.user_id == user_id,
            )
            result = await db.execute(stmt)
            report = result.scalar_one_or_none()

            if not report:
                return _report_not_found(report_uuid)

            # Authorized against the report's context, not the session's
            # workspace (same gate as rollback_session).
            refusal = await _authorize_report_rollback(db, user_id, report)
            if refusal:
                return refusal

            from services.sync_managed_guard import assert_context_mutable

            await assert_context_mutable(db, report.context_id)

            # #2547: after the context gate (a caller who cannot reach the
            # context learns nothing about the row) and before the status
            # check, so a failed or cancelled analysis row gets this answer too.
            if report.source == _SOURCE_ANALYSIS:
                return _error_response(
                    "analysis_report",
                    f"Report {report_uuid} is an analysis report: it records the LLM spend "
                    "of a Memory Analysis run and has no Sleep actions, so there is "
                    "nothing to roll back.",
                    help=(
                        "get_sleep_history lists the context's Sleep runs (source 'sleep', "
                        "its default); roll back one of those."
                    ),
                )

            # #1183: 'degraded' runs (partial judge failures) still executed
            # real merges/promotions — they must stay rollbackable.
            if report.status not in ("completed", "degraded"):
                return _error_response(
                    "invalid_status",
                    "Can only rollback 'completed' or 'degraded' reports. "
                    f"Current status: '{report.status}'.",
                )

            # Fetch actions in reverse order
            actions_stmt = (
                select(SleepAction)
                .where(SleepAction.report_id == report_uuid)
                .order_by(SleepAction.id.desc())
            )
            actions_result = await db.execute(actions_stmt)
            actions = list(actions_result.scalars().all())

            if not actions:
                return _error_response(
                    "no_actions",
                    "No recorded actions to rollback. This report may pre-date action recording.",
                )

            if any(_restores_tombstone(action) for action in actions):
                await hold_point_writer_lock(db)

            # Get context embedding info for re-embedding
            collection_name = "kagura_memories"
            embedding_model = None
            if report.context_id:
                config_stmt = select(ContextSearchConfig).where(
                    ContextSearchConfig.context_id == report.context_id
                )
                config_result = await db.execute(config_stmt)
                search_config = config_result.scalar_one_or_none()
                if search_config and search_config.embedding_model:
                    collection_name = get_collection_name(
                        search_config.embedding_model,
                        search_config.embedding_dimensions,
                    )
                    embedding_model = search_config.embedding_model

            rollback_summary = {
                "edges_deleted": 0,
                "merges_reversed": 0,
                # #1450: recorded merges the rollback could NOT reverse because a
                # later writer changed the edge. Counted separately from
                # ``merges_reversed`` so "0 reversed" stops being the only hint
                # that something was left standing.
                "merges_unreversible": 0,
                "importance_restored": 0,
                "promotions_reversed": 0,
                # #1523: by-design skips — the row was pinned, forgotten or gone
                # since the run, so the recorded change is left standing. Not
                # errors: the rest of the run still reverses.
                "importance_kept": 0,
                "promotions_kept": 0,
                "archives_restored": 0,
                # #2061: restored memories whose chunk write failed, re-queued
                # for the embedding sweep (the restore itself went through).
                "chunks_requeued": 0,
                # #2065: restored memories whose point write failed (a
                # resource whose schema is gone, a provider down), re-queued
                # the same way: the sweep rebuilds the point.
                "points_requeued": 0,
                "errors": [],
            }

            ctx = _RollbackCtx(
                user_id=user_id,
                ws_id=await _resolve_rollback_workspace_id(db, report),
                ctx_id_str=str(report.context_id) if report.context_id else "",
                collection_name=collection_name,
                embedding_svc=EmbeddingService(db, model=embedding_model),
                memory_cache=await _prefetch_rollback_memories(db, actions, user_id),
                edge_repo=NeuralEdgeRepository(db),
                lane_type_syncs=[],
            )

            # #3245: the lane picker's actions are undone with the person's
            # own credential only; otherwise they stay and are counted.
            lane_allowed = _lane_details_allowed()
            if lane_allowed:
                # The memory rows of the lane actions first, in id order
                # (``lane_picks``' lock order, a pass's own): undone one by
                # one in reverse action order they could cross a pass that
                # writes them in plan order. No lane action: no statement.
                from services import lane_picks

                await lane_picks.lock_memories(
                    db,
                    [a.memory_id for a in actions if a.phase == _LANE_PHASE and a.memory_id],
                    user_id=user_id,
                )
            # One id per run, shared by every failed action's log line (#1684).
            correlation_id: str | None = None
            for action in actions:
                handler = _UNDO_HANDLERS.get(action.action_type)
                if handler is None:
                    continue
                if action.phase == _LANE_PHASE and not lane_allowed:
                    _bump(rollback_summary, "lane_actions_kept")
                    rollback_summary["lane_actions_kept_reason"] = _LANE_WITHHELD_REASON
                    continue
                # #3245: a handler that raises queued nothing that stands.
                queued = len(ctx.lane_type_syncs or ())
                try:
                    # #2065: each undo in a SAVEPOINT of its own. A handler
                    # that raises leaves nothing behind: without it the final
                    # commit below saved its partial writes too — a restored
                    # row whose point could not be rebuilt went live with no
                    # point, under a report this handler then refuses to roll
                    # back again. Rolled back, the tombstone stays as it was.
                    async with db.begin_nested():
                        await handler(db, action, ctx, rollback_summary)
                except Exception as e:
                    if ctx.lane_type_syncs is not None:
                        del ctx.lane_type_syncs[queued:]
                    # Per-action isolation: one failed undo must not abandon the
                    # rest of the run. The error lands in the summary, which is
                    # what flips the report to partial_rollback below.
                    # #1684: the summary is returned to the caller, so it names
                    # the action, the failure category and the correlation_id;
                    # the exception text (SQL, vector-store or model-provider
                    # messages) stays in the server log under that id.
                    correlation_id = correlation_id or new_correlation_id()
                    cause = classify_cause(e)
                    logger.warning(
                        "rollback_action_failed",
                        action_id=action.id,
                        action_type=action.action_type,
                        cause=cause,
                        correlation_id=correlation_id,
                        exc_type=type(e).__name__,
                        exc=str(e),
                        exc_info=e,
                    )
                    rollback_summary["errors"].append(
                        f"Action {action.id} ({action.action_type}) failed: {cause} "
                        f"(correlation_id {correlation_id})"
                    )

            has_errors = bool(rollback_summary["errors"])
            report.status = "rolled_back" if not has_errors else "failed"
            report.completed_at = utcnow()
            if has_errors:
                report.error_message = (
                    f"Partial rollback: {len(rollback_summary['errors'])} action(s) failed"
                )

            ctx_id = report.context_id
            from services.operation_history_writer import record_operation

            record_operation(
                db,
                operation="sleep.undo",
                actor_user_id=user_id,
                workspace_id=report.workspace_id,
                context_id=ctx_id,
                target_id=report.id,
                outcome="failure" if has_errors else "success",
                surface="mcp",
                event_key=f"sleep-rollback:{report.id}",
            )
            await _log_tool_usage(
                db,
                user_id,
                "rollback_sleep_run",
                start_time,
                200 if not has_errors else 500,
                ctx_id,
                workspace_id,
            )
            await db.commit()
            # #3245: the lane undos' retypes, now committed. Never raises.
            from services.lane_picks import sync_types_after_commit

            await sync_types_after_commit(
                db,
                ctx.lane_type_syncs or [],
                event_prefix="lane_rollback_payload",
                reason="lane_rollback",
            )

            if has_errors:
                return _error_response(
                    "partial_rollback",
                    f"Rollback completed with {len(rollback_summary['errors'])} error(s). "
                    "Report marked as 'failed'; rollback_summary shows what was reversed.",
                    help=_PARTIAL_ROLLBACK_HELP,
                    retryable=False,
                    report_id=str(report_uuid),
                    rollback_summary=rollback_summary,
                    **({"correlation_id": correlation_id} if correlation_id else {}),
                )

            return _success_response(
                report_id=str(report_uuid),
                status="rolled_back",
                rollback_summary=rollback_summary,
            )
        except _ContextNotFoundError as e:
            await db.rollback()
            return e.to_response()
        except Exception:
            await db.rollback()
            raise

    return _error_response("db_error", "Database unavailable.")
