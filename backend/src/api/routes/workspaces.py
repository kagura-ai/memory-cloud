"""Workspace API Routes.

Issue #115 Phase B-3: Workspace-level Multi-tenancy

Provides REST API for workspace CRUD and member management.
"""

import re
from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.analysis_allowlist import check_workspace_in_allowlist
from auth.dependencies import (
    APIKeyOrSessionUser,
    SessionUser,
    get_current_user,
    require_byok_enabled,
)
from auth.programmatic_workspace_auth import (
    audit_programmatic_workspace_action,
    authorize_workspace_management,
)
from auth.workspace_roles import WorkspaceRole
from config.constants import (
    CONTEXT_SUMMARY_MAX_LENGTH,
    CONTEXT_USAGE_GUIDE_MAX_LENGTH,
    EMBEDDING_MODEL_REGISTRY,
    WORKSPACE_DESCRIPTION_MAX_LENGTH,
)
from config.settings import get_settings
from db.base import get_db
from models.api_base import TZAwareBaseModel
from models.auth import Context, ExternalAPIKey, User, Workspace, WorkspaceMember
from models.schemas import OpenAIKeyStatusResponse
from services.byok_resolution import accepted_key_kinds, refuse_unaccepted_key_kind
from services.identity_link_service import linked_user_ids
from services.ownership_notifications import (
    notify_new_owner_best_effort as _notify_new_owner_best_effort,
)
from services.permission_service import PermissionService
from services.plan_seats import seat_limit
from services.workspace_ownership_service import WorkspaceOwnershipService
from services.workspace_service import WorkspaceService
from services.workspace_slot_gate import SlotPolicy
from services.workspace_slots import suspended_workspace_ids
from utils.auth_helpers import get_user_id
from utils.datetime import to_utc_iso, utcnow
from utils.exceptions import NotFoundException, ValidationError
from utils.logger import get_logger
from utils.query_bounds import NO_NUL_PATTERN

logger = get_logger(__name__)

router = APIRouter(tags=["workspaces"])


# ============================================================================
# Request/Response Models
# ============================================================================


class WorkspaceCreate(BaseModel):
    """Request model for creating workspace.

    Issue #146: OpenAI API key is now optional (can be added later).
    Issue #169: Default context settings (summary, usage_guide, embedding_model).
    Issue #276: Slug removed - not used for routing, simplified UX.
    """

    # #2857: no stored text holds a NUL.
    name: str = Field(..., min_length=1, max_length=255, pattern=NO_NUL_PATTERN)
    openai_api_key: str | None = Field(None, pattern=r"^sk-[A-Za-z0-9_-]+$", min_length=20)
    description: str | None = Field(
        None, max_length=WORKSPACE_DESCRIPTION_MAX_LENGTH, pattern=NO_NUL_PATTERN
    )
    # Issue #169: Default context settings
    default_context_name: str | None = Field(None, pattern=r"^[a-z0-9_-]+$", max_length=100)
    # #1193: same caps as every other Context.summary/usage_guide write path
    # (single source of truth in config.constants).
    default_context_summary: str | None = Field(
        None, max_length=CONTEXT_SUMMARY_MAX_LENGTH, pattern=NO_NUL_PATTERN
    )
    default_context_usage_guide: str | None = Field(
        None, max_length=CONTEXT_USAGE_GUIDE_MAX_LENGTH, pattern=NO_NUL_PATTERN
    )
    # #1517: derived from the registry rather than a hardcoded pair, which
    # listed only the two OpenAI models. A deployment that serves a self-hosted
    # model (e.g. qwen3-embedding:4b) otherwise had no value a BYOK caller could
    # legally send here. The deployment allowlist narrows this
    # further at ContextService.create_context, with a message naming what IS
    # available.
    default_context_embedding_model: str | None = Field(
        None, pattern=rf"^({'|'.join(re.escape(m) for m in EMBEDDING_MODEL_REGISTRY)})$"
    )


# A member's account id in a path; no stored id holds a NUL.
MemberUserId = Annotated[str, Path(pattern=NO_NUL_PATTERN)]


def _first_day_is_a_date(days: int) -> int:
    """Refuse a ``days`` window whose first day falls outside the calendar.

    A window starts ``days - 1`` days before today. A value above the route's
    cap is clamped by the route, so only a value below 1 can move the first
    day past the last date there is.
    """
    if days < 1:
        try:
            _ = utcnow().date() + timedelta(days=1 - days)
        except OverflowError:
            raise ValueError("days is out of range") from None
    return days


DaysWindow = Annotated[int, AfterValidator(_first_day_is_a_date)]


class WorkspaceUpdate(BaseModel):
    """Request model for updating workspace.

    Issue #276: Slug removed.
    """

    name: str | None = Field(None, min_length=1, max_length=255, pattern=NO_NUL_PATTERN)
    # #1743: capped in WorkspaceService.update_workspace, not here, so a
    # description stored before the cap can be saved back unchanged (the
    # settings form always resends it — the #1193 lesson).
    description: str | None = Field(None, pattern=NO_NUL_PATTERN)


class WorkspaceResponse(BaseModel):
    """Response model for workspace.

    Issue #276: Slug removed.
    """

    id: UUID
    name: str
    description: str | None
    owner_user_id: str
    plan_name: str
    member_count: int
    context_count: int
    # The effective context cap, so clients never re-derive it (#1487). The web
    # UI used to hardcode "free means 1", which ignored the PLAN_*_MAX_CONTEXTS
    # settings overrides, the purchasable addon bonus, and basic/pro entirely.
    # Serve the same number the create path enforces, from the same property.
    max_contexts: int
    created_at: str
    current_user_role: str | None = None  # Current user's role in this workspace
    analyses_enabled: bool = False  # Memory Analysis allowlist (#497)
    # #2918: the workspace is suspended because its owner owns more workspaces
    # than their allowance. Filled by the list (every row, members' too) and
    # false elsewhere; always false unless WORKSPACE_SLOT_SUSPENSION=enforce.
    slot_suspended: bool = False
    # #3378: "profile" for a workspace that belongs to a host profile
    # (HOST_PROFILES), "standard" otherwise. A profile is enabled only outside
    # production (HOST_PROFILES_ALLOW_ENABLED, config/settings.py); every other
    # deployment has "standard" workspaces only. The profile id is not returned.
    kind: Literal["standard", "profile"] = "standard"

    class Config:
        from_attributes = True


class CredentialsStatusInfo(BaseModel):
    """Credentials status information for member."""

    api_key_count: int = 0
    api_key_visible: bool = False
    claude_app_visible: bool | None = None  # None = not created
    chatgpt_app_visible: bool | None = None
    custom_app_count: int = 0


class ContextStatsItem(TZAwareBaseModel):
    """Context usage statistics item.

    Issue #249: Per-context statistics for workspace overview.
    """

    context_id: str
    context_name: str
    memory_count: int
    last_activity: datetime | None
    member_count: int
    api_calls_week: int = 0
    active_users_week: int = 0
    avg_response_time_ms: float = 0.0


class WorkspaceTotals(BaseModel):
    """Workspace-wide totals.

    Issue #249: Summary totals for all contexts.

    ``active_users_week`` is the number of distinct users over the same
    7-day, context-scoped usage rows as the per-context counts (#2744); a
    user active in several contexts is counted once, so it is not the sum
    of the per-context values.
    """

    memory_count: int
    active_users_week: int = 0


class WorkspaceContextStatsResponse(BaseModel):
    """Response model for context statistics.

    Issue #249: GET /api/v1/workspaces/{workspace_id}/contexts/stats
    """

    contexts: list[ContextStatsItem]
    total_contexts: int
    workspace_totals: WorkspaceTotals


class DailyUsageItem(BaseModel):
    """Daily usage statistics item.

    Issue #249: Time-series usage data for context.
    """

    date: str
    api_calls: int
    unique_users: int


class UserActivityItem(TZAwareBaseModel):
    """User activity statistics item.

    Issue #249: Per-user activity breakdown.
    """

    user_id: str
    user_name: str | None
    user_email: str | None
    api_calls: int
    last_activity: datetime | None


class ContextUsageTimelineResponse(BaseModel):
    """Response model for context usage timeline.

    Issue #249: GET /api/v1/workspaces/{workspace_id}/contexts/{context_id}/usage-timeline
    """

    context_id: str
    context_name: str
    daily_usage: list[DailyUsageItem]
    total_calls: int


class ContextUserActivityResponse(BaseModel):
    """Response model for context user activity.

    Issue #249: GET /api/v1/workspaces/{workspace_id}/contexts/{context_id}/user-activity
    """

    context_id: str
    context_name: str
    users: list[UserActivityItem]
    total_users: int


class DailyMemoryCount(BaseModel):
    """Daily memory count item for timeline.

    Issue #275 Task 6: Memory timeline visualization.
    """

    date: str
    count: int


class MemoryTimelineResponse(BaseModel):
    """Response model for workspace memory timeline.

    Issue #275 Task 6: GET /api/v1/workspaces/{workspace_id}/memory-timeline
    """

    workspace_id: str
    workspace_name: str
    daily_counts: list[DailyMemoryCount]
    memories_created_in_period: int  # Renamed for clarity
    period_start: str
    period_end: str


class TimelineItem(BaseModel):
    """Timeline data point.

    Issue #265: P1-6 - Type-safe timeline.
    """

    date: str
    count: int


class SearchTimelineItem(BaseModel):
    """Search timeline data point with anonymous/authenticated split.

    Issue #265: P1-6 - Type-safe timeline.
    """

    date: str
    total: int
    anonymous: int
    authenticated: int


class ResourceIngestStats(BaseModel):
    """Resource Ingest API statistics.

    Issue #265: Public API usage stats.
    """

    total_events: int
    last_n_days: int
    avg_per_day: float
    active_tokens: int
    timeline: list[TimelineItem]  # P1-6: Type-safe


class PublicSearchStats(BaseModel):
    """Public Search API statistics.

    Issue #265: Public API usage stats.
    """

    total_searches: int
    last_n_days: int
    anonymous: int
    authenticated: int
    timeline: list[SearchTimelineItem]  # P1-6: Type-safe


class PublicAPIStatsResponse(BaseModel):
    """Response model for public API statistics.

    Issue #265: GET /api/v1/workspaces/{workspace_id}/contexts/{context_id}/public-api-stats
    """

    resource_ingest: ResourceIngestStats
    public_search: PublicSearchStats


class WorkspaceMemberResponse(BaseModel):
    """Response model for workspace member."""

    user_id: str
    user_name: str | None = None
    user_email: str | None = None
    role: str
    joined_at: str | None
    # #1943: no seat on the workspace's plan — refused until the plan carries
    # enough seats or a member is removed (the owner always has a seat).
    seat_paused: bool = False
    credentials_status: CredentialsStatusInfo | None = None  # New: credentials info

    # User activity fields
    last_login_at: str | None = None
    # Issue #246: current_context_id removed

    # Issue #234: Context access restriction
    allowed_context_ids: list[str] | None = None

    class Config:
        from_attributes = True


# One text for both requests that carry a member's context access list (#2326).
_ALLOWED_CONTEXT_IDS_DESCRIPTION = (
    "List of context IDs the member can access. "
    "null = not set: a member reaches no context, a viewer every shared context. "
    "[] = no context access. "
    "[uuid1, uuid2, ...] = only these contexts. "
    "Ignored for owners and admins."
)


class AddMemberRequest(BaseModel):
    """Request model for adding member."""

    user_id: str = Field(..., min_length=1, pattern=NO_NUL_PATTERN)
    role: str = Field(..., pattern=r"^(owner|admin|member|viewer)$")
    # #2326: optional, so a caller that sends no list keeps today's "not set"
    # row (unlike an invitation, which requires one for a member or viewer).
    allowed_context_ids: list[UUID] | None = Field(
        None, description=_ALLOWED_CONTEXT_IDS_DESCRIPTION
    )


class UpdateMemberRoleRequest(BaseModel):
    """Request model for updating member role."""

    role: str = Field(..., pattern=r"^(owner|admin|member|viewer)$")


class UpdateMemberContextAccessRequest(BaseModel):
    """Request model for updating member's context access.

    Issue #234: Context access restriction for member/viewer.
    """

    # #1693: UUID-typed, so a malformed entry is a canonical 422 (VAL-001) at the
    # request boundary instead of a 500 from an unguarded ``UUID(...)``.
    allowed_context_ids: list[UUID] | None = Field(
        None, description=_ALLOWED_CONTEXT_IDS_DESCRIPTION
    )


# ============================================================================
# Workspace CRUD Endpoints
# ============================================================================


@router.post("", response_model=WorkspaceResponse, status_code=201)
async def create_workspace(
    body: WorkspaceCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Create a new workspace.

    The authenticated user becomes the workspace owner.

    Issue #149: Plan tier enforcement - check multi-workspace restrictions.
    """
    user = await get_current_user(request)
    workspace_service = WorkspaceService(db)

    # Issue #149: Check if user can create another workspace
    from services.quota_service import QuotaService

    quota_service = QuotaService(db)
    can_create, error = await quota_service.check_workspace_creation_allowed(
        user["user_id"], raise_on_denied=True
    )

    # #3393: the key is stored like one of the external-key routes.
    if body.openai_api_key:
        refuse_unaccepted_key_kind("openai")

    # Issue #169: Pass default context settings
    workspace = await workspace_service.create_workspace(
        name=body.name,
        owner_user_id=user["user_id"],
        openai_api_key=body.openai_api_key,
        description=body.description,
        default_context_name=body.default_context_name,
        default_context_summary=body.default_context_summary,
        default_context_usage_guide=body.default_context_usage_guide,
        default_context_embedding_model=body.default_context_embedding_model,
    )

    # Get member and context counts
    stats = await workspace_service.get_workspace_stats(workspace.id)

    return WorkspaceResponse(
        id=workspace.id,
        name=workspace.name,
        description=workspace.description,
        owner_user_id=workspace.owner_user_id,
        plan_name=workspace.plan_name,
        member_count=stats["member_count"],
        context_count=stats["context_count"],
        max_contexts=workspace.effective_max_contexts,
        kind=workspace.kind,
        created_at=to_utc_iso(workspace.created_at) or "",
        analyses_enabled=check_workspace_in_allowlist(workspace.id),
    )


@router.get("", response_model=list[WorkspaceResponse])
async def list_workspaces(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """List all workspaces user belongs to."""
    user = await get_current_user(request)
    workspace_service = WorkspaceService(db)

    workspaces = await workspace_service.list_user_workspaces(user["user_id"])
    # #2918: one statement for the whole list, none unless the mode is enforce.
    suspended = await suspended_workspace_ids(db, [w.id for w in workspaces])

    # Get stats and user role for each workspace
    result = []
    for workspace in workspaces:
        stats = await workspace_service.get_workspace_stats(workspace.id)

        # Get current user's role in this workspace
        member = await workspace_service.get_member(
            workspace.id, user["user_id"], raise_if_not_found=False
        )
        user_role: str | None = member.role if member else None

        result.append(
            WorkspaceResponse(
                id=workspace.id,
                name=workspace.name,
                description=workspace.description,
                owner_user_id=workspace.owner_user_id,
                plan_name=workspace.plan_name,
                member_count=stats["member_count"],
                context_count=stats["context_count"],
                max_contexts=workspace.effective_max_contexts,
                kind=workspace.kind,
                created_at=to_utc_iso(workspace.created_at) or "",
                current_user_role=user_role,
                analyses_enabled=check_workspace_in_allowlist(workspace.id),
                slot_suspended=workspace.id in suspended,
            )
        )

    return result


@router.get("/{workspace_id}", response_model=WorkspaceResponse)
async def get_workspace(
    workspace_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Get workspace details."""
    user = await get_current_user(request)
    workspace_service = WorkspaceService(db)
    perm_service = PermissionService(db)

    # Check access
    await perm_service.check_workspace_access(
        user["user_id"], workspace_id, required_role=WorkspaceRole.MEMBER
    )

    workspace = await workspace_service.get_workspace(workspace_id)
    stats = await workspace_service.get_workspace_stats(workspace_id)

    return WorkspaceResponse(
        id=workspace.id,
        name=workspace.name,
        description=workspace.description,
        owner_user_id=workspace.owner_user_id,
        plan_name=workspace.plan_name,
        member_count=stats["member_count"],
        context_count=stats["context_count"],
        max_contexts=workspace.effective_max_contexts,
        kind=workspace.kind,
        created_at=to_utc_iso(workspace.created_at) or "",
        analyses_enabled=check_workspace_in_allowlist(workspace.id),
    )


@router.put("/{workspace_id}", response_model=WorkspaceResponse)
async def update_workspace(
    workspace_id: UUID,
    body: WorkspaceUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Update workspace details (name, description).

    Issue #276: Slug removed.

    Requires owner role.
    """
    user = await get_current_user(request)
    workspace_service = WorkspaceService(db)
    perm_service = PermissionService(db)

    # Check owner access (Settings is owner-only)
    await perm_service.check_workspace_owner(user["user_id"], workspace_id)

    workspace = await workspace_service.update_workspace(
        workspace_id=workspace_id,
        name=body.name,
        description=body.description,
    )

    stats = await workspace_service.get_workspace_stats(workspace_id)

    return WorkspaceResponse(
        id=workspace.id,
        name=workspace.name,
        description=workspace.description,
        owner_user_id=workspace.owner_user_id,
        plan_name=workspace.plan_name,
        member_count=stats["member_count"],
        context_count=stats["context_count"],
        max_contexts=workspace.effective_max_contexts,
        kind=workspace.kind,
        created_at=to_utc_iso(workspace.created_at) or "",
        analyses_enabled=check_workspace_in_allowlist(workspace.id),
    )


@router.delete("/{workspace_id}", status_code=204)
async def delete_workspace(
    workspace_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Delete workspace (soft delete).

    Requires owner role. Returns 409 ``BILLING-005`` while a paid subscription
    is still running for the workspace, including a scheduled cancellation
    (Issue #1940).
    """
    user = await get_current_user(request)
    workspace_service = WorkspaceService(db)
    perm_service = PermissionService(db)

    # SECURITY: Workspace boundary check for destructive operation
    # Issue #269: check_workspace_owner verifies ownership (sufficient for security)
    # Additional owner_user_id check for extra safety on destructive operations
    # #2918: deleting is the owner's way out of a slot suspension too.
    await perm_service.check_workspace_owner(
        user["user_id"], workspace_id, slot=SlotPolicy.OWNER_MANAGEMENT
    )

    # Double verification for destructive operation
    from models.auth import Workspace

    workspace_result = await db.execute(select(Workspace).where(Workspace.id == workspace_id))
    workspace = workspace_result.scalar_one_or_none()

    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")

    if workspace.owner_user_id != user["user_id"]:
        raise HTTPException(
            status_code=403, detail="Only the workspace owner can delete the workspace."
        )

    await workspace_service.delete_workspace(workspace_id, deleted_by=user["user_id"])


@router.put("/{workspace_id}/switch")
async def switch_workspace(
    workspace_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Switch to a different workspace.

    Updates the user's current_workspace_id to the specified workspace.
    Requires the user to have at least viewer access to the workspace.
    """
    user = await get_current_user(request)
    perm_service = PermissionService(db)

    # Verify the user can access this workspace. VIEWER is the floor on purpose:
    # the workspace switcher lists every workspace the user belongs to (incl.
    # viewer-role memberships), and switching only sets current_workspace_id — a
    # mutable UI preference that is never trusted for authorization (see
    # PermissionService.resolve_resource_by_slug contract). A viewer who can
    # already read the workspace must be able to enter it; requiring MEMBER here
    # left viewers listed-but-unenterable (403 role_too_low). All real access is
    # still enforced per-operation downstream.
    await perm_service.check_workspace_access(
        user["user_id"], workspace_id, required_role=WorkspaceRole.VIEWER
    )

    # Update user's current workspace
    user_result = await db.execute(select(User).where(User.user_id == user["user_id"]))
    user_record = user_result.scalar_one_or_none()

    if user_record:
        user_record.current_workspace_id = workspace_id
        # Issue #246: current_context_id assignment removed (column deleted)

        await db.commit()
        logger.info(
            "org_switched_context_not_assigned",
            user_id=user["user_id"],
            workspace_id=str(workspace_id),
            reason="User must explicitly choose context for security",
        )

    return {"status": "ok", "workspace_id": str(workspace_id)}


# ============================================================================
# Workspace Member Management Endpoints
# ============================================================================


@router.get("/{workspace_id}/members", response_model=list[WorkspaceMemberResponse])
async def list_members(
    workspace_id: UUID,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """List all members of workspace.

    Issue #1164: session member+ (unchanged) OR workspace-owner API key.
    """
    workspace_service = WorkspaceService(db)

    # Issue #1164: session keeps member+ gate; API key requires owner; OAuth 403.
    await authorize_workspace_management(
        user, workspace_id, db, session_required_role=WorkspaceRole.MEMBER
    )

    members = await workspace_service.list_members(workspace_id)
    # #1943: ``list_members`` is ordered by the seat ranking, so the first
    # ``seat_limit`` rows hold the seats and the rest are paused — the flag
    # is the row's position, no second query, and it cannot drift from the
    # order the list is shown in.
    workspace_row = await db.get(Workspace, workspace_id)
    seats = seat_limit(workspace_row) if workspace_row is not None else len(members)
    owner_user_id = workspace_row.owner_user_id if workspace_row is not None else None

    # Fetch user details + credentials status for each member
    from sqlalchemy import and_, func

    from models.auth import APIKey, OAuth2Client

    member_responses = []
    for position, m in enumerate(members):
        # Get user details from database
        user_result = await db.execute(select(User).where(User.user_id == m.user_id))
        user_record = user_result.scalar_one_or_none()

        # Issue #246: current_context_id removed - skip context lookup
        # Get current context if user has one
        # if user_record and user_record.current_context_id:
        #     context_result = await db.execute(
        #         select(Context.name, Context.display_name, Context.is_private, Context.created_by)
        #         .where(
        #             Context.id == user_record.current_context_id,
        #             Context.deleted_at.is_(None)
        #         )
        #     )
        #     context = context_result.one_or_none()
        #     if context:
        #         # Issue #165: Privacy check - only show context name if:
        #         # 1. Context is shared (is_private=False), OR
        #         # 2. Viewing user is the creator
        #         current_user_id = user["user_id"]
        #
        #         if not context.is_private or context.created_by == current_user_id:
        #         else:
        #             # Private context, non-creator: mask the name

        # Get credentials status (API Keys + OAuth Apps)
        # API Keys
        api_keys_result = await db.execute(
            select(
                func.count(APIKey.id).label("api_key_count"),
                func.bool_or(APIKey.hidden_at.is_(None)).label("any_visible"),
            ).where(
                and_(
                    APIKey.user_id == m.user_id,
                    APIKey.workspace_id == workspace_id,
                    APIKey.revoked_at.is_(None),
                )
            )
        )
        api_key_stats = api_keys_result.one_or_none()
        api_key_count = (
            api_key_stats.api_key_count if api_key_stats and api_key_stats.api_key_count else 0
        )
        api_key_visible = (
            bool(api_key_stats.any_visible)
            if api_key_stats and api_key_stats.any_visible is not None
            else False
        )

        # OAuth Apps by provider
        oauth_apps_result = await db.execute(
            select(OAuth2Client).where(
                and_(
                    OAuth2Client.owner_id == m.user_id,
                    OAuth2Client.workspace_id == workspace_id,
                )
            )
        )
        oauth_apps = oauth_apps_result.scalars().all()

        claude_app = next((a for a in oauth_apps if a.provider == "claude"), None)
        chatgpt_app = next((a for a in oauth_apps if a.provider == "chatgpt"), None)
        custom_apps = [a for a in oauth_apps if a.provider == "custom"]

        credentials_status = CredentialsStatusInfo(
            api_key_count=api_key_count,
            api_key_visible=api_key_visible,
            claude_app_visible=claude_app.hidden_at is None if claude_app else None,
            chatgpt_app_visible=chatgpt_app.hidden_at is None if chatgpt_app else None,
            custom_app_count=len(custom_apps),
        )

        member_responses.append(
            WorkspaceMemberResponse(
                user_id=m.user_id,
                user_name=user_record.name if user_record else None,
                user_email=user_record.email if user_record else None,
                role=m.role,
                joined_at=to_utc_iso(m.joined_at),
                # #1943: past the seats — unless the row is the owner (role or
                # ``owner_user_id``), who the refusal never pauses either.
                seat_paused=position >= seats
                and m.role != WorkspaceRole.OWNER
                and m.user_id != owner_user_id,
                credentials_status=credentials_status,
                last_login_at=to_utc_iso(user_record.last_login_at) if user_record else None,
                # Issue #234: the context access list, as strings
                allowed_context_ids=_context_ids_str(m.allowed_context_ids),
            )
        )

    return member_responses


def _reject_programmatic_owner_assignment(principal, role) -> None:
    """A programmatic (API-key) member mutation must NOT assign the owner role —
    ownership changes go through the dedicated transfer flow (#254). Shared by
    add_member and update_member_role so the rule stays identical on both."""
    if principal.kind == "api_key" and role == WorkspaceRole.OWNER:
        raise ValidationError(
            "Programmatic member management cannot assign the owner role; "
            "use the ownership transfer flow.",
            field="role",
        )


async def _validated_context_ids(
    db: AsyncSession, workspace_id: UUID, ids: list[UUID] | None
) -> list[UUID] | None:
    """The context access list a request may store for a member of ``workspace_id``.

    ``None`` (not set) and ``[]`` (no context) pass through. Otherwise every id
    must be a live context of the workspace; two spellings of one id parse to
    the same UUID (#1693) and are kept once, in order. Shared by the add and
    the context-access routes so both answer the same (#2326).

    Raises:
        HTTPException: 400 naming the ids that are not live contexts of the
            workspace (another workspace's, a deleted one, an unknown one).
    """
    if not ids:
        return ids
    context_result = await db.execute(
        select(Context.id).where(
            Context.workspace_id == workspace_id,
            Context.id.in_(ids),
            Context.deleted_at.is_(None),
        )
    )
    valid_ids = {row[0] for row in context_result.all()}
    # Compared as UUIDs, not strings: an uppercase / braced spelling of a
    # context that exists is the same id (#1693).
    invalid_ids = set(ids) - valid_ids
    if invalid_ids:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid context IDs: {sorted(str(i) for i in invalid_ids)}",
        )
    return list(dict.fromkeys(ids))


def _context_count(ids: list[UUID] | None) -> int | str:
    """The list size for an audit row; ``"not_set"`` (the service log's spelling) for no list."""
    return len(ids) if ids is not None else "not_set"


def _context_ids_str(ids: list[UUID] | None) -> list[str] | None:
    """A stored context access list as response strings (``None`` stays ``None``)."""
    return [str(i) for i in ids] if ids is not None else None


@router.post("/{workspace_id}/members", response_model=WorkspaceMemberResponse, status_code=201)
async def add_member(
    workspace_id: UUID,
    body: AddMemberRequest,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Add a member to the workspace, optionally with its context access list.

    Issue #1164: session admin+ (unchanged) OR workspace-owner API key; OAuth
    access tokens are refused (403). Programmatic principals cannot assign
    ``owner`` (422) — owner assignment stays with the ownership-transfer flow.

    `allowed_context_ids` (#2326) is optional. Left out or `null`, the
    member's list is not set, as before; `[]` gives no context; a list must
    name live contexts of this workspace (else 400 `Invalid context IDs`).
    What the list means per role:

    | Role | Not set (`null`) | Empty (`[]`) | A list |
    |------|------------------|--------------|--------|
    | Owner / Admin | Every context (the list is ignored) | Every context | Every context |
    | Member | No context until one is assigned | No context | Exactly these contexts |
    | Viewer | Every shared context | No context | Exactly these contexts |

    A private context stays open only to its creator, whatever the list says.
    The list is kept across role changes; change it later with
    `PUT /api/v1/workspaces/{workspace_id}/members/{user_id}/context-access`.
    """
    workspace_service = WorkspaceService(db)

    principal = await authorize_workspace_management(
        user, workspace_id, db, session_required_role=WorkspaceRole.ADMIN
    )
    _reject_programmatic_owner_assignment(principal, body.role)

    allowed_context_ids = await _validated_context_ids(db, workspace_id, body.allowed_context_ids)

    # Issue #1164 / #3163: audit the mutation (API key and session). Added
    # before the service call so it commits atomically with the membership.
    await audit_programmatic_workspace_action(
        db,
        principal,
        user,
        workspace_id,
        action="workspace_member_added",
        target=body.user_id,
        metadata={
            "role": str(body.role),
            "context_count": _context_count(allowed_context_ids),
        },
    )

    member = await workspace_service.add_member(
        workspace_id=workspace_id,
        user_id=body.user_id,
        role=body.role,
        invited_by=user["user_id"],
        allowed_context_ids=allowed_context_ids,
    )

    return WorkspaceMemberResponse(
        user_id=member.user_id,
        role=member.role,
        joined_at=to_utc_iso(member.joined_at),
        allowed_context_ids=_context_ids_str(member.allowed_context_ids),
    )


@router.put("/{workspace_id}/members/{user_id}", response_model=WorkspaceMemberResponse)
async def update_member_role(
    workspace_id: UUID,
    user_id: MemberUserId,
    body: UpdateMemberRoleRequest,
    current_user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Update member's role.

    Issue #1164: session admin+ (unchanged) OR workspace-owner API key.
    Programmatic principals cannot assign ``owner`` (422).
    """
    workspace_service = WorkspaceService(db)

    principal = await authorize_workspace_management(
        current_user, workspace_id, db, session_required_role=WorkspaceRole.ADMIN
    )

    _reject_programmatic_owner_assignment(principal, body.role)

    # Issue #254: Prevent users from changing their own role
    if user_id == current_user["user_id"]:
        raise HTTPException(
            status_code=403,
            detail="Cannot modify your own role. Another administrator must change your role.",
        )

    # Issue #254: Prevent non-owners from changing owner's role. The caller's
    # membership comes from the authorization result (owner for the API-key
    # principal by construction; the session caller's own row otherwise) — no
    # second lookup needed.
    caller_is_owner = principal.member.role == WorkspaceRole.OWNER
    target_member = await workspace_service.get_member(workspace_id, user_id)
    if target_member.role == WorkspaceRole.OWNER and not caller_is_owner:
        raise HTTPException(
            status_code=403,
            detail="Only the owner can change the owner's role.",
        )

    await audit_programmatic_workspace_action(
        db,
        principal,
        current_user,
        workspace_id,
        action="workspace_member_role_changed",
        target=user_id,
        metadata={"new_role": str(body.role)},
    )

    member = await workspace_service.update_member_role(
        workspace_id=workspace_id,
        user_id=user_id,
        new_role=body.role,
        actor_user_id=current_user["user_id"],
    )

    return WorkspaceMemberResponse(
        user_id=member.user_id,
        role=member.role,
        joined_at=to_utc_iso(member.joined_at),
        # The list as stored: a member with none who becomes a viewer gets [].
        allowed_context_ids=_context_ids_str(member.allowed_context_ids),
    )


@router.put("/{workspace_id}/members/{user_id}/context-access")
async def update_member_context_access(
    workspace_id: UUID,
    user_id: MemberUserId,
    body: UpdateMemberContextAccessRequest,
    current_user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Set a member's context access list.

    Issue #234: Context access restriction for member/viewer.

    - `allowed_context_ids: null`: not set
    - `allowed_context_ids: []`: no context
    - `allowed_context_ids: [uuid1, uuid2]`: exactly these contexts; every id
      must be a live context of this workspace (else 400 `Invalid context IDs`)

    | Role | Not set (`null`) | Empty (`[]`) | A list |
    |------|------------------|--------------|--------|
    | Owner / Admin | Every context (the list is ignored) | Every context | Every context |
    | Member | No context until one is assigned | No context | Exactly these contexts |
    | Viewer | Every shared context | No context | Exactly these contexts |

    A private context stays open only to its creator, whatever the list says.
    The list is kept across role changes. It can also be given when the
    member is added (`POST /api/v1/workspaces/{workspace_id}/members`).

    Auth: a session admin or owner, or a workspace-owner API key (#2326,
    audited); OAuth access tokens are refused (403).
    """
    workspace_service = WorkspaceService(db)

    principal = await authorize_workspace_management(
        current_user, workspace_id, db, session_required_role=WorkspaceRole.ADMIN
    )

    allowed_context_ids = await _validated_context_ids(db, workspace_id, body.allowed_context_ids)

    # Added before the service call, which commits it with the change (#2326).
    await audit_programmatic_workspace_action(
        db,
        principal,
        current_user,
        workspace_id,
        action="workspace_member_context_access_set",
        target=user_id,
        metadata={"context_count": _context_count(allowed_context_ids)},
    )

    member = await workspace_service.update_member_context_access(
        workspace_id=workspace_id,
        user_id=user_id,
        allowed_context_ids=allowed_context_ids,
        actor_user_id=current_user["user_id"],
    )

    return {
        "status": "ok",
        "user_id": member.user_id,
        "allowed_context_ids": _context_ids_str(member.allowed_context_ids),
    }


class MemberContextAccessContext(BaseModel):
    """A context the context access dialog offers for one member (#2327)."""

    id: UUID
    name: str
    display_name: str | None = None
    summary: str | None = None
    is_private: bool
    # The member's own private context (or one of an account linked to the
    # member, #1784): assignable to them, to nobody else.
    is_own_private: bool = False


class MemberContextAccessResponse(BaseModel):
    """A member's context access list and the contexts it may hold (#2327)."""

    user_id: str
    role: str
    allowed_context_ids: list[UUID] | None = None
    contexts: list[MemberContextAccessContext]


@router.get(
    "/{workspace_id}/members/{user_id}/context-access",
    response_model=MemberContextAccessResponse,
)
async def get_member_context_access(
    workspace_id: UUID,
    user_id: MemberUserId,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
) -> MemberContextAccessResponse:
    """A member's context access list and the contexts it can be given.

    #2327: the members page's context access dialog. ``contexts`` holds every
    live shared context of the workspace and the member's own private ones
    (``is_own_private``), by name; another account's private context is never
    listed. A private context stays open to its creator and the accounts
    linked to it (#1784) only, so it is offered to them alone.

    Session admin+ or a workspace-owner API key (OAuth 403); 404 when
    ``user_id`` is not a member of the workspace.
    """
    await authorize_workspace_management(
        user, workspace_id, db, session_required_role=WorkspaceRole.ADMIN
    )
    member = await WorkspaceService(db).get_member(workspace_id, user_id, raise_if_not_found=False)
    if member is None:
        raise NotFoundException("Member")

    owners = await linked_user_ids(db, user_id)
    result = await db.execute(
        select(Context)
        .where(
            Context.workspace_id == workspace_id,
            Context.deleted_at.is_(None),
            or_(Context.is_private.is_(False), Context.created_by.in_(owners)),
        )
        .order_by(Context.name)
    )
    contexts = [
        MemberContextAccessContext(
            id=c.id,
            name=c.name,
            display_name=c.display_name,
            summary=c.summary,
            is_private=c.is_private,
            is_own_private=c.is_private and c.created_by in owners,
        )
        for c in result.scalars().all()
    ]
    return MemberContextAccessResponse(
        user_id=member.user_id,
        role=member.role,
        allowed_context_ids=(
            None if member.allowed_context_ids is None else list(member.allowed_context_ids)
        ),
        contexts=contexts,
    )


@router.delete("/{workspace_id}/members/{user_id}", status_code=204)
async def remove_member(
    workspace_id: UUID,
    user_id: MemberUserId,
    current_user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Remove member from workspace.

    The member's private contexts are deleted with everything in them,
    including entries others wrote there while a context was shared; the
    member's entries in other members' private contexts are deleted too.
    Shared contexts (and connector write targets), and the member's entries
    in them, move to the owner.

    Issue #217: owner role only. Cannot remove owner.
    Issue #1164: session owner (unchanged) OR workspace-owner API key.
    """
    workspace_service = WorkspaceService(db)

    # Both session and API-key principals must be owner here (#217).
    principal = await authorize_workspace_management(
        current_user, workspace_id, db, session_required_role=WorkspaceRole.OWNER
    )

    await audit_programmatic_workspace_action(
        db,
        principal,
        current_user,
        workspace_id,
        action="workspace_member_removed",
        target=user_id,
    )

    await workspace_service.remove_member(
        workspace_id, user_id, actor_user_id=current_user["user_id"]
    )


# ============================================================================
# Workspace Statistics
# ============================================================================


async def _resolve_workspace_context(
    perm_service: PermissionService,
    member: WorkspaceMember,
    user: dict,
    workspace_id: UUID,
    context_id: UUID,
) -> None:
    """A per-context dashboard reads a live context of ``workspace_id`` and,
    for a caller below admin, only one it can open (its context access list
    and context privacy); anything else is the uniform ``Context not found``.
    Owners and admins keep the view the workspace context stats give them."""
    from services.capacity_lock import CapacityPolicy
    from utils.exceptions import NotFoundException

    if member.role in (WorkspaceRole.OWNER, WorkspaceRole.ADMIN):
        found = (
            await perm_service.db.execute(
                select(Context.id).where(
                    Context.id == context_id,
                    Context.workspace_id == workspace_id,
                    Context.deleted_at.is_(None),
                )
            )
        ).first()
        if found is None:
            raise NotFoundException("Context", str(context_id))
        return
    context = await perm_service.resolve_context_for_workspace_read(
        user["user_id"],
        context_id,
        capacity=CapacityPolicy.ALLOWED,
        required_role=WorkspaceRole.MEMBER,
        key_workspace_id=user.get("api_key_workspace_id"),
    )
    if context.workspace_id != workspace_id:
        raise NotFoundException("Context", str(context_id))


async def _opened_context_ids(
    perm_service: PermissionService, member: WorkspaceMember, user_id: str, workspace_id: UUID
) -> set[UUID] | None:
    """The contexts a workspace total covers (#2325): every one for an owner
    or admin (``None``), else the ones the member can open — its context
    access list and context privacy, as ``get_accessible_contexts`` applies
    them."""
    if member.role in (WorkspaceRole.OWNER, WorkspaceRole.ADMIN):
        return None
    return {c.id for c in await perm_service.get_accessible_contexts(user_id, workspace_id)}


@router.get("/{workspace_id}/stats")
async def get_workspace_stats(
    workspace_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Get workspace statistics.

    Owners and admins total every context; a member the contexts it can
    open (its context access list and context privacy, #2325).

    Returns:
        - total_memories: Total memories across the covered contexts
        - context_count: Number of covered contexts
        - member_count: Number of members
    """
    user = await get_current_user(request)
    workspace_service = WorkspaceService(db)
    perm_service = PermissionService(db)

    # SECURITY: Workspace boundary check
    # Issue #269: Membership verification is sufficient (no current_workspace_id required)
    # Users can access stats for any workspace they are a member of
    member = await perm_service.check_workspace_access(
        user["user_id"], workspace_id, required_role=WorkspaceRole.MEMBER
    )

    stats = await workspace_service.get_workspace_stats(
        workspace_id,
        context_ids=await _opened_context_ids(perm_service, member, user["user_id"], workspace_id),
    )

    return stats


@router.get("/{workspace_id}/contexts/stats", response_model=WorkspaceContextStatsResponse)
async def get_context_stats(
    workspace_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> WorkspaceContextStatsResponse:
    """Get per-context usage statistics.

    Issue #249: Context usage overview for workspace page.

    Returns context-level statistics including memory count, storage,
    last activity, and member count for each context.

    Security:
        - Requires workspace Member role or higher
        - Owners and admins see every context; a member sees the contexts it
          can open (its context access list and context privacy)

    Returns:
        WorkspaceContextStatsResponse with per-context stats and totals
    """
    user = await get_current_user(request)
    workspace_service = WorkspaceService(db)
    perm_service = PermissionService(db)

    # SECURITY: Workspace boundary check
    # Issue #269: Membership verification is sufficient (no current_workspace_id required)
    member = await perm_service.check_workspace_access(
        user["user_id"], workspace_id, required_role=WorkspaceRole.MEMBER
    )

    context_ids = await _opened_context_ids(perm_service, member, user["user_id"], workspace_id)

    stats = await workspace_service.get_context_stats(workspace_id, context_ids=context_ids)

    return WorkspaceContextStatsResponse(**stats)


@router.get(
    "/{workspace_id}/contexts/{context_id}/usage-timeline",
    response_model=ContextUsageTimelineResponse,
)
async def get_context_usage_timeline(
    workspace_id: UUID,
    context_id: UUID,
    request: Request,
    days: DaysWindow = 7,
    db: AsyncSession = Depends(get_db),
) -> ContextUsageTimelineResponse:
    """Get time-series usage statistics for a specific context.

    Issue #249: Context activity timeline for graphs.

    Args:
        workspace_id: Workspace ID
        context_id: Context ID
        days: Number of days to include (default: 7, max: 30)

    Returns:
        Daily API call counts and unique users
    """
    user = await get_current_user(request)
    workspace_service = WorkspaceService(db)
    perm_service = PermissionService(db)

    # SECURITY: Workspace boundary check
    # Issue #269: Membership verification is sufficient (no current_workspace_id required)
    member = await perm_service.check_workspace_access(
        user["user_id"], workspace_id, required_role=WorkspaceRole.MEMBER
    )

    await _resolve_workspace_context(perm_service, member, user, workspace_id, context_id)

    # Limit days to prevent excessive queries
    days = min(days, 30)

    timeline = await workspace_service.get_context_usage_timeline(workspace_id, context_id, days)

    return ContextUsageTimelineResponse(**timeline)


@router.get(
    "/{workspace_id}/contexts/{context_id}/user-activity",
    response_model=ContextUserActivityResponse,
)
async def get_context_user_activity(
    workspace_id: UUID,
    context_id: UUID,
    request: Request,
    days: DaysWindow = 7,
    db: AsyncSession = Depends(get_db),
) -> ContextUserActivityResponse:
    """Get per-user activity statistics for a specific context.

    Issue #249: User activity breakdown for context.

    Args:
        workspace_id: Workspace ID
        context_id: Context ID
        days: Number of days to include (default: 7, max: 30)

    Returns:
        Per-user API call counts and last activity
    """
    user = await get_current_user(request)
    workspace_service = WorkspaceService(db)
    perm_service = PermissionService(db)

    # SECURITY: Workspace boundary check
    # Issue #269: Membership verification is sufficient (no current_workspace_id required)
    await perm_service.check_workspace_access(
        user["user_id"], workspace_id, required_role=WorkspaceRole.ADMIN
    )

    # Limit days to prevent excessive queries
    days = min(days, 30)

    activity = await workspace_service.get_context_user_activity(workspace_id, context_id, days)

    return ContextUserActivityResponse(**activity)


@router.get("/{workspace_id}/memory-timeline", response_model=MemoryTimelineResponse)
async def get_workspace_memory_timeline(
    workspace_id: UUID,
    request: Request,
    days: DaysWindow = 30,
    context_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
) -> MemoryTimelineResponse:
    """Get workspace memory creation timeline.

    Issue #275 Task 6: Memory count timeline visualization.
    Issue #134: Optional context_id filter for dashboard global filter.
    """
    user = await get_current_user(request)
    workspace_service = WorkspaceService(db)
    perm_service = PermissionService(db)

    member = await perm_service.check_workspace_access(
        user["user_id"], workspace_id, required_role=WorkspaceRole.MEMBER
    )

    context_ids: set[UUID] | None = None
    if context_id is not None:
        await _resolve_workspace_context(perm_service, member, user, workspace_id, context_id)
    else:
        # #2325: the aggregate covers the contexts the caller can open.
        context_ids = await _opened_context_ids(perm_service, member, user["user_id"], workspace_id)

    days = min(days, 90)  # Performance limit

    timeline = await workspace_service.get_workspace_memory_timeline(
        workspace_id, days, context_id=context_id, context_ids=context_ids
    )

    return MemoryTimelineResponse(**timeline)


@router.get(
    "/{workspace_id}/contexts/{context_id}/public-api-stats", response_model=PublicAPIStatsResponse
)
async def get_context_public_api_stats(
    workspace_id: UUID,
    context_id: UUID,
    request: Request,
    days: DaysWindow = 7,
    db: AsyncSession = Depends(get_db),
) -> PublicAPIStatsResponse:
    """Get Public API usage statistics for a public context.

    Issue #265: Resource Ingest API and Public Search API stats.

    Args:
        workspace_id: Workspace ID
        context_id: Context ID
        days: Number of days (default: 7, max: 30)

    Returns:
        PublicAPIStatsResponse with resource_ingest and public_search stats

    Security:
        - Requires Workspace Member or higher
        - Context must be public (is_public=true)

    Example:
        GET /api/v1/workspaces/{workspace_id}/contexts/{context_id}/public-api-stats?days=7
    """
    # Get user from session
    user = await get_current_user(request)

    # Initialize services
    workspace_service = WorkspaceService(db)
    perm_service = PermissionService(db)

    # SECURITY: Workspace boundary check
    # Issue #269: Membership verification is sufficient (no current_workspace_id required)
    member = await perm_service.check_workspace_access(
        user["user_id"], workspace_id, required_role=WorkspaceRole.MEMBER
    )

    await _resolve_workspace_context(perm_service, member, user, workspace_id, context_id)

    # Limit days to prevent excessive queries
    days = min(days, 30)

    # Get public API stats (will raise ValidationError if context is not public)
    stats = await workspace_service.get_context_public_api_stats(workspace_id, context_id, days)

    return PublicAPIStatsResponse(**stats)


# ============================================================================
# OpenAI API Key Status (Issue #181)
# ============================================================================


@router.get(
    "/{workspace_id}/openai-key-status",
    response_model=OpenAIKeyStatusResponse,
    # Issue #1167: this probe is a BYOK read surface — 404 when ENABLE_BYOK
    # is false. Leaving it up would report has_key=false in deployments where
    # env keys serve embeddings, and the contexts page blocks creation on
    # has_key=false. Both frontend consumers degrade gracefully on failure.
    dependencies=[Depends(require_byok_enabled)],
)
async def check_openai_key_status(
    workspace_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> OpenAIKeyStatusResponse:
    """Check if workspace has valid OpenAI API key.

    Issue #181: OpenAI API key guidance in context creation.

    Returns status about whether workspace has an enabled OpenAI API key,
    and whether current user has permissions to configure it.

    Args:
        workspace_id: Workspace ID
        request: HTTP request
        db: Database session

    Returns:
        OpenAIKeyStatusResponse with has_key, can_configure, external_keys_url

    Raises:
        HTTPException 403: User not member of workspace
    """
    user = await get_current_user(request)
    perm_service = PermissionService(db)

    # Check access (any member can view) and get member info
    workspace_member = await perm_service.check_workspace_access(
        user["user_id"], workspace_id, required_role=WorkspaceRole.VIEWER
    )

    # Query for OpenAI key (prioritize workspace-scoped, fallback to user-scoped)
    # First try workspace-scoped
    stmt = select(ExternalAPIKey).where(
        ExternalAPIKey.workspace_id == workspace_id,
        ExternalAPIKey.key_name == "OPENAI_API_KEY",
        ExternalAPIKey.enabled.is_(True),
    )
    result = await db.execute(stmt)
    openai_key = result.scalar_one_or_none()
    # #3393: BYOK_KEY_KINDS may accept neither kind an OpenAI key serves, or
    # the language models only.
    settings = get_settings()
    kinds = accepted_key_kinds(settings)
    openai_accepted = "llm" in kinds or "embedding" in kinds

    # Fallback to user-scoped (legacy) if not found
    if not openai_key:
        stmt = select(ExternalAPIKey).where(
            ExternalAPIKey.workspace_id.is_(None),
            ExternalAPIKey.user_id == user["user_id"],  # Filter by user for user-scoped keys
            ExternalAPIKey.key_name == "OPENAI_API_KEY",
            ExternalAPIKey.enabled.is_(True),
        )
        result = await db.execute(stmt)
        openai_key = result.scalar_one_or_none()

    # Check if user can configure (owner/admin)
    can_configure = openai_accepted and workspace_member.role in (
        WorkspaceRole.OWNER,
        WorkspaceRole.ADMIN,
    )

    logger.info(
        f"User {user['user_id']} checked OpenAI key status for workspace {workspace_id}: "
        f"has_key={openai_key is not None}, can_configure={can_configure}"
    )

    # #1495: whether the workspace can EMBED is a different question from
    # whether it owns a key. The resolution chain ends at a platform
    # OPENAI_API_KEY, so a workspace with none of its own is served fine when
    # the deployment sets one — which is the documented deployment path and
    # what the Pro tier's managed_embeddings feature describes.
    #
    # The comment on this route already recorded the hazard ("would report
    # has_key=false in deployments where env keys serve embeddings") and #1167
    # handled the ENABLE_BYOK=false case by 404ing. This closes the other half:
    # BYOK enabled AND a platform key set, where every warning driven by
    # has_key fires against a workspace that is working perfectly.
    # The plan gate is NOT re-implemented here. #1030 lets a deployment restrict
    # the platform fallback to plans carrying managed_embeddings, and a second
    # copy of that condition would drift from the one the embedding path
    # enforces — which is precisely the defect this field exists to fix. One
    # function, both callers.
    import os

    from services.embedding_service import platform_fallback_allowed

    ws_row = (
        await db.execute(select(Workspace.plan_name).where(Workspace.id == workspace_id))
    ).scalar_one_or_none()

    embedding_available = (openai_key is not None and "embedding" in kinds) or (
        bool(os.getenv("OPENAI_API_KEY"))
        and ws_row is not None
        and platform_fallback_allowed(ws_row)
    )

    return OpenAIKeyStatusResponse(
        has_key=openai_key is not None and openai_accepted,
        embedding_available=embedding_available,
        can_configure=can_configure,
        external_keys_url="/integrations/external-keys",
    )


# ============================================================================
# Ownership transfer (Issue #1094)
# ============================================================================


class TransferOwnershipRequest(BaseModel):
    """Request to transfer workspace ownership to an existing member."""

    target_user_id: str = Field(
        ...,
        min_length=1,
        max_length=255,
        pattern=NO_NUL_PATTERN,
        description="User ID of an existing workspace member to promote to owner.",
    )


class TransferOwnershipResponse(BaseModel):
    """Result of an ownership transfer (or idempotent no-op)."""

    workspace_id: str
    previous_owner_id: str
    new_owner_id: str
    ownership_epoch: int
    changed: bool = Field(
        ..., description="False when the target already owned the workspace (no-op)."
    )


@router.post("/{workspace_id}/transfer-ownership", response_model=TransferOwnershipResponse)
async def transfer_workspace_ownership(
    workspace_id: UUID,
    body: TransferOwnershipRequest,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> TransferOwnershipResponse:
    """Transfer ownership of a workspace to an existing member.

    Current-owner-only and session-only (a Bearer API key / OAuth token is
    rejected 403 — a sensitive governance action must require a real browser
    session). The owner check binds to the **path** ``workspace_id``, never the
    caller's current workspace. Atomic single-owner invariant under a row lock,
    idempotent, and writes an audit row + bumps the ownership epoch on success.

    #2918, with ``WORKSPACE_SLOT_SUSPENSION=enforce``: a slot-suspended
    workspace answers 403 ``SLOT-001``; 409 ``SLOT-004`` when the new owner
    has no free workspace slot; 409 ``RES-002`` (``workspace_slots_busy``)
    while another change for the new owner is in progress (retry).
    """
    user_id = get_user_id(user)
    # Owner-only against the explicit path workspace_id (#389 cross-tenant guard).
    await PermissionService(db).check_workspace_owner(user_id, workspace_id)

    result = await WorkspaceOwnershipService(db).transfer_ownership(
        workspace_id=workspace_id,
        current_owner_id=user_id,
        target_user_id=body.target_user_id,
        performed_by_email=str(user.get("email") or user_id),
    )

    # Courtesy-notify the new owner (#1103) — only on an actual change (skip the
    # idempotent no-op), best-effort: the transfer already committed, so a
    # notification failure must never surface to the caller.
    if result.changed:
        await _notify_new_owner_best_effort(db, workspace_id, result.new_owner_id)

    return TransferOwnershipResponse(
        workspace_id=str(result.workspace_id),
        previous_owner_id=result.previous_owner_id,
        new_owner_id=result.new_owner_id,
        ownership_epoch=result.ownership_epoch,
        changed=result.changed,
    )
