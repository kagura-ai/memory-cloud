"""Share-key routes — context-scoped, read-only, TTL-bounded share keys (#1027).

Two surfaces, deliberately separated so the security model is structural:

- ``router`` (``/config/share-keys``) — management, **session-authenticated**.
  Mint / list / revoke. Minting requires the caller to OWN the bound context.
- ``recall_router`` (``/share``) — the single **share-key-authenticated** read
  surface. A share key is honored here and nowhere else; every other endpoint
  authenticates against ``api_keys`` and rejects a share key outright
  (fail-closed allow-list, not a verb deny-list).

Recall through a share key is confined to the bound context: the bound context
is forced as the recall context, and a client-supplied ``context_id`` that
differs is rejected (mirrors ``_resolve_public_attribution``'s
BOUND_SCOPE_VIOLATION, #963/#150 non-regression).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import SessionUser, ShareKeyUser
from auth.share_keys import ShareKeyManager
from auth.workspace_roles import ContextRole
from db.base import get_db
from models.api_base import TZAwareBaseModel
from models.auth import ShareKey
from models.schemas import RecallRequest, RecallResponse
from services.agent_state_service import AgentStateService
from services.capacity_lock import CapacityPolicy, ensure_context_not_capacity_locked
from services.memory_service import MemoryService
from services.permission_service import PermissionService
from services.workspace_kind import assert_standard_workspace
from utils.auth_helpers import get_user_id
from utils.datetime import utcnow
from utils.exceptions import (
    AuthorizationError,
    BadRequestError,
    FeatureNotAvailableError,
    NotFoundException,
    ValidationError,
)
from utils.logger import get_logger
from utils.public_id import PublicIdPrefix, ShareKeyPublicId, public_id_pattern
from utils.recall_order import date_ordered

logger = get_logger(__name__)

# Session-authenticated management surface.
router = APIRouter(prefix="/config/share-keys", tags=["share-keys"])
# Share-key-authenticated read surface (the ONLY place a share key is honored).
recall_router = APIRouter(prefix="/share", tags=["share-keys"])


# ============================================================================
# Dependency Injection
# ============================================================================


async def get_share_key_manager(db: AsyncSession = Depends(get_db)) -> ShareKeyManager:
    """Get a ShareKeyManager bound to the request session."""
    return ShareKeyManager(db)


async def get_memory_service(db: AsyncSession = Depends(get_db)) -> MemoryService:
    """Get a MemoryService bound to the request session."""
    return MemoryService(db)


async def get_agent_state_service(db: AsyncSession = Depends(get_db)) -> AgentStateService:
    """Get an AgentStateService bound to the request session."""
    return AgentStateService(db)


# ============================================================================
# Pydantic Models
# ============================================================================


class ShareKeyCreate(BaseModel):
    """Request to mint a share key bound to one owned context."""

    name: str = Field(..., min_length=1, max_length=100, description="Friendly name")
    context_id: UUID = Field(
        ..., description="The single context to confine the key to (must be owned)"
    )
    ttl_days: int | None = Field(
        None,
        ge=1,
        le=3650,
        description="Requested lifetime in days. Clamped server-side to a 30-day ceiling; omit for the 30-day default.",
    )


class ShareKeyResponse(TZAwareBaseModel):
    """Share-key metadata (never includes the secret)."""

    id: str = Field(
        ...,
        description="Public id of the share key (`skey_` + 22 base62 characters)",
        pattern=public_id_pattern(PublicIdPrefix.SHARE_KEY),
    )
    key_prefix: str = Field(..., description="First 16 characters of the key (display only)")
    name: str = Field(..., description="Friendly name")
    user_id: str = Field(..., description="Minting owner")
    context_id: UUID = Field(..., description="The single context this key is confined to")
    scope: str = Field(..., description="Always 'memory:read'")
    created_at: datetime = Field(..., description="Creation timestamp")
    last_used_at: datetime | None = Field(None, description="Last usage timestamp")
    revoked_at: datetime | None = Field(None, description="Revocation timestamp")
    expires_at: datetime = Field(..., description="Expiry timestamp (always set)")
    status: Literal["active", "revoked", "expired"] = Field(..., description="Current status")

    model_config = {"from_attributes": True}


class ShareKeyCreateResponse(ShareKeyResponse):
    """Mint response — includes the plaintext key ONCE."""

    share_key: str = Field(
        ..., description="Plaintext share key (ONLY shown once — must be saved by the client)"
    )


# ============================================================================
# Helpers
# ============================================================================


def _determine_status(
    revoked_at: datetime | None, expires_at: datetime
) -> Literal["active", "revoked", "expired"]:
    """Derive display status. Revoked wins over expired."""
    if revoked_at:
        return "revoked"
    if utcnow() > expires_at:
        return "expired"
    return "active"


def _format_key_response(key: ShareKey) -> ShareKeyResponse:
    """Format a ShareKey row into a ShareKeyResponse."""
    return ShareKeyResponse(
        id=key.public_id,
        key_prefix=key.key_prefix,
        name=key.name,
        user_id=key.user_id,
        context_id=key.context_id,
        scope=key.scope,
        created_at=key.created_at,
        last_used_at=key.last_used_at,
        revoked_at=key.revoked_at,
        expires_at=key.expires_at,
        status=_determine_status(key.revoked_at, key.expires_at),
    )


# ============================================================================
# Management routes (session-authenticated)
# ============================================================================


@router.post("", response_model=ShareKeyCreateResponse, status_code=status.HTTP_201_CREATED)
async def create_share_key(
    data: ShareKeyCreate,
    user: SessionUser,
    manager: ShareKeyManager = Depends(get_share_key_manager),
    db: AsyncSession = Depends(get_db),
) -> ShareKeyCreateResponse:
    """Mint a read-only, TTL-bounded share key for one owned context (#1027).

    The caller must OWN ``context_id`` — enforced via
    ``check_context_access(..., OWNER)``, which raises a uniform 404 if the
    context does not exist or the caller cannot reach it, and 403 if the
    caller reaches it without owner rights. This prevents minting a share
    key for a context the user cannot administer. Sleep's lane picks in the
    context are taken back in the same transaction (#3245): a context a live
    share key reads is not private to its creator for the lane jobs. While
    a Sleep run of the context holds picks or picked rows it has not
    committed, the answer is 409 with ``Retry-After`` and no key is minted
    (nothing waits: the request holds the workspace row).
    """
    user_id = get_user_id(user)

    # Ownership gate — must be able to OWNER-access the bound context.
    perm = PermissionService(db)
    context, _role = await perm.check_context_access(
        user_id, data.context_id, required_role=ContextRole.OWNER, capacity=CapacityPolicy.ALLOWED
    )
    # #3396: no share key for a context in a workspace of a host profile. Read
    # by id, before the turn guard takes the workspace row lock.
    await assert_standard_workspace(db, context.workspace_id, action="share_key_create")
    # #3091: no share key for a context that stores conversation turns or
    # still holds stored turns. The key row is inserted and committed under
    # the workspace row lock this guard takes, so a concurrent turn-on either
    # sees the key or committed before this read.
    from services.turn_store import refuse_if_turns

    await refuse_if_turns(db, data.context_id)

    try:
        share_key, created = await manager.create_key(
            name=data.name,
            user_id=user_id,
            context_id=data.context_id,
            ttl_days=data.ttl_days,
        )
    except ValueError as e:
        raise BadRequestError(str(e)) from e
    # #3245: the key's holder reads the context, so it is no longer private
    # to its creator for Sleep's lane jobs: their picks go back in this
    # transaction, as when a context is made shared. A Sleep run that holds
    # uncommitted picks answers 409 (no wait); one that picks later reads
    # the key.
    from services import lane_picks

    await lane_picks.withdraw(db, data.context_id, cause=lane_picks.CAUSE_NOT_PRIVATE)

    await db.commit()
    response_data = _format_key_response(created)
    return ShareKeyCreateResponse(**response_data.model_dump(), share_key=share_key)


@router.get("", response_model=list[ShareKeyResponse])
async def list_share_keys(
    user: SessionUser,
    manager: ShareKeyManager = Depends(get_share_key_manager),
    db: AsyncSession = Depends(get_db),
    context_id: UUID | None = Query(
        None,
        description=(
            "List every share key bound to this context, whoever created it. Needs "
            "OWNER-level access to the context, the rule minting applies: on a shared "
            "context the workspace owner or an admin, or a member holding the context's "
            "owner role whose access list reaches it; on a private context only its "
            "creator (or an account linked to the creator). Without it: the caller's "
            "own keys."
        ),
    ),
) -> list[ShareKeyResponse]:
    """List share keys, newest first.

    Without ``context_id``: the current user's share keys. With it (#2930,
    experimental): every share key bound to that context, all creators
    (``user_id`` names each one), decided like minting
    (``check_context_access`` with the context OWNER role): a caller who
    cannot reach the context, has too low a role or has no plan seat gets the
    context routes' uniform 404; a caller who passed that decision on a
    slot-suspended workspace gets 403 ``SLOT-001``.
    """
    user_id = get_user_id(user)
    if context_id is None:
        keys = await manager.list_keys(user_id=user_id)
    else:
        try:
            await PermissionService(db).check_context_access(
                user_id,
                context_id,
                required_role=ContextRole.OWNER,
                capacity=CapacityPolicy.ALLOWED,
            )
        except (AuthorizationError, FeatureNotAvailableError):
            raise NotFoundException("Context") from None
        keys = await manager.list_context_keys(context_id)
    return [_format_key_response(k) for k in keys]


@router.post("/{key_id}/revoke", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def revoke_share_key(
    key_id: ShareKeyPublicId,
    user: SessionUser,
    manager: ShareKeyManager = Depends(get_share_key_manager),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Revoke a share key (soft delete).

    Allowed for the key's creator and (#2930) for a caller with OWNER-level
    access to the key's bound context, the rule minting applies: on a shared
    context the workspace owner or an admin, or a member holding the context's
    owner role whose access list reaches it; on a private context only its
    creator (or an account linked to the creator). Revoking is never blocked
    by a slot suspension. An unknown id, an already revoked key and a key the
    caller may not revoke all answer the same 404. The operation record names
    the caller as actor and the creator as subject.
    """
    user_id = get_user_id(user)
    revoked = await manager.revoke_key(public_id=key_id, user_id=user_id)
    if not revoked:
        raise NotFoundException("Share key")
    await db.commit()


# ============================================================================
# Read surface (share-key-authenticated) — the ONLY place a share key works
# ============================================================================


@recall_router.post("/recall", response_model=RecallResponse, response_model_exclude_none=True)
async def share_recall(
    request: RecallRequest,
    principal: ShareKeyUser,
    memory_service: MemoryService = Depends(get_memory_service),
) -> RecallResponse:
    """Recall confined to the share key's bound context (#1027).

    The bound context (and its workspace) come from the verified share key —
    never from the request or the owner's current workspace. A client-supplied
    ``filters.context_id`` that differs from the bound context is rejected
    (BOUND_SCOPE_VIOLATION), and otherwise recall is forced to the bound
    context so cross-context read is structurally impossible (#963/#150).
    """
    bound_context_id: UUID = principal["share_key_context_id"]

    # Reject an attempt to point a share key at a different context. A
    # malformed context_id is a 422 (bad input), not a 403 (scope violation),
    # so callers get an accurate signal; a well-formed but different context is
    # the BOUND_SCOPE_VIOLATION 403.
    requested = request.filters.get("context_id") if request.filters else None
    if requested is not None:
        try:
            requested_uuid = requested if isinstance(requested, UUID) else UUID(str(requested))
        except (ValueError, TypeError) as e:
            raise ValidationError("Invalid context_id", field="context_id") from e
        if requested_uuid != bound_context_id:
            logger.warning(
                "share_key_bound_scope_violation",
                share_key_id=principal.get("share_key_id"),
                bound_context_id=str(bound_context_id),
            )
            raise AuthorizationError("Share key is bound to a different context")

    # #1941: a share-key reader is never a member of the owning workspace
    # (the principal carries the key creator's id), so a capacity lock is
    # refused in its redacted form — no counts, no cleanup page.
    await ensure_context_not_capacity_locked(memory_service.db, bound_context_id, outsider=True)

    # #2124: a share key reads summaries only, as before recall could carry
    # content — this surface has no reference(), and widening a share key's
    # read to Layer-3 text is a separate decision.
    request = request.model_copy(update={"full": 0})

    try:
        result = await memory_service.recall(
            request,
            user_id=principal["user_id"],
            current_context_id=bound_context_id,
            current_workspace_id=principal["current_workspace_id"],
            # #2508: the principal is the key's creator, and a share key never
            # writes: whether the creator could accept a suggestion is neither
            # the reader's to act on nor theirs to learn.
            supersede_acceptance=False,
        )
    except ValueError as e:
        raise ValidationError(str(e)) from e

    # #3004: the request model is shared with /memory/recall, so its order
    # option means the same here: the same rows, oldest first.
    if request.order == "date":
        return date_ordered(result)
    return result


# ============================================================================
# Session-state observation (share-key-authenticated, read-only) — Issue #1064
# ============================================================================


class SharedSessionState(TZAwareBaseModel):
    """One agent session-state entry, projected for read-only observation (#1064)."""

    key: str = Field(..., description="The agent-state key (e.g. a thread id)")
    status: str | None = Field(
        None, description="Extracted from value.status when the value is an object; else null"
    )
    awaiting_approval: bool = Field(
        ..., description="True when status == 'awaiting_approval' — surfaces operator-gated work"
    )
    updated_at: datetime = Field(
        ...,
        description=(
            "Checkpoint time of this entry — the consumer treats this as the *historical* "
            "read time (memory-cloud), not 'live now' (the cockpit is authoritative for now). "
            "Relates to #1047 staleness honesty."
        ),
    )
    value: Any = Field(..., description="The raw checkpointed run-state value")


class SharedSessionsResponse(TZAwareBaseModel):
    """The bound context's live agent session-state, for a status board (#1064)."""

    sessions: list[SharedSessionState] = Field(..., description="Live entries, most recent first")
    count: int = Field(..., ge=0, description="Number of live entries")
    as_of: datetime = Field(..., description="Server time this snapshot was read")


_AWAITING_APPROVAL = "awaiting_approval"


@recall_router.get("/sessions", response_model=SharedSessionsResponse)
async def share_sessions(
    principal: ShareKeyUser,
    agent_state_service: AgentStateService = Depends(get_agent_state_service),
) -> SharedSessionsResponse:
    """List the bound context's live agent session-state, read-only (#1064).

    A **read-only projection** of the #889/#906 agent session-state lane,
    driven by a #1027 share key and confined to the key's bound context — so an
    external, observe-only dashboard can render live agent status without
    holding a privileged credential and without the agent dialling out.

    Confinement and read-only-ness are structural (inherited from #1027): the
    context comes from the verified share key (never the request), and write /
    control verbs on the lane (`PUT`/`DELETE /contexts/{id}/state`) authenticate
    against `api_keys` — a share key is rejected there outright. Approvals stay
    on the cockpit/Slack operator path; this surface can only *observe*.
    """
    bound_context_id: UUID = principal["share_key_context_id"]
    # #1941: agent state is blocked while locked (MCP get_state is too);
    # redacted, as for share_recall.
    await ensure_context_not_capacity_locked(
        agent_state_service.db, bound_context_id, outsider=True
    )
    entries = await agent_state_service.list_state_detail(bound_context_id)

    sessions = []
    for e in entries:
        value = e["value"]
        status_val = value.get("status") if isinstance(value, dict) else None
        sessions.append(
            SharedSessionState(
                key=e["key"],
                status=status_val,
                awaiting_approval=(status_val == _AWAITING_APPROVAL),
                updated_at=e["updated_at"],
                value=value,
            )
        )

    return SharedSessionsResponse(sessions=sessions, count=len(sessions), as_of=utcnow())
