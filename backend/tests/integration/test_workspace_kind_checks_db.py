"""The one read behind the workspace kind checks, on PostgreSQL (#3394)."""

from __future__ import annotations

from types import MappingProxyType
from uuid import uuid4

import pytest

from models.auth import Context, User, Workspace
from services import fixed_settings
from services.fixed_settings import (
    FIXED_CONTEXT_SETTINGS,
    assert_fixed_context_settings,
    assert_fixed_settings,
)
from services.workspace_kind import assert_standard_workspace, is_profile_workspace_id
from tests.integration._kind_checks import (
    KIND_READ,
    KindWorld,
    kind_reads,
    kind_world,  # noqa: F401
    violating_value,
)
from tests.integration._slot_world import StatementRecorder
from utils.exceptions import FixedSettingError, WorkspaceKindRestrictedError

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def test_the_fixture_rows(kind_world: KindWorld) -> None:  # noqa: F811
    async with kind_world.maker() as db:
        for workspace_id, context_id, kind in (
            (kind_world.standard, kind_world.standard_context, "standard"),
            (kind_world.profile, kind_world.profile_context, "profile"),
        ):
            workspace = await db.get(Workspace, workspace_id)
            context = await db.get(Context, context_id)
            assert workspace is not None and context is not None
            assert (workspace.kind, workspace.owner_user_id) == (kind, kind_world.owner)
            assert (workspace.plan_name, workspace.entitlement_source) == ("free", "admin_grant")
            assert (context.workspace_id, context.is_private) == (workspace_id, True)


async def test_one_read_per_session_and_workspace(kind_world: KindWorld, async_engine) -> None:  # noqa: F811
    async with kind_world.maker() as db:
        for workspace_id, profile in (
            (kind_world.standard, False),
            (kind_world.profile, True),
            (uuid4(), False),
        ):
            with StatementRecorder(async_engine) as recorder:
                assert await is_profile_workspace_id(db, workspace_id) is profile
                assert await is_profile_workspace_id(db, workspace_id) is profile
            assert recorder.statements == [KIND_READ]
    async with kind_world.maker() as db:
        with StatementRecorder(async_engine) as recorder:
            assert await is_profile_workspace_id(db, kind_world.profile) is True
        assert recorder.statements == [KIND_READ]


async def test_the_read_loads_no_entity_and_flushes_nothing(
    kind_world: KindWorld,  # noqa: F811
    async_engine,
) -> None:
    async with kind_world.maker() as db:
        pending = User(user_id=f"kind-{uuid4().hex[:10]}", email="kind@example.org", name="kind")
        db.add(pending)
        with StatementRecorder(async_engine) as recorder:
            await assert_standard_workspace(db, kind_world.standard, action="member_add")
            with pytest.raises(WorkspaceKindRestrictedError):
                await assert_standard_workspace(db, kind_world.profile, action="member_add")
        assert recorder.statements == [KIND_READ, KIND_READ]
        assert pending in db.new
        assert list(db.identity_map) == []


@pytest.mark.parametrize("name", list(FIXED_CONTEXT_SETTINGS))
async def test_a_fixed_setting_reads_the_kind_only_for_another_value(
    kind_world: KindWorld,  # noqa: F811
    async_engine,
    name: str,
) -> None:
    changes = {name: violating_value(name)}
    async with kind_world.maker() as db:
        with StatementRecorder(async_engine) as recorder:
            for workspace_id in (kind_world.standard, kind_world.profile):
                await assert_fixed_settings(db, workspace_id, {})
                await assert_fixed_settings(db, workspace_id, {name: FIXED_CONTEXT_SETTINGS[name]})
        assert recorder.statements == []
        with StatementRecorder(async_engine) as recorder:
            await assert_fixed_settings(db, kind_world.standard, changes)
        assert recorder.statements == [KIND_READ]
        with StatementRecorder(async_engine) as recorder:
            with pytest.raises(FixedSettingError) as refused:
                await assert_fixed_settings(db, kind_world.profile, changes)
        assert recorder.statements == [KIND_READ]
        assert refused.value.details["settings"] == [name]


async def test_a_context_id_costs_two_reads(
    kind_world: KindWorld,  # noqa: F811
    async_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = MappingProxyType({**FIXED_CONTEXT_SETTINGS, "turn_retention_days": None})
    monkeypatch.setattr(fixed_settings, "FIXED_CONTEXT_SETTINGS", table)
    changes = {"turn_retention_days": 30}
    async with kind_world.maker() as db:
        with StatementRecorder(async_engine) as standard:
            await assert_fixed_context_settings(db, kind_world.standard_context, changes)
        with StatementRecorder(async_engine) as profile:
            with pytest.raises(FixedSettingError):
                await assert_fixed_context_settings(db, kind_world.profile_context, changes)
    for recorder in (standard, profile):
        assert len(recorder.statements) == 2
        assert recorder.statements[1] == KIND_READ
        assert kind_reads(recorder) == [KIND_READ]
