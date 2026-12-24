"""Workspace Plan Management API Routes.

Issue #164: User Management拡張 + Plan Management改善
Issue #252: Session-only authentication (no API keys)

Owner-facing read views of a workspace's plan.

Self-service plan *changes* were removed in #1096: the in-process Stripe billing
path is retired and the backend is Stripe-agnostic. Plan changes happen via the
billing handoff (#1093) / internal entitlement endpoint (#954), or
administratively via /admin/plans. This module is read-only.

Endpoints:
- GET /api/v1/workspaces/{workspace_id}/plan - Get workspace plan info
- GET /api/v1/workspaces/plans/available - List available plans
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import SessionUser
from config.plan_tiers import (
    PLAN_ORDER,
    PLAN_TIERS,
    PlanTier,
    feature_enforcement_modes,
    get_plan_tier,
    plan_rank,
)
from db.base import get_db
from models.auth import (
    Context,
    Workspace,
)
from services import turn_store
from services.memory_counts import count_live_memories, count_live_turns
from services.permission_service import PermissionService
from services.plan_suspension import suspended_features
from utils.logger import get_logger
from utils.plan_resolver import tier_owned_workspace_cap

logger = get_logger(__name__)

router = APIRouter(tags=["workspace-plan"])


# ============================================================================
# Request/Response Models
# ============================================================================


class WorkspacePlanQuotas(BaseModel):
    """Effective quotas of one workspace, as ``GET /workspaces/{id}/plan`` returns them.

    Typed rather than a bare ``dict`` because the frontend reads named keys off
    this payload: the token screens take "used / max" and the quota-capacity
    line from ``max_resource_tokens`` / ``max_quota_capacity`` (#1560). A rename
    here must fail pyright at the construction site, not silently degrade the UI
    to its "cap unknown" fallback.
    """

    memory_limit: int
    # Issue #3310: the part of ``memory_limit`` that referrals added.
    referral_memory_bonus: int = 0
    max_contexts: int
    # Issue #242: SERVE caps for resource tokens. They stay positive on M/L for
    # tokens that already exist there even though creating a new one is XL-only
    # (#1551) — the create gate is the tier matrix's ``resources`` boolean.
    max_resource_tokens: int
    max_quota_capacity: int  # events/hour across all active tokens
    mcp_calls_per_day: int
    mcp_calls_per_week: int
    rest_calls_per_day: int
    public_calls_per_day: int
    # Issue #3091: the stored-turn pool (live turns, turns created per UTC day).
    turn_memory_limit: int = 0
    turns_per_day: int = 0


class WorkspacePlanInfo(BaseModel):
    """Workspace plan information with usage stats."""

    workspace_id: str
    workspace_name: str
    current_plan: str
    plan_display_name: str
    usage: dict  # Current usage (memories, storage, contexts)
    quotas: WorkspacePlanQuotas
    can_upgrade: bool
    can_downgrade: bool
    # Issue #1939: paid-only features paused because the plan no longer
    # carries them (back on Free) while the workspace still has objects they
    # drive — a subset of ``connectors`` / ``resources`` / ``sleep`` /
    # ``public``. Nothing was deleted; re-subscribing resumes them.
    suspended: list[str] = Field(default_factory=list)
    # Issue #3091: live stored conversation turns (not in usage.memories) and
    # whether this deployment stores turns at all.
    turn_memory_count: int = 0
    store_turns_available: bool = False


class AvailablePlanInfo(BaseModel):
    """Available plan tier information."""

    name: str
    display_name: str
    quotas: dict
    features: list[str]


class PlanTierFeature(BaseModel):
    """One tier's curated feature/limit values for the comparison matrix (#1138).

    Single source of truth = ``config/plan_tiers.py`` (env-overridable). Price is
    intentionally omitted — pricing lives in www / the payment service; this
    surface is feature *limits* only, so the OSS Plan page never fabricates an
    amount (consistent with #1141 / #1096). Numeric fields use ``0`` for "not
    available on this tier"; the frontend renders that as ✗.
    """

    name: str
    display_name: str
    # Numeric limits (0 == not available on this tier)
    max_contexts: int
    max_members: int
    # #1550: owned-workspace cap a user whose highest-tier workspace is on
    # this tier gets with zero slot bonus (1 base + owned_workspace_grant).
    owned_workspaces: int
    memory_limit: int
    memories_per_day: int  # Issue #1549: memories created per UTC day
    # Issue #3147: the tier's stored-turn pool (#3091), live turns and turns
    # created per UTC day. Whether the deployment stores turns at all is
    # ``features.store_turns`` on /system/info.
    turn_memory_limit: int
    turns_per_day: int
    storage_limit_bytes: int
    mcp_calls_per_day: int
    rest_calls_per_day: int
    public_calls_per_day: int
    max_resource_tokens: int
    max_connectors: int
    # Issue #2103: contexts that may have content chunk vectors active (0 when
    # the tier lacks ``content_chunks``). Enforced only where the deployment
    # sets CONTENT_CHUNKS_REQUIRE_PLAN — see ``feature_enforcement``.
    max_content_chunk_contexts: int
    analysis_runs_per_day: int
    sleep_enabled_contexts_limit: int
    # Boolean capabilities
    reranking: bool
    managed_embeddings: bool
    # Issue #1569: Memory Analysis may run on the deployment's managed LLM
    # lane (no workspace key). Only takes effect where MANAGED_LLM_* is set.
    managed_llm: bool
    secret_store: bool
    shared_contexts: bool
    team_invitations: bool
    # Issue #1551: XL-only "may create" gates. When false, the matching
    # numeric rows above read 0 in this (creation) view.
    resources: bool
    connectors: bool
    public_contexts: bool
    content_chunks: bool  # Issue #2103
    operation_history: bool = False  # #2739: workspace history read entitlement.
    # Issue #3076: the user-fact mark. Applied only where the deployment sets
    # USER_FACT_MARK_REQUIRE_PLAN ("conditional"); nothing is refused.
    user_fact_mark: bool = False
    # Issue #1648: what each feature name actually DOES at runtime —
    # ``"enforced"`` (a check refuses the request), ``"conditional"`` (a check
    # refuses or withholds only where a deployment setting turns it on),
    # ``"degrades"`` (the request succeeds with reduced behaviour) or
    # ``"advertised"`` (no runtime check at all; the row exists so the plan
    # pages can list it).
    # Tier-INDEPENDENT: the
    # same map rides on every row because a client gating a control needs the
    # mode of a feature this tier does *not* have. Additive — a client that
    # ignores the field behaves exactly as before.
    feature_enforcement: dict[str, str]


# ============================================================================
# Endpoints
# ============================================================================


@router.get("/workspaces/{workspace_id}/plan", response_model=WorkspacePlanInfo)
async def get_workspace_plan(
    workspace_id: UUID,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Get workspace plan information.

    Issue #246: Owner-only access (frontend shows in owner-only menu).

    Returns current plan, usage stats, quotas, and upgrade/downgrade options.
    """
    workspace_uuid = workspace_id

    # Issue #246: Owner-only access
    perm_service = PermissionService(db)
    await perm_service.check_workspace_owner(user["user_id"], workspace_uuid)

    # Get workspace
    workspace_result = await db.execute(select(Workspace).where(Workspace.id == workspace_uuid))
    workspace = workspace_result.scalar_one_or_none()

    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")

    # Get plan tier info
    plan_tier = get_plan_tier(workspace.plan_name)

    # Get current usage stats
    # Memories: the same workspace-scoped live count the remember gate compares
    # against memory_limit (#1946), so the page and the gate agree.
    memory_count = await count_live_memories(db, workspace_uuid)
    turn_memory_count = await count_live_turns(db, workspace_uuid)  # #3091

    # Count contexts
    context_count_result = await db.execute(
        select(func.count(Context.id)).where(
            Context.workspace_id == workspace_uuid, Context.deleted_at.is_(None)
        )
    )
    context_count = context_count_result.scalar() or 0

    # Log for debugging
    logger.info(
        "get_workspace_plan",
        workspace_id=str(workspace_uuid),
        workspace_name=workspace.name,
        plan_name=workspace.plan_name,
        context_count=context_count,
        max_contexts=plan_tier.max_contexts_per_workspace,
        memory_count=memory_count,
    )

    # Determine upgrade/downgrade options
    current_index = plan_rank(workspace.plan_name)

    return WorkspacePlanInfo(
        workspace_id=str(workspace.id),
        workspace_name=workspace.name,
        current_plan=workspace.plan_name,
        plan_display_name=plan_tier.display_name,
        usage={
            "memories": memory_count,
            "contexts": context_count,
        },
        quotas=WorkspacePlanQuotas(
            memory_limit=workspace.effective_memory_limit,
            referral_memory_bonus=workspace.effective_referral_memory_bonus,
            max_contexts=workspace.effective_max_contexts,
            max_resource_tokens=plan_tier.max_resource_tokens,  # Issue #242
            max_quota_capacity=plan_tier.max_resource_tokens * 10000,  # Issue #242: events/hour
            mcp_calls_per_day=workspace.effective_mcp_calls_per_day,
            mcp_calls_per_week=workspace.effective_mcp_calls_per_week,
            rest_calls_per_day=workspace.effective_rest_calls_per_day,
            public_calls_per_day=workspace.effective_public_calls_per_day,
            turn_memory_limit=workspace.effective_turn_memory_limit,
            turns_per_day=workspace.effective_turns_per_day,
        ),
        can_upgrade=current_index < len(PLAN_ORDER) - 1,
        can_downgrade=current_index > 0,
        suspended=await suspended_features(db, workspace),
        turn_memory_count=turn_memory_count,
        # Issue #3147: the switch, the retention job and the mark, as in
        # /system/info features.store_turns, and the plan when the mark is
        # plan-gated (as context_turn_state pauses writes with reason "plan").
        store_turns_available=turn_store.storage_available_for_plan(workspace.plan_name),
    )


@router.get("/workspaces/plans/available", response_model=list[AvailablePlanInfo])
async def get_available_plans(
    user: SessionUser,
):
    """Get available plan tiers.

    Public information, accessible by any authenticated user.
    """
    # Feature display name mapping
    feature_display_names = {
        "api_keys": "API Keys",
        "reranking": "Search Reranking",
        "oauth": "OAuth Applications",
        "team_invitations": "Team Invitations",
        "shared_contexts": "Shared Contexts",
        "content_chunks": "Content Chunk Vectors",  # Issue #2103
        "user_fact_mark": "User-Fact Mark",  # Issue #3076
        "operation_history": "Operation History",  # Issue #2739
    }

    return [
        AvailablePlanInfo(
            name=tier.name,
            display_name=tier.display_name,
            quotas={
                "memory_limit": tier.memory_limit,
                "max_contexts": tier.max_contexts_per_workspace,
                "mcp_calls_per_day": tier.mcp_calls_per_day,
                "mcp_calls_per_week": tier.mcp_calls_per_week,
                "rest_calls_per_day": tier.rest_calls_per_day,
                "public_calls_per_day": tier.public_calls_per_day,
            },
            features=[feature_display_names.get(f, f) for f in sorted(tier.features)],
        )
        for tier in PLAN_TIERS.values()
    ]


def _plan_tier_feature(tier: PlanTier) -> PlanTierFeature:
    """Project a ``PlanTier`` onto the curated comparison-matrix shape (#1138).

    Issue #1551: the matrix is the *creation* view. Resource tokens, connectors
    and public calls are XL-only to create, so on tiers without the feature
    those numeric rows read 0 (✗) here — WITHOUT touching the tier dataclass,
    whose positive M/L caps still serve objects that already exist.
    """
    has_resources = "resources" in tier.features
    has_connectors = "connectors" in tier.features
    has_public = "public_contexts" in tier.features
    has_chunks = "content_chunks" in tier.features
    return PlanTierFeature(
        name=tier.name,
        display_name=tier.display_name,
        max_contexts=tier.max_contexts_per_workspace,
        max_members=tier.max_members_per_workspace,
        owned_workspaces=tier_owned_workspace_cap(tier),
        memory_limit=tier.memory_limit,
        memories_per_day=tier.memories_per_day,
        turn_memory_limit=tier.turn_memory_limit,  # Issue #3147
        turns_per_day=tier.turns_per_day,  # Issue #3147
        storage_limit_bytes=tier.storage_limit_bytes,
        mcp_calls_per_day=tier.mcp_calls_per_day,
        rest_calls_per_day=tier.rest_calls_per_day,
        public_calls_per_day=tier.public_calls_per_day if has_public else 0,
        max_resource_tokens=tier.max_resource_tokens if has_resources else 0,
        max_connectors=tier.max_connectors if has_connectors else 0,
        max_content_chunk_contexts=tier.max_content_chunk_contexts if has_chunks else 0,
        analysis_runs_per_day=tier.analysis_runs_per_day,
        sleep_enabled_contexts_limit=tier.sleep_enabled_contexts_limit,
        reranking="reranking" in tier.features,
        managed_embeddings="managed_embeddings" in tier.features,
        managed_llm="managed_llm" in tier.features,
        secret_store="secret_store" in tier.features,
        shared_contexts=tier.allows_shared_contexts,
        team_invitations="team_invitations" in tier.features,
        resources=has_resources,
        connectors=has_connectors,
        public_contexts=has_public,
        content_chunks=has_chunks,
        operation_history="operation_history" in tier.features,
        user_fact_mark="user_fact_mark" in tier.features,
        # #1648: the same tier-independent map on every row — see the field's
        # comment. A UI may hard-disable a control only for an ``enforced``
        # feature; ``conditional``, ``degrades`` and ``advertised`` rows have
        # no refusal behind them on a default deployment, so disabling on those
        # invents a gate the backend does not have.
        feature_enforcement=feature_enforcement_modes(),
    )


@router.get("/workspaces/plans/tiers", response_model=list[PlanTierFeature])
async def get_plan_tier_matrix(
    user: SessionUser,
) -> list[PlanTierFeature]:
    """Curated per-tier feature matrix for the Plan page comparison (#1138).

    Single source of truth = ``config/plan_tiers.py`` (env-overridable). Price is
    omitted by design — pricing lives in www / the payment service. Returns the
    tiers in upgrade order (free → basic → pro). Public reference data; accessible
    by any authenticated session user (the Plan page itself is owner-gated).

    Each row also carries ``feature_enforcement`` (#1648): the registry's
    per-feature runtime mode, so a client can tell a real gate from a plan-page
    label instead of assuming every feature name is enforced.

    Path note: the ``/workspaces/plans/...`` two-segment shape (mirroring
    ``/workspaces/plans/available``) is deliberate — a one-segment
    ``/workspaces/plan-tiers`` would be shadowed by the earlier-registered
    ``GET /workspaces/{workspace_id}`` route and 422 on the UUID parse.
    """
    # Iterate PLAN_TIERS directly (insertion order = PLAN_ORDER, lowest first) so a
    # custom/added tier is never silently dropped — mirrors get_available_plans.
    return [_plan_tier_feature(tier) for tier in PLAN_TIERS.values()]
