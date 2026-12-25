"""MCP tool handler for get_usage — quota and usage query."""

from __future__ import annotations

import time
from typing import Any
from uuid import UUID

from mcp.types import TextContent

from mcp_server.tools._errors import _tool_exception_response
from mcp_server.tools._helpers import (
    _check_workspace_membership,
    _error_response,
    _log_tool_usage,
    _success_response,
)


def _turn_memories(used: int, limit: int, available: bool) -> dict[str, Any]:
    """#3091: the stored-turn pool, when the deployment stores turns or the
    workspace holds some. #3147: "stores turns" is
    ``turn_store.storage_available_for_plan()`` (the switch, the retention
    job, the user-fact mark and, where the mark is plan-gated, the plan), the
    same answer the plan route gives."""
    if not available and used == 0:
        return {}
    pct = round(used / limit * 100, 1) if limit > 0 else 0
    return {"turn_memories": {"used": used, "limit": limit, "percentage": pct}}


async def handle_get_usage(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Get current workspace usage and quota limits.

    Returns memory, context, and member usage with effective limits. Requires
    membership of the session workspace (#2928), as the REST usage readouts
    do: a non-member gets the uniform ``permission_denied``. A member without
    a seat on the plan still reads the usage.
    """
    from sqlalchemy import func, select

    from db.base import get_db
    from models.auth import Context, Workspace, WorkspaceMember
    from services.capacity_lock import capacity_lock_state
    from services.effective_quota_service import EffectiveQuotaService
    from services.memory_counts import count_live_memories, count_live_turns
    from services.quota_service import QuotaService
    from services.turn_store import storage_available_for_plan

    start_time = time.time()

    if not workspace_id:
        return _error_response("workspace_required", "No active workspace")

    async for db in get_db():
        try:
            # #2928: membership of the session workspace before anything of it is read.
            denied = await _check_workspace_membership(
                db, user_id, workspace_id, "get usage", require_seat=False
            )
            if denied:
                return denied

            ws_result = await db.execute(select(Workspace).where(Workspace.id == workspace_id))
            workspace = ws_result.scalar_one_or_none()

            if not workspace:
                return _error_response("workspace_not_found", f"Workspace {workspace_id} not found")

            memory_count = await count_live_memories(db, workspace_id)
            turn_count = await count_live_turns(db, workspace_id)  # #3091

            ctx_result = await db.execute(
                select(func.count(Context.id)).where(
                    Context.workspace_id == workspace_id,
                    Context.deleted_at.is_(None),
                )
            )
            context_count = ctx_result.scalar() or 0

            member_result = await db.execute(
                select(func.count(WorkspaceMember.id)).where(
                    WorkspaceMember.workspace_id == workspace_id
                )
            )
            member_count = member_result.scalar() or 0

            quotas = await EffectiveQuotaService(db).get_effective_quotas(workspace_id)
            effective_memory = quotas["memory_limit"]
            memory_pct = (
                round(memory_count / effective_memory * 100, 1) if effective_memory > 0 else 0
            )

            mcp_used_today = await QuotaService(db).count_mcp_calls_today(workspace_id)

            # #1941: ``null`` unless the workspace is over its Free capacity;
            # then the numbers and what still works (not the plan page, #3328).
            lock = await capacity_lock_state(db, workspace)
            capacity_lock = None
            if lock is not None:
                capacity_lock = {**lock.as_dict(), "help": lock.to_error().help_text}
                capacity_lock.pop("cleanup_url", None)

            await _log_tool_usage(db, user_id, "get_usage", start_time, 200, None, workspace_id)

            return _success_response(
                plan=workspace.plan_name,
                memories={
                    "used": memory_count,
                    "limit": effective_memory,
                    "percentage": memory_pct,
                },
                contexts={
                    "used": context_count,
                    "limit": quotas["max_contexts"],
                },
                members={
                    "used": member_count,
                    "limit": quotas["max_members"],
                },
                mcp_calls_per_day={
                    "used": mcp_used_today,
                    "limit": quotas["mcp_calls_per_day"],
                },
                capacity_lock=capacity_lock,
                **_turn_memories(
                    turn_count,
                    quotas["turn_memory_limit"],
                    storage_available_for_plan(workspace.plan_name),
                ),
            )

        except Exception as e:
            await db.rollback()
            await _log_tool_usage(db, user_id, "get_usage", start_time, 500, None, workspace_id)
            return _tool_exception_response("get_usage", e, error="get_usage_error")

    return _error_response("internal_error", "Failed to acquire database session")
