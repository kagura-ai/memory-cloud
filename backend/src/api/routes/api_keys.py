"""API Key management routes.

Provides CRUD operations for API keys with role-based access control.
Issue #106: Refactored to use consolidated utilities
Issue #252: Session-only authentication (no API keys)
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.api_keys import (
    APIKeyManager,
    bound_key_owner_holds_context_workspace,
    key_owner_holds_workspace,
    lock_key_rotation,
)
from auth.connector_keys import CONNECTOR_KEY_REGENERATE_MESSAGE, reject_reserved_key_name
from auth.dependencies import SessionUser, get_current_user
from db.base import get_db
from models.api_base import TZAwareBaseModel
from models.auth import APIKey, Context
from services.audit_rows import add_personal_key_row
from services.credential_default_context import default_context_names, readable_context
from services.memory_source import carry_api_key_source
from services.security_notification_service import (
    SecurityEvent,
    schedule_security_notification,
)
from services.workspace_slot_gate import ensure_slot_active
from services.workspace_slots import workspace_slots_enforced
from utils import db_transaction, get_user_id
from utils.datetime import utcnow
from utils.exceptions import (
    BadRequestError,
    NotFoundException,
    ValidationError,
    WorkspaceKindRestrictedError,
    WorkspaceSlotSuspendedError,
)
from utils.logger import get_logger
from utils.public_id import APIKeyPublicId, PublicIdPrefix, public_id_pattern

logger = get_logger(__name__)

router = APIRouter(prefix="/config/api-keys", tags=["api-keys"])


# ============================================================================
# Dependency Injection
# ============================================================================


async def get_api_key_manager(db: AsyncSession = Depends(get_db)) -> APIKeyManager:
    """Get APIKeyManager instance.

    Args:
        db: Database session

    Returns:
        APIKeyManager instance
    """
    return APIKeyManager(db)


# ============================================================================
# Pydantic Models
# ============================================================================


async def _key_workspace_held(db: AsyncSession, key: APIKey, *, live_context: bool = False) -> bool:
    """Whether the key's owner holds the key's workspace (#2928).

    A workspace-scoped key needs the condition key verification applies: a
    live workspace its owner owns or has a membership row in. A public-bound
    key needs the same of the workspace of its bound context, the condition
    the REST public search applies, and with ``live_context`` a bound context
    that is not soft-deleted (a rotation re-mints the binding). True for a
    global key.
    """
    if key.workspace_id is not None:
        return await key_owner_holds_workspace(
            db, user_id=key.user_id, workspace_id=key.workspace_id
        )
    if key.bound_context_id is not None:
        return await bound_key_owner_holds_context_workspace(
            db, user_id=key.user_id, context_id=key.bound_context_id, live_context=live_context
        )
    return True


async def _bound_context_locked(db: AsyncSession, key: APIKey) -> bool:
    """Lock a public-bound key's context ``FOR KEY SHARE``; True for any other key.

    Lock order: the bound context before the key, the order user deletion
    takes (the doomed contexts, then the keys bound to them). ``FOR KEY
    SHARE`` is the lock the replacement's foreign key takes anyway: it waits
    on a hard delete of the context, not on an edit of it, and a soft delete
    is such an edit. False when the context is gone after that wait, or was
    already soft-deleted when the statement started: ``deleted_at`` is read
    as committed at statement start, so a soft delete still in flight is not
    seen.
    """
    if key.bound_context_id is None:
        return True
    locked = await db.execute(
        select(Context.id)
        .where(Context.id == key.bound_context_id, Context.deleted_at.is_(None))
        .with_for_update(read=True, key_share=True)
    )
    return locked.scalar_one_or_none() is not None


async def _key_locked_for_rotation(db: AsyncSession, key: APIKey) -> APIKey | None:
    """Lock the key ``FOR UPDATE`` and return it as committed now (#3058).

    The rotation decides on the key only from this read: a second rotation of
    the same key waits here for the first one's commit and then sees the key
    revoked (the route's 400), so exactly one replacement is minted. None when
    the key was deleted in the meantime (the route's 404).

    Lock order: every row the replacement's foreign keys reference is locked
    before the key, so no lock is taken on a parent row while the key is held.
    The owner's ``users`` row, the workspace row and the bound context are
    locked by the caller (``lock_key_rotation``, ``_bound_context_locked``);
    here the key's agent and its MCP default context, ``FOR KEY SHARE`` (the
    lock the insert takes anyway). Deleting an agent or a context locks that
    row first and reaches the keys in the ``ON DELETE`` actions, the same
    order. ``agent_id`` never changes; the default context can be edited
    between the two reads, and a different one in the locked read is then
    locked after the key.
    """
    from models.agent import Agent

    default_context_id = key.default_context_id
    if key.agent_id is not None:
        await db.execute(
            select(Agent.id)
            .where(Agent.id == key.agent_id)
            .with_for_update(read=True, key_share=True)
        )
    if default_context_id is not None:
        await _lock_context_key_share(db, default_context_id)
    locked = (
        await db.execute(
            select(APIKey)
            .where(APIKey.id == key.id, APIKey.user_id == key.user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if (
        locked is not None
        and locked.default_context_id is not None
        and locked.default_context_id != default_context_id
    ):
        await _lock_context_key_share(db, locked.default_context_id)
    return locked


async def _lock_context_key_share(db: AsyncSession, context_id: UUID) -> None:
    await db.execute(
        select(Context.id)
        .where(Context.id == context_id)
        .with_for_update(read=True, key_share=True)
    )


def _record_workspace_key(db: AsyncSession, key: APIKey, actor: str, operation: str) -> None:
    from services.operation_history_writer import record_operation

    record_operation(
        db,
        operation=operation,
        actor_user_id=actor,
        subject_user_id=key.user_id,
        workspace_id=key.workspace_id,
        context_id=key.bound_context_id,
        target_id=key.public_id,
        event_key=f"api-key:{key.public_id}:{operation}",
    )


class APIKeyCreate(BaseModel):
    """Request model for creating an API key."""

    name: str = Field(
        ..., min_length=1, max_length=100, description="Friendly name for the API key"
    )

    # #1944: the ``connector:{id}`` prefix is reserved for connector keys (#1952).
    _name_not_reserved = field_validator("name")(reject_reserved_key_name)

    # Issue #1537: omitted → server default (365 days); 0 → never expires
    # (explicit opt-in — a key cannot end up without an expiry by accident).
    expires_days: int | None = Field(
        None,
        ge=0,
        le=3650,
        description=(
            "Expiration in days (1-3650). Omit for the server default (365 days); "
            "0 opts in to a key that never expires."
        ),
    )

    # #2129: the key's MCP default context. Must be a context the user can
    # read now; 404 otherwise (uniform, like every context read).
    default_context_id: UUID | None = Field(
        None,
        description=(
            "MCP default context of the key: a context-scoped tool called without "
            "context_id runs in it (?context= on the URL wins). Omit for none."
        ),
    )


class APIKeyUpdate(BaseModel):
    """Request model for ``PATCH /config/api-keys/{key_id}`` (#2129)."""

    default_context_id: UUID | None = Field(
        ...,
        description="The key's MCP default context; null clears it.",
    )


class DailyStats(BaseModel):
    """Daily usage statistics."""

    date: str = Field(..., description="Date in ISO format (YYYY-MM-DD)")
    count: int = Field(..., ge=0, description="Number of requests on this date")


class APIKeyStats(BaseModel):
    """API key usage statistics."""

    total_requests: int = Field(..., ge=0, description="Total requests in period")
    daily_stats: list[DailyStats] = Field(..., description="Daily breakdown")
    period_start: str = Field(..., description="Start date of statistics period")
    period_end: str = Field(..., description="End date of statistics period")


class APIKeyResponse(TZAwareBaseModel):
    """Response model for API key metadata."""

    id: str = Field(
        ...,
        description="Public id of the key (`akey_` + 22 base62 characters)",
        pattern=public_id_pattern(PublicIdPrefix.API_KEY),
    )
    key_prefix: str = Field(..., description="First 16 characters of key (for display)")
    name: str = Field(..., description="Friendly name")
    user_id: str = Field(..., description="Owner user ID")
    created_at: datetime = Field(..., description="Creation timestamp")
    last_used_at: datetime | None = Field(None, description="Last usage timestamp")
    revoked_at: datetime | None = Field(None, description="Revocation timestamp")
    expires_at: datetime | None = Field(None, description="Expiration timestamp")
    status: Literal["active", "revoked", "expired"] = Field(..., description="Current status")
    default_context_id: UUID | None = Field(
        None, description="The key's MCP default context (#2129); null when none."
    )
    default_context_name: str | None = Field(
        None,
        description=(
            "Name of the default context; null when none is set or the context is "
            "no longer readable by the key's owner."
        ),
    )
    connector_id: UUID | None = Field(
        None,
        description=(
            "The connector this key is the shared write key of (#1952); null for "
            "an ordinary key. Classify connector keys by this, not by the name (#2299)."
        ),
    )
    issued_by_other: bool = Field(
        False,
        description=(
            "The key was issued by an account other than its holder (a workspace owner "
            "provisioned it). It acts as the holder but never reaches the holder's "
            "private contexts."
        ),
    )

    model_config = {"from_attributes": True}


class APIKeyCreateResponse(APIKeyResponse):
    """Response model for API key creation (includes plaintext key)."""

    api_key: str = Field(
        ...,
        description="Plaintext API key (ONLY shown once - must be saved by client)",
    )


# ============================================================================
# Helper Functions
# ============================================================================


def _determine_status(
    revoked_at: datetime | None, expires_at: datetime | None
) -> Literal["active", "revoked", "expired"]:
    """Determine API key status.

    Args:
        revoked_at: Revocation timestamp
        expires_at: Expiration timestamp

    Returns:
        Status string: "active", "revoked", or "expired"
    """
    if revoked_at:
        return "revoked"

    if expires_at:
        if utcnow() > expires_at:
            return "expired"

    return "active"


def _format_key_response(key: APIKey, default_context_name: str | None = None) -> APIKeyResponse:
    """Format APIKey object into APIKeyResponse.

    Args:
        key: APIKey ORM object
        default_context_name: The readable name of ``key.default_context_id``
            (``default_context_names``), ``None`` when unset or unreadable.

    Returns:
        Formatted APIKeyResponse model
    """
    status = _determine_status(key.revoked_at, key.expires_at)

    return APIKeyResponse(
        id=key.public_id,
        key_prefix=key.key_prefix,
        name=key.name,
        user_id=key.user_id,
        created_at=key.created_at,
        last_used_at=key.last_used_at,
        revoked_at=key.revoked_at,
        expires_at=key.expires_at,
        status=status,
        default_context_id=key.default_context_id,
        default_context_name=default_context_name,
        connector_id=key.connector_id,
        issued_by_other=getattr(key, "issued_by_user_id", None) is not None,
    )


# ============================================================================
# Routes
# ============================================================================


@router.get("", response_model=list[APIKeyResponse])
async def list_api_keys(
    user: SessionUser,
    manager: APIKeyManager = Depends(get_api_key_manager),
) -> list[APIKeyResponse]:
    """List API keys for the current user.

    Issue #246: Returns all user's API keys (no context filtering).
    """
    try:
        user_id = get_user_id(user)
        # Issue #246: current_context_id removed
        # current_context_id = user.get("current_context_id")

        keys = await manager.list_keys(
            user_id=user_id,
        )
        names = await default_context_names(manager.db, user_id=user_id, keys=keys)
        return [_format_key_response(key, names.get(key.id)) for key in keys]
    except Exception as e:
        logger.error(f"Failed to list API keys: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve API keys",
        ) from e


@router.post("", response_model=APIKeyCreateResponse, status_code=status.HTTP_201_CREATED)
async def create_api_key(
    data: APIKeyCreate,
    request: Request,
    background_tasks: BackgroundTasks,
    user: SessionUser,
    manager: APIKeyManager = Depends(get_api_key_manager),
) -> APIKeyCreateResponse:
    """Create a new API key for the current user.

    Issue #246: Creates API key with context_id=None (no auto-assignment).
    Issue #1752: the owner is emailed a security notice once the key is
    committed (the key's name only, never its value).
    """
    user_id = get_user_id(user)
    # #2129: the default must be readable by the user now. This route mints
    # global keys (no workspace scope), so membership alone decides.
    default_context_name: str | None = None
    if data.default_context_id is not None:
        context = await readable_context(
            manager.db, user_id=user_id, context_id=data.default_context_id
        )
        if context is None:
            raise NotFoundException("Context")
        default_context_name = context.name

    try:
        # Issue #246: current_context_id removed
        # current_context_id = user.get("current_context_id")

        api_key, created_key = await manager.create_key(
            name=data.name,
            user_id=user_id,
            expires_days=data.expires_days,
            default_context_id=data.default_context_id,
        )
        # #3163: the key's audit row, committed with it.
        add_personal_key_row(manager.db, user, created_key)
        # Commit here rather than in get_db's teardown so the notice is only
        # scheduled for a key that exists.
        await manager.db.commit()
        schedule_security_notification(
            background_tasks,
            user_id=user_id,
            event=SecurityEvent.API_KEY_CREATED,
            request=request,
            key_name=created_key.name,
        )

        response_data = _format_key_response(created_key, default_context_name)
        return APIKeyCreateResponse(**response_data.model_dump(), api_key=api_key)

    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except (HTTPException, WorkspaceKindRestrictedError):
        raise
    except Exception as e:
        logger.error(f"Failed to create API key: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create API key",
        ) from e


@router.delete("/{key_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_api_key(
    key_id: APIKeyPublicId,
    user: SessionUser,
    manager: APIKeyManager = Depends(get_api_key_manager),
    db: AsyncSession = Depends(get_db),
):
    """Permanently delete an API key.

    Issue #112: Delete by ID directly to avoid ambiguity with duplicate names across contexts.

    WARNING: Hard delete. Use POST /{key_id}/revoke for soft delete.
    """
    try:
        user_id = get_user_id(user)

        # Delete by ID directly (Issue #112: avoids name ambiguity)
        result = await db.execute(
            select(APIKey).where(
                and_(
                    APIKey.public_id == key_id,
                    APIKey.user_id == user_id,  # Security: verify ownership
                )
            )
        )
        target_key = result.scalar_one_or_none()

        if not target_key:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="API key not found or not owned by you",
            )

        # #2928: one's own key is always deletable; the history record goes to
        # its workspace only while the owner holds it (like a global key, a
        # key whose owner does not is not recorded).
        if target_key.revoked_at is None and await _key_workspace_held(db, target_key):
            _record_workspace_key(db, target_key, user_id, "credential.revoked")
        await db.delete(target_key)
        await db.commit()

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to delete API key: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete API key",
        ) from e


@router.post("/{key_id}/revoke", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def revoke_api_key(
    key_id: APIKeyPublicId,
    user: SessionUser,
    manager: APIKeyManager = Depends(get_api_key_manager),
    db: AsyncSession = Depends(get_db),
):
    """Revoke an API key (soft delete, preserves audit trail).

    Issue #112: Revoke by ID directly to avoid ambiguity with duplicate names.
    """
    try:
        user_id = get_user_id(user)

        # Get key by ID (Issue #112: avoids name ambiguity)
        result = await db.execute(
            select(APIKey).where(
                and_(
                    APIKey.public_id == key_id,
                    APIKey.user_id == user_id,  # Security: verify ownership
                )
            )
        )
        target_key = result.scalar_one_or_none()

        if not target_key:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="API key not found or not owned by you",
            )

        # Revoke the key
        if target_key.revoked_at is not None:
            return
        # #2928: recorded into the key's workspace only while the owner holds it.
        if await _key_workspace_held(db, target_key):
            _record_workspace_key(db, target_key, user_id, "credential.revoked")
        target_key.revoked_at = utcnow()
        await db.commit()

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to revoke API key: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to revoke API key",
        ) from e


@router.patch("/{key_id}", response_model=APIKeyResponse)
async def update_api_key(
    key_id: APIKeyPublicId,
    data: APIKeyUpdate,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> APIKeyResponse:
    """Set or clear the key's MCP default context (#2129).

    The only field this route changes. A context-scoped MCP tool called with
    this key and without ``context_id`` runs in the default (``?context=``
    on the URL wins). The context must be readable by the key's owner now,
    within the key's workspace scope; otherwise 404 ``Context not found``
    (the same answer for a context that does not exist). Public-bound and
    agent-bound keys cannot carry one (422): an agent key's default is its
    agent's default binding.

    Raises:
        NotFoundException: The key is not the caller's, or the context is not
            readable (404).
        BadRequestError: The key is revoked (400).
        ValidationError: The key is public-bound, agent-bound or a connector's
            shared key (422).
    """
    user_id = get_user_id(user)
    target_key = (
        await db.execute(
            select(APIKey).where(
                and_(
                    APIKey.public_id == key_id,
                    APIKey.user_id == user_id,  # Security: verify ownership
                )
            )
        )
    ).scalar_one_or_none()
    if target_key is None:
        raise NotFoundException("API key")
    if target_key.revoked_at is not None:
        raise BadRequestError("Cannot change a revoked key", error_code="KEY-REVOKED")
    if data.default_context_id is not None and (
        target_key.bound_context_id is not None or target_key.agent_id is not None
    ):
        raise ValidationError(
            "A public-bound or agent-bound key cannot have a default context; "
            "an agent key uses its agent's default binding",
            field="default_context_id",
        )
    # A connector's shared key never applies one on MCP (its owner is not the
    # person behind the connector), so it cannot be set either
    # (ck_api_keys_connector_not_default, #1952).
    if data.default_context_id is not None and target_key.connector_id is not None:
        raise ValidationError(
            "A connector key cannot have a default context",
            field="default_context_id",
        )

    default_context_name: str | None = None
    if data.default_context_id is not None:
        context = await readable_context(
            db,
            user_id=user_id,
            context_id=data.default_context_id,
            key_workspace_id=target_key.workspace_id,
        )
        if context is None:
            raise NotFoundException("Context")
        default_context_name = context.name

    target_key.default_context_id = data.default_context_id
    await db.commit()
    logger.info(
        "api_key_default_context_changed",
        public_id=key_id,
        user_id=user_id,
        default_context_set=data.default_context_id is not None,
    )
    return _format_key_response(target_key, default_context_name)


@router.post("/{key_id}/regenerate", response_model=APIKeyCreateResponse)
async def regenerate_api_key(
    key_id: APIKeyPublicId,
    request: Request,
    background_tasks: BackgroundTasks,
    user: SessionUser,
    manager: APIKeyManager = Depends(get_api_key_manager),
    db: AsyncSession = Depends(get_db),
) -> APIKeyCreateResponse:
    """Regenerate an API key (revokes old key, creates new one with same name).

    Issue #169: Secret regeneration feature. Issue #1752: the owner is emailed
    a security notice after the commit. #2928: a workspace-scoped key needs its
    owner to hold the workspace, a public-bound key the workspace of its bound
    context (404 otherwise, as for a key that is not yours).

    WARNING: This immediately invalidates the old key. Update all applications.
    """
    try:
        user_id = get_user_id(user)

        # #2370 / #3052 (``lock_key_rotation``): the caller's users row, then
        # a workspace-scoped key's workspace row, before the key is read and
        # locked: the order of the deletions that sweep a user's keys and of
        # the workspace delete cascade. The key's workspace is read first,
        # without a lock (it never changes); a workspace gone after the wait
        # is the 404 below.
        key_workspace_id = await db.scalar(
            select(APIKey.workspace_id).where(
                and_(APIKey.public_id == key_id, APIKey.user_id == user_id)
            )
        )
        workspace_locked = await lock_key_rotation(
            db, key_owner=user_id, workspace_id=key_workspace_id
        )

        # Get existing key (its bindings; its state is read again, locked,
        # below).
        result = await db.execute(
            select(APIKey).where(
                and_(
                    APIKey.public_id == key_id,
                    APIKey.user_id == user_id,
                )
            )
        )
        old_key = result.scalar_one_or_none()

        # #2928: a workspace-scoped key is rotated only while its owner holds
        # the workspace, the condition key verification applies, and a bound
        # key only while its context is live, locked before the key is
        # revoked; otherwise the same 404, before anything is minted or
        # recorded. #3058: then the key itself, FOR UPDATE, after every row
        # the replacement references: a concurrent rotation of the same key
        # waits here and then sees it revoked (the 400 below).
        if (
            not workspace_locked
            or not old_key
            or not await _key_workspace_held(db, old_key, live_context=True)
            or not await _bound_context_locked(db, old_key)
            or not (old_key := await _key_locked_for_rotation(db, old_key))
        ):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="API key not found or not owned by you",
            )

        if old_key.revoked_at:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot regenerate a revoked key",
            )
        # #1952: the connector holds this key's secret; only its own rotation
        # can hand it the replacement.
        if old_key.connector_id is not None:
            raise HTTPException(status_code=422, detail=CONNECTOR_KEY_REGENERATE_MESSAGE)
        # #2918: a slot-suspended workspace issues no new secret (deleting the
        # key stays possible): the key's workspace, or for a public-bound key
        # the workspace of its bound context (read only in enforce).
        gated_workspace = old_key.workspace_id
        if (
            gated_workspace is None
            and old_key.bound_context_id is not None
            and workspace_slots_enforced()
        ):
            gated_workspace = await db.scalar(
                select(Context.workspace_id).where(Context.id == old_key.bound_context_id)
            )
        await ensure_slot_active(db, gated_workspace, user_id=user_id)

        # Store old key info. agent_id / bound_context_id are immutable
        # bindings — the replacement must keep them, otherwise regenerating an
        # agent-bound key silently drops its agent containment (and picks up
        # the longer workspace default instead of the agent one — #1537), and
        # a public-bound key turns into an unbound one.
        key_name = old_key.name
        key_workspace_id = old_key.workspace_id
        key_expires_at = old_key.expires_at
        key_agent_id = old_key.agent_id
        key_bound_context_id = old_key.bound_context_id
        # #2129: the MCP default is a setting of the key, not of its secret.
        key_default_context_id = old_key.default_context_id

        # Carry the remaining lifetime forward. A key that had no expiry (or
        # whose expiry already passed) leaves expires_days=None so the new key
        # gets the server default instead of inheriting "never" (#1537).
        expires_days = None
        if key_expires_at:
            remaining = key_expires_at - utcnow()
            if remaining.total_seconds() > 0:
                expires_days = max(1, remaining.days)

        # Revoke old key
        old_key.revoked_at = utcnow()
        await db.flush()

        # Create new key with same name.
        #
        # #1551 (block-new-only): the ``public_contexts`` create gate is
        # intentionally NOT applied here. Rotation replaces an existing bound
        # key — the old row is revoked above, ``bound_context_id`` is copied
        # from it (there is no request body that could bind an unbound key or
        # re-point it at another context), and ``create_key`` re-verifies the
        # context is still public — so the number of bound keys never grows.
        # That is the "may serve" side of the rule: a workspace that left XL
        # keeps rotating the keys it already has.
        new_api_key, new_key = await manager.create_key(
            name=key_name,
            user_id=user_id,
            expires_days=expires_days,
            workspace_id=key_workspace_id,
            bound_context_id=key_bound_context_id,
            agent_id=key_agent_id,
            default_context_id=key_default_context_id,
        )

        # #3346: the same client under a new secret stays one creation source.
        await carry_api_key_source(db, old_key.public_id, new_key.public_id)
        _record_workspace_key(db, old_key, user_id, "credential.revoked")
        _record_workspace_key(db, new_key, user_id, "credential.issued")
        # #3163: the rotation's audit row, committed with it.
        add_personal_key_row(db, user, new_key, replaced=old_key)
        await db.commit()
        schedule_security_notification(
            background_tasks,
            user_id=user_id,
            event=SecurityEvent.API_KEY_REGENERATED,
            request=request,
            key_name=key_name,
        )

        logger.info(
            "api_key_regenerated",
            old_key_id=old_key.id,
            old_public_id=key_id,
            new_key_id=new_key.id,
            new_public_id=new_key.public_id,
            user_id=user_id,
        )

        names = await default_context_names(db, user_id=user_id, keys=[new_key])
        response_data = _format_key_response(new_key, names.get(new_key.id))
        return APIKeyCreateResponse(**response_data.model_dump(), api_key=new_api_key)

    except ValueError as e:
        # create_key re-validates the carried bindings (agent must still be
        # active, bound context still public) — surface that as a client
        # error like the create route does, not a 500.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except (HTTPException, WorkspaceKindRestrictedError, WorkspaceSlotSuspendedError):
        raise
    except Exception as e:
        logger.error(f"Failed to regenerate API key: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to regenerate API key",
        ) from e


@router.get("/{key_id}/stats", response_model=APIKeyStats)
async def get_api_key_stats(
    key_id: APIKeyPublicId,
    user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    days: int = Query(30, ge=1, le=365),
):
    """Get API key usage statistics."""
    user_id = get_user_id(user)

    async with db_transaction(db, "get_api_key_stats", "Failed to retrieve API key statistics"):
        result = await db.execute(
            select(APIKey).where(APIKey.public_id == key_id, APIKey.user_id == user_id)
        )
        api_key = result.scalar_one_or_none()

        if not api_key:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="API key not found or not owned by you",
            )

        # Calculate period
        now = utcnow()
        period_start = now - timedelta(days=days)

        # Generate daily stats (placeholder - TODO: actual usage tracking)
        daily_stats = []
        current_date = period_start.date()
        end_date = now.date()

        while current_date <= end_date:
            daily_stats.append({"date": current_date.isoformat(), "count": 0})
            current_date += timedelta(days=1)

        logger.info("api_key_stats_retrieved", key_id=api_key.id, public_id=key_id, days=days)

        return APIKeyStats(
            total_requests=0,
            daily_stats=daily_stats,
            period_start=period_start.date().isoformat(),
            period_end=end_date.isoformat(),
        )
