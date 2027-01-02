"""Context management routes.

Issue #82: Context-based multi-collection support.
Issue #252: CRUD operations use session-only auth (SessionUser).
Issue #150: Read-only analytics (memory-stats, duplicates) accept API key auth (APIKeyOrSessionUser).

Provides CRUD operations for contexts with collection management.
Each context maps to a separate Qdrant collection for memory isolation.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.profile_read_views import profile_contexts
from auth.dependencies import APIKeyOrSessionUser, SessionUser, get_current_user
from auth.profile_reads import fixed_context_id, read_context, read_workspace
from auth.workspace_roles import ContextRole, WorkspaceRole, reaches_context
from config.constants import (
    CONTEXT_DESCRIPTION_MAX_LENGTH,
    CONTEXT_SUMMARY_MAX_LENGTH,
    CONTEXT_USAGE_GUIDE_MAX_LENGTH,
    NEVER_DELIVERED_AGE_DAYS,
    RESOURCE_ID_MAX_LENGTH,
    RESOURCE_ID_PATTERN,
)
from db.base import get_db
from models.api_base import TZAwareBaseModel
from models.auth import Context, Workspace, WorkspaceMember
from models.schemas import ContextExportResponse, RelatedTagItem
from models.sleep import SleepMode
from services.audit_rows import add_context_export_row
from services.capacity_lock import CapacityPolicy
from services.context_service import ContextListingFailedError, ContextService, TagSortMode
from services.exempt_tags import exempt_tags
from services.identity_link_service import linked_user_ids
from services.memory_listing import count_never_delivered
from services.permission_service import PermissionService
from services.plan_seats import writes_paused_context_ids
from services.workspace_side import additional_profile
from utils.datetime import to_utc_iso
from utils.exceptions import (
    AuthorizationError,
    BadRequestError,
    ConflictError,
    ContextNotInAccessListError,
    FeatureNotAvailableError,
    MemoryCloudException,
    NotFoundException,
    ValidationError,
)
from utils.logger import get_logger
from utils.query_bounds import NO_NUL_PATTERN

logger = get_logger(__name__)

router = APIRouter(prefix="/contexts", tags=["contexts"])


# ============================================================================
# Helper Functions
# ============================================================================


async def _handle_resource_id_duplicate_error(
    db: AsyncSession,
    resource_id: str,
    workspace_id: UUID,
    exclude_context_id: UUID | None = None,
) -> None:
    """Handle resource_id duplicate IntegrityError with descriptive message.

    Issue #276: Provide helpful error message showing which context uses the resource_id.

    Args:
        db: Database session
        resource_id: The duplicate resource_id
        workspace_id: Workspace to search in
        exclude_context_id: Context ID to exclude from search (for updates)

    Raises:
        HTTPException: 400 with descriptive error message
    """
    from models.auth import Context

    # Rollback to allow new query after IntegrityError
    await db.rollback()

    try:
        # Find which context is using this resource_id
        query = select(Context.id, Context.display_name, Context.name).where(
            and_(
                Context.resource_id == resource_id,
                Context.workspace_id == workspace_id,
                Context.deleted_at.is_(None),
            )
        )

        if exclude_context_id:
            query = query.where(Context.id != exclude_context_id)

        result = await db.execute(query)
        existing_ctx = result.one_or_none()

        if existing_ctx:
            ctx_id, display_name, name = existing_ctx
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Resource ID '{resource_id}' is already used by context '{display_name or name}' in this workspace. Please choose a different Resource ID.",
            )
    except HTTPException:
        raise
    except Exception as e:
        # Query failed - still show generic error
        logger.error(f"Failed to query duplicate resource_id: {e}")
        pass

    # Fallback error message
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        # #2284: ``ux_contexts_resource_id_active`` is server-wide; a clash
        # outside this workspace is not named (no cross-tenant disclosure).
        detail=(
            f"Resource ID '{resource_id}' is already used by another context on this "
            "server (it may belong to another workspace)."
        ),
    )


# ============================================================================
# Pydantic Models
# ============================================================================


class ContextCreate(BaseModel):
    """Request model for creating a context.

    Issue #146: Now requires embedding model selection (immutable after creation).
    """

    expected_workspace_id: UUID | None = Field(
        None, description="If supplied, refuse creation when a different workspace is selected."
    )
    name: str = Field(
        ...,
        min_length=1,
        max_length=100,
        pattern=r"^[a-z0-9_-]+$",
        description="Context name (lowercase alphanumeric, hyphen, underscore)",
    )
    display_name: str | None = Field(
        None,
        max_length=200,
        description="Human-readable display name (optional, defaults to name)",
    )
    description: str | None = Field(
        None,
        max_length=CONTEXT_DESCRIPTION_MAX_LENGTH,
        description="Optional context description",
    )
    summary: str | None = Field(
        None,
        max_length=CONTEXT_SUMMARY_MAX_LENGTH,
        description="LLM-oriented context summary",
    )
    usage_guide: str | None = Field(
        None,
        max_length=CONTEXT_USAGE_GUIDE_MAX_LENGTH,
        description="LLM-oriented memory usage guidelines",
    )
    embedding_model: str | None = Field(
        None,
        description="Embedding model for this context. Default: global EMBEDDING_MODEL setting. Immutable after creation.",
    )
    is_private: bool = Field(
        True,
        description="Privacy: TRUE=private (creator only), FALSE=shared (workspace members)",
    )


class ContextUpdate(BaseModel):
    """Request model for updating a context."""

    display_name: str | None = Field(
        None,
        max_length=200,
        description="Updated display name",
    )
    description: str | None = Field(
        None,
        max_length=CONTEXT_DESCRIPTION_MAX_LENGTH,
        description="Updated context description",
    )
    summary: str | None = Field(
        None,
        max_length=CONTEXT_SUMMARY_MAX_LENGTH,
        description="Updated context summary",
    )
    usage_guide: str | None = Field(
        None,
        max_length=CONTEXT_USAGE_GUIDE_MAX_LENGTH,
        description="Updated usage guidelines",
    )
    is_private: bool | None = Field(
        None,
        description="Privacy flag (Migration 034: Shared → Private removes non-owner members)",
    )
    is_public: bool | None = Field(
        None,
        description="Public flag (Issue #238: Public REST API access)",
    )
    resource_id: str | None = Field(
        None,
        max_length=RESOURCE_ID_MAX_LENGTH,
        pattern=RESOURCE_ID_PATTERN,
        description="Resource ID for contexts (lowercase alphanumeric, underscore, and hyphen)",
    )
    is_locked: bool | None = Field(
        None,
        description="When true, prevents this context from being deleted until unlocked.",
    )
    sleep_mode: SleepMode | None = Field(
        None,
        description="Sleep maintenance mode: full=all phases, edges_only=edge discovery+reindex, skip=none",
    )


class ContextResponse(TZAwareBaseModel):
    """Response model for context data."""

    feed_management_mode: str | None = Field(
        default=None, description="Feed ownership mode; display only"
    )
    public_mcp_endpoint_live: bool = Field(
        default=False,
        description=(
            "Whether the context backs a live public MCP endpoint, whose clients get the "
            "endpoint's own public description and usage guide; display only"
        ),
    )

    id: UUID = Field(..., description="Context UUID")
    workspace_id: UUID | None = Field(default=None, description="Workspace that owns this context")
    name: str = Field(..., description="Context name")
    display_name: str | None = Field(default=None, description="Human-readable display name")
    description: str | None = Field(default=None, description="Context description")
    summary: str | None = Field(default=None, description="LLM-oriented context summary")
    usage_guide: str | None = Field(default=None, description="LLM-oriented usage guidelines")
    is_default: bool = Field(..., description="Whether this is the default context")
    # Issue #246: is_current removed (context always explicit from Frontend URL)
    is_private: bool = Field(
        default=True, description="Privacy: TRUE=private, FALSE=shared"
    )  # Issue #165
    is_public: bool = Field(
        default=False, description="Public: TRUE=external API access, FALSE=internal"
    )  # Issue #238
    resource_id: str | None = Field(
        default=None, description="Resource ID for public contexts"
    )  # Issue #238
    # #1943: no writable slot on the workspace's plan — content writes are
    # refused until the plan carries enough contexts or an older one is deleted.
    writes_paused: bool = Field(
        default=False, description="Content writes paused: the plan has no slot for this context"
    )
    is_locked: bool = Field(
        default=False, description="When true, deletion is prevented until unlocked"
    )
    # #3091: the context stores connected clients' conversation turns.
    store_turns: bool = Field(
        default=False, description="Whether conversation turns are stored in this context"
    )
    sleep_mode: SleepMode = Field(
        default="skip", description="Sleep maintenance mode: full, edges_only, or skip"
    )
    created_by: str | None = Field(default=None, description="Creator user ID")  # Issue #165
    created_by_name: str | None = Field(default=None, description="Creator name")
    created_at: datetime = Field(..., description="Creation timestamp")
    updated_at: datetime | None = Field(default=None, description="Last update timestamp")
    # Issue #217: Search config summary for context card display
    use_rerank: bool | None = Field(default=None, description="Reranking enabled (Basic+ only)")
    reranker_provider: str | None = Field(
        default=None, description="Reranker provider: voyage/cohere"
    )
    # #3393: for every reader of the context; a provider name, never key material.
    external_reranker_provider: Literal["voyage", "cohere"] | None = Field(
        default=None,
        description=(
            "GET of one context only: the external provider that recalls of this context which "
            "rerank send the search query and the text of the candidate memories to now; null "
            "when they send to none or it could not be read. Not set in lists and in the answers "
            "to changes"
        ),
    )
    # Embedding model info (Issue #49)
    embedding_model: str | None = Field(
        default=None, description="Embedding model used for this context"
    )
    embedding_dimensions: int | None = Field(
        default=None, description="Embedding vector dimensions"
    )
    # Context members count (workspace members with access + explicit context members)
    member_count: int | None = Field(
        default=None, description="Number of members with access to this context"
    )
    # Issue #187: Memory count and last activity for contexts table redesign
    memory_count: int = Field(default=0, description="Number of active memories in this context")
    last_activity_at: datetime | None = Field(
        default=None, description="Most recent memory activity (max of updated_at across memories)"
    )

    model_config = {"from_attributes": True}


class ContextListResponse(BaseModel):
    """Response model for context list."""

    contexts: list[ContextResponse] = Field(..., description="List of contexts")
    # Issue #246: current_context_id removed (context always explicit)
    total: int = Field(..., description="Total number of contexts")


class ContextStatsResponse(BaseModel):
    """Response model for context statistics.

    Single Collection Migration: Stats now from PostgreSQL (memory_count).
    """

    context_id: UUID = Field(..., description="Context UUID")
    context_name: str = Field(..., description="Context name")
    memory_count: int = Field(..., description="Number of memories in context")
    status: str = Field(..., description="Context status")


class ContextTagsResponse(BaseModel):
    """Response model for ``GET /contexts/{context_id}/tags`` (Issue #614).

    Envelope wrapper consistent with ``ContextListResponse``. ``RelatedTagItem``
    inherits ``TZAwareBaseModel`` so the per-item ``last_used_at`` datetime
    serializes with an explicit UTC ``Z`` suffix when populated.
    """

    context_id: UUID = Field(..., description="Context UUID")
    context_name: str | None = Field(
        None, description="Context name (#1669; same value as MCP list_tags)."
    )
    tags: list[RelatedTagItem] = Field(
        ..., description="Aggregated tag info, sorted per the `sort` parameter."
    )
    total: int = Field(..., description="Number of tags returned (post-filter, post-limit).")


# ============================================================================
# Dependency Injection
# ============================================================================


async def get_context_service(db: AsyncSession = Depends(get_db)) -> ContextService:
    """Get ContextService instance.

    Args:
        db: Database session

    Returns:
        ContextService instance
    """
    return ContextService(db)


# ============================================================================
# Endpoints
# ============================================================================


async def _contexts_of_profile(
    service: ContextService, db: AsyncSession, user: dict, host_profile: str
) -> tuple[list[Context], UUID | None]:
    """The one context of the account's workspace on the profile, and its id.

    The list is empty while there is none, or the account does not reach it. Any
    other context of the workspace is left out: no read and no connection of
    the profile answers it (#3435).
    """
    workspace_id = read_workspace(user)
    try:
        contexts = await service.list_contexts(
            user["user_id"], workspace_id=workspace_id, raise_on_lookup_error=True
        )
    except ContextListingFailedError as e:
        # Not an empty list: the person would read it as having nothing.
        raise (e.__cause__ or e) from None
    context_id = await fixed_context_id(db, user, host_profile)
    return [c for c in contexts if c.id == context_id], context_id


@router.get("", response_model=ContextListResponse)
async def list_contexts(
    user: SessionUser,
    service: ContextService = Depends(get_context_service),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """List all contexts for current user.

    Returns:
        List of contexts (Issue #246: no current context indicator)
    """
    user_id = user.get("user_id")
    # Issue #246: current_context_id removed

    # On an additional host profile: the one context of its workspace, with the
    # fields to show only (``api.profile_read_views``).
    profile = additional_profile()
    default_context_id: UUID | None = None
    if profile is None:
        contexts_list = await service.list_contexts(user_id)
    else:
        contexts_list, default_context_id = await _contexts_of_profile(service, db, user, profile)
    # #1943: the live contexts beyond the plan's writable slots.
    writes_paused_ids: set[UUID] = set()
    if user.get("current_workspace_id"):
        workspace_row = await db.get(Workspace, UUID(str(user["current_workspace_id"])))
        if workspace_row is not None:
            writes_paused_ids = await writes_paused_context_ids(db, workspace_row)

    # Get creator names for all contexts
    creator_ids = [c.created_by for c in contexts_list if c.created_by]
    creator_names = {}
    if creator_ids:
        from models.auth import User

        stmt = select(User).where(User.user_id.in_(creator_ids))
        result = await db.execute(stmt)
        users = result.scalars().all()
        # User.name is nullable (str | None); the downstream consumer at
        # `creator_names.get(context.created_by)` already handles the optional
        # value, so the dict value type matches the underlying column.
        creator_names: dict[str, str | None] = {u.user_id: u.name for u in users}

    # Issue #217: Get search configs for all contexts (single query)
    context_ids = [c.id for c in contexts_list]
    search_configs: dict[UUID, Any] = {}
    if context_ids:
        from models.config import ContextSearchConfig

        stmt = select(ContextSearchConfig).where(ContextSearchConfig.context_id.in_(context_ids))
        result = await db.execute(stmt)
        configs = result.scalars().all()
        search_configs = {c.context_id: c for c in configs}

    # Calculate member counts for all contexts (single query)
    member_counts: dict[UUID, int] = {}
    if context_ids and user.get("current_workspace_id"):
        from models.auth import WorkspaceMember

        workspace_id = user.get("current_workspace_id")
        # Get all workspace members for this workspace
        workspace_members_stmt = select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id
        )
        workspace_members_result = await db.execute(workspace_members_stmt)
        workspace_members = workspace_members_result.scalars().all()

        # Count, per context, the workspace members who reach it
        # (``reaches_context``: owner/admin always, otherwise the member's
        # context access list).
        for context in contexts_list:
            member_counts[context.id] = sum(
                1
                for om in workspace_members
                if reaches_context(om.role, om.allowed_context_ids, context.id)
            )

    # Issue #187: Batch memory count + last activity (single query, no N+1)
    memory_stats: dict[UUID, tuple[int, datetime | None]] = {}
    if context_ids:
        from models.memory import Memory

        stats_stmt = (
            select(
                Memory.context_id,
                # Label is "memory_count" (not "count") to avoid clashing with
                # tuple.count, which pyright resolves first when the label is
                # accessed as ``row.count`` and then complains the int() cast
                # below has a method-typed argument.
                func.count(Memory.id).label("memory_count"),
                func.max(func.coalesce(Memory.updated_at, Memory.created_at)).label(
                    "last_activity"
                ),
            )
            .where(
                Memory.context_id.in_(context_ids),
                Memory.deleted_at.is_(None),
            )
            .group_by(Memory.context_id)
        )
        stats_result = await db.execute(stats_stmt)
        memory_stats = {
            row.context_id: (int(row.memory_count), row.last_activity) for row in stats_result.all()
        }

    context_responses = []
    from services.sync_managed_guard import live_public_endpoint_context_ids, management_modes

    managed_modes = await management_modes(db, context_ids)
    live_public = await live_public_endpoint_context_ids(db, context_ids)
    linked_ids: frozenset[str] | None = None
    from auth.credential_delegation import credential_is_delegated

    delegated = credential_is_delegated()
    for context in contexts_list:
        # Issue #165: Privacy filtering
        # - Private contexts: Only show to creator
        # - Shared contexts: Show to all workspace members
        if context.is_private and delegated:
            continue  # A key issued by someone else lists no private context.
        if context.is_private and context.created_by != user_id:
            # #1784: a private context of an account linked to the caller is
            # the caller's own. Resolved once, and only when one shows up.
            if linked_ids is None:
                linked_ids = await linked_user_ids(db, user_id)
            if context.created_by not in linked_ids:
                continue  # Skip private contexts from other users

        # Shared contexts (is_private=False) are visible to all workspace members
        # Private contexts by current user are visible

        # Issue #217: Get search config for this context
        search_config = search_configs.get(context.id)

        # Issue #187: Memory count and last activity
        ctx_stats = memory_stats.get(context.id, (0, None))

        context_responses.append(
            ContextResponse(
                id=context.id,
                workspace_id=context.workspace_id,
                name=context.name,
                display_name=context.display_name,
                description=context.description,
                summary=context.summary,
                usage_guide=context.usage_guide,
                is_default=context.is_default,
                # Issue #246: is_current removed
                is_private=context.is_private,  # Issue #165
                is_public=context.is_public,  # Issue #238
                resource_id=context.resource_id,  # Issue #238
                is_locked=context.is_locked,  # Issue #85
                store_turns=getattr(context, "store_turns", False) is True,  # #3091
                writes_paused=context.id in writes_paused_ids,  # #1943
                feed_management_mode=managed_modes.get(context.id),
                public_mcp_endpoint_live=context.id in live_public,
                sleep_mode=context.sleep_mode,
                created_by=context.created_by,  # Issue #165
                created_by_name=creator_names.get(context.created_by)
                if context.created_by
                else None,
                created_at=context.created_at,
                updated_at=context.updated_at,
                # Issue #217: Search config summary
                use_rerank=search_config.use_rerank if search_config else None,
                reranker_provider=search_config.reranker_provider if search_config else None,
                # Issue #49: Embedding model info
                embedding_model=search_config.embedding_model if search_config else None,
                embedding_dimensions=search_config.embedding_dimensions if search_config else None,
                # Member count
                member_count=member_counts.get(context.id, 0) if not context.is_private else None,
                # Issue #187: Memory stats
                memory_count=ctx_stats[0],
                last_activity_at=ctx_stats[1],
            )
        )

    if profile is not None:
        return profile_contexts(context_responses, default_context_id)
    return ContextListResponse(
        contexts=context_responses,
        # Issue #246: current_context_id removed
        total=len(context_responses),
    )


@router.post("", response_model=ContextResponse, status_code=status.HTTP_201_CREATED)
async def create_context(
    request: ContextCreate,
    user: SessionUser,
    service: ContextService = Depends(get_context_service),
) -> ContextResponse:
    """Create a new context.

    Issue #115 Phase B: Contexts are created under user's current workspace.

    Args:
        request: Context creation request

    Returns:
        Created context data

    Raises:
        400: If context name is invalid or already exists
        400: If user has no workspace
    """
    user_id = user.get("user_id")
    # Issue #246: current_context_id removed

    try:
        # Issue #115 Phase B: Get user's current workspace
        # Issue #146: No auto-creation, user must create workspace with OpenAI key first
        workspace_id = user.get("current_workspace_id")
        if not workspace_id:
            raise HTTPException(
                status_code=400, detail="No workspace found. Please create an workspace first."
            )

        if request.expected_workspace_id is not None and str(request.expected_workspace_id) != str(
            workspace_id
        ):
            raise ConflictError("The selected workspace changed.", reason="workspace_changed")

        # Issue #149: Check if workspace can create another context (Free plan: max 1 context)
        from services.quota_service import QuotaService

        quota_service = QuotaService(service.db)
        can_create, error = await quota_service.check_context_creation_allowed(
            workspace_id, raise_on_denied=True
        )

        # SECURITY: Check plan allows shared contexts
        # Issue #271 Code Review H-1: Use plan_tiers instead of hardcoded plan names
        # #1561: feature-gated + registry-derived refusal (FEAT-001), the same
        # text as the service-layer gate — no fixed "Pro plan" wording.
        if not request.is_private:
            from config.plan_tiers import has_feature
            from models.auth import Workspace

            workspace_result = await service.db.execute(
                select(Workspace).where(Workspace.id == workspace_id)
            )
            workspace = workspace_result.scalar_one_or_none()

            # A profile workspace holds private contexts only (#3395): before
            # the plan gate, so the answer never names a plan.
            if workspace:
                from services.fixed_settings import assert_fixed_settings

                await assert_fixed_settings(
                    service.db, workspace, {"is_private": request.is_private}
                )

            if workspace and not has_feature(workspace.plan_name, "shared_contexts"):
                raise FeatureNotAvailableError.for_feature(workspace.plan_name, "shared_contexts")

        # Validate embedding model if provided.
        # #1517: check against what this deployment OFFERS, not the whole
        # registry. Checking the registry here would reject before the
        # service-layer gate is reached, and the "Supported:" list would
        # advertise models the deployment refuses — the same disclosure this
        # change removes from GET /system/embedding/models.
        if request.embedding_model:
            from config.embedding_policy import allowed_embedding_models
            from config.settings import get_settings

            offered = allowed_embedding_models(get_settings().embedding_model_allowlist)
            if request.embedding_model not in offered:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown embedding model: {request.embedding_model}. "
                    f"Supported: {', '.join(offered)}",
                )

        context = await service.create_context(
            workspace_id=workspace_id,
            name=request.name,
            display_name=request.display_name,
            description=request.description,
            summary=request.summary,
            usage_guide=request.usage_guide,
            created_by=user_id,
            embedding_model=request.embedding_model,
            is_private=request.is_private,  # Issue #165: Privacy control
        )

        logger.info(
            "context_created_api",
            user_id=user_id,
            workspace_id=str(workspace_id),
            context_id=str(context.id),
            context_name=request.name,
            is_private=context.is_private,
        )

        # Issue #246: Auto-set current context logic removed

        # Fetch search config for response
        from models.config import ContextSearchConfig

        config_result = await service.db.execute(
            select(ContextSearchConfig).where(ContextSearchConfig.context_id == context.id)
        )
        ctx_config = config_result.scalar_one_or_none()

        return ContextResponse(
            id=context.id,
            workspace_id=context.workspace_id,
            name=context.name,
            display_name=context.display_name,
            description=context.description,
            summary=context.summary,
            usage_guide=context.usage_guide,
            is_default=context.is_default,
            is_private=context.is_private,
            sleep_mode=context.sleep_mode,
            created_by=context.created_by,
            created_at=context.created_at,
            updated_at=context.updated_at,
            embedding_model=ctx_config.embedding_model if ctx_config else None,
            embedding_dimensions=ctx_config.embedding_dimensions if ctx_config else None,
        )

    except ValidationError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except Exception as e:
        # Issue #276: Catch IntegrityError for resource_id duplication
        from sqlalchemy.exc import IntegrityError

        err_str = str(e)
        if isinstance(e, IntegrityError) and (
            "unique_context_resource_id" in err_str
            or "unique_workspace" in err_str
            or "resource_id" in err_str
        ):
            # ContextCreate has no resource_id field today, so in practice the
            # (workspace_id, name) uniqueness constraint is what fires here —
            # surface that case with a name-collision message and keep the
            # generic resource_id message as a defensive fallback for the
            # other constraint substrings the outer filter accepts.
            if "unique_workspace" in err_str and "unique_context_resource_id" not in err_str:
                detail = "A context with this name already exists in this workspace."
            else:
                detail = "Resource ID conflict detected."
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=detail,
            ) from e
        raise


# Issue #246: Explicit 404 for deleted /current endpoint
@router.get("/current")
async def get_current_context_removed():
    """Issue #246: Endpoint removed - context must be explicit."""
    raise HTTPException(
        status_code=404, detail="Endpoint removed. Use GET /contexts to list all contexts."
    )


@router.get("/{context_id}", response_model=ContextResponse)
async def get_context(
    context_id: UUID,
    user: SessionUser,
    service: ContextService = Depends(get_context_service),
    db: AsyncSession = Depends(get_db),
) -> ContextResponse:
    """Get a specific context.

    Args:
        context_id: Context UUID

    Returns:
        Context data

    Raises:
        404: If project not found
    """
    user_id = user.get("user_id")
    # Issue #246: current_context_id removed

    try:
        context = await service.get_context(user_id, context_id)

        from services.sync_managed_guard import (
            live_public_endpoint_context_ids,
            management_modes,
        )

        managed_modes = await management_modes(db, [context.id])
        live_public = await live_public_endpoint_context_ids(db, [context.id])

        from services.reranker_service import external_reranker_in_use

        external_reranker = await external_reranker_in_use(db, context.id)

        # Get creator name
        creator_name = None
        if context.created_by:
            from sqlalchemy import select

            from models.auth import User

            creator_result = await db.execute(
                select(User).where(User.user_id == context.created_by)
            )
            creator = creator_result.scalar_one_or_none()
            creator_name = creator.name if creator else None

        return ContextResponse(
            id=context.id,
            workspace_id=context.workspace_id,
            name=context.name,
            display_name=context.display_name,
            description=context.description,
            summary=context.summary,
            usage_guide=context.usage_guide,
            is_default=context.is_default,
            is_private=context.is_private,
            is_public=context.is_public,
            resource_id=context.resource_id,
            is_locked=context.is_locked,
            store_turns=getattr(context, "store_turns", False) is True,  # #3091
            feed_management_mode=managed_modes.get(context.id),
            external_reranker_provider=cast(
                "Literal['voyage', 'cohere'] | None", external_reranker
            ),
            public_mcp_endpoint_live=context.id in live_public,
            sleep_mode=context.sleep_mode,
            created_by=context.created_by,
            created_by_name=creator_name,
            created_at=context.created_at,
            updated_at=context.updated_at,
        )

    except NotFoundException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


@router.get("/{context_id}/stats", response_model=ContextStatsResponse)
async def get_context_stats(
    context_id: UUID,
    user: SessionUser,
    service: ContextService = Depends(get_context_service),
) -> ContextStatsResponse:
    """Get context statistics (memory count, storage).

    Args:
        context_id: Context UUID

    Returns:
        Context statistics

    Raises:
        404: If project not found
    """
    user_id = user.get("user_id")

    try:
        stats = await service.get_context_stats(user_id, context_id)

        return ContextStatsResponse(
            context_id=UUID(stats["context_id"]),
            context_name=stats["context_name"],
            memory_count=stats["memory_count"],
            status=stats["status"],
        )

    except NotFoundException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


@router.get("/{context_id}/export", response_model=ContextExportResponse)
async def export_context(
    context_id: UUID,
    user: APIKeyOrSessionUser,
    service: ContextService = Depends(get_context_service),
) -> ContextExportResponse:
    """Export a context as portable JSON (Issue #950 — GDPR Art.20 portability).

    Returns the context metadata, its search configuration, and every memory
    visible to the caller — a private context exports only the caller's own
    memories, a shared context exports every member's, exactly as
    ``GET /memory/list`` scopes them. Vectors, neural edges, and sessions are
    intentionally omitted: they are regenerated / re-learned on re-import.

    This is a context-scoped portability export (anti-lock-in), not a per-user
    Art.20 subject-access request; a created_by-filtered cross-context export
    is a planned follow-up, as is workspace-wide export.

    Raises:
        404: context not found, or the caller lacks read access (uniform —
            does not reveal whether the context exists in another workspace).
        413: the context exceeds the single-export memory cap.
    """
    user_id = user.get("user_id") or user.get("sub")
    if not user_id:
        # Authenticated but the token carries no principal claim — 401, not the
        # uniform 404 a None user_id would otherwise produce inside the
        # workspace-read resolver. Mirrors list_memories' user_id guard.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unable to determine caller identity",
        )
    export = await service.export_context(
        user_id=user_id,
        context_id=context_id,
        key_workspace_id=user.get("api_key_workspace_id"),
    )
    # #3163: a completed export writes one audit row (ids and the count, never
    # the content), committed before the export is returned: no row, no export.
    # The caller's user row is held to the commit, as a memory write holds it:
    # a running erasure is waited for, a committed one is a 404 with no row
    # (the row would bring back the erased id and address).
    from services.erasure_write_guard import hold_remember_author

    await hold_remember_author(service.db, user_id)
    export_workspace_id = await service.db.scalar(
        select(Context.workspace_id).where(Context.id == context_id)
    )
    add_context_export_row(
        service.db,
        user,
        actor_id=user_id,
        context_id=context_id,
        workspace_id=export_workspace_id,
        memory_count=export.memory_count,
    )
    await service.db.commit()
    # #3165 (D4): the completed export's access event (agents always; people
    # at MEMORY_ACCESS_EVENTS_PEOPLE=denies). Fail-open, after the commit.
    from services.memory_access_event_writer import emit_memory_access_event

    await emit_memory_access_event(
        operation="export",
        outcome="success",
        workspace_id=export_workspace_id,
        user_id=user_id,
        context_id=context_id,
        result_count=export.memory_count,
    )
    return export


@router.get("/{context_id}/tags", response_model=ContextTagsResponse)
async def list_context_tags(
    context_id: UUID,
    user: APIKeyOrSessionUser,
    service: ContextService = Depends(get_context_service),
    db: AsyncSession = Depends(get_db),
    limit: int = Query(50, ge=1, le=500, description="Maximum tags to return."),
    min_count: int = Query(
        1,
        ge=1,
        le=10_000,
        description=(
            "Minimum memory count per tag. Default 1 surfaces one-off tags so "
            "drift typos are visible; raise to hide low-frequency noise."
        ),
    ),
    sort: TagSortMode = Query(
        "count",
        description="Sort: count (default), recent, or alpha (lower-case).",
    ),
    prefix: str = Query(
        "",
        max_length=200,
        description=(
            "Case-insensitive prefix filter for autocomplete. `%` / `_` are "
            "escaped to literal characters — the parameter cannot be used as "
            "a wildcard probe."
        ),
    ),
    q: str | None = Query(
        None,
        max_length=200,
        description=(
            "Optional case-insensitive substring filter on memory.summary "
            "(#618). When set, only tags on matching memories are aggregated, "
            "so the tag cloud facets to the current search. Whitespace-only is "
            "treated as no filter."
        ),
    ),
    with_tags: list[str] = Query(
        default_factory=list,
        description=(
            "Repeatable tag filter for multi-tag AND drill-down (#830). When "
            "set, only tags that co-occur on memories carrying ALL of these "
            "tags are aggregated, and the with_tags values themselves are "
            "excluded from the result. AND-combined with `q`. Counts reflect "
            "the faceted (co-occurrence) subset."
        ),
    ),
) -> ContextTagsResponse:
    """List existing tag vocabulary in a context (Issue #614).

    Surfaces aggregated tags with usage counts and last-used timestamps so
    LLM clients can discover existing tag spellings before calling
    ``remember()`` (avoid drift: ``troubleshoot`` vs ``troubleshooting``) or
    build accurate ``recall(filters={"tags": [...]})`` filters. Empty
    contexts return ``200`` with ``tags=[]`` (no 404). Soft-deleted memories
    are excluded, and the workspace boundary is honored for shared contexts.

    Args:
        context_id: Target context UUID.
        limit: Max tags returned (1-500).
        min_count: Minimum memory count per tag (default 1).
        sort: Sort mode (``count`` | ``recent`` | ``alpha``).
        prefix: Case-insensitive literal prefix filter.

    Raises:
        404: Context not found or caller has no access.
        422: Invalid ``sort`` or ``min_count`` (FastAPI bound checks).
    """
    user_id = user.get("user_id")
    read_in = read_workspace(user)  # #963

    try:
        await read_context(db, user, context_id, operation="list")
        result = await service.aggregate_tags(
            user_id,
            context_id,
            limit=limit,
            min_count=min_count,
            sort=sort,
            prefix=prefix,
            q=q,
            with_tags=with_tags,
            key_workspace_id=read_in,
        )
    except NotFoundException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except ValidationError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e

    tags = [
        RelatedTagItem(
            tag=row["tag"],
            count=row["count"],
            last_used_at=row["last_used_at"],
        )
        for row in result["rows"]
    ]
    return ContextTagsResponse(
        context_id=context_id,
        context_name=result.get("context_name"),
        tags=tags,
        total=len(tags),
    )


@router.put("/{context_id}", response_model=ContextResponse)
async def update_context(
    context_id: UUID,
    request: ContextUpdate,
    user: SessionUser,
    service: ContextService = Depends(get_context_service),
    db: AsyncSession = Depends(get_db),
) -> ContextResponse:
    """Update a context's display_name, description and settings.

    Permission (Issue #165 Phase 3):
    - summary/usage_guide/is_private/is_public/resource_id/is_locked/sleep_mode:
      Requires OWNER access (owner-only fields — see ``owner_only_fields`` list)
    - display_name/description: Requires EDITOR access

    Args:
        context_id: Context UUID
        request: Update request
        user: Authenticated user
        service: Context service
        db: Database session

    Returns:
        Updated context data

    Raises:
        403: If insufficient permissions
        404: If context not found
        409: Making the context shared or public, or giving it a
            ``resource_id``, while a Sleep run of the context holds lane
            picks or picked rows it has not committed (#3245): nothing is
            waited for (the request holds the workspace row) and nothing is
            changed; ``Retry-After`` says when to send it again.
    """
    user_id = user.get("user_id")
    # Issue #246: current_context_id removed

    # DEBUG: Log received request data (Issue #238)
    logger.info(
        "update_context_request_received",
        context_id=str(context_id),
        is_public=request.is_public,
        resource_id=request.resource_id,
        is_private=request.is_private,
    )

    # Check if trying to update owner-only fields (Issue #165 Phase 3)
    from services.permission_service import PermissionService

    perm_service = PermissionService(db)
    owner_only_fields = [
        "summary",
        "usage_guide",
        "is_private",
        "is_public",
        "resource_id",
        "is_locked",
        "sleep_mode",
    ]  # Issue #238: is_public, resource_id; Issue #85: is_locked — owner-only
    is_updating_owner_fields = any(
        getattr(request, field, None) is not None for field in owner_only_fields
    )

    # Issue #272 M-3: Reuse context from permission check to avoid redundant DB query
    if is_updating_owner_fields:
        # Requires owner access
        existing_context = await perm_service.check_context_owner(
            user_id, context_id, capacity=CapacityPolicy.ALLOWED
        )
    else:
        # Editor can update description
        existing_context, _ = await perm_service.check_context_access(
            user_id, context_id, required_role=ContextRole.EDITOR, capacity=CapacityPolicy.ALLOWED
        )

    try:
        # Context already retrieved by permission check (no second query needed)

        # Save workspace_id for later use (before potential rollback)
        existing_workspace_id = existing_context.workspace_id if existing_context else None

        # A fixed setting of a profile workspace keeps its value (#3395): the
        # whole request is refused, before the first lock, write or side effect.
        if existing_context:
            from services.fixed_settings import assert_fixed_settings

            await assert_fixed_settings(
                db, existing_context.workspace_id, request.model_dump(exclude_none=True)
            )

        # #3091: a context that stores conversation turns, or still holds
        # stored turns, stays private. The first row lock of this request
        # (the workspace row), before ContextService.update_context writes.
        if existing_context and (
            (request.is_private is False and existing_context.is_private)
            or (request.is_public and not existing_context.is_public)
            or (request.resource_id and request.resource_id != existing_context.resource_id)
        ):
            from services.turn_store import refuse_if_turns

            await refuse_if_turns(db, context_id)
            # #3245: Sleep's lane picks go back in this transaction (a public
            # or resource context, or a shared one, is read by others).
            from services import lane_picks

            await lane_picks.withdraw(db, context_id, cause=lane_picks.CAUSE_NOT_PRIVATE)

        # #1583: the privacy rules fire on a real transition only. A request
        # that re-submits the stored value changes nothing, so it must not
        # refuse an unrelated edit (sleep_mode, summary, ...) riding with it.
        if (
            request.is_private is not None
            and existing_context
            and request.is_private != existing_context.is_private
        ):
            # Prevent Public→Private change if has resource_id (Issue #242)
            if existing_context.resource_id and request.is_private:
                raise ValidationError(
                    "Cannot change to private: This context has a resource_id and is used by Resource Tokens. "
                    "Please revoke all tokens first or remove resource_id."
                )

            # SECURITY: Check plan allows shared contexts
            # Issue #271 Code Review H-1: Use plan_tiers instead of hardcoded plan names
            # #1561: same feature gate + FEAT-001 refusal as the create path
            # (was a 400 — route-translated ValidationError — with fixed
            # "Pro plan" text). Private → shared only: a context that is
            # already shared stays editable on its current tier
            # (block-new-only, like ``is_public`` below).
            if not request.is_private:
                from config.plan_tiers import has_feature
                from models.auth import Workspace

                workspace = await db.get(Workspace, existing_context.workspace_id)

                if workspace and not has_feature(workspace.plan_name, "shared_contexts"):
                    raise FeatureNotAvailableError.for_feature(
                        workspace.plan_name, "shared_contexts"
                    )

        # Issue #1551: "public" is its own gate, independent of "shared" (which
        # stays on L). Only the transition INTO public is gated — a context that
        # is already public keeps serving on its current tier (block-new-only).
        if request.is_public and existing_context and not existing_context.is_public:
            from config.plan_tiers import has_feature
            from models.auth import Workspace

            workspace = await db.get(Workspace, existing_context.workspace_id)
            # Fail closed: a context whose workspace row is missing has no plan,
            # hence no feature (same posture as setup_resource's preflight).
            plan_name = workspace.plan_name if workspace else None
            if not has_feature(plan_name or "", "public_contexts"):
                raise FeatureNotAvailableError.for_feature(plan_name, "public_contexts")

        # SECURITY: resource_id uniqueness is enforced by the DB, not here
        # (Issue #271 H-2: no check-then-write race). ``ux_contexts_resource_id_active``
        # (migration a96) is a server-wide partial UNIQUE index (#2284).

        # A resource_id change or an unpublish revokes every token of the old
        # ID inside ``service.update_context``, in this transaction.

        context = await service.update_context(
            user_id=user_id,
            context_id=context_id,
            display_name=request.display_name,
            description=request.description,
            summary=request.summary,
            usage_guide=request.usage_guide,
            is_private=request.is_private,  # Migration 034
            is_public=request.is_public,  # Issue #238
            resource_id=request.resource_id,  # Issue #238
            is_locked=request.is_locked,  # Issue #85
            sleep_mode=request.sleep_mode,
        )

        logger.info(
            "context_updated_api",
            user_id=user_id,
            context_id=str(context_id),
        )

        return ContextResponse(
            id=context.id,
            workspace_id=context.workspace_id,
            name=context.name,
            display_name=context.display_name,
            description=context.description,
            summary=context.summary,
            usage_guide=context.usage_guide,
            is_default=context.is_default,
            # Issue #246: is_current removed
            is_locked=context.is_locked,
            store_turns=getattr(context, "store_turns", False) is True,  # #3091
            sleep_mode=context.sleep_mode,
            is_private=context.is_private,
            is_public=context.is_public,
            resource_id=context.resource_id,
            created_by=context.created_by,
            created_at=context.created_at,
            updated_at=context.updated_at,
        )

    except NotFoundException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except ValidationError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except MemoryCloudException:
        raise
    except Exception as e:
        # Issue #271 Code Review H-2: Catch IntegrityError for resource_id duplication
        from sqlalchemy.exc import IntegrityError

        if isinstance(e, IntegrityError) and (
            "unique_context_resource_id" in str(e)
            or "unique_workspace" in str(e)
            or "resource_id" in str(e)
        ):
            if existing_workspace_id and request.resource_id:
                await _handle_resource_id_duplicate_error(
                    db, request.resource_id, existing_workspace_id, exclude_context_id=context_id
                )
            else:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail="Resource ID conflict detected."
                ) from e
        raise


# Issue #246: PUT /{context_id}/activate endpoint removed (context always explicit)


class ContextFilesDeleteResponse(BaseModel):
    """What ``DELETE /contexts/{id}/files`` removed (#1960)."""

    deleted: int = Field(
        ...,
        ge=0,
        description=(
            "Uploaded files soft-deleted — what the file list showed; cancelled in-flight "
            "uploads release their bytes but are not counted"
        ),
    )
    released_bytes: int = Field(
        ...,
        ge=0,
        description=(
            "Bytes released from the storage quota: the uploaded files' bytes plus the "
            "reservations of cancelled in-flight uploads"
        ),
    )


@router.delete("/{context_id}/files", response_model=ContextFilesDeleteResponse)
async def delete_context_files(
    context_id: UUID,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> ContextFilesDeleteResponse:
    """Soft-delete every file of the context and release their quota (#1960).

    Owner only. Allowed while the workspace is capacity-locked (#1941): it is
    cleanup, the way an owner gets back under the storage limit — and the
    default context cannot be deleted, so this is how its files are cleared in
    bulk. The files take the same road as a single ``DELETE /files/{id}``: the
    rows are soft-deleted now, the R2 objects go with the 7-day GC.

    Raises:
        403: Not the context owner.
        404: Context not found.
        409: The context is locked (``is_locked``), as for deleting it.
    """
    user_id = user.get("user_id")
    from services import storage_quota_service
    from services.file_storage_service import FileStorageService
    from services.permission_service import PermissionService

    context = await PermissionService(db).check_context_owner(
        user_id, context_id, capacity=CapacityPolicy.ALLOWED
    )
    if context.is_locked:
        # Issue #85: the lock protects the context's content, its files included.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Context is locked. Unlock it before deleting its files.",
        )
    count, released_bytes = await FileStorageService(db).purge_context_files(context.id)
    await db.commit()
    if released_bytes:
        # After the commit: Redis follows the durable rows (R5).
        await storage_quota_service.release_storage_bytes(
            workspace_id=context.workspace_id, size_bytes=released_bytes
        )
    logger.info(
        "context_files_deleted_api",
        user_id=user_id,
        context_id=str(context_id),
        files=count,
        released_bytes=released_bytes,
    )
    return ContextFilesDeleteResponse(deleted=count, released_bytes=released_bytes)


@router.delete("/{context_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_context(
    context_id: UUID,
    user: SessionUser,
    service: ContextService = Depends(get_context_service),
    db: AsyncSession = Depends(get_db),
):
    """Delete a context and its collection.

    Only context owner can delete their context. The context, its memories and
    its files are soft-deleted together and the files' bytes leave the storage
    quota at once (#1960); an admin restore within 6 days brings the files back
    unless the same content was uploaded again in the meantime.

    Args:
        context_id: Context UUID to delete

    Raises:
        400: If trying to delete default context
        403: If not context owner
        404: If context not found
    """
    user_id = user.get("user_id")
    # Issue #246: current_context_id removed (deletion check removed)

    try:
        # Check if user is context owner (creator only can delete)
        from services.permission_service import PermissionService

        perm_service = PermissionService(db)
        # Issue #272 M-3: Reuse context from permission check to avoid redundant DB query
        context = await perm_service.check_context_owner(
            user_id, context_id, capacity=CapacityPolicy.ALLOWED
        )

        # Issue #85: Block deletion if context is locked
        if context.is_locked:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Context is locked. Unlock it before deleting.",
            )

        # Issue #242: the context's resource tokens are revoked inside
        # ``service.delete_context`` (every delete path does it there).
        await service.delete_context(user_id, context_id)

        logger.info(
            "context_deleted_api",
            user_id=user_id,
            context_id=str(context_id),
        )

    except NotFoundException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e

    except ValidationError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e

    except MemoryCloudException:
        raise
    except Exception as e:
        if isinstance(e, ConflictError):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
        raise


# ============================================================================
# Context Member Management (Issue #115 Phase B-3)
# ============================================================================


class ContextMemberResponse(BaseModel):
    """Response model for context member."""

    user_id: str
    user_name: str | None = None
    user_email: str | None = None
    role: str
    # ISO-8601 timestamp of when this access was established. For explicit
    # ContextMember rows this is ContextMember.created_at; for workspace-
    # derived rows (Pass 1 and Pass 3) it falls back to WorkspaceMember
    # .joined_at. None only when the underlying source timestamp is missing.
    added_at: str | None = None
    # True when access is workspace-role-derived (owner / admin / viewer).
    # Clients should treat these rows as read-only — even if a legacy
    # explicit ContextMember row happens to exist for the user, the workspace
    # role is authoritative (check_context_access returns the workspace-
    # effective role regardless of ContextMember.role). Mutations via /members
    # may succeed on the DB row but will not change effective access.
    is_workspace_admin: bool = False
    # #2327: set on an add that also added the context to the member's
    # workspace context access list (``extend_access_list``).
    access_list_extended: bool = False

    class Config:
        from_attributes = True


# A member's account id in a path; no stored id holds a NUL (#2857).
ContextMemberUserId = Annotated[str, Path(pattern=NO_NUL_PATTERN)]


class AddContextMemberRequest(BaseModel):
    """Request model for adding context member."""

    user_id: str = Field(..., min_length=1, pattern=NO_NUL_PATTERN)
    role: str = Field(..., pattern=r"^(owner|editor|viewer)$")
    extend_access_list: bool = Field(
        False,
        description=(
            "When the member's (or viewer's) workspace context access list does not "
            "include this context, add the context to that list in the same step. "
            "Without it such an add answers 409 (details.reason = "
            "context_not_in_access_list). Workspace owner or admin only."
        ),
    )


class UpdateContextMemberRoleRequest(BaseModel):
    """Request model for updating context member role."""

    role: str = Field(..., pattern=r"^(owner|editor|viewer)$")


@router.get("/{context_id}/members", response_model=list[ContextMemberResponse])
async def list_context_members(
    context_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """List all members who have access to context.

    Returns both explicit context members and workspace owners/admins
    (who have automatic access).

    Requires viewer access to context.
    """
    from models.auth import ContextMember, WorkspaceMember
    from services.permission_service import PermissionService

    user = await get_current_user(request)
    perm_service = PermissionService(db)

    # SECURITY: Workspace boundary check
    # Issue #271 Code Review C-2: check_context_access already verifies workspace membership
    # Issue #272 M-3: Reuse context from check_context_access to avoid redundant DB query
    context, _ = await perm_service.check_context_access(
        user["user_id"],
        context_id,
        required_role=ContextRole.VIEWER,
        capacity=CapacityPolicy.ALLOWED,
    )

    # Get context for member list query
    from sqlalchemy import select

    # Context already retrieved by check_context_access (no second query needed)

    # Get explicit context members
    stmt = (
        select(ContextMember)
        .where(ContextMember.context_id == context_id)
        .order_by(ContextMember.role.desc(), ContextMember.created_at)
    )
    result = await db.execute(stmt)
    explicit_members_raw = result.scalars().all()

    # Get all workspace members who have access to this context
    from models.auth import User

    # 1. Owners/Admins (automatic full access)
    # 2. Viewers who reach this context (``reaches_context``)
    # 3. Members who reach this context and hold a context membership row
    org_stmt = select(WorkspaceMember).where(WorkspaceMember.workspace_id == context.workspace_id)
    workspace_result = await db.execute(org_stmt)
    all_workspace_members = workspace_result.scalars().all()

    # Filter workspace members by effective access. Mirrors check_context_access:
    #   - owner/admin: always have access
    #   - viewer: access when its context access list reaches the context
    #   - member: NO implicit access here — it needs an explicit ContextMember
    #     row in a context it reaches, surfaced via Pass 2 from explicit_members.
    accessible_members = []
    for om in all_workspace_members:
        if om.role in (WorkspaceRole.OWNER, WorkspaceRole.ADMIN):
            accessible_members.append(om)
        elif om.role == WorkspaceRole.VIEWER and reaches_context(
            om.role, om.allowed_context_ids, context_id
        ):
            accessible_members.append(om)
        # workspace member: skip — explicit ContextMember row is authoritative

    # Filter explicit ContextMember rows to current workspace members who
    # reach this context. Issue #362 Guard 3 prevents new cross-workspace
    # adds, but legacy orphan rows (created before the guard) may still exist;
    # surfacing them would show user emails/names across workspaces to any
    # viewer of this context. A row of a member whose context access list does
    # not reach the context grants nothing (check_context_access), so it is
    # not listed either.
    reaching_user_ids = {
        om.user_id
        for om in all_workspace_members
        if reaches_context(om.role, om.allowed_context_ids, context_id)
    }
    explicit_members = [cm for cm in explicit_members_raw if cm.user_id in reaching_user_ids]

    # Get user info for all accessible members
    all_user_ids = list(
        {om.user_id for om in accessible_members} | {m.user_id for m in explicit_members}
    )
    user_stmt = select(User).where(User.user_id.in_(all_user_ids))
    user_result = await db.execute(user_stmt)
    users = {u.user_id: u for u in user_result.scalars().all()}

    # Build response. One row per user_id with this precedence:
    #   1. Workspace owner/admin → shown with workspace role + is_workspace_admin=True.
    #      Their workspace-level bypass access dominates any explicit ContextMember row
    #      (removing the ContextMember row would not revoke their access).
    #   2. Explicit ContextMember row (authoritative for workspace members, who have
    #      no implicit access per check_context_access:349-361 / Migration 042).
    #   3. Fallback for workspace viewers without an explicit ContextMember row.
    #      Workspace "member" users never reach Pass 3 — they were filtered out of
    #      accessible_members above because they require an explicit row.
    #
    # is_workspace_admin semantics: TRUE when access is workspace-role-derived
    # (Pass 1: owner/admin, Pass 3: viewer) — these rows cannot be mutated via
    # the /members endpoints because there is no ContextMember row to delete
    # or update. FALSE only for Pass 2 (explicit ContextMember rows that the
    # caller can add/update/remove via the mutation endpoints).
    #
    # Workspace viewers are routed through Pass 3 (workspace-role-derived)
    # even if they have an explicit ContextMember row, because
    # check_context_access returns "viewer" for workspace viewers regardless
    # of ContextMember role — the ContextMember row is ineffective for them.
    # Derive this set from all_workspace_members (NOT accessible_members)
    # so that viewers excluded by their allowed_context_ids whitelist are
    # still kept out of Pass 2. Such viewers lack effective access per
    # check_context_access and simply do not appear in the response at all.
    workspace_viewer_ids = {
        om.user_id for om in all_workspace_members if om.role == WorkspaceRole.VIEWER
    }
    response = []
    seen_user_ids: set[str] = set()

    # Pass 1 — workspace owner/admin (dominant access layer)
    for om in accessible_members:
        if om.role not in (WorkspaceRole.OWNER, WorkspaceRole.ADMIN):
            continue
        user_info = users.get(om.user_id)
        response.append(
            ContextMemberResponse(
                user_id=om.user_id,
                user_name=user_info.name if user_info else None,
                user_email=user_info.email if user_info else None,
                role=om.role,
                added_at=to_utc_iso(om.joined_at),
                is_workspace_admin=True,
            )
        )
        seen_user_ids.add(om.user_id)

    # Pass 2 — explicit ContextMember rows for non-workspace-admin users.
    # Skip workspace viewers: their ContextMember row is ineffective
    # (check_context_access:340-347 returns "viewer" regardless), so Pass 3
    # routes them as workspace-derived view-only rows instead.
    for cm in explicit_members:
        if cm.user_id in seen_user_ids or cm.user_id in workspace_viewer_ids:
            continue
        user_info = users.get(cm.user_id)
        response.append(
            ContextMemberResponse(
                user_id=cm.user_id,
                user_name=user_info.name if user_info else None,
                user_email=user_info.email if user_info else None,
                role=cm.role,
                added_at=to_utc_iso(cm.created_at),
                is_workspace_admin=False,
            )
        )
        seen_user_ids.add(cm.user_id)

    # Pass 3 — remaining workspace viewers without explicit ContextMember.
    # is_workspace_admin=True because these rows have no ContextMember row to
    # mutate; the Members UI should render them as view-only.
    for om in accessible_members:
        if om.user_id in seen_user_ids:
            continue
        user_info = users.get(om.user_id)
        response.append(
            ContextMemberResponse(
                user_id=om.user_id,
                user_name=user_info.name if user_info else None,
                user_email=user_info.email if user_info else None,
                role=om.role,
                added_at=to_utc_iso(om.joined_at),
                is_workspace_admin=True,
            )
        )
        seen_user_ids.add(om.user_id)

    return response


def _outside_access_list(member: WorkspaceMember, context_id: UUID) -> bool:
    """A member or viewer whose context access list does not reach ``context_id``
    (#2327): a context member row would grant it nothing. Owners and admins
    reach every context."""
    return member.role in (WorkspaceRole.MEMBER, WorkspaceRole.VIEWER) and not reaches_context(
        member.role, member.allowed_context_ids, context_id
    )


def _already_context_member(user_id: str) -> HTTPException:
    """The 400 for an add of a user the context already has a member row for:
    the existing-row check and the commit-time race (#2639) answer the same."""
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"User {user_id} is already a context member",
    )


@router.post(
    "/{context_id}/members",
    response_model=ContextMemberResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_context_member(
    context_id: UUID,
    body: AddContextMemberRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Add a member to context.

    Requires owner access to context (or workspace admin/owner).

    #2327: a member or viewer whose workspace context access list does not
    include the context answers 409 (``details.reason`` =
    ``context_not_in_access_list``) unless ``extend_access_list`` is sent, in
    which case a workspace owner or admin adds the context to that list in the
    same transaction (``access_list_extended`` in the response). The same holds
    for a member's existing context member row the list does not reach (it
    grants nothing and is hidden from the member list): the extend keeps that
    row at the requested role. A row that already grants the context is a
    duplicate (400). A concurrent add of the same user loses at commit and
    gets the same 400 (#2639).
    """
    from sqlalchemy import func, select
    from sqlalchemy.exc import IntegrityError

    from db.constraint_names import (
        CONTEXT_MEMBERS_CONTEXT_USER_UNIQUE,
        integrity_error_constraint_name,
    )
    from models.auth import ContextMember
    from services.permission_service import PermissionService
    from services.workspace_service import WorkspaceService

    user = await get_current_user(request)
    perm_service = PermissionService(db)

    # SECURITY: Workspace boundary check
    # Issue #271 Code Review C-2: check_context_owner already verifies ownership
    # Issue #272 M-3: Reuse context from check_context_owner to avoid redundant DB query
    context = await perm_service.check_context_owner(
        user["user_id"], context_id, capacity=CapacityPolicy.ALLOWED
    )

    # Context already retrieved by check_context_owner (no second query needed)

    # Issue #234: Private contexts cannot have members added
    # Note: context is guaranteed to exist (check_context_owner ensures it)
    if context.is_private:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot add members to a private context. Change to Shared first.",
        )

    # Issue #362: Reject user_ids that are not workspace members.
    # Backend truth boundary — UI gating can be bypassed by a direct API call.
    target_in_workspace = await perm_service.is_workspace_member(body.user_id, context.workspace_id)
    if not target_in_workspace:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User is not a member of this workspace.",
        )

    # Check if member already exists

    stmt = select(ContextMember).where(
        ContextMember.context_id == context_id,
        ContextMember.user_id == body.user_id,
    )
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()

    # #2327: a member or viewer whose context access list does not reach this
    # context gets nothing from a context member row (check_context_access
    # refuses the context before the row is read) and the row stays hidden
    # from the member list. Refused unless the caller asks to extend the list.
    # An existing row of such a member is that hidden row: the add is handled
    # as a new one, so extending the list makes the row count; only a row
    # that already grants the context is a duplicate.
    workspace_service = WorkspaceService(db)
    access_list_extended = False
    target = await workspace_service.get_member(
        context.workspace_id, body.user_id, raise_if_not_found=False
    )
    if target is not None and _outside_access_list(target, context_id):
        if not body.extend_access_list:
            raise ContextNotInAccessListError(user_id=body.user_id, context_id=context_id)
        # The list is the workspace admin's (PUT …/context-access); a context
        # owner below admin manages this context's members only. The caller
        # already manages this context, so the refusal can say why.
        try:
            await perm_service.check_workspace_admin(user["user_id"], context.workspace_id)
        except AuthorizationError as exc:
            if exc.reason != "role_too_low":
                raise
            raise AuthorizationError(
                "Only a workspace owner or admin can add a context to a member's "
                "context access list.",
                reason="role_too_low",
            ) from None
        # A repaired hidden row takes the requested role: the last-owner
        # guard of update_context_member_role applies, before anything is
        # written.
        if (
            existing is not None
            and existing.role == ContextRole.OWNER
            and body.role != ContextRole.OWNER
            and await perm_service.count_context_owners(context_id) <= 1
        ):
            raise BadRequestError(
                "Cannot demote the last context owner. Promote another member to owner first."
            )
        # Only an extend rewrites the row: lock it and decide on what is
        # committed now.
        target = await workspace_service.get_member(
            context.workspace_id,
            body.user_id,
            raise_if_not_found=False,
            with_lock=True,
            populate_existing=True,
        )
        if target is not None and _outside_access_list(target, context_id):
            target.allowed_context_ids = [*(target.allowed_context_ids or []), context_id]
            target.updated_at = func.now()
            access_list_extended = True
    if target is None:
        # Removed from the workspace since the membership check above.
        raise BadRequestError("User is not a member of this workspace.")
    if existing is not None and not access_list_extended:
        raise _already_context_member(body.user_id)

    if existing is not None:
        # The hidden row counts from now on: keep it, at the requested role.
        member = existing
        member.role = cast(ContextRole, body.role)
        member.updated_at = func.now()
    else:
        member = ContextMember(
            context_id=context_id,
            user_id=body.user_id,
            role=body.role,
            invited_by=user["user_id"],
            invited_at=func.now(),
        )
        db.add(member)
    from services.operation_history_writer import record_operation

    record_operation(
        db,
        operation="member.access_changed" if existing is not None else "member.added",
        actor_user_id=user["user_id"],
        subject_user_id=body.user_id,
        context=context,
        target_id=body.user_id,
        changed_fields=["role", "allowed_context_ids"] if access_list_extended else ["role"],
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        # #2639: another add of this user committed after the existing-row
        # check above; the unique constraint refuses this second row.
        if integrity_error_constraint_name(exc) == CONTEXT_MEMBERS_CONTEXT_USER_UNIQUE:
            raise _already_context_member(body.user_id) from exc
        raise
    await db.refresh(member)

    if access_list_extended:
        logger.info(
            "member_context_access_extended",
            workspace_id=str(context.workspace_id),
            user_id=body.user_id,
            context_id=str(context_id),
            actor_user_id=user["user_id"],
        )
    logger.info(
        "context_member_added",
        context_id=str(context_id),
        user_id=body.user_id,
        role=body.role,
        actor_user_id=user["user_id"],
    )

    return ContextMemberResponse(
        user_id=member.user_id,
        role=member.role,
        added_at=to_utc_iso(member.created_at),
        access_list_extended=access_list_extended,
    )


@router.put("/{context_id}/members/{user_id}", response_model=ContextMemberResponse)
async def update_context_member_role(
    context_id: UUID,
    user_id: ContextMemberUserId,
    body: UpdateContextMemberRoleRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Update context member's role.

    Requires owner access to context (or workspace admin/owner).
    """
    from sqlalchemy import func, select

    from models.auth import ContextMember
    from services.permission_service import PermissionService

    current_user = await get_current_user(request)
    perm_service = PermissionService(db)

    # SECURITY: Workspace boundary check
    # Issue #271 Code Review C-2: check_context_owner already verifies ownership
    context = await perm_service.check_context_owner(
        current_user["user_id"], context_id, capacity=CapacityPolicy.ALLOWED
    )

    # Get member
    stmt = select(ContextMember).where(
        ContextMember.context_id == context_id,
        ContextMember.user_id == user_id,
    )
    result = await db.execute(stmt)
    member = result.scalar_one_or_none()

    if not member:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Member {user_id} not found in context",
        )

    # Issue #362: Prevent the last remaining owner from being demoted.
    # Without this guard, an owner -> editor update followed by a delete would
    # silently bypass the "Cannot remove context owner" check below and leave
    # the context without a ContextMember owner.
    #
    # Known TOCTOU: two concurrent demote-owner requests on a 2-owner context
    # can both see count=2 and both commit, leaving 0 owners. Accepted for
    # v0.12.1 — this endpoint is admin-click frequency, and a workspace admin
    # can always promote another member to recover. Revisit with row-level
    # locking if traffic patterns change.
    if member.role == ContextRole.OWNER and body.role != ContextRole.OWNER:
        owner_count = await perm_service.count_context_owners(context_id)
        if owner_count <= 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot demote the last context owner. "
                "Promote another member to owner first.",
            )

    # Update role
    # body.role is constrained to owner|editor|viewer by the request schema's
    # regex; the column is Mapped[ContextRole] (a StrEnum). Cast rather than
    # convert so this stays a pure typing fix with no new runtime validation
    # — unifying the request schemas onto the enums is a separate change (#1442).
    if member.role != body.role:
        from services.operation_history_writer import record_operation

        record_operation(
            db,
            operation="member.role_changed",
            actor_user_id=current_user["user_id"],
            subject_user_id=user_id,
            context=context,
            target_id=user_id,
            changed_fields=["role"],
        )
    member.role = cast(ContextRole, body.role)
    member.updated_at = func.now()

    await db.commit()
    await db.refresh(member)

    logger.info(
        "context_member_role_updated",
        context_id=str(context_id),
        user_id=user_id,
        role=body.role,
        actor_user_id=current_user["user_id"],
    )

    return ContextMemberResponse(
        user_id=member.user_id,
        role=member.role,
        added_at=to_utc_iso(member.created_at),
    )


@router.delete(
    "/{context_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
async def remove_context_member(
    context_id: UUID,
    user_id: ContextMemberUserId,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Remove member from context.

    Requires owner access to context (or workspace admin/owner).
    Cannot remove context owner.
    """
    from sqlalchemy import select

    from models.auth import ContextMember
    from services.permission_service import PermissionService

    current_user = await get_current_user(request)
    perm_service = PermissionService(db)

    # SECURITY: Workspace boundary check
    # Issue #271 Code Review C-2: check_context_owner already verifies ownership
    context = await perm_service.check_context_owner(
        current_user["user_id"], context_id, capacity=CapacityPolicy.ALLOWED
    )

    # Issue #362: Prevent self-removal even when the caller is an owner/admin.
    # Governance change should always require another actor.
    if user_id == current_user["user_id"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot remove yourself from the context. "
            "Ask another owner or workspace admin to remove you.",
        )

    # Get member
    stmt = select(ContextMember).where(
        ContextMember.context_id == context_id,
        ContextMember.user_id == user_id,
    )
    result = await db.execute(stmt)
    member = result.scalar_one_or_none()

    if not member:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Member {user_id} not found in context",
        )

    # Cannot remove owner
    if member.role == ContextRole.OWNER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot remove context owner",
        )

    # Delete member
    from services.operation_history_writer import record_operation

    record_operation(
        db,
        operation="member.removed",
        actor_user_id=current_user["user_id"],
        subject_user_id=user_id,
        context=context,
        target_id=user_id,
    )
    await db.delete(member)
    await db.commit()

    logger.info(
        "context_member_removed",
        context_id=str(context_id),
        user_id=user_id,
        actor_user_id=current_user["user_id"],
    )


# ============================================================================
# Memory Usage Stats & Duplicate Detection (Issue #83)
# ============================================================================


class MemoryStatItem(BaseModel):
    """Per-memory usage statistics."""

    id: str
    summary: str
    type: str
    importance: float
    scope: str
    # Issue #1046: ``access_count`` = surfacing (recall return + explore +
    # reference); ``reference_count`` = adoption (reference() only). The dead
    # always-zero ``use_count`` column it replaced was dropped.
    access_count: int
    reference_count: int
    last_used_at: str | None
    embedding_status: str
    created_at: str


class MemoryUsageStatsResponse(BaseModel):
    """Response for per-memory stats endpoint."""

    memories: list[MemoryStatItem]
    total: int
    sort_by: str
    sort_order: str


VALID_SORT_FIELDS = {
    "access_count",
    "reference_count",
    "importance",
    "created_at",
    "last_used_at",
}
VALID_SORT_ORDERS = {"asc", "desc"}


@router.get("/{context_id}/memory-stats", response_model=MemoryUsageStatsResponse)
async def get_memory_usage_stats(
    context_id: UUID,
    user: APIKeyOrSessionUser,
    sort_by: str = Query("access_count", description="Sort field"),
    sort_order: str = Query("desc", description="Sort order: asc or desc"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> MemoryUsageStatsResponse:
    """Get per-memory recall statistics for a context.

    Issue #83: Memory usage stats for context cleanup workflows.
    Supports sorting by access_count, reference_count, importance, created_at,
    last_used_at (issue #1046 replaced the dead ``use_count`` sort with the
    adoption-signal ``reference_count``; default sort moved to ``access_count``).
    """
    from sqlalchemy import asc as sa_asc
    from sqlalchemy import desc as sa_desc
    from sqlalchemy import func, select

    from models.memory import Memory
    from services.permission_service import PermissionService

    perm_service = PermissionService(db)
    await perm_service.check_context_access(
        user["user_id"],
        context_id,
        capacity=CapacityPolicy.ALLOWED,
        # #963: a workspace-scoped key stays in its own workspace.
        key_workspace_id=user.get("api_key_workspace_id"),
    )

    if sort_by not in VALID_SORT_FIELDS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid sort_by. Must be one of: {', '.join(sorted(VALID_SORT_FIELDS))}",
        )
    if sort_order not in VALID_SORT_ORDERS:
        raise HTTPException(status_code=400, detail="Invalid sort_order. Must be 'asc' or 'desc'")

    sort_col = getattr(Memory, sort_by)
    order_fn = sa_desc if sort_order == "desc" else sa_asc

    # Total count
    count_stmt = select(func.count(Memory.id)).where(
        Memory.context_id == context_id, Memory.deleted_at.is_(None)
    )
    total = (await db.execute(count_stmt)).scalar() or 0

    # Paginated query
    stmt = (
        select(Memory)
        .where(Memory.context_id == context_id, Memory.deleted_at.is_(None))
        .order_by(order_fn(sort_col).nulls_last())
        .limit(limit)
        .offset(offset)
    )
    result = await db.execute(stmt)
    memories = result.scalars().all()

    items = [
        MemoryStatItem(
            id=str(m.id),
            summary=m.summary[:200] if m.summary else "",
            type=m.type or "note",
            importance=float(m.importance) if m.importance is not None else 0.5,
            scope=m.scope or "persistent",
            access_count=m.access_count or 0,
            reference_count=m.reference_count or 0,
            last_used_at=to_utc_iso(m.last_used_at),
            embedding_status=m.embedding_status or "pending",
            created_at=to_utc_iso(m.created_at) or "",
        )
        for m in memories
    ]

    return MemoryUsageStatsResponse(
        memories=items,
        total=total,
        sort_by=sort_by,
        sort_order=sort_order,
    )


class NeverDeliveredCountResponse(BaseModel):
    """#3022: how many of the caller's memories in a context were never delivered."""

    count: int = Field(..., description="Never-delivered memories of the caller in this context")
    older_than_days: int = Field(..., description="The age threshold the count applied")
    exempt_tags: list[str] = Field(
        ..., description="Tags that keep a memory out of the count (exact match), sorted"
    )


@router.get(
    "/{context_id}/never-delivered-count",
    response_model=NeverDeliveredCountResponse,
)
async def get_never_delivered_count(
    context_id: UUID,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> NeverDeliveredCountResponse:
    """Count the caller's never-delivered memories in a context (#3022).

    The caller's own memories (linked accounts included) created more than
    ``NEVER_DELIVERED_AGE_DAYS`` ago whose content was never delivered and
    which show no earlier use; pinned, time and tool-guardrail memories, rows
    indexed from a connected source, rows with an exempt tag, every memory of
    a public context and the newer side of a supersede link are left out
    (``services.never_delivered``). The number equals the ``total`` of
    ``GET /memory/list?context_id=...&never_delivered=true`` and of the MCP
    ``list`` filter. Session only; computed per request, never cached; served
    while the workspace is capacity-locked (the clean-up surface).

    Raises:
        NotFoundException: 404 for a context the caller cannot read.
    """
    user_id = user["user_id"]
    context = await PermissionService(db).resolve_context_for_workspace_read(
        user_id=user_id,
        context_id=context_id,
        key_workspace_id=user.get("api_key_workspace_id"),
        capacity=CapacityPolicy.ALLOWED,
    )
    exempt = exempt_tags()
    count = await count_never_delivered(
        db,
        context_id=context_id,
        owner_user_id=user_id if context.is_private else None,
        viewer_user_id=user_id,
        exempt=exempt,
    )
    return NeverDeliveredCountResponse(
        count=count,
        older_than_days=NEVER_DELIVERED_AGE_DAYS,
        exempt_tags=sorted(exempt),
    )


class DuplicateMemoryInfo(BaseModel):
    """Memory info for duplicate pair display."""

    id: str
    summary: str
    type: str
    created_at: str


class DuplicatePair(BaseModel):
    """A pair of similar memories."""

    memory_a: DuplicateMemoryInfo
    memory_b: DuplicateMemoryInfo
    similarity: float


class DuplicatesResponse(BaseModel):
    """Response for duplicate detection endpoint."""

    pairs: list[DuplicatePair]
    total_pairs: int
    threshold: float
    memories_scanned: int


@router.get("/{context_id}/duplicates", response_model=DuplicatesResponse)
async def find_duplicates(
    context_id: UUID,
    user: APIKeyOrSessionUser,
    threshold: float = Query(0.90, ge=0.5, le=1.0),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> DuplicatesResponse:
    """Find duplicate memory pairs using Qdrant vector similarity.

    Issue #83: Duplicate detection for context cleanup.
    Scans recent memories (max 200) and finds pairs above similarity threshold.
    """
    from sqlalchemy import select

    from db.qdrant import KAGURA_MEMORIES_COLLECTION, get_qdrant_client, search_memories_qdrant
    from models.memory import Memory
    from services.permission_service import PermissionService

    perm_service = PermissionService(db)
    await perm_service.check_context_access(
        user["user_id"],
        context_id,
        capacity=CapacityPolicy.ALLOWED,
        # #963: a workspace-scoped key stays in its own workspace.
        key_workspace_id=user.get("api_key_workspace_id"),
    )

    collection_name = KAGURA_MEMORIES_COLLECTION

    # Fetch recent memories (cap at 200 for performance)
    mem_stmt = (
        select(Memory)
        .where(
            Memory.context_id == context_id,
            Memory.deleted_at.is_(None),
            Memory.embedding_status == "success",
        )
        .order_by(Memory.created_at.desc())
        .limit(200)
    )
    mem_result = await db.execute(mem_stmt)
    memories = list(mem_result.scalars().all())

    if not memories:
        return DuplicatesResponse(pairs=[], total_pairs=0, threshold=threshold, memories_scanned=0)

    # Build ID→Memory lookup
    mem_map = {m.id: m for m in memories}
    memory_ids = set(mem_map.keys())

    # Retrieve existing vectors from Qdrant (no re-embedding needed)
    client = get_qdrant_client()
    point_ids = [str(m.id) for m in memories]
    vectors: dict[UUID, list[float]] = {}
    batch_size = 100
    for i in range(0, len(point_ids), batch_size):
        batch = point_ids[i : i + batch_size]
        points = await client.retrieve(
            collection_name=collection_name,
            ids=batch,
            with_vectors=True,
            with_payload=False,
        )
        for point in points:
            vec = point.vector
            if isinstance(vec, dict):
                vec = vec.get("dense", [])
            if vec:
                vectors[UUID(str(point.id))] = vec

    # Find similar pairs using retrieved vectors
    pairs: list[DuplicatePair] = []
    seen: set[tuple[UUID, UUID]] = set()
    workspace_id = user.get("current_workspace_id", "")

    for memory in memories:
        if len(pairs) >= limit:
            break
        vector = vectors.get(memory.id)
        if not vector:
            continue
        try:
            results = await search_memories_qdrant(
                user_id=user["user_id"],
                query_vector=vector,
                workspace_id=str(workspace_id),
                context_id=str(context_id),
                limit=5,
                collection_name=collection_name,
            )
            for hit in results:
                if hit["score"] < threshold:
                    continue
                hit_id = UUID(str(hit["id"]))
                if hit_id == memory.id or hit_id not in memory_ids:
                    continue
                a, b = sorted([memory.id, hit_id], key=str)
                pair_key = (a, b)
                if pair_key in seen:
                    continue
                seen.add(pair_key)

                mem_a = mem_map[a]
                mem_b = mem_map[b]
                pairs.append(
                    DuplicatePair(
                        memory_a=DuplicateMemoryInfo(
                            id=str(a),
                            summary=mem_a.summary[:200] if mem_a.summary else "",
                            type=mem_a.type or "note",
                            created_at=to_utc_iso(mem_a.created_at) or "",
                        ),
                        memory_b=DuplicateMemoryInfo(
                            id=str(b),
                            summary=mem_b.summary[:200] if mem_b.summary else "",
                            type=mem_b.type or "note",
                            created_at=to_utc_iso(mem_b.created_at) or "",
                        ),
                        similarity=hit["score"],
                    )
                )
        except Exception as e:
            logger.warning("duplicate_scan_error", memory_id=str(memory.id), error=str(e))

    returned_pairs = pairs[:limit]
    return DuplicatesResponse(
        pairs=returned_pairs,
        total_pairs=len(returned_pairs),
        threshold=threshold,
        memories_scanned=len(memories),
    )
