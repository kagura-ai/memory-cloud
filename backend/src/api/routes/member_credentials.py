"""Member Credentials API Routes.

Migration 034: Member-scoped API Keys and OAuth Apps with Zero-knowledge visibility.
Issue #252: Session-only authentication (no API keys)

Endpoints:
- GET /workspaces/{workspace_id}/members/{user_id}/credentials
- POST /workspaces/{workspace_id}/members/{user_id}/credentials/api-key/hide
- POST /workspaces/{workspace_id}/members/{user_id}/credentials/api-key/regenerate
  (your own key: a new key; another member's key: revoked, no key returned)
- DELETE /workspaces/{workspace_id}/members/{user_id}/credentials/api-key
- Similar for OAuth apps

Every route requires the caller to hold a membership row (any role, the
owner's included) in the workspace of the path (#2928): a session caller
through ``_require_path_workspace_member``, an API-key owner through
``authorize_workspace_management``.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Query, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from auth.api_keys import APIKeyManager, apply_zero_knowledge_hide, lock_key_rotation
from auth.connector_keys import CONNECTOR_KEY_REGENERATE_MESSAGE
from auth.dependencies import APIKeyOrSessionUser, SessionUser
from auth.programmatic_workspace_auth import (
    audit_programmatic_workspace_action,
    audit_workspace_action,
    authorize_workspace_management,
    is_api_key_principal,
    is_oauth_principal,
    is_session_principal,
)
from auth.workspace_roles import WorkspaceRole
from db.base import get_db
from models.schemas import (
    CreateAPIKeyRequest,
    MemberAPIKeyResponse,
    MemberCredentialsResponse,
    RegenerateAPIKeyResponse,
    RegenerateOAuthSecretResponse,
)
from services.audit_rows import add_personal_key_row
from services.credential_default_context import readable_context
from services.member_credentials_service import MemberCredentialsService
from services.memory_source import carry_api_key_source
from services.permission_service import PermissionService
from services.security_notification_service import (
    SecurityEvent,
    schedule_security_notification,
)
from services.workspace_slot_gate import SlotPolicy, ensure_slot_active
from utils.datetime import to_utc_iso, utcnow
from utils.exceptions import (
    AuthorizationError,
    BadRequestError,
    FeatureNotAvailableError,
    NotFoundException,
    ValidationError,
    WorkspaceSlotSuspendedError,
)
from utils.logger import get_logger
from utils.public_id import APIKeyPublicId, PublicIdPrefix, public_id_pattern
from utils.query_bounds import NO_NUL_PATTERN

logger = get_logger(__name__)

router = APIRouter(
    prefix="/api/v1/workspaces/{workspace_id}/members",
    tags=["member-credentials"],
)

# The member's account id in the path; no stored id holds a NUL.
MemberUserId = Annotated[str, Path(pattern=NO_NUL_PATTERN)]


# ============================================================================
# Helper Functions
# ============================================================================


def _reject_oauth(user: dict, action: str) -> None:
    """Reject an OAuth bearer principal on the credential surface (#1165).

    Every ``kagura auth login`` device token carries ``memory:read
    memory:write``, so accepting OAuth here would silently turn every user's
    MCP token into a credential-management credential. One helper keeps the
    policy message consistent across the three credential endpoints. The
    message says "access tokens", not "bearer": both SDKs drop any server
    message containing that word, which hid this refusal (#1693).
    """
    if is_oauth_principal(user):
        raise AuthorizationError(
            message=f"OAuth access tokens cannot {action}. Use a workspace-owner API key."
        )


async def _require_path_workspace_member(db: AsyncSession, user: dict, workspace_id: UUID) -> None:
    """Require the session caller to hold a membership row in the path workspace.

    Any role, the owner's included: an owner whose membership row is missing
    is refused here, as on the workspace switch and the usage readouts. Every
    session route of this router runs it before anything else it does
    (#2928): before a lookup, a write or an operation-history record. A caller
    without a row gets the uniform ``AUTH-101`` refusal the workspace routes
    give, the same body whether the workspace exists or not. Membership only,
    not the seat on the plan: a member without a seat still hides, rotates and
    deletes their own credentials.

    Membership only, also for a slot-suspended workspace (#2918): each route
    runs the slot gate itself after its own authorization, and a revoke route
    with the ``REVOCATION`` policy, so revoking stays possible.

    Raises:
        AuthorizationError: 403 for a non-member or a deleted or unknown workspace.
    """
    await PermissionService(db).check_workspace_access(
        user.get("user_id"),
        workspace_id,
        required_role=WorkspaceRole.VIEWER,
        require_seat=False,
        slot=None,
    )


def _minted_key_response(
    new_key,
    plaintext_key: str,
    *,
    is_visible: bool,
    visibility_expires_at: str | None,
    last_used_at: str | None,
    default_context_name: str | None = None,
) -> dict:
    """Build the one-time ``MemberAPIKeyResponse`` dict for a freshly minted key.

    Shared by the owner-provisioned mint (force-hidden: not visible) and the
    session self-mint (visible for its auto-hide window) — the two differ only
    in ``is_visible`` / ``visibility_expires_at`` / ``last_used_at``.
    ``default_context_name`` is the name read when the default was checked
    (#2188); ``None`` when no default was set.
    """
    return {
        "id": new_key.public_id,
        "name": new_key.name,
        "key_prefix": new_key.key_prefix,
        "plaintext_key": plaintext_key,  # shown once
        "is_visible": is_visible,
        "visibility_expires_at": visibility_expires_at,
        "created_at": to_utc_iso(new_key.created_at),
        "last_used_at": last_used_at,
        "revoked_at": None,
        "expires_at": to_utc_iso(new_key.expires_at),  # #1165: owner-set expiry
        "bound_context_id": (str(new_key.bound_context_id) if new_key.bound_context_id else None),
        # #2188: the MCP default context and the agent-bound marker.
        "default_context_id": (
            str(new_key.default_context_id) if new_key.default_context_id else None
        ),
        "default_context_name": default_context_name,
        "agent_id": str(new_key.agent_id) if new_key.agent_id else None,
        # #2299: member mints never link a connector; kept for the shape.
        "connector_id": str(new_key.connector_id) if new_key.connector_id else None,
        # Issued by someone other than its holder: never reaches the holder's
        # private contexts.
        "issued_by_other": getattr(new_key, "issued_by_user_id", None) is not None,
    }


async def check_permission(
    service: MemberCredentialsService,
    requester_id: str,
    workspace_id: UUID,
    target_user_id: str,
    action: str,
) -> None:
    """Check permission and raise HTTPException if not allowed.

    Args:
        service: MemberCredentialsService instance
        requester_id: Requesting user ID
        workspace_id: Workspace ID
        target_user_id: Target user ID
        action: Action to perform

    Raises:
        HTTPException: 403 if not authorized
    """
    can_perform = await service.check_can_manage(
        requester_id=requester_id,
        workspace_id=workspace_id,
        target_user_id=target_user_id,
        action=action,
    )

    if not can_perform:
        raise AuthorizationError(message=f"Not authorized to {action} credentials")


async def _require_downgrade_target(
    db: AsyncSession,
    user_id: str,
    workspace_id: UUID,
    *,
    action_desc: str,
) -> None:
    """Owner-provisioned mint/revoke may only target a member/viewer.

    Owner-key provisioning is strictly privilege-DOWNGRADE (service identities):
    the target's workspace role must be ``member``/``viewer``. Shared by
    ``_owner_provisioned_mint`` and ``delete_api_key_by_id`` so the allowed-target
    set stays in lockstep across mint and revoke — diverging the two would open a
    silent authorization gap on one path (max code-review, PR #1171).

    Args:
        db: Async DB session.
        user_id: The TARGET member's user id.
        workspace_id: The PATH workspace id (permission scope).
        action_desc: Sentence prefix for the 403 message, completed with
            "member/viewer targets, not role=...".

    Raises:
        AuthorizationError: 403 if the target's role is not member/viewer.
    """
    target_role = await MemberCredentialsService(db).get_workspace_role(user_id, workspace_id)
    if target_role not in (WorkspaceRole.MEMBER, WorkspaceRole.VIEWER):
        # ``.value`` via getattr (preserving the not-a-member ``None`` case):
        # ``!r`` on a StrEnum member leaks the Python repr
        # ``<WorkspaceRole.ADMIN: 'admin'>`` to API clients (#1180).
        raise AuthorizationError(
            message=(
                f"{action_desc} member/viewer targets, "
                f"not role={getattr(target_role, 'value', target_role)!r}."
            )
        )


async def _owner_provisioned_mint(
    workspace_id: UUID,
    user_id: str,
    data: CreateAPIKeyRequest,
    user: dict,
    db: AsyncSession,
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict:
    """Issue #1165: mint an API key for another member with a workspace-owner key.

    Guardrails (all 403/400 before any write):
    - owner-only on the PATH workspace (via authorize_workspace_management, which
      also applies the #963 scoped-key confinement → uniform 404);
    - 403 when ``target == caller`` (anti self-replication — a leaked owner key
      must not mint fresh keys for itself and defeat revocation);
    - 403 unless the target's workspace role is ``member``/``viewer`` (owner-key
      minting is strictly privilege-DOWNGRADE provisioning for service identities);
    - 400 if ``expires_days`` omitted (never-expiring CI keys are unacceptable here);
    - 400 if ``bound_context_id`` set (public-bound keys stay self-only).
    The minted key is force-hidden (``hidden_at=now``) so ``plaintext_key`` exists
    only in this single 201 response; a follow-up GET returns it null. The
    target member is emailed a security notice naming the owner (#1752).
    """
    # Owner gate FIRST on the path workspace (+ #963 confinement). The helper
    # fails closed on a malformed principal missing user_id (clean 403, never a
    # KeyError/500), so read caller_id via .get() only after it passes (Copilot
    # review, PR #1171). session_required_role is unused for the API-key
    # principal but must be supplied.
    principal = await authorize_workspace_management(
        user, workspace_id, db, session_required_role=WorkspaceRole.OWNER
    )
    caller_id = user.get("user_id")

    if caller_id == user_id:
        raise AuthorizationError(
            message="An owner key cannot mint keys for itself. Use session self-mint."
        )

    await _require_downgrade_target(
        db, user_id, workspace_id, action_desc="Owner-provisioned keys can only be minted for"
    )

    if data.expires_days is None:
        raise BadRequestError(
            message="expires_days is required for owner-provisioned API keys (1-3650)."
        )
    if data.bound_context_id is not None:
        raise BadRequestError(
            message="bound_context_id is not allowed for owner-provisioned keys "
            "(public-bound keys are self-only)."
        )
    # #2188: the default is the key owner's preference; the target member sets
    # it later through PATCH /config/api-keys/{key_id}.
    if data.default_context_id is not None:
        raise BadRequestError(
            message="default_context_id is not allowed for owner-provisioned keys"
        )

    manager = APIKeyManager(db)
    try:
        plaintext_key, new_key = await manager.create_key(
            name=data.name,
            user_id=user_id,
            workspace_id=workspace_id,
            expires_days=data.expires_days,
            auto_hide_minutes=0,  # visibility_expires_at = now
            # Issue #1275: optional agent binding. Mint-time gates (agent
            # exists, same workspace, active) live in create_key and surface
            # as ValueError → 400 below.
            agent_id=data.agent_id,
            # The owner receives the secret, not the member: the key acts as
            # the member but never reaches the member's private contexts.
            issued_by_user_id=caller_id,
        )
        # Force-hide immediately so plaintext is never re-revealed via GET, and
        # null the encrypted-at-rest copy too (Migration-035 zero-knowledge). The
        # hourly auto-hide sweeper only clears rows with hidden_at IS NULL, so a
        # force-hidden row it never touches would otherwise retain a
        # Fernet-decryptable copy of a live long-lived key indefinitely (max
        # code-review, PR #1171). Shared with hide_key so the two never drift.
        apply_zero_knowledge_hide(new_key)

        # Audit via the shared helper (#1164) — it records the ACTING owner key
        # under metadata["key_prefix"] and hardcodes via/workspace_id/target; we
        # override the resource to point at the minted key and carry the minted
        # prefix under a distinct key so the actor prefix is not clobbered.
        await audit_programmatic_workspace_action(
            db,
            principal,
            user,
            workspace_id,
            action="member_api_key_provisioned",
            target=user_id,
            resource=f"api_key:{new_key.public_id}",
            metadata={
                "minted_key_prefix": new_key.key_prefix,  # the MINTED key
                "expires_days": data.expires_days,
                # Issue #1275: record the agent binding in the existing audit
                # metadata (design contract: "Mint records agent_id").
                **({"agent_id": str(data.agent_id)} if data.agent_id else {}),
            },
        )
        await db.commit()
        schedule_security_notification(
            background_tasks,
            user_id=user_id,
            event=SecurityEvent.API_KEY_CREATED,
            request=request,
            key_name=new_key.name,
            actor_user_id=caller_id,
        )

        logger.info(
            "member_api_key_provisioned",
            key_id=new_key.id,
            public_id=new_key.public_id,
            actor_id=caller_id,
            target=user_id,
            workspace_id=str(workspace_id),
        )
        # Force-hidden: plaintext exists only in this one 201 response.
        return _minted_key_response(
            new_key,
            plaintext_key,
            is_visible=False,
            visibility_expires_at=None,
            last_used_at=None,
        )
    except ValueError as e:
        raise BadRequestError(message=str(e)) from e
    except IntegrityError as e:
        # Issue #1275: a concurrent agent hard-delete between create_key's
        # active-agent check and the INSERT flush violates the api_keys.agent_id
        # FK. Fail-closed (no key minted), but surface it as a clean 400 rather
        # than letting the SQLAlchemy handler map it to a 503/500 (code-review).
        await db.rollback()
        raise BadRequestError(
            message="Agent binding is no longer valid (the agent may have been "
            "deleted or suspended concurrently). Retry the mint.",
            error_code="AGENT-001",
        ) from e


@router.get("/{user_id}/credentials", response_model=MemberCredentialsResponse)
async def get_member_credentials(
    workspace_id: UUID,
    user_id: MemberUserId,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
) -> MemberCredentialsResponse:
    """Get or create member credentials (Lazy initialization).

    Migration 034: Zero-knowledge model (unchanged for sessions).
    - A session caller sees plaintext ONLY for their OWN key while it is still
      visible (``get_or_create_credentials`` includes ``plaintext_key`` only
      when ``requester_id == user_id``). Session owner/admin viewing ANOTHER
      member sees metadata only.
    - Issue #1165: an API-key OWNER principal may also view another member's key,
      but the response is ALWAYS metadata-only (``plaintext_key`` nulled) —
      programmatic responses get logged, so plaintext must never appear.
    - OAuth bearer principals are rejected (403).

    Raises:
        HTTPException: If not authorized.
    """
    # Issue #1165: OAuth rejected; API-key principal must be workspace owner.
    _reject_oauth(user, "view member credentials")
    programmatic = is_api_key_principal(user)
    caller_role: str | None = None
    service = MemberCredentialsService(db)
    if programmatic:
        # authorize_workspace_management already fetched the caller's owner
        # WorkspaceMember row; reuse its role so the view-permission check below
        # does not re-SELECT the same row (max code-review, PR #1171). It also
        # runs the slot gate (#2918).
        principal = await authorize_workspace_management(
            user, workspace_id, db, session_required_role=WorkspaceRole.OWNER
        )
        caller_role = principal.member.role
    else:
        await _require_path_workspace_member(db, user, workspace_id)
        # #2918: membership, then the view permission (403 for a member who
        # may not view another member), then the slot gate, before anything
        # of the workspace is read or created.
        caller_role = await service.check_can_view(user["user_id"], workspace_id, user_id)
        await ensure_slot_active(db, workspace_id, user_id=user["user_id"])

    try:
        credentials = await service.get_or_create_credentials(
            workspace_id=workspace_id,
            user_id=user_id,
            requester_id=user["user_id"],
            requester_role=caller_role,
        )

        # Issue #1165: metadata-only for programmatic principals — never leak
        # plaintext into a response that may be logged.
        if programmatic:
            for key in credentials.get("api_keys", []):
                if isinstance(key, dict):
                    key["plaintext_key"] = None

        # Get target user's workspace role (for permission checks)
        target_role = await service.get_workspace_role(user_id, workspace_id)
        if target_role is None:
            # Target is not (or no longer) a workspace member. Without this the
            # non-optional MemberCredentialsResponse.target_user_role would fail
            # validation and the blanket ``except Exception`` below would turn a
            # wrong/removed target into an opaque 500. Raise HTTPException (not
            # NotFoundException, which subclasses MemoryCloudException and WOULD
            # be swallowed here) so ``except HTTPException: raise`` returns a
            # clean 404 (v0.42 max review).
            raise HTTPException(status_code=404, detail="Member not found")

        return MemberCredentialsResponse(**credentials, target_user_role=target_role)
    except (HTTPException, AuthorizationError, WorkspaceSlotSuspendedError):
        # A caller without the owner or admin role viewing another member is
        # the uniform 403, not a server error; a slot refusal is SLOT-001.
        raise
    except ValueError as e:
        logger.error("get_member_credentials_invalid", error=str(e), user_id=user_id)
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error("get_member_credentials_failed", error=str(e), user_id=user_id)
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/{user_id}/credentials/api-key/hide")
async def hide_api_key(
    workspace_id: UUID,
    user_id: MemberUserId,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
    key_id: Annotated[
        str | None,
        Query(
            pattern=public_id_pattern(PublicIdPrefix.API_KEY),
            description="Public id of the key to hide. Omit for the newest active key (legacy).",
        ),
    ] = None,
) -> dict:
    """Manually hide API key (Owner only).

    Migration 034: Zero-knowledge - only owner can hide.

    ``key_id`` selects the key. Omitting it preserves the legacy newest-key
    behavior, which hides another key than the one meant when the member has
    several active keys (#3338).

    Args:
        workspace_id: Workspace ID
        user_id: Target user ID
        user: Current user (from auth)
        db: Database session
        key_id: Public id of the selected key, or None for the legacy selection

    Returns:
        Status message

    Raises:
        HTTPException: If not owner or key not found
    """
    await _require_path_workspace_member(db, user, workspace_id)
    # Permission check: owner only
    if user["user_id"] != user_id:
        raise AuthorizationError(message="Only owner can hide API key")
    # #2918: nothing changes in a slot-suspended workspace but revocation.
    await ensure_slot_active(db, workspace_id, user_id=user["user_id"])

    from sqlalchemy import and_, select

    from models.auth import APIKey

    # The id lookup is scoped as tightly as the legacy lookup: an id from
    # another owner or workspace, or a revoked key, is the same 404.
    statement = select(APIKey).where(
        and_(
            APIKey.user_id == user_id,
            APIKey.workspace_id == workspace_id,
            APIKey.revoked_at.is_(None),
        )
    )
    if key_id is not None:
        statement = statement.where(APIKey.public_id == key_id)
    else:
        statement = statement.order_by(APIKey.created_at.desc(), APIKey.id.desc()).limit(1)
    api_key = (await db.execute(statement)).scalar_one_or_none()

    if not api_key:
        raise HTTPException(status_code=404, detail="API key not found")

    # Hide key
    manager = APIKeyManager(db)
    try:
        await manager.hide_key(api_key.id, user_id)
        await db.commit()
        return {"status": "hidden", "key_id": api_key.public_id}
    except PermissionError as e:
        # CWE-639: keep the raw PermissionError text off the wire (log-only
        # ``reason``); the handler emits the uniform "Insufficient permissions".
        raise AuthorizationError(reason=str(e)) from e
    except ValueError as e:
        # Sibling of the 403 above — converted together so this handler does
        # not emit a mixed {detail}/{error} shape (#992 Phase 1).
        raise NotFoundException("API key") from e


@router.post(
    "/{user_id}/credentials/api-key/regenerate",
    response_model=RegenerateAPIKeyResponse,
)
async def regenerate_api_key(
    workspace_id: UUID,
    user_id: MemberUserId,
    request: Request,
    background_tasks: BackgroundTasks,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
    key_id: Annotated[
        str | None,
        Query(
            pattern=public_id_pattern(PublicIdPrefix.API_KEY),
            description="Public id of the key to rotate. Omit for the newest active key (legacy).",
        ),
    ] = None,
) -> RegenerateAPIKeyResponse:
    """Regenerate your own API key, or revoke another member's (permission-based).

    Your own key: creates a replacement for the selected active workspace key,
    revokes the selected key and returns the new key once. Omitting ``key_id``
    preserves the legacy newest-key behavior (#2379).

    Another member's key (the workspace owner: admin/member/viewer keys; an
    admin: member/viewer keys): the selected key is revoked and nothing is
    issued in its place. A key acts as its owner, so a secret minted for the
    member never goes to someone else: the response carries
    ``status="revoked"``, no ``key``, and the revoked key's id and prefix; the
    member creates a new key themselves. Revoking is not blocked by a slot
    suspension.

    The key owner is emailed a security notice; when an admin acted, it
    names the admin (#1752) and says the key was revoked.

    Args:
        workspace_id: Workspace ID
        user_id: Target user ID
        request: The request (IP / user agent for the notice)
        background_tasks: Runs the notice after the response
        user: Current user (from auth)
        db: Database session
        key_id: Public id of the selected key, or None for the legacy selection

    Returns:
        The new plaintext key (shown once) for your own key; for another
        member's key, the revoked key's id with ``status="revoked"`` and no key.

    Raises:
        HTTPException: If not authorized or key not found
    """
    await _require_path_workspace_member(db, user, workspace_id)
    # Permission check: hierarchical
    service = MemberCredentialsService(db)
    await check_permission(service, user["user_id"], workspace_id, user_id, "regenerate")
    # Decided once: only the key's owner ever receives a new secret. Anyone
    # else revokes the selected key and gets no key back.
    revoke_only = user["user_id"] != user_id
    # #2918: a slot-suspended workspace issues no new secret; revoking access
    # is never blocked by a slot suspension.
    if revoke_only:
        await ensure_slot_active(
            db, workspace_id, user_id=user["user_id"], policy=SlotPolicy.REVOCATION
        )
    else:
        await ensure_slot_active(db, workspace_id, user_id=user["user_id"])

    from sqlalchemy import and_, or_, select

    from models.auth import APIKey

    # #2370 / #3052 (``lock_key_rotation``): the key owner's users row, then
    # the workspace row, both FOR KEY SHARE, before the key is read and
    # locked. User deletion, account erasure and member removal lock the
    # owner's users row FOR UPDATE before they sweep the owner's keys (a swept
    # key is the 404 below, and no replacement is minted past it); deleting
    # the workspace's sole owner locks the workspace row first and reaches
    # the keys in the workspace delete cascade (a workspace gone after the
    # wait is the same 404).
    workspace_locked = await lock_key_rotation(db, key_owner=user_id, workspace_id=workspace_id)

    # Scope the id lookup as tightly as the legacy lookup: an id from another
    # owner/workspace, a public-bound key or an inactive key is the same 404.
    statement = select(APIKey).where(
        and_(
            APIKey.user_id == user_id,
            APIKey.workspace_id == workspace_id,
            APIKey.revoked_at.is_(None),
            or_(APIKey.expires_at.is_(None), APIKey.expires_at > utcnow()),
        )
    )
    if key_id is not None:
        statement = statement.where(APIKey.public_id == key_id)
    else:
        statement = statement.order_by(APIKey.created_at.desc(), APIKey.id.desc()).limit(1)
    old_key: APIKey | None = None
    if workspace_locked:
        # A second rotation of the same id must observe its revocation before minting.
        old_key = (await db.execute(statement.with_for_update())).scalar_one_or_none()

    if not old_key:
        raise HTTPException(status_code=404, detail="API key not found")
    # #1952: the selected key can be a connector's key, whose secret the
    # connector holds; only its own rotation can hand it the replacement.
    if old_key.connector_id is not None:
        raise HTTPException(status_code=422, detail=CONNECTOR_KEY_REGENERATE_MESSAGE)

    if revoke_only:
        return await _revoke_member_key(
            db,
            old_key,
            workspace_id=workspace_id,
            user_id=user_id,
            actor_user_id=user["user_id"],
            actor=user,
            request=request,
            background_tasks=background_tasks,
        )

    from services.operation_history_writer import record_operation

    # Revoke old key

    old_key.revoked_at = utcnow()

    # Create new key
    manager = APIKeyManager(db)
    try:
        new_plaintext_key, new_key = await manager.create_key(
            name=old_key.name,
            user_id=user_id,
            workspace_id=workspace_id,
            auto_hide_minutes=10,
            # #2129: the MCP default is a setting of the key, not of its secret.
            default_context_id=old_key.default_context_id,
            agent_id=old_key.agent_id,
        )
    except ValueError as exc:
        # In particular, a suspended agent must stay bound and fail closed.
        raise BadRequestError(message=str(exc)) from exc

    # Rotation changes the secret, not the binding or its exact expiration.
    new_key.expires_at = old_key.expires_at
    # #3346: nor the creation source of what the key's client writes.
    await carry_api_key_source(db, old_key.public_id, new_key.public_id)
    # #3163: the rotation's audit row, committed with it.
    add_personal_key_row(db, user, new_key, replaced=old_key)

    record_operation(
        db,
        operation="credential.revoked",
        actor_user_id=user["user_id"],
        workspace_id=workspace_id,
        subject_user_id=user_id,
        target_id=old_key.public_id,
        context_id=old_key.bound_context_id,
        event_key=f"api-key:{old_key.public_id}:credential.revoked",
    )
    record_operation(
        db,
        operation="credential.issued",
        actor_user_id=user["user_id"],
        workspace_id=workspace_id,
        subject_user_id=user_id,
        target_id=new_key.public_id,
        context_id=new_key.bound_context_id,
        event_key=f"api-key:{new_key.public_id}:credential.issued",
    )
    await db.commit()
    schedule_security_notification(
        background_tasks,
        user_id=user_id,
        event=SecurityEvent.API_KEY_REGENERATED,
        request=request,
        key_name=old_key.name,
        actor_user_id=user["user_id"],
    )

    logger.info(
        "api_key_regenerated",
        old_key_id=old_key.id,
        old_public_id=old_key.public_id,
        new_key_id=new_key.id,
        new_public_id=new_key.public_id,
        user_id=user_id,
    )

    return RegenerateAPIKeyResponse(
        status="regenerated",
        key=new_plaintext_key,
        key_prefix=new_key.key_prefix,
        key_id=new_key.public_id,
    )


async def _revoke_member_key(
    db: AsyncSession,
    old_key,
    *,
    workspace_id: UUID,
    user_id: str,
    actor_user_id: str,
    actor: dict,
    request: Request,
    background_tasks: BackgroundTasks,
) -> RegenerateAPIKeyResponse:
    """Revoke another member's key for ``regenerate_api_key``; issue nothing.

    The key stays as a revoked row (``revoked_at``, at-rest plaintext
    dropped), as the programmatic revoke keeps it. The member is told the
    key was revoked and by whom; the response carries no secret.
    """
    from services.operation_history_writer import record_operation

    old_key.revoked_at = utcnow()
    apply_zero_knowledge_hide(old_key)
    # #3163: the session revoke writes the row the programmatic revoke writes.
    audit_workspace_action(
        db,
        actor,
        workspace_id,
        via="session",
        action="member_api_key_revoked",
        target=user_id,
        resource=f"api_key:{old_key.public_id}",
        metadata={"revoked_key_prefix": old_key.key_prefix, "self_revoke": False},
    )
    record_operation(
        db,
        operation="credential.revoked",
        actor_user_id=actor_user_id,
        workspace_id=workspace_id,
        subject_user_id=user_id,
        target_id=old_key.public_id,
        context_id=old_key.bound_context_id,
        changed_fields=["credential"],
        event_key=f"api-key:{old_key.public_id}:credential.revoked",
    )
    await db.commit()
    schedule_security_notification(
        background_tasks,
        user_id=user_id,
        event=SecurityEvent.API_KEY_REVOKED,
        request=request,
        key_name=old_key.name,
        actor_user_id=actor_user_id,
    )
    logger.info(
        "member_api_key_revoked_by_admin",
        key_id=old_key.id,
        public_id=old_key.public_id,
        actor_id=actor_user_id,
        user_id=user_id,
        workspace_id=str(workspace_id),
    )
    return RegenerateAPIKeyResponse(
        status="revoked",
        key=None,
        key_prefix=old_key.key_prefix,
        key_id=old_key.public_id,
    )


@router.post(
    "/{user_id}/credentials/api-keys", response_model=MemberAPIKeyResponse, status_code=201
)
async def create_api_key(
    workspace_id: UUID,
    user_id: MemberUserId,
    data: CreateAPIKeyRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Create new API key.

    Issue #1165: two principals.
    - **Session** (web UI): self-mint only (``#252`` unchanged) — the caller
      may only mint their OWN key. ``expires_days`` is NOT accepted on this path
      (400 if supplied — session keys keep their historical no-expiry behavior);
      ``bound_context_id`` is still allowed (#626 public-bound path).
    - **API-key owner** (programmatic): may mint for ANOTHER member, gated to
      workspace-OWNER on the path workspace. Guardrails: 403 when target ==
      caller (anti self-replication, #252 threat); 403 unless the target's
      workspace role is ``member``/``viewer`` (privilege-downgrade provisioning
      only); ``expires_days`` REQUIRED (400 if omitted — never-expiring CI keys
      are not an acceptable default); ``bound_context_id`` rejected (400 —
      public-bound keys stay self-only); the minted key is force-hidden so the
      plaintext exists only in this one 201 response.
    OAuth bearer principals are rejected (403).

    Issue #626: If ``data.bound_context_id`` is supplied, the key is stored
    as a public-bound key (``api_keys.workspace_id`` is left NULL) and is
    attributed to that one ``is_public=true`` context for the rate-limit /
    audit / revoke surface on ``/api/v1/public/{ctx}/*``. The binding is
    immutable — to change it, revoke this key and create a new one.

    Issue #2188: session self-mint takes an optional ``default_context_id``
    (the MCP default context), checked before the key is minted: 422 with a
    ``bound_context_id``, 404 ``Context not found`` when the caller cannot
    read it in the key's workspace scope. Owner-provisioned mints reject it
    (400).

    Issue #1752: the key owner is emailed a security notice after the commit
    (naming the owner key's user on the owner-provisioned path).

    Args:
        workspace_id: Workspace ID (from URL — used as permission scope; also
            assigned to ``api_keys.workspace_id`` unless a bound context is set)
        user_id: Target user ID
        data: API key creation data (name, auto_hide_minutes, bound_context_id,
            default_context_id)
        user: Current user (from auth)
        db: Database session

    Returns:
        Created API key with plaintext (shown once)

    Raises:
        HTTPException: If not owner, name already exists, tier gate fails,
            or the bound context is missing / not public / not in this workspace.
    """
    # Issue #1165: OAuth bearer tokens must never mint long-lived credentials.
    _reject_oauth(user, "mint API keys")

    # Issue #1165: owner-provisioned programmatic minting for ANOTHER member.
    if is_api_key_principal(user):
        return await _owner_provisioned_mint(
            workspace_id, user_id, data, user, db, request, background_tasks
        )

    # Fail closed: only a POSITIVELY-identified session may reach the self-mint
    # path. Reaching it by elimination (not OAuth, not API-key => assume session)
    # would let an unrecognized principal shape mint a key; mirror the shared
    # authorize_workspace_management helper's positive-session default. Legit
    # sessions always carry the OIDC ``sub`` (SessionManager.create_session
    # requires it) (v0.42 max review).
    if not is_session_principal(user):
        raise AuthorizationError(message="Unrecognized principal for API key creation")

    await _require_path_workspace_member(db, user, workspace_id)

    # Session path (#252 unchanged): self-mint only.
    if user["user_id"] != user_id:
        raise AuthorizationError(
            message="You can only create your own API keys in a session. "
            "To provision a key for another member, use a workspace-owner API key."
        )
    # #2918: a slot-suspended workspace issues no new key.
    await ensure_slot_active(db, workspace_id, user_id=user["user_id"])

    # Issue #1165: expires_days is an owner-provisioned-only field. Session
    # self-mint does not plumb expires_days to APIKeyManager — reject it
    # explicitly rather than silently ignoring a client-supplied value (Copilot
    # review, PR #1171). Since #1537 the omitted value resolves to the server
    # default lifetime (365 days) inside create_key, not to "never".
    if data.expires_days is not None:
        raise BadRequestError(
            message="expires_days is only supported for owner-provisioned keys "
            "(via a workspace-owner API key), not session self-mint."
        )

    # Issue #1275: agent binding is owner-provisioned-only — agent workloads
    # authenticate with provisioned service-member keys, never with a session
    # user's self-minted key. Reject explicitly (same posture as expires_days).
    if data.agent_id is not None:
        raise BadRequestError(
            message="agent_id is only supported for owner-provisioned keys "
            "(via a workspace-owner API key), not session self-mint."
        )

    # Issue #626: Public-bound key creation gating + scope decision.
    # When ``bound_context_id`` is supplied, the key is public-bound and the
    # ``api_keys.workspace_id`` column is left NULL (mutually exclusive per
    # the DB CHECK constraint). The URL ``workspace_id`` continues to scope
    # permission (the workspace must own the context, the plan must include
    # ``public_contexts``) but does NOT scope the key itself.
    bound_context_uuid: UUID | None = None
    key_scope_workspace_id: UUID | None = workspace_id
    if data.bound_context_id is not None:
        try:
            bound_context_uuid = UUID(data.bound_context_id)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="bound_context_id must be a valid UUID"
            ) from exc

        # Verify the context exists, is public, and belongs to this workspace.
        from sqlalchemy import select as _select

        from models.auth import Context

        # A soft-deleted context reads as a missing one.
        ctx_row = await db.execute(
            _select(Context).where(Context.id == bound_context_uuid, Context.deleted_at.is_(None))
        )
        ctx = ctx_row.scalar_one_or_none()
        if ctx is None:
            raise HTTPException(status_code=404, detail="bound_context_id: context not found")
        if ctx.workspace_id != workspace_id:
            raise AuthorizationError(
                message="bound_context_id: context does not belong to this workspace"
            )
        if ctx.is_public is not True:
            raise HTTPException(
                status_code=422,
                detail="bound_context_id: context is not public (set is_public=true first)",
            )
        # Ownership gate: only the context creator can mint a public-bound key
        # against it. In a multi-member PRO workspace this prevents a non-admin
        # member from minting per-key buckets (and an audit-trail footprint)
        # against another member's public context. Workspace owner/admin gets
        # this implicitly by creating their own context to bind.
        # Strict match: ``created_by == user_id`` only. Legacy contexts with
        # ``created_by IS NULL`` (pre-#160 backfill survivors) are NOT
        # eligible — there is no way to prove client-side OR server-side
        # which workspace member should own a null-created context, so
        # defaulting-to-permit would let any workspace member mint keys
        # against it. The owner can resolve by updating the context's
        # ``created_by`` (via a separate admin action) or by recreating
        # the context.
        if ctx.created_by != user_id:
            raise AuthorizationError(
                message=(
                    "bound_context_id: only the context creator can mint a "
                    "public-bound key against this context"
                )
            )

        # Tier gate: workspace plan must include the ``public_contexts`` feature
        # AND have a non-zero per-key minute quota. The two checks defend in
        # depth: the feature-flag check is the primary intent (XL / ``promax``
        # since #1551 — minting a NEW bound key is "may create"; keys that
        # already exist keep serving), but a custom plan / env override that
        # left ``bound_public_calls_per_minute`` at 0 would otherwise mint a
        # key that 429s on every public-endpoint call. Refuse creation
        # up-front so the operator sees the misconfiguration immediately, not
        # after distributing a dead key.
        from sqlalchemy import select as _select_ws

        from config.plan_tiers import get_plan_tier, has_feature
        from models.auth import Workspace

        ws_row = await db.execute(_select_ws(Workspace).where(Workspace.id == workspace_id))
        ws = ws_row.scalar_one_or_none()
        # ``ws.plan_name`` itself is nullable for legacy rows that
        # pre-date the plan_name backfill — coerce to "free" so
        # ``has_feature`` / ``get_plan_tier`` don't see ``None`` and 500.
        plan_name = (ws.plan_name if ws is not None else None) or "free"
        if not has_feature(plan_name, "public_contexts"):
            # FEAT-001 with the registry-derived tier (not the uniform AUTH-101
            # text) so the client can show the upgrade path.
            raise FeatureNotAvailableError.for_feature(plan_name, "public_contexts")
        if get_plan_tier(plan_name).bound_public_calls_per_minute <= 0:
            raise AuthorizationError(
                message=(
                    "Workspace plan does not provision a per-key quota for "
                    "public-bound API keys (bound_public_calls_per_minute=0)"
                )
            )

        # Mutual exclusion with workspace scope (#169).
        key_scope_workspace_id = None

    # #2188: an MCP default context, checked before anything is minted. The
    # same rules as PATCH /config/api-keys/{key_id}: not on a public-bound key
    # (422), and readable by the key's owner in the key's workspace scope —
    # otherwise the uniform 404.
    default_context_name: str | None = None
    if data.default_context_id is not None:
        if bound_context_uuid is not None:
            raise ValidationError(
                "A public-bound key cannot have a default context",
                field="default_context_id",
            )
        context = await readable_context(
            db,
            user_id=user_id,
            context_id=data.default_context_id,
            key_workspace_id=key_scope_workspace_id,
        )
        if context is None:
            raise NotFoundException("Context")
        default_context_name = context.name

    manager = APIKeyManager(db)

    try:
        plaintext_key, new_key = await manager.create_key(
            name=data.name,
            user_id=user_id,
            workspace_id=key_scope_workspace_id,
            bound_context_id=bound_context_uuid,
            auto_hide_minutes=data.auto_hide_minutes,
            default_context_id=data.default_context_id,
        )

        # Issue #626: audit log entry for public-bound key creation; #3163:
        # every other self-minted key writes ``api_key_created``. One row per
        # key: a public-bound key keeps its own action.
        if bound_context_uuid is None:
            add_personal_key_row(db, user, new_key)
        else:
            from models.auth import AuditLog

            db.add(
                AuditLog(
                    user_email=user.get("email") or f"{user_id}@api",
                    user_id=user_id,
                    action="public_bound_key_created",
                    resource=f"api_key:{new_key.public_id}",
                    user_metadata={
                        "bound_context_id": str(bound_context_uuid),
                        "workspace_id": str(workspace_id),
                        "key_name": data.name,
                    },
                )
            )

        from services.operation_history_writer import record_operation

        record_operation(
            db,
            operation="credential.issued",
            actor_user_id=user["user_id"],
            workspace_id=workspace_id,
            subject_user_id=user_id,
            target_id=new_key.public_id,
            context_id=new_key.bound_context_id,
            changed_fields=["credential"],
            event_key=f"api-key:{new_key.public_id}:credential.issued",
        )
        await db.commit()
        schedule_security_notification(
            background_tasks,
            user_id=user_id,
            event=SecurityEvent.API_KEY_CREATED,
            request=request,
            key_name=new_key.name,
        )

        logger.info(
            "api_key_created",
            key_id=new_key.id,
            public_id=new_key.public_id,
            user_id=user_id,
            name=data.name,
            bound_context_id=str(bound_context_uuid) if bound_context_uuid else None,
        )

        # Return with plaintext (shown once); visible for its auto-hide window.
        return _minted_key_response(
            new_key,
            plaintext_key,
            is_visible=True,
            visibility_expires_at=to_utc_iso(new_key.visibility_expires_at),
            last_used_at=to_utc_iso(new_key.last_used_at),
            default_context_name=default_context_name,
        )

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error("create_api_key_failed", error=str(e), user_id=user_id)
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.delete("/{user_id}/credentials/api-key")
async def delete_api_key(
    workspace_id: UUID,
    user_id: MemberUserId,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete API key (Permission-based).

    Permission matrix:
    - Owner: Delete own key
    - Workspace Owner: Delete any member's key
    - Workspace Admin: Delete member/viewer's key

    Args:
        workspace_id: Workspace ID
        user_id: Target user ID
        user: Current user (from auth)
        db: Database session

    Returns:
        Status message

    Raises:
        HTTPException: If not authorized or key not found
    """
    await _require_path_workspace_member(db, user, workspace_id)
    service = MemberCredentialsService(db)

    # Permission check
    await check_permission(service, user["user_id"], workspace_id, user_id, "delete")
    # #2918: revoking access is never blocked by a slot suspension.
    await ensure_slot_active(
        db, workspace_id, user_id=user["user_id"], policy=SlotPolicy.REVOCATION
    )

    # Get and delete key
    from sqlalchemy import and_, select

    from models.auth import APIKey

    result = await db.execute(
        select(APIKey)
        .where(
            and_(
                APIKey.user_id == user_id,
                APIKey.workspace_id == workspace_id,
                APIKey.revoked_at.is_(None),  # Only delete active keys
            )
        )
        .order_by(APIKey.created_at.desc())
        .limit(1)
    )
    api_key = result.scalar_one_or_none()

    if not api_key:
        raise HTTPException(status_code=404, detail="API key not found")

    await db.delete(api_key)
    # #3163: a session delete (own key or another member's) writes the row the
    # programmatic revoke writes.
    audit_workspace_action(
        db,
        user,
        workspace_id,
        via="session",
        action="member_api_key_revoked",
        target=user_id,
        resource=f"api_key:{api_key.public_id}",
        metadata={
            "revoked_key_prefix": api_key.key_prefix,
            "self_revoke": user_id == user["user_id"],
        },
    )
    from services.operation_history_writer import record_operation

    record_operation(
        db,
        operation="credential.revoked",
        actor_user_id=user["user_id"],
        workspace_id=workspace_id,
        subject_user_id=user_id,
        target_id=api_key.public_id,
        context_id=api_key.bound_context_id,
        changed_fields=["credential"],
        event_key=f"api-key:{api_key.public_id}:credential.revoked",
    )
    await db.commit()

    logger.info("api_key_deleted", key_id=api_key.id, public_id=api_key.public_id, user_id=user_id)

    return {"status": "deleted", "key_id": api_key.public_id}


@router.delete("/{user_id}/credentials/api-keys/{key_id}")
async def delete_api_key_by_id(
    workspace_id: UUID,
    user_id: MemberUserId,
    key_id: APIKeyPublicId,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete/revoke a specific API key by its public id (``akey_...``, #1008).

    Issue #626: per-id endpoint (also revokes public-bound keys). The URL
    ``workspace_id`` is the permission scope, not a filter on the key's column.

    Issue #1165: two principals.
    - **Session**: self-only (``#252`` unchanged) — hard delete of your own key.
    - **API-key OWNER** (programmatic): may revoke ANOTHER member's key (target
      must be member/viewer). This is a **soft revoke** (``revoked_at=now``, row
      retained for forensics), and the audit row is written BEFORE the state
      change. OAuth bearer principals are rejected (403).

    Raises:
        HTTPException: 403 if not permitted, 404 if key not found.
    """
    _reject_oauth(user, "revoke API keys")
    # Fail closed on a malformed principal missing user_id — .get() (not
    # indexing) so a bad dict yields a clean 403, never a KeyError/500. The
    # programmatic branch's authorize_workspace_management re-validates; the
    # session branch's self-only check (caller_id != user_id) rejects a None
    # caller (Copilot review, PR #1171).
    caller_id = user.get("user_id")
    programmatic = is_api_key_principal(user)
    principal = None
    if programmatic:
        # Owner gate on the path workspace (+ #963 confinement).
        principal = await authorize_workspace_management(
            user,
            workspace_id,
            db,
            session_required_role=WorkspaceRole.OWNER,
            # #2918: revoking access is never blocked by a slot suspension.
            slot=SlotPolicy.REVOCATION,
        )
        if user_id != caller_id:
            # Cross-member revoke is owner-provisioned; restrict target role.
            await _require_downgrade_target(
                db, user_id, workspace_id, action_desc="Owner-provisioned revocation is limited to"
            )
    else:
        # Fail closed: only a POSITIVELY-identified session may reach the
        # self-only delete path (not OAuth, not API-key => assume session would
        # let an unrecognized principal shape through). Legit sessions always
        # carry the OIDC ``sub`` (v0.42 max review).
        if not is_session_principal(user):
            raise AuthorizationError(message="Unrecognized principal for API key deletion")
        await _require_path_workspace_member(db, user, workspace_id)
        if caller_id != user_id:
            # Session path (#252 unchanged): self-only.
            raise AuthorizationError(
                message="You can only delete your own API keys in a session. "
                "To revoke another member's key, use a workspace-owner API key."
            )
        # #2918: revoking access is never blocked by a slot suspension.
        await ensure_slot_active(db, workspace_id, user_id=caller_id, policy=SlotPolicy.REVOCATION)

    from sqlalchemy import and_, select

    from models.auth import APIKey, Context

    result = await db.execute(
        select(APIKey).where(and_(APIKey.public_id == key_id, APIKey.user_id == user_id))
    )
    api_key = result.scalar_one_or_none()
    if api_key is None:
        raise HTTPException(status_code=404, detail="API key not found")

    # A soft-revoked row is a retained forensic record (#1165). Any further
    # delete/revoke must not touch it: a SESSION self-delete would HARD-delete
    # the evidence (the member erasing the key an owner just revoked on them),
    # and a repeated programmatic revoke would overwrite the original
    # revoked_at timestamp and append a duplicate audit row. Treat an
    # already-revoked key as not-found for both paths — uniform 404 so the
    # forensic row's continued existence is not revealed (v0.42 max review).
    if api_key.revoked_at is not None:
        raise HTTPException(status_code=404, detail="API key not found")

    # Verify the URL ``workspace_id`` matches the key's real scope.
    # Without this, an authenticated user could pass an arbitrary
    # ``workspace_id`` in the path and the AuditLog row would record a
    # workspace that has nothing to do with the deleted key. Owner-only
    # enforcement above prevents privilege escalation, but auditing
    # integrity matters: the workspace in the audit trail must reflect
    # where the key was actually scoped.
    if api_key.workspace_id is not None:
        # Workspace-scoped key (#169) — URL workspace must match the column.
        if api_key.workspace_id != workspace_id:
            raise AuthorizationError(message="API key does not belong to this workspace")
    elif api_key.bound_context_id is not None:
        # Public-bound key (#626) — the binding's workspace must match.
        ctx_row = await db.execute(select(Context).where(Context.id == api_key.bound_context_id))
        bound_ctx = ctx_row.scalar_one_or_none()
        # If the bound context was deleted (SET NULL would have already
        # nulled bound_context_id, but in-flight requests may race), the
        # key has no anchoring workspace — fall through to delete without
        # the workspace-match assertion.
        if bound_ctx is not None and bound_ctx.workspace_id != workspace_id:
            raise AuthorizationError(
                message="API key is bound to a context in a different workspace"
            )
    else:
        # Global / owner-scoped key (both columns NULL) — not anchored to any
        # workspace. For a SESSION self-delete or a programmatic SELF-revoke the
        # URL workspace is purely permission scope and the owner-only check above
        # is the only gate. But a programmatic CROSS-member revoke cannot be
        # anchored here: the path-workspace owner has no proven authority over a
        # member's account-global key — it may be the key that member uses in
        # their OTHER workspaces. Refuse with a uniform 404 rather than revoke
        # across a workspace boundary (and misattribute the audit row to this
        # workspace) (max code-review, PR #1171).
        if programmatic and user_id != caller_id:
            raise NotFoundException("API key")

    # Capture binding info before mutation — the audit-log entry below
    # needs the original ``bound_context_id``.
    bound_ctx_id = api_key.bound_context_id

    # Issue #1165: ALL programmatic (API-key) revocations are SOFT revokes
    # (revoked_at set, row retained for forensics) + audited — including an
    # owner revoking their OWN key, so a programmatic credential action is
    # never a silent hard delete (Copilot review, PR #1171). The audit row and
    # the revoked_at update commit atomically in one transaction. Session
    # self-delete keeps the existing hard-delete semantics (#252, #626).
    if programmatic:
        # authorize_workspace_management above returned a (non-None) api_key
        # principal for the programmatic branch.
        assert principal is not None
        # Audit via the shared helper (#1164): it records the ACTING owner key
        # under metadata["key_prefix"]; the revoked key's prefix is carried under
        # a distinct key so the actor prefix is not clobbered. resource points at
        # the revoked key, not the workspace.
        await audit_programmatic_workspace_action(
            db,
            principal,
            user,
            workspace_id,
            action="member_api_key_revoked",
            target=user_id,
            resource=f"api_key:{key_id}",
            metadata={
                "revoked_key_prefix": api_key.key_prefix,  # the REVOKED key
                "self_revoke": user_id == caller_id,
            },
        )
        api_key.revoked_at = utcnow()
        # Zero-knowledge (Migration-035): drop any at-rest plaintext on revoke.
        # The hourly auto-hide sweeper only clears rows with revoked_at IS NULL,
        # so a key revoked inside its visibility window would otherwise retain a
        # Fernet-decryptable plaintext copy indefinitely (v0.42 max review).
        apply_zero_knowledge_hide(api_key)
        from services.operation_history_writer import record_operation

        record_operation(
            db,
            operation="credential.revoked",
            actor_user_id=user["user_id"],
            workspace_id=workspace_id,
            subject_user_id=user_id,
            target_id=api_key.public_id,
            context_id=api_key.bound_context_id,
            changed_fields=["credential"],
            event_key=f"api-key:{api_key.public_id}:credential.revoked",
        )
        await db.commit()
        logger.info(
            "member_api_key_revoked",
            key_id=api_key.id,
            public_id=key_id,
            actor_id=caller_id,
            target=user_id,
            workspace_id=str(workspace_id),
        )
        return {"status": "revoked", "key_id": key_id}

    await db.delete(api_key)

    # Issue #626: audit log entry for public-bound key revocation; #3163: a
    # session self-delete of any other key writes ``member_api_key_revoked``.
    # One row per key.
    if bound_ctx_id is None:
        audit_workspace_action(
            db,
            user,
            workspace_id,
            via="session",
            action="member_api_key_revoked",
            target=user_id,
            resource=f"api_key:{key_id}",
            metadata={"revoked_key_prefix": api_key.key_prefix, "self_revoke": True},
        )
    else:
        from models.auth import AuditLog

        db.add(
            AuditLog(
                user_email=user.get("email") or f"{user_id}@api",
                user_id=user_id,
                action="public_bound_key_revoked",
                resource=f"api_key:{key_id}",
                user_metadata={
                    "bound_context_id": str(bound_ctx_id),
                    "workspace_id": str(workspace_id),
                },
            )
        )

    from services.operation_history_writer import record_operation

    record_operation(
        db,
        operation="credential.revoked",
        actor_user_id=user["user_id"],
        workspace_id=workspace_id,
        subject_user_id=user_id,
        target_id=api_key.public_id,
        context_id=api_key.bound_context_id,
        changed_fields=["credential"],
        event_key=f"api-key:{api_key.public_id}:credential.revoked",
    )
    await db.commit()

    logger.info(
        "api_key_deleted",
        key_id=api_key.id,
        public_id=key_id,
        user_id=user_id,
        bound_context_id=str(bound_ctx_id) if bound_ctx_id is not None else None,
    )

    return {"status": "deleted", "key_id": key_id}


# ============================================================================
# OAuth App Endpoints
# ============================================================================


@router.post("/{user_id}/credentials/oauth/hide")
async def hide_oauth_app(
    workspace_id: UUID,
    user_id: MemberUserId,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Manually hide OAuth app secret (Owner only).

    Migration 034: Zero-knowledge - only owner can hide.

    Args:
        workspace_id: Workspace ID
        user_id: Target user ID
        user: Current user (from auth)
        db: Database session

    Returns:
        Status message

    Raises:
        HTTPException: If not owner or app not found
    """
    await _require_path_workspace_member(db, user, workspace_id)
    # Permission check: owner only
    if user["user_id"] != user_id:
        raise AuthorizationError(message="Only owner can hide OAuth app")
    # #2918: nothing changes in a slot-suspended workspace but revocation.
    await ensure_slot_active(db, workspace_id, user_id=user["user_id"])

    from sqlalchemy import and_, select

    from models.auth import OAuth2Client

    result = await db.execute(
        select(OAuth2Client).where(
            and_(
                OAuth2Client.owner_id == user_id,
                OAuth2Client.workspace_id == workspace_id,
            )
        )
    )
    oauth_app = result.scalar_one_or_none()

    if not oauth_app:
        raise HTTPException(status_code=404, detail="OAuth app not found")

    # Hide app
    oauth_app.hidden_at = utcnow()
    oauth_app.visibility_expires_at = None  # Cancel auto-hide
    oauth_app.plaintext_secret_encrypted = None  # Migration 035: Delete encrypted secret

    await db.commit()

    logger.info("oauth_app_hidden", client_id=oauth_app.client_id, user_id=user_id)

    return {"status": "hidden", "client_id": oauth_app.client_id}


@router.post(
    "/{user_id}/credentials/oauth/regenerate",
    response_model=RegenerateOAuthSecretResponse,
)
async def regenerate_oauth_secret(
    workspace_id: UUID,
    user_id: MemberUserId,
    request: Request,
    background_tasks: BackgroundTasks,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> RegenerateOAuthSecretResponse:
    """Regenerate your own OAuth client secret, or revoke another member's.

    Migration 034: your own app gets a new secret, returned once.

    Another member's app (the workspace owner: admin/member/viewer apps; an
    admin: member/viewer apps): its secret stops working and no new secret is
    issued to the caller. The stored hash is replaced by the hash of a value
    nobody receives, and no copy is kept; in the same transaction the app's
    pending authorization and device codes are deleted and every access and
    refresh token it was issued is revoked. Regenerating your own secret
    leaves the app's tokens as they are. The response carries
    ``status="revoked"`` and no ``client_secret``. The member generates a new
    secret themselves. Revoking is not blocked by a slot suspension.

    The app owner is emailed a security notice; when an admin acted, it
    names the admin (#1752) and says the secret was revoked.

    Args:
        workspace_id: Workspace ID
        user_id: Target user ID
        request: The request (IP / user agent for the notice)
        background_tasks: Runs the notice after the response
        user: Current user (from auth)
        db: Database session

    Returns:
        The new plaintext secret (shown once) for your own app; for another
        member's app, ``status="revoked"`` and no secret.

    Raises:
        HTTPException: If not authorized or app not found
    """
    await _require_path_workspace_member(db, user, workspace_id)
    # Permission check: hierarchical
    service = MemberCredentialsService(db)
    can_regenerate = await service.check_can_manage(
        requester_id=user["user_id"],
        workspace_id=workspace_id,
        target_user_id=user_id,
        action="regenerate",
    )

    if not can_regenerate:
        raise AuthorizationError(message="Not authorized to regenerate OAuth secret")
    # Decided once: only the app's owner ever receives a new secret.
    revoke_only = user["user_id"] != user_id
    # #2918: a slot-suspended workspace issues no new secret; revoking access
    # is never blocked by a slot suspension.
    if revoke_only:
        await ensure_slot_active(
            db, workspace_id, user_id=user["user_id"], policy=SlotPolicy.REVOCATION
        )
    else:
        await ensure_slot_active(db, workspace_id, user_id=user["user_id"])

    import hashlib
    import secrets
    from datetime import timedelta

    from sqlalchemy import and_, select

    from models.auth import OAuth2Client

    # Get OAuth app
    result = await db.execute(
        select(OAuth2Client).where(
            and_(
                OAuth2Client.owner_id == user_id,
                OAuth2Client.workspace_id == workspace_id,
            )
        )
    )
    oauth_app = result.scalar_one_or_none()

    if not oauth_app:
        raise HTTPException(status_code=404, detail="OAuth app not found")

    from services.operation_history_writer import record_operation

    if revoke_only:
        # The app's grants end with its secret, in the same transaction: the
        # pending codes go and every access and refresh token it was issued is
        # revoked, so nothing obtained with the old secret keeps working. First,
        # before the app row changes: it locks the users rows, then the grant
        # rows, the order account erasure takes them in.
        from services.oauth_grant_revocation import revoke_client_grants

        revoked_grants = await revoke_client_grants(db, oauth_app.client_id)
        # The hash of a value that is never kept or returned: the old secret
        # stops working and no working secret exists until the member makes one.
        oauth_app.client_secret_hash = hashlib.sha256(
            secrets.token_urlsafe(32).encode()
        ).hexdigest()
        oauth_app.hidden_at = utcnow()
        oauth_app.visibility_expires_at = None
        oauth_app.plaintext_secret_encrypted = None
        record_operation(
            db,
            operation="credential.revoked",
            actor_user_id=user["user_id"],
            workspace_id=workspace_id,
            subject_user_id=user_id,
            target_id=oauth_app.client_id,
            changed_fields=["credential"],
        )
        await db.commit()
        schedule_security_notification(
            background_tasks,
            user_id=user_id,
            event=SecurityEvent.OAUTH_SECRET_REVOKED,
            request=request,
            client_name=oauth_app.client_name,
            actor_user_id=user["user_id"],
        )
        logger.info(
            "member_oauth_secret_revoked_by_admin",
            client_id=oauth_app.client_id,
            actor_id=user["user_id"],
            user_id=user_id,
            tokens_revoked=revoked_grants.tokens,
            codes_deleted=revoked_grants.authorization_codes + revoked_grants.device_codes,
        )
        return RegenerateOAuthSecretResponse(
            status="revoked", client_secret=None, client_id=oauth_app.client_id
        )

    # Generate new secret
    new_secret = secrets.token_urlsafe(32)
    new_secret_hash = hashlib.sha256(new_secret.encode()).hexdigest()

    # Migration 035: Encrypt plaintext for storage
    from utils.encryption import get_encryptor

    plaintext_secret_encrypted = get_encryptor().encrypt(new_secret)

    # Update app
    oauth_app.client_secret_hash = new_secret_hash
    oauth_app.hidden_at = None  # Make visible
    oauth_app.visibility_expires_at = utcnow() + timedelta(minutes=10)  # 10 minutes
    oauth_app.plaintext_secret_encrypted = plaintext_secret_encrypted  # Migration 035

    record_operation(
        db,
        operation="credential.issued",
        actor_user_id=user["user_id"],
        workspace_id=workspace_id,
        subject_user_id=user_id,
        target_id=oauth_app.client_id,
        changed_fields=["credential"],
    )
    await db.commit()
    schedule_security_notification(
        background_tasks,
        user_id=user_id,
        event=SecurityEvent.OAUTH_SECRET_REGENERATED,
        request=request,
        client_name=oauth_app.client_name,
        actor_user_id=user["user_id"],
    )

    logger.info(
        "oauth_secret_regenerated",
        client_id=oauth_app.client_id,
        user_id=user_id,
    )

    return RegenerateOAuthSecretResponse(
        status="regenerated",
        client_secret=new_secret,
        client_id=oauth_app.client_id,
    )


@router.delete("/{user_id}/credentials/oauth")
async def delete_oauth_app(
    workspace_id: UUID,
    user_id: MemberUserId,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete OAuth app (Permission-based).

    Permission matrix:
    - Owner: Delete own app
    - Workspace Owner: Delete any member's app
    - Workspace Admin: Delete member/viewer's app

    Args:
        workspace_id: Workspace ID
        user_id: Target user ID
        user: Current user (from auth)
        db: Database session

    Returns:
        Status message

    Raises:
        HTTPException: If not authorized or app not found
    """
    await _require_path_workspace_member(db, user, workspace_id)
    service = MemberCredentialsService(db)

    # Permission check
    can_delete = await service.check_can_manage(
        requester_id=user["user_id"],
        workspace_id=workspace_id,
        target_user_id=user_id,
        action="delete",
    )

    if not can_delete:
        raise AuthorizationError(message="Not authorized to delete OAuth app")
    # #2918: revoking access is never blocked by a slot suspension.
    await ensure_slot_active(
        db, workspace_id, user_id=user["user_id"], policy=SlotPolicy.REVOCATION
    )

    # Get and delete app
    from sqlalchemy import and_, select

    from models.auth import OAuth2Client

    result = await db.execute(
        select(OAuth2Client).where(
            and_(
                OAuth2Client.owner_id == user_id,
                OAuth2Client.workspace_id == workspace_id,
            )
        )
    )
    oauth_app = result.scalar_one_or_none()

    if not oauth_app:
        raise HTTPException(status_code=404, detail="OAuth app not found")

    await db.delete(oauth_app)
    from services.operation_history_writer import record_operation

    record_operation(
        db,
        operation="credential.revoked",
        actor_user_id=user["user_id"],
        workspace_id=workspace_id,
        subject_user_id=user_id,
        target_id=oauth_app.client_id,
        changed_fields=["credential"],
    )
    await db.commit()

    logger.info("oauth_app_deleted", client_id=oauth_app.client_id, user_id=user_id)

    return {"status": "deleted", "client_id": oauth_app.client_id}
