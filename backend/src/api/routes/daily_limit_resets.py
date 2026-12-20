"""Use a daily creation limit reset (#3260).

``POST /api/v1/workspaces/{workspace_id}/daily-limit-resets`` adds the
configured amount to the workspace's ``memories_per_day`` allowance for the
current UTC day (``services.daily_limit_reset``). The reset is counted on the
workspace OWNER's account, whoever presses the button, and the window is the
owner's (the days after their account was created, to the end of the UTC
day on which they end). It is the act of a person:

* **session only** (``SessionUser``): API keys and OAuth tokens, agent-bound
  ones included, are refused with 403 like the other plan actions (the
  billing handoff, the plan page);
* **owner or admin of the path workspace** (``check_workspace_admin`` on the
  explicit id, never the caller's mutable ``current_workspace_id``); the
  default slot gate refuses a slot-suspended workspace;
* **refused while the workspace is capacity-locked** (``CAPACITY-001``): its
  writes are refused before any daily limit, so a reset would be wasted.

Each use writes an operation history event (``workspace.daily_limit_reset``,
where the workspace's plan records operation history) and an ``audit_logs``
row (``workspace.daily_limit_reset_used``, every plan), in the transaction of
the use, which holds the acting account's ``users`` row
(``services.erasure_write_guard``): a caller whose account is gone by then
is refused (401 ``SYSADMIN-005``) and nothing is spent or recorded.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import SessionUser
from auth.programmatic_workspace_auth import audit_workspace_action
from db.base import get_db
from models.api_base import TZAwareBaseModel
from services import daily_limit_reset
from services.capacity_lock import ensure_not_capacity_locked
from services.operation_history_writer import record_operation
from services.permission_service import PermissionService
from utils.auth_helpers import get_user_id
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(tags=["workspace-plan"])


class DailyLimitResetResult(TZAwareBaseModel):
    """The workspace's resets and today's allowance after a use."""

    resets_left: int = Field(
        ...,
        description=(
            "Resets the workspace owner can still use (one count across every "
            "workspace they own or have owned)"
        ),
    )
    resets_total: int = Field(..., description="Resets an account gets in total")
    amount: int = Field(..., description="Creations this reset added to the current UTC day")
    expires_at: datetime = Field(
        ...,
        description=(
            "The last second in which the resets can be used (UTC): 23:59:59 of "
            "the UTC day on which the configured number of days after the "
            "workspace owner's account was created end"
        ),
    )
    memories_per_day: int = Field(
        ..., description="Today's creation allowance, the resets used today included"
    )
    memories_created_today: int = Field(..., description="Memories created today (UTC)")


@router.post(
    "/workspaces/{workspace_id}/daily-limit-resets",
    response_model=DailyLimitResetResult,
    responses={
        403: {"description": "Not a session of a workspace owner or admin"},
        409: {
            "description": (
                "RESET-001: no reset can be used now; details.reason is not_offered, "
                "window_ended, none_left, not_at_limit, over_limit or "
                "memory_limit_reached"
            )
        },
    },
)
async def use_daily_limit_reset(
    workspace_id: UUID,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> DailyLimitResetResult:
    """Use one daily creation limit reset in the workspace.

    The reset is counted on the workspace owner's account (one count across
    every workspace they own or have owned), within the configured days after
    the owner's account was created.

    Allowed while today's creations are at today's allowance (reached, and
    less than one reset above it) and the workspace is below its total memory
    limit; adds the configured amount to the current UTC day only. The plan's
    total memory limit still applies, and stored conversation turns keep
    their own daily limit.
    """
    user_id = get_user_id(user)
    await PermissionService(db).check_workspace_admin(user_id, workspace_id)
    await ensure_not_capacity_locked(db, workspace_id, user_id=user_id)

    used = await daily_limit_reset.use_daily_limit_reset(db, workspace_id, actor_user_id=user_id)
    status = used.status
    record_operation(
        db,
        operation=daily_limit_reset.OPERATION,
        actor_user_id=user_id,
        workspace_id=workspace_id,
        target_id=workspace_id,
        count=status.amount,
    )
    audit_workspace_action(
        db,
        user,
        workspace_id,
        via="session",
        action="workspace.daily_limit_reset_used",
        target=str(workspace_id),
        metadata={"amount": status.amount, "resets_left": status.left},
    )
    await db.commit()
    return DailyLimitResetResult(
        resets_left=status.left,
        resets_total=status.total,
        amount=status.amount,
        expires_at=status.expires_at,
        memories_per_day=status.daily_limit,
        memories_created_today=used.used_today,
    )
