"""The ``store_turns`` setting of a context (#3091).

``GET /api/v1/contexts/{context_id}/store-turns`` reads it (read access to the
context); ``PUT`` changes it or the context's retention period (the context
owner or a workspace owner/admin, with a user credential). Turning it on
needs a web session (#3104) and the notice's version as ``ack``: without the
ack nothing changes and the 409 carries the notice. Turning it off works with
any user credential, while the workspace is over its capacity too, and for
the person whose private context it is whatever their workspace role.
Session or API key, like the search-config routes.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import APIKeyOrSessionUser
from auth.workspace_roles import ContextRole
from db.base import get_db
from models.auth import Context
from models.schemas import StoreTurnsResponse, StoreTurnsUpdate
from services import turn_store
from services.capacity_lock import CapacityPolicy
from services.permission_service import PermissionService
from utils.exceptions import AuthorizationError, ConflictError
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/contexts", tags=["contexts"])


async def _authorize_turn_off(perm: PermissionService, user: dict, context_id: UUID) -> Context:
    """``turn_store.authorize_turn_off`` with the resolver call in this module
    (the slot-suspension route table reads it here)."""
    try:
        context, role = await perm.check_context_access(
            user["user_id"],
            context_id,
            required_role=ContextRole.VIEWER,
            capacity=CapacityPolicy.ALLOWED,
            key_workspace_id=user.get("api_key_workspace_id"),
        )
    except AuthorizationError as exc:
        raise AuthorizationError(
            turn_store.OWNER_ONLY_MESSAGE, reason="store_turns_owner_only"
        ) from exc
    turn_store.check_turn_off_role(context, role)
    return context


async def _may_change(perm: PermissionService, user: dict, context_id: UUID) -> bool:
    """Whether the caller has the role and the credential to turn it on
    (where it is a web session: ``disabled_reason`` ``web_session``)."""
    try:
        turn_store.require_user_credential()
        await perm.check_context_owner(
            user["user_id"],
            context_id,
            capacity=CapacityPolicy.ALLOWED,
            key_workspace_id=user.get("api_key_workspace_id"),
        )
    except AuthorizationError:
        return False
    return True


async def _may_turn_off(perm: PermissionService, user: dict, context_id: UUID) -> bool:
    """Whether the caller has the role and the credential to turn it off (#3104)."""
    try:
        turn_store.require_user_credential()
        await _authorize_turn_off(perm, user, context_id)
    except AuthorizationError:
        return False
    return True


async def _response(
    db: AsyncSession,
    perm: PermissionService,
    user: dict,
    context: Context,
    *,
    may_change: bool,
    also_changed: list[str] | None = None,
) -> StoreTurnsResponse:
    status = await turn_store.store_turns_status(
        db,
        context,
        can_change_role=may_change,
        web_session=turn_store.is_web_session(user),
        can_turn_off=await _may_turn_off(perm, user, context.id),
    )
    return StoreTurnsResponse(**status, also_changed=also_changed or [])


@router.get("/{context_id}/store-turns", response_model=StoreTurnsResponse)
async def get_store_turns(
    context_id: UUID,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
) -> StoreTurnsResponse:
    """Read the context's ``store_turns`` setting, its retention period, the
    count of stored turns and the notice (read access to the context).

    ``can_change`` / ``disabled_reason`` say whether this caller could turn it
    on now (read without locks; the ``PUT`` decides again). An API key or an
    OAuth access token that could otherwise turn it on reads
    ``disabled_reason`` ``web_session``: a person turns it on in the web UI.
    """
    perm = PermissionService(db)
    context, _ = await perm.check_context_access(
        user["user_id"],
        context_id,
        required_role=ContextRole.VIEWER,
        capacity=CapacityPolicy.ALLOWED,
        key_workspace_id=user.get("api_key_workspace_id"),
    )
    may_change = await _may_change(perm, user, context_id)
    return await _response(db, perm, user, context, may_change=may_change)


@router.put("/{context_id}/store-turns", response_model=StoreTurnsResponse)
async def update_store_turns(
    context_id: UUID,
    body: StoreTurnsUpdate,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
) -> StoreTurnsResponse:
    """Turn ``store_turns`` on or off, or set the context's retention period.

    The context owner or a workspace owner/admin, with a user credential (an
    agent credential is refused). A body that only turns it off
    (``{"enabled": false}``) is also accepted from the person whose private
    context it is when their workspace role is viewer, and while the
    workspace is over its capacity. Turning it on needs a web session (an API
    key or an OAuth access token is refused) and: the context is private, not
    public, has no resource id, is not a connector target, has no live share
    key, the deployment stores turns and runs the user-fact mark (for this
    plan, where gated) and the context's ``user_fact_mark`` is ``auto``; then
    ``ack`` must equal the notice's version. Turning it on also turns the
    context's ``user_facts_lane`` on (``also_changed``). Turning it off deletes
    nothing. Sending the stored value is not a change.

    Raises:
        403 AUTH-101: not the owner, an agent credential, or turning it on
            without a web session.
        403 FEAT-001: the deployment or the plan does not allow it.
        409 RES-002: ``reason`` ``store_turns_private_only``,
            ``store_turns_share_key``, ``store_turns_mark_off`` or
            ``store_turns_notice_required`` (with ``notice`` and ``notice_version``).
    """
    user_id = user["user_id"]
    perm = PermissionService(db)
    fields = body.model_fields_set
    # #3104: withdrawal always works: a body that only turns it off is not
    # refused by the capacity lock, and the person whose private context it
    # is may send it whatever their workspace role.
    turn_off_only = (
        "enabled" in fields and body.enabled is False and "turn_retention_days" not in fields
    )
    if turn_off_only:
        authorised = await _authorize_turn_off(perm, user, context_id)
    else:
        try:
            authorised = await perm.check_context_owner(
                user_id,
                context_id,
                capacity=CapacityPolicy.BLOCKED,
                key_workspace_id=user.get("api_key_workspace_id"),
            )
        except AuthorizationError as exc:
            raise AuthorizationError(
                turn_store.OWNER_ONLY_MESSAGE, reason="store_turns_owner_only"
            ) from exc
    # The creator the check saw; the change is refused under its locks when
    # the context was handed over since.
    authorised_creator = authorised.created_by
    turn_store.require_user_credential()
    web_session = turn_store.is_web_session(user)
    via: turn_store.Via = "web" if web_session else "api"

    also_changed: list[str] = []
    if "enabled" in fields and body.enabled is not None:
        result = await turn_store.set_store_turns(
            db,
            context_id,
            user_id=user_id,
            enabled=body.enabled,
            ack=body.ack,
            via=via,
            authorised_creator=authorised_creator,
            web_session=web_session,
        )
        if result.notice_required:
            await db.rollback()
            context = await db.get(Context, context_id)
            raise ConflictError(
                "Show the notice to the user and send its version as ack.",
                reason=turn_store.REASON_NOTICE_REQUIRED,
                notice_version=turn_store.TURN_NOTICE_VERSION,
                notice=turn_store.notice_for(context),
            )
        if result.lane_turned_on:
            also_changed.append("user_facts_lane")
    if "turn_retention_days" in fields:
        await turn_store.set_turn_retention_days(
            db, context_id, user_id=user_id, days=body.turn_retention_days, via=via
        )
    await db.commit()
    context = await db.get(Context, context_id, populate_existing=True)
    assert context is not None
    may_change = True if not turn_off_only else await _may_change(perm, user, context_id)
    return await _response(
        db, perm, user, context, may_change=may_change, also_changed=also_changed
    )
