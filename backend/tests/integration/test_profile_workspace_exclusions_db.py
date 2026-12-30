"""A workspace of a host profile is outside the owned allowance (#3383).

On real PostgreSQL: it changes no number of its owner (cap, creation gate,
usage, admin list, slot overview), whatever its plan and the slot mode; it is
never suspended and cannot be selected; a suspension row found on one counts
for nothing and is pruned. The rows are written directly
(``SlotWorld.workspace(profile=...)``): no code path creates such a workspace.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes.admin import _fetch_workspace_caps, get_user_detail
from api.routes.usage import _build_workspaces_usage
from config.settings import get_settings
from models.workspace_slots import WorkspaceSlotState
from services.quota_service import QuotaService
from services.workspace_slots import (
    SlotChange,
    get_slot_overview,
    owner_selection_required,
    owner_slot_lock,
    preview_selection,
    reconcile_workspace_slots,
    save_selection,
    suspended_workspace_ids,
)
from utils.exceptions import ValidationError
from utils.plan_resolver import get_user_workspace_cap_summary

from ._admin_helpers import mock_admin
from ._slot_world import T0, SlotWorld, slot_mode

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _read(world: SlotWorld, read: Callable[[AsyncSession], Awaitable[Any]]) -> Any:
    """``read`` in a session of its own, rolled back (the gate takes a lock)."""
    async with world.maker() as s:
        try:
            return await read(s)
        finally:
            await s.rollback()


async def _numbers(world: SlotWorld, owner: str) -> dict[str, Any]:
    """Every read of the owner's allowance."""
    return {
        "summary": await _read(world, lambda s: get_user_workspace_cap_summary(s, owner)),
        "gate": await _read(
            world, lambda s: QuotaService(s).check_workspace_creation_allowed(owner)
        ),
        "usage": await _read(world, lambda s: _build_workspaces_usage(s, owner)),
        "admin": (await _read(world, lambda s: _fetch_workspace_caps(s, [owner])))[owner],
        "overview": await _read(world, lambda s: get_slot_overview(s, owner)),
        "selection_required": await _read(world, lambda s: owner_selection_required(s, owner)),
    }


async def _reconcile(world: SlotWorld, owner: str, **kwargs: Any):
    async with world.maker() as s:
        assert await owner_slot_lock(s, owner, wait=True)
        outcome = await reconcile_workspace_slots(s, owner, **kwargs)
        await s.commit()
    return outcome


@pytest.mark.parametrize(
    ("mode", "cap_enforced"),
    [("off", False), ("off", True), ("shadow", False), ("shadow", True), ("enforce", True)],
)
async def test_a_profile_workspace_changes_no_number(
    slot_world: SlotWorld, monkeypatch: pytest.MonkeyPatch, mode: str, cap_enforced: bool
) -> None:
    owner = await slot_world.user("kind")
    standard = await slot_world.workspace(owner, current=True)
    monkeypatch.setattr(get_settings(), "enforce_workspace_cap", cap_enforced)
    with slot_mode(mode):
        before = await _numbers(slot_world, owner)
        await slot_world.workspace(owner, plan="promax", profile="second")
        after = await _numbers(slot_world, owner)

    assert after == before
    summary, overview = after["summary"], after["overview"]
    assert (summary.owned_count, summary.cap, summary.tier) == (1, 1, "free")
    assert [w.id for w in overview.workspaces] == [standard]
    allowed, message = after["gate"]
    if cap_enforced:
        assert allowed is False and message
    else:
        assert allowed is True


async def test_the_admin_detail_lists_every_kind(slot_world: SlotWorld) -> None:
    """The list keeps every live workspace the user owns, each with its kind;
    the count and the cap are about the standard ones."""
    owner = await slot_world.user("kind-detail")
    standard = await slot_world.workspace(owner, current=True)

    async def summary():
        detail = await _read(
            slot_world, lambda s: get_user_detail(user_id=owner, admin=mock_admin(), db=s)
        )
        assert detail.workspace_summary is not None
        return detail.workspace_summary

    before = await summary()
    assert before.profile_workspaces == 0
    assert [(w.id, w.kind) for w in before.owned_workspaces] == [(str(standard), "standard")]

    profile = await slot_world.workspace(owner, plan="promax", profile="second")
    after = await summary()
    assert (after.owned_count, after.cap, after.is_at_cap) == (1, 1, True)
    assert after.profile_workspaces == 1
    assert {(w.id, w.kind) for w in after.owned_workspaces} == {
        (str(standard), "standard"),
        (str(profile), "profile"),
    }
    assert after.owned_count == len(after.owned_workspaces) - after.profile_workspaces


async def test_a_drop_suspends_standard_workspaces_only(slot_world: SlotWorld) -> None:
    """Two owners lose the same paid plan; one also owns a workspace of a host
    profile, on the highest plan. Both drops are the same."""
    suspended: list[int] = []
    for with_profile in (False, True):
        owner = await slot_world.user("kind-drop")
        maxed = await slot_world.workspace(
            owner, plan="promax", source="external_billing", current=True
        )
        await slot_world.workspace(owner)
        await slot_world.workspace(owner)
        profile = (
            await slot_world.workspace(owner, plan="promax", profile="second")
            if with_profile
            else None
        )
        with slot_mode("enforce"):
            await slot_world.set_plan(maxed, "free", "external_billing")
            outcome = await _reconcile(
                slot_world,
                owner,
                cause="billing_snapshot",
                change=SlotChange(maxed, "promax", "external_billing"),
                allow_suspend=True,
            )
            assert outcome.drop is True
            suspended.append(len(outcome.suspended))
            if profile is None:
                continue
            assert profile not in outcome.suspended
            assert profile not in await slot_world.rows(owner)
            async with slot_world.maker() as s:
                assert await suspended_workspace_ids(s, [profile]) == frozenset()
                overview = await get_slot_overview(s, owner)
        assert overview.owned_count == 3
        assert profile not in {w.id for w in overview.workspaces}
    assert suspended == [2, 2]


async def test_a_profile_workspace_cannot_be_selected(slot_world: SlotWorld) -> None:
    owner = await slot_world.user("kind-select")
    await slot_world.workspace(owner, current=True)
    profile: UUID = await slot_world.workspace(owner, profile="second")
    with slot_mode("enforce"):
        for select_it in (
            lambda s: preview_selection(s, owner, [profile], "current"),
            lambda s: save_selection(s, owner, [profile], 0),
        ):
            with pytest.raises(ValidationError) as caught:
                await _read(slot_world, select_it)
            assert caught.value.details["invalid_ids"] == [str(profile)]
    assert await slot_world.state(owner) is None
    assert await slot_world.rows(owner) == {}


async def test_a_row_left_on_a_profile_workspace_counts_for_nothing_and_is_pruned(
    slot_world: SlotWorld,
) -> None:
    owner = await slot_world.user("kind-row")
    await slot_world.workspace(owner, current=True)
    profile = await slot_world.workspace(owner, profile="second")
    await slot_world.suspend_row(profile, owner)
    async with slot_world.maker() as s:
        s.add(WorkspaceSlotState(owner_user_id=owner, selection_required_since=T0, updated_at=T0))
        await s.commit()
    with slot_mode("enforce"):
        async with slot_world.maker() as s:
            assert await suspended_workspace_ids(s, [profile]) == frozenset()
            assert await owner_selection_required(s, owner) is False
        outcome = await _reconcile(slot_world, owner, cause="sweep", allow_suspend=False)
    assert outcome.pruned == 1
    assert await slot_world.rows(owner) == {}
