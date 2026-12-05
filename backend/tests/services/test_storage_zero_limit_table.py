"""One table for what a storage limit means, in every place that reads it (#3112).

A storage limit of 0 is the zero-floor rule (#569) like every other quota: the
tier has no file storage, never "unlimited". The same expectations hold for

- the upload reservation (``storage_quota_service.reserve_storage_bytes``),
- the usage API (``build_workspace_quota_usage``, the ``storage`` meter),
- downgrade eligibility (``DowngradeEligibilityService._evaluate_tier``),
- the capacity lock (``capacity_lock.capacity_lock_state``),

and the plan comparison table (``PlanFeatureMatrix.test.tsx``, same limits)
shows 0 as "not included".

Each row: a tier base (0, 1 byte, an ordinary value), a storage add-on (none
or 1 MB) and stored bytes (0, 1 byte, over the effective limit). The add-on
follows ``_zero_floor``: on a base of 0 it grants nothing, so base 0 plus an
add-on is still no file storage.
"""

from __future__ import annotations

import dataclasses
import types
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from api.routes import workspace_quota_usage as meters
from api.routes.usage import CurrentUsage, PlanLimits, WorkspacesUsage
from config import plan_tiers
from models.auth import ENTITLEMENT_SOURCE_EXTERNAL_BILLING, Workspace
from services import capacity_lock as cl
from services import storage_quota_service
from services.downgrade_eligibility_service import (
    DowngradeDimension,
    DowngradeEligibilityService,
    WorkspaceUsage,
)
from utils.exceptions import QuotaExceededError

MB = 1024 * 1024
ORDINARY = 100 * MB

BASES = [0, 1, ORDINARY]
ADDONS_MB = [0, 1]


def _effective(base: int, addon_mb: int) -> int:
    """The expected limit, written out rather than calling ``_zero_floor``."""
    if base == 0:
        return 0
    return base + addon_mb * MB


def _usages(effective: int) -> list[int]:
    # 0 bytes, 1 byte, and one byte over the effective limit.
    return sorted({0, 1, effective + 1})


CASES = [
    pytest.param(base, addon_mb, used, id=f"base={base}-addon_mb={addon_mb}-used={used}")
    for base in BASES
    for addon_mb in ADDONS_MB
    for used in _usages(_effective(base, addon_mb))
]


@pytest.fixture
def free_tier_storage(monkeypatch):
    """Set the Free tier's storage base for one case (the registry is a copy)."""

    def set_base(base: int):
        tier = dataclasses.replace(plan_tiers.PLAN_TIERS["free"], storage_limit_bytes=base)
        monkeypatch.setitem(plan_tiers.PLAN_TIERS, "free", tier)
        return tier

    return set_base


def _workspace(addon_mb: int) -> Workspace:
    return Workspace(
        id=uuid4(),
        plan_name="free",
        addon_storage_bonus_mb=addon_mb,
        entitlement_source=ENTITLEMENT_SOURCE_EXTERNAL_BILLING,
    )


async def _reserve(workspace: Workspace, used: int, size: int) -> bool:
    """Run the reservation against a counter holding ``used``; True if accepted."""
    counter = {"value": used}

    async def atomic(_key, size_bytes, quota_bytes):
        current = counter["value"]
        if current + size_bytes > quota_bytes:
            return (-1, current)
        counter["value"] = current + size_bytes
        return (counter["value"], current)

    with (
        patch.object(storage_quota_service, "get_cache", AsyncMock(return_value=str(used))),
        patch.object(storage_quota_service, "set_cache", AsyncMock()),
        patch.object(storage_quota_service, "_aggregate_from_db", AsyncMock(return_value=used)),
        patch.object(storage_quota_service, "_atomic_check_and_incr", side_effect=atomic),
    ):
        try:
            await storage_quota_service.reserve_storage_bytes(
                workspace_id=workspace.id,
                size_bytes=size,
                quota_bytes=workspace.effective_storage_limit_bytes,
                db=MagicMock(),
            )
        except QuotaExceededError as exc:
            assert exc.details["limit"] == workspace.effective_storage_limit_bytes
            assert exc.details["current"] == used
            return False
    return True


async def _usage_meter(workspace: Workspace, used: int, monkeypatch):
    tier = plan_tiers.get_plan_tier(workspace.plan_name)
    monkeypatch.setattr(meters, "get_current_storage_usage", AsyncMock(return_value=used))
    monkeypatch.setattr(meters, "_get_user_timezone", AsyncMock(return_value="UTC"))
    monkeypatch.setattr(meters, "get_today_analysis_count", AsyncMock(return_value=0))
    monkeypatch.setattr(
        meters,
        "get_settings",
        lambda: types.SimpleNamespace(enable_byok=False, enable_cost_display=False),
    )
    monkeypatch.setattr(meters, "content_chunks_gated", lambda: True)
    db = AsyncMock()
    db.execute.side_effect = [
        MagicMock(
            one=lambda: types.SimpleNamespace(contexts=1, members=1, connectors=0, content_chunks=0)
        ),
        MagicMock(one=lambda: types.SimpleNamespace(token_count=0, capacity=0)),
    ]
    plan = PlanLimits(
        plan_name=workspace.plan_name,
        memory_limit=workspace.effective_memory_limit,
        memories_per_day=workspace.effective_memories_per_day,
        daily_total_limit=0,
        weekly_total_limit=0,
        **{
            f"{mode}_calls_per_{period}": getattr(workspace, f"effective_{mode}_calls_per_{period}")
            for mode in ("mcp", "rest", "public")
            for period in ("day", "week")
        },
    )
    usage = CurrentUsage(
        memory_count=0,
        memories_created_today=0,
        api_calls_today=0,
        api_calls_this_week=0,
        mcp_calls_today=0,
        mcp_calls_this_week=0,
        workspaces=WorkspacesUsage(used=1, limit=1, remaining=0),
    )
    result = await meters.build_workspace_quota_usage(db, workspace, "user", usage, plan)
    assert tier.storage_limit_bytes == workspace._plan_tier.storage_limit_bytes
    return next(m for m in result if m.id == "storage")


@pytest.mark.asyncio
@pytest.mark.parametrize(("base", "addon_mb", "used"), CASES)
async def test_one_meaning_of_the_storage_limit(
    base, addon_mb, used, free_tier_storage, monkeypatch
):
    tier = free_tier_storage(base)
    workspace = _workspace(addon_mb)
    effective = _effective(base, addon_mb)
    over = used > effective

    # The model's effective limit follows the zero-floor rule.
    assert workspace.effective_storage_limit_bytes == effective

    # Upload reservation: a 1-byte upload fits only while used + 1 <= limit;
    # at limit 0 nothing fits, whatever is stored.
    assert await _reserve(workspace, used, 1) is (used + 1 <= effective)

    # Usage API: the limit is reported as is, 0 included (never null).
    meter = await _usage_meter(workspace, used, monkeypatch)
    assert meter.limit == effective
    assert meter.used == used
    assert meter.bonus == max(0, effective - base)

    # Downgrade eligibility to this tier: blocked exactly when over.
    eligibility = DowngradeEligibilityService(db=MagicMock())._evaluate_tier(
        workspace,
        WorkspaceUsage(
            members=0,
            contexts=0,
            shared_contexts=0,
            memories=0,
            resource_tokens=0,
            connectors=0,
            sleep_enabled_contexts=0,
            storage_bytes=used,
        ),
        tier,
    )
    storage_blockers = [
        b for b in eligibility.blockers if b.dimension == DowngradeDimension.STORAGE_BYTES
    ]
    assert bool(storage_blockers) is over
    if over:
        assert storage_blockers[0].limit == effective
        assert storage_blockers[0].overage == used - effective

    # Capacity lock (a Free workspace from billing): locked exactly when over.
    db = MagicMock()
    db.scalar = AsyncMock(return_value=0)  # live memories
    with (
        patch.object(cl, "reducible_storage_bytes", AsyncMock(return_value=used)),
        patch.object(
            cl,
            "get_settings",
            return_value=types.SimpleNamespace(frontend_url="https://app.example.test"),
        ),
    ):
        lock = await cl.capacity_lock_state(db, workspace)
        projected = await cl.projected_free_capacity(db, workspace)
    for state in (lock, projected):
        assert (state is not None) is over
        if state is not None:
            assert state.storage_limit_bytes == effective
            assert state.over_bytes == used - effective


@pytest.mark.parametrize("tier_name", ["free", "basic", "pro", "promax"])
def test_the_default_tiers_keep_a_positive_storage_limit(tier_name):
    """The four shipped tiers are unaffected: each has file storage."""
    assert plan_tiers.PLAN_TIERS[tier_name].storage_limit_bytes > 0
