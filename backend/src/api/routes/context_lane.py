"""What Sleep's lane picker decided in a context, and taking it back (#3245).

``GET /api/v1/contexts/{context_id}/lane-decisions`` lists the ledger: one row
per memory of the caller's that the experimental ``lane_select`` phase judged
(the probability, a reason code, the state and, for a pick, the type it
replaced), rows judged "no" included. No memory text.

``POST /api/v1/contexts/{context_id}/lane-decisions/revert`` gives every
Sleep pick of the caller's memories in the context its old type back
(``include_relayed`` also takes back a yes a client relayed); the ledger rows
become ``withdrawn``: not picked again until their text changes.

Both need the person's own credential: no agent-bound key, no key someone else
issued, no connector key (``sleep_jobs_policy.require_own_credential``).
Reads need access to the context; the revert needs the editor role and is
refused while the workspace is over its capacity. Both work whatever the
deployment switch says: picks made while it was on must stay reversible.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import APIKeyOrSessionUser
from auth.workspace_roles import ContextRole
from db.base import get_db
from models.api_base import TZAwareBaseModel
from models.memory import REVISION_WRITER_API, Memory
from models.sleep import SleepLaneDecision
from services import lane_picks
from services.capacity_lock import CapacityPolicy
from services.permission_service import PermissionService
from services.sleep_jobs_policy import require_own_credential
from utils.exceptions import ValidationError
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/contexts", tags=["contexts"])

LaneDecisionState = Literal[
    "judged", "picked", "asked", "confirmed", "declined", "expired", "withdrawn"
]
LANE_DECISIONS_DEFAULT_LIMIT = 50
LANE_DECISIONS_MAX_LIMIT = 200


class LaneDecisionItem(TZAwareBaseModel):
    """One judged memory of the caller's (no memory text)."""

    decision_id: UUID
    memory_id: UUID
    state: str = Field(
        description="judged, picked (Sleep retyped it to 'fact'), asked, confirmed, "
        "declined (the person retyped a pick back; never picked again), expired or "
        "withdrawn (taken back; not picked again until the text changes)"
    )
    p: float = Field(
        description="The model's probability that the memory states a "
        "standing fact the user stated about themself"
    )
    reason: str = Field(
        description="A closed reason code (constraint, risk, preference, "
        "circumstance, event_or_task, temporary, not_about_user, unclear)"
    )
    memory_type: str = Field(description="The memory's type now")
    prior_type: str | None = Field(
        default=None, description="The type a pick replaced (what a revert puts back)"
    )
    judged_at: datetime
    judged_report_id: UUID | None = None
    judge_model: str | None = None
    prompt_version: int | None = None
    applied_at: datetime | None = None
    applied_report_id: UUID | None = None
    answered_via: str | None = None


class LaneDecisionsResponse(TZAwareBaseModel):
    """A page of the lane picker's ledger, oldest first."""

    decisions: list[LaneDecisionItem]
    next_cursor: str | None = Field(
        default=None, description="Pass as cursor for the next page; null on the last"
    )


class LaneRevertRequest(BaseModel):
    """Body of ``POST /contexts/{id}/lane-decisions/revert``."""

    include_relayed: bool = Field(
        default=False,
        description="Also take back a yes a client relayed over MCP or an API key",
    )


class LaneRevertResponse(BaseModel):
    """What the revert did."""

    reverted: int = Field(description="Memories given their old type back")
    kept: int = Field(description="Relayed yes answers left as they are")


def _cursor(row: Any) -> str:
    return f"{row.created_at.isoformat()}_{row.id}"


def _parse_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        at, _, ident = cursor.rpartition("_")
        return datetime.fromisoformat(at), UUID(ident)
    except ValueError as exc:
        raise ValidationError("cursor is not a lane-decisions cursor", field="cursor") from exc


@router.get("/{context_id}/lane-decisions", response_model=LaneDecisionsResponse)
async def list_lane_decisions(
    context_id: UUID,
    user: APIKeyOrSessionUser,
    state: LaneDecisionState | None = Query(default=None, description="Only this state"),
    report_id: UUID | None = Query(
        default=None, description="Only rows a run judged or applied (a Sleep report id)"
    ),
    limit: int = Query(default=LANE_DECISIONS_DEFAULT_LIMIT, ge=1, le=LANE_DECISIONS_MAX_LIMIT),
    cursor: str | None = Query(default=None, description="next_cursor of the previous page"),
    db: AsyncSession = Depends(get_db),
) -> LaneDecisionsResponse:
    """List what Sleep's lane picker decided about the caller's memories here.

    Read access to the context and the person's own credential (403 for an
    agent-bound, delegated or connector key). Rows of the caller's own
    memories only; no memory text.
    """
    await PermissionService(db).check_context_access(
        user["user_id"],
        context_id,
        required_role=ContextRole.VIEWER,
        capacity=CapacityPolicy.ALLOWED,
        key_workspace_id=user.get("api_key_workspace_id"),
    )
    require_own_credential()
    d = SleepLaneDecision
    stmt = (
        select(d, Memory.type.label("memory_type"))
        .join(Memory, Memory.id == d.memory_id)
        .where(d.context_id == context_id, Memory.user_id == user["user_id"])
        .order_by(d.created_at, d.id)
        .limit(limit + 1)
    )
    if state is not None:
        stmt = stmt.where(d.state == state)
    if report_id is not None:
        stmt = stmt.where(or_(d.judged_report_id == report_id, d.applied_report_id == report_id))
    if cursor:
        at, ident = _parse_cursor(cursor)
        stmt = stmt.where(or_(d.created_at > at, and_(d.created_at == at, d.id > ident)))
    rows = (await db.execute(stmt)).all()
    more = len(rows) > limit
    rows = rows[:limit]
    return LaneDecisionsResponse(
        decisions=[
            LaneDecisionItem(
                decision_id=row[0].id,
                memory_id=row[0].memory_id,
                state=row[0].state,
                p=row[0].p,
                reason=row[0].reason,
                memory_type=row.memory_type,
                prior_type=row[0].prior_type,
                judged_at=row[0].judged_at,
                judged_report_id=row[0].judged_report_id,
                judge_model=row[0].judge_model,
                prompt_version=row[0].prompt_version,
                applied_at=row[0].applied_at,
                applied_report_id=row[0].applied_report_id,
                answered_via=row[0].answered_via,
            )
            for row in rows
        ],
        next_cursor=_cursor(rows[-1][0]) if more and rows else None,
    )


@router.post("/{context_id}/lane-decisions/revert", response_model=LaneRevertResponse)
async def revert_lane_decisions(
    context_id: UUID,
    user: APIKeyOrSessionUser,
    body: LaneRevertRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> LaneRevertResponse:
    """Give every Sleep pick of the caller's memories here its old type back.

    The editor role on the context and the person's own credential (403 for
    an agent-bound, delegated or connector key); refused while the workspace
    is over its capacity. A memory the person retyped since keeps its type.
    The vector payloads are patched after the commit; a failed patch
    re-queues the memory for embedding. A Sleep run of the context that is
    writing picks is waited for at most a few seconds; past that the answer
    is 409 (``RES-002``) with ``Retry-After``.
    """
    request = body or LaneRevertRequest()
    await PermissionService(db).check_context_access(
        user["user_id"],
        context_id,
        required_role=ContextRole.EDITOR,
        capacity=CapacityPolicy.BLOCKED,
        key_workspace_id=user.get("api_key_workspace_id"),
    )
    require_own_credential()
    # The person's own revert: each revision is theirs (writer ``api``,
    # ``by_you`` in ``list_revisions``), not a Sleep event.
    result = await lane_picks.withdraw(
        db,
        context_id,
        cause=lane_picks.CAUSE_REVERT,
        user_id=user["user_id"],
        include_relayed=request.include_relayed,
        requeue=False,
        writer=REVISION_WRITER_API,
        actor_user_id=user["user_id"],
    )
    await db.commit()
    await _sync_payloads(db, context_id, result.put_back)
    return LaneRevertResponse(reverted=result.reverted, kept=result.kept)


async def _sync_payloads(
    db: AsyncSession, context_id: UUID, restored: list[lane_picks.PutBack]
) -> None:
    """Patch the reverted rows' vector payload ``type``, after the commit."""
    if not restored:
        return
    from db.qdrant import update_memory_payload_in_qdrant
    from services.content_chunk_writer import chunk_cascade_needed
    from services.context_routing import resolve_collection_name
    from services.payload_sync import (
        PlannedPatch,
        RequeueEmbeddingOnFailure,
        sync_payloads_after_commit,
    )

    collection = await resolve_collection_name(db, context_id)
    cascade = await chunk_cascade_needed(db, context_id)
    by_id = {item.memory_id: item for item in restored}

    def plan(memory_id: UUID, rows: Mapping[UUID, Any] | None) -> PlannedPatch[str] | None:
        memory = rows.get(memory_id) if rows is not None else None
        item = by_id[memory_id]
        if memory is None or memory.deleted_at is not None or memory.version != item.version:
            return None  # gone, or an edit since syncs its own payload
        return PlannedPatch(
            memory_id, item.prior_type, embedded=memory.embedding_status == "success"
        )

    async def apply(patch: PlannedPatch[str]) -> None:
        await update_memory_payload_in_qdrant(
            memory_id=patch.memory_id,
            payload_updates={"type": patch.data},
            collection_name=collection,
            cascade_chunks=cascade,
        )

    await sync_payloads_after_commit(
        db,
        sorted(by_id),
        memory_id=lambda i: i,
        plan=plan,
        apply=apply,
        on_failure=RequeueEmbeddingOnFailure("lane_revert_payload", reason="lane_revert"),
    )
