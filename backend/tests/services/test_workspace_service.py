"""Tests for services/workspace_service.py.

Covers CRUD, member management, and statistics.
Heavy dependencies (ContextService, Qdrant) are mocked.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from auth.workspace_roles import WorkspaceRole
from models.auth import Context, User, Workspace, WorkspaceMember
from models.memory import Memory
from services.workspace_locks import lock_workspace_for_update
from services.workspace_service import WorkspaceService
from utils.datetime import utcnow
from utils.exceptions import (
    FeatureNotAvailableError,
    NotFoundException,
    QuotaExceededError,
    ValidationError,
)

# ---------------------------------------------------------------------------
# validate_role
# ---------------------------------------------------------------------------


class TestValidateRole:
    @pytest.mark.parametrize("role", ["owner", "admin", "member", "viewer"])
    def test_valid_roles(self, role: str) -> None:
        assert WorkspaceService.validate_role(role) is None

    def test_invalid_role_raises(self) -> None:
        with pytest.raises(ValidationError, match="Invalid role"):
            WorkspaceService.validate_role("hacker")


# ---------------------------------------------------------------------------
# create_workspace
# ---------------------------------------------------------------------------


class TestCreateWorkspace:
    @pytest.mark.asyncio
    async def test_create_without_api_key_no_context(self, db_session) -> None:
        db_session.add(User(user_id="u1", email="u1@example.test"))
        await db_session.flush()
        service = WorkspaceService(db_session)
        ws = await service.create_workspace(
            name="Test WS",
            owner_user_id="u1",
            openai_api_key=None,
            create_default_context=False,
        )
        assert ws.name == "Test WS"
        assert ws.owner_user_id == "u1"
        assert ws.plan_name == "free"

    @pytest.mark.asyncio
    async def test_create_with_api_key_creates_context(self, db_session) -> None:
        db_session.add(User(user_id="u2", email="u2@example.test"))
        await db_session.flush()
        service = WorkspaceService(db_session)
        mock_ctx = MagicMock()
        fake_context = MagicMock()
        fake_context.id = uuid4()
        mock_ctx.create_context = AsyncMock(return_value=fake_context)

        with (
            patch("services.context_service.ContextService", return_value=mock_ctx),
            patch("utils.encryption.get_encryptor") as mock_enc,
        ):
            mock_enc.return_value.encrypt.return_value = "encrypted"
            ws = await service.create_workspace(
                name="Test WS2",
                owner_user_id="u2",
                openai_api_key="sk-test",
            )
        assert ws.name == "Test WS2"
        mock_ctx.create_context.assert_called_once()


# ---------------------------------------------------------------------------
# get_workspace
# ---------------------------------------------------------------------------


class TestGetWorkspace:
    @pytest.mark.asyncio
    async def test_get_success(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W1", owner_user_id="u1", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        result = await service.get_workspace(ws.id)
        assert result.id == ws.id
        assert result.name == "W1"

    @pytest.mark.asyncio
    async def test_get_not_found(self, db_session) -> None:
        service = WorkspaceService(db_session)
        with pytest.raises(NotFoundException, match="Workspace not found"):
            await service.get_workspace(uuid4())


# ---------------------------------------------------------------------------
# list_user_workspaces
# ---------------------------------------------------------------------------


class TestListUserWorkspaces:
    @pytest.mark.asyncio
    async def test_empty(self, db_session) -> None:
        service = WorkspaceService(db_session)
        result = await service.list_user_workspaces("ghost_user")
        assert result == []

    @pytest.mark.asyncio
    async def test_lists_memberships(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W2", owner_user_id="u2", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        member = WorkspaceMember(workspace_id=ws.id, user_id="u2", role=WorkspaceRole.OWNER)
        db_session.add(member)
        await db_session.flush()

        result = await service.list_user_workspaces("u2")
        names = {w.name for w in result}
        assert "W2" in names


# ---------------------------------------------------------------------------
# update_workspace
# ---------------------------------------------------------------------------


class TestUpdateWorkspace:
    @pytest.mark.asyncio
    async def test_update_name_and_description(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="Old", owner_user_id="u3", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        updated = await service.update_workspace(ws.id, name="New", description="desc")
        assert updated.name == "New"
        assert updated.description == "desc"

    @pytest.mark.asyncio
    async def test_new_description_over_the_cap_is_refused(self, db_session) -> None:
        """#1743: new descriptions are held to WORKSPACE_DESCRIPTION_MAX_LENGTH."""
        from config.constants import WORKSPACE_DESCRIPTION_MAX_LENGTH

        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="Cap", owner_user_id="u3", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        with pytest.raises(ValidationError):
            await service.update_workspace(
                ws.id, description="x" * (WORKSPACE_DESCRIPTION_MAX_LENGTH + 1)
            )
        ok = await service.update_workspace(
            ws.id, description="x" * WORKSPACE_DESCRIPTION_MAX_LENGTH
        )
        assert len(ok.description) == WORKSPACE_DESCRIPTION_MAX_LENGTH

    @pytest.mark.asyncio
    async def test_unchanged_pre_cap_description_can_be_saved_back(self, db_session) -> None:
        """#1743: the settings form resends the stored description; a longer one
        written before the cap must not brick the save (the #1193 lesson)."""
        legacy = "y" * 5_000
        service = WorkspaceService(db_session)
        ws = Workspace(
            id=uuid4(), name="Legacy", owner_user_id="u3", plan_name="free", description=legacy
        )
        db_session.add(ws)
        await db_session.flush()

        updated = await service.update_workspace(ws.id, name="Renamed", description=legacy)
        assert updated.name == "Renamed"
        assert updated.description == legacy


# ---------------------------------------------------------------------------
# add_member
# ---------------------------------------------------------------------------


class TestAddMember:
    @pytest.mark.asyncio
    async def test_add_member_success(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W3", owner_user_id="u4", plan_name="pro")
        db_session.add(ws)
        await db_session.flush()

        member = await service.add_member(ws.id, "u5", role=WorkspaceRole.MEMBER)
        assert member.user_id == "u5"
        assert member.role == "member"
        # No list given: the row keeps "not set" (#2326 leaves this default).
        assert member.allowed_context_ids is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("given", ["list", "empty"])
    async def test_add_member_stores_the_context_access_list(self, db_session, given) -> None:
        """#2326: the list given at add time lands on the new row."""
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W3b", owner_user_id="u4b", plan_name="pro")
        db_session.add(ws)
        await db_session.flush()
        ctx = Context(id=uuid4(), workspace_id=ws.id, name="c-2326", created_by="u4b")
        db_session.add(ctx)
        await db_session.flush()
        allowed = [ctx.id] if given == "list" else []

        member = await service.add_member(
            ws.id, f"u5b-{given}", role=WorkspaceRole.MEMBER, allowed_context_ids=allowed
        )

        assert member.allowed_context_ids == allowed
        db_session.expunge_all()
        stored = await service.get_member(ws.id, f"u5b-{given}")
        assert stored is not None
        assert stored.allowed_context_ids == allowed

    @pytest.mark.asyncio
    async def test_free_plan_cannot_add_members(self, db_session) -> None:
        """#1939: the direct-add route used to skip the invitation flow's plan
        gate, so an API key could grow a Free workspace past its one seat."""
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W5", owner_user_id="u8", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        with pytest.raises(FeatureNotAvailableError) as exc:
            await service.add_member(ws.id, "u9", role=WorkspaceRole.MEMBER)
        assert exc.value.details["feature"] == "team_invitations"
        assert await service.get_member(ws.id, "u9", raise_if_not_found=False) is None

    @pytest.mark.asyncio
    async def test_seat_cap_counts_members_and_pending_invitations(
        self, db_session, monkeypatch
    ) -> None:
        """Same seat rule as an invitation: members + pending invites < cap."""
        import services.quota_service as qs

        async def _two_seats(self, workspace_id):
            return {"max_members": 2}

        monkeypatch.setattr(qs.EffectiveQuotaService, "get_effective_quotas", _two_seats)
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W6", owner_user_id="u10", plan_name="pro")
        db_session.add(ws)
        await db_session.flush()
        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id="u10", role="owner"))
        await db_session.flush()

        await service.add_member(ws.id, "u11", role=WorkspaceRole.MEMBER)  # seat 2 of 2
        with pytest.raises(QuotaExceededError) as exc:
            await service.add_member(ws.id, "u12", role=WorkspaceRole.MEMBER)
        assert exc.value.details["quota_type"] == "members"

    @pytest.mark.asyncio
    async def test_workspace_row_is_locked_before_the_seat_check(self) -> None:
        """#1939: two concurrent direct adds both read "one seat left" unless
        they serialize — the workspace row lock is taken before the plan and
        seat checks, and held until the insert commits."""
        from unittest.mock import AsyncMock, MagicMock, patch

        calls: list[str] = []
        workspace = Workspace(id=uuid4(), name="W7", owner_user_id="u13", plan_name="pro")

        async def _lock(db, workspace_id):
            calls.append("lock")
            return workspace

        async def _seat_check(self, workspace_id, raise_on_exceeded=False):
            calls.append("seat_check")
            return True, None

        db = MagicMock()
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        service = WorkspaceService(db)
        service.get_member = AsyncMock(return_value=None)
        with (
            patch("services.workspace_service.lock_workspace_for_update", side_effect=_lock),
            patch(
                "services.workspace_service.QuotaService.check_member_quota",
                new=_seat_check,
            ),
        ):
            await service.add_member(workspace.id, "u14", role=WorkspaceRole.MEMBER)

        assert calls == ["lock", "seat_check"]
        from models.operation_history import OperationHistory

        added = [call.args[0] for call in db.add.call_args_list]
        assert sum(isinstance(row, WorkspaceMember) for row in added) == 1
        assert sum(isinstance(row, OperationHistory) for row in added) == 1

    @pytest.mark.asyncio
    async def test_add_duplicate_raises(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W4", owner_user_id="u6", plan_name="pro")
        db_session.add(ws)
        await db_session.flush()

        await service.add_member(ws.id, "u7", role=WorkspaceRole.MEMBER)
        with pytest.raises(ValidationError, match="already a member"):
            await service.add_member(ws.id, "u7", role=WorkspaceRole.MEMBER)


# ---------------------------------------------------------------------------
# get_member
# ---------------------------------------------------------------------------


class TestGetMember:
    @pytest.mark.asyncio
    async def test_get_member_success(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W5", owner_user_id="u8", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        member = WorkspaceMember(workspace_id=ws.id, user_id="u9", role=WorkspaceRole.ADMIN)
        db_session.add(member)
        await db_session.flush()

        result = await service.get_member(ws.id, "u9")
        assert result.role == "admin"

    @pytest.mark.asyncio
    async def test_get_member_not_found_raises(self, db_session) -> None:
        service = WorkspaceService(db_session)
        with pytest.raises(NotFoundException, match="Member not found"):
            await service.get_member(uuid4(), "ghost")

    @pytest.mark.asyncio
    async def test_get_member_not_found_no_raise(self, db_session) -> None:
        service = WorkspaceService(db_session)
        result = await service.get_member(uuid4(), "ghost", raise_if_not_found=False)
        assert result is None

    @pytest.mark.asyncio
    async def test_get_member_with_lock(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W6", owner_user_id="u10", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        member = WorkspaceMember(workspace_id=ws.id, user_id="u11", role=WorkspaceRole.MEMBER)
        db_session.add(member)
        await db_session.flush()

        result = await service.get_member(ws.id, "u11", with_lock=True)
        assert result.role == "member"


# ---------------------------------------------------------------------------
# list_members
# ---------------------------------------------------------------------------


class TestListMembers:
    @pytest.mark.asyncio
    async def test_lists_all(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W7", owner_user_id="u12", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id="u12", role=WorkspaceRole.OWNER))
        db_session.add(
            WorkspaceMember(workspace_id=ws.id, user_id="u13", role=WorkspaceRole.MEMBER)
        )
        await db_session.flush()

        result = await service.list_members(ws.id)
        assert len(result) == 2


# ---------------------------------------------------------------------------
# update_member_role
# ---------------------------------------------------------------------------


class TestUpdateMemberRole:
    @pytest.mark.asyncio
    async def test_promote_to_admin(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W8", owner_user_id="u14", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id="u14", role=WorkspaceRole.OWNER))
        db_session.add(
            WorkspaceMember(workspace_id=ws.id, user_id="u15", role=WorkspaceRole.MEMBER)
        )
        await db_session.flush()

        updated = await service.update_member_role(ws.id, "u15", "admin")
        assert updated.role == "admin"

    @pytest.mark.asyncio
    async def test_promote_to_owner_blocked(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W9", owner_user_id="u16", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id="u16", role=WorkspaceRole.OWNER))
        db_session.add(
            WorkspaceMember(workspace_id=ws.id, user_id="u17", role=WorkspaceRole.MEMBER)
        )
        await db_session.flush()

        with pytest.raises(ValidationError, match="already has an owner"):
            await service.update_member_role(ws.id, "u17", "owner")

    @pytest.mark.asyncio
    async def test_demote_owner_blocked(self, db_session) -> None:
        # #1108: demoting the owner via update_member_role would desync
        # owner_user_id (the SoT) from member.role — it would leave zero
        # OWNER-role rows while owner_user_id still names the demoted user.
        # Refuse here; owner changes must go through transfer_ownership
        # (symmetric to the promote-to-owner guard, same 'transfer first'
        # guidance).
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W10", owner_user_id="u18", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id="u18", role=WorkspaceRole.OWNER))
        await db_session.flush()

        with pytest.raises(ValidationError, match="transfer ownership"):
            await service.update_member_role(ws.id, "u18", "admin")

    @pytest.mark.asyncio
    async def test_demote_owner_preserves_owner_invariant(self, db_session) -> None:
        # The refused demotion must leave BOTH owner representations intact:
        # owner_user_id unchanged AND exactly one OWNER-role member remaining
        # (and it is still the owner_user_id holder). This is the desync the
        # #1102 lock did not by itself prevent.
        from sqlalchemy import select

        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W10b", owner_user_id="u19", plan_name="free")
        db_session.add(ws)
        await db_session.flush()
        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id="u19", role=WorkspaceRole.OWNER))
        await db_session.flush()

        with pytest.raises(ValidationError):
            await service.update_member_role(ws.id, "u19", "viewer")

        refreshed = await db_session.get(Workspace, ws.id)
        assert refreshed is not None
        assert refreshed.owner_user_id == "u19"

        owners = (
            (
                await db_session.execute(
                    select(WorkspaceMember).where(
                        WorkspaceMember.workspace_id == ws.id,
                        WorkspaceMember.role == WorkspaceRole.OWNER,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(owners) == 1
        assert owners[0].user_id == "u19"

    @pytest.mark.asyncio
    async def test_owner_change_takes_workspace_lock(self, db_session) -> None:
        # #1102: an owner-mutating change must serialize on the workspace row
        # lock. #1108: that change is now refused (demotion → transfer first),
        # but the lock is still acquired BEFORE the refusal, so the owner
        # invariant check runs under serialization. The mock returns the
        # workspace so the guard can read locked_workspace.owner_user_id (the SoT
        # it now keys on).
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="WLk1", owner_user_id="o1", plan_name="free")
        db_session.add(ws)
        await db_session.flush()
        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id="o1", role=WorkspaceRole.OWNER))
        await db_session.flush()

        with patch(
            "services.workspace_service.lock_workspace_for_update",
            AsyncMock(return_value=ws),
        ) as lock:
            with pytest.raises(ValidationError, match="transfer ownership"):
                await service.update_member_role(ws.id, "o1", "admin")
        lock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_demote_stray_owner_row_allowed_for_repair(self, db_session) -> None:
        # #1108 (PR #1114 review): the guard keys on the owner_user_id SoT, not
        # on member.role == OWNER. So a *stray* second OWNER-role row that is NOT
        # the owner_user_id holder (a multi-owner corruption) CAN be demoted —
        # this is the repair path. Demoting it neither touches owner_user_id nor
        # drops the real owner's OWNER row, so no desync results.
        from sqlalchemy import select

        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W10c", owner_user_id="real_owner", plan_name="free")
        db_session.add(ws)
        await db_session.flush()
        db_session.add(
            WorkspaceMember(workspace_id=ws.id, user_id="real_owner", role=WorkspaceRole.OWNER)
        )
        db_session.add(
            WorkspaceMember(workspace_id=ws.id, user_id="stray", role=WorkspaceRole.OWNER)
        )
        await db_session.flush()

        # Demoting the stray (non-SoT) OWNER row is allowed — it repairs the
        # corruption rather than causing a desync.
        updated = await service.update_member_role(ws.id, "stray", "admin")
        assert updated.role == "admin"

        # The SoT owner is untouched and remains the sole OWNER.
        refreshed = await db_session.get(Workspace, ws.id)
        assert refreshed is not None
        assert refreshed.owner_user_id == "real_owner"
        owners = (
            (
                await db_session.execute(
                    select(WorkspaceMember).where(
                        WorkspaceMember.workspace_id == ws.id,
                        WorkspaceMember.role == WorkspaceRole.OWNER,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(owners) == 1
        assert owners[0].user_id == "real_owner"

    @pytest.mark.asyncio
    async def test_non_owner_change_takes_workspace_lock(self, db_session) -> None:
        # #2571: a member<->admin change moves who erasure step 2 can hand the
        # workspace to, so it serializes on the workspace row too, taken before
        # the member is read (it used to skip the lock).
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="WLk2", owner_user_id="o2", plan_name="free")
        db_session.add(ws)
        await db_session.flush()
        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id="o2", role=WorkspaceRole.OWNER))
        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id="m2", role=WorkspaceRole.MEMBER))
        await db_session.flush()
        order: list[str] = []
        get_member = service.get_member

        async def reading(*args, **kwargs):
            order.append("member")
            return await get_member(*args, **kwargs)

        async def locking(db, workspace_id):
            order.append("lock")
            return ws

        with (
            patch("services.workspace_service.lock_workspace_for_update", side_effect=locking),
            patch.object(service, "get_member", side_effect=reading),
        ):
            updated = await service.update_member_role(ws.id, "m2", "admin")
        assert updated.role == "admin"
        assert order == ["lock", "member"]

    @pytest.mark.asyncio
    async def test_role_change_reads_the_member_as_committed_under_the_lock(
        self, db_session
    ) -> None:
        # #2571: the route reads the target member before update_member_role
        # takes the workspace lock. A change another admin commits in between
        # is what the service must see, not the instance the route loaded:
        # viewer -> member committed elsewhere, then -> viewer here is a
        # member -> viewer change and stores [] (a viewer with no list would
        # reach every shared context).
        from sqlalchemy.ext.asyncio import async_sessionmaker

        owner, target = f"o-{uuid4().hex[:8]}", f"v-{uuid4().hex[:8]}"
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="WFresh", owner_user_id=owner, plan_name="free")
        db_session.add(ws)
        await db_session.flush()
        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id=owner, role=WorkspaceRole.OWNER))
        db_session.add(
            WorkspaceMember(workspace_id=ws.id, user_id=target, role=WorkspaceRole.VIEWER)
        )
        await db_session.commit()
        loaded = await service.get_member(ws.id, target)  # the route's read
        assert loaded is not None and loaded.allowed_context_ids is None

        maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
        async with maker() as other:
            await WorkspaceService(other).update_member_role(ws.id, target, "member")

        updated = await service.update_member_role(ws.id, target, "viewer")
        assert updated.role == "viewer"
        assert updated.allowed_context_ids == []

    @pytest.mark.asyncio
    async def test_a_desynced_owner_holder_is_not_lowered_but_can_be_restored(
        self, db_session
    ) -> None:
        # #2571: with the lock taken for every role change, the #1108 guard also
        # covers the owner_user_id holder whose own row is not OWNER (a desync):
        # lowering it further is refused like any demotion of the owner. The
        # repair, promoting it back to OWNER, still goes through.
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W10d", owner_user_id="holder", plan_name="free")
        db_session.add(ws)
        await db_session.flush()
        db_session.add(
            WorkspaceMember(workspace_id=ws.id, user_id="holder", role=WorkspaceRole.ADMIN)
        )
        await db_session.flush()

        with pytest.raises(ValidationError, match="transfer ownership"):
            await service.update_member_role(ws.id, "holder", "member")

        restored = await service.update_member_role(ws.id, "holder", "owner")
        assert restored.role == "owner"


# ---------------------------------------------------------------------------
# lock_workspace_for_update (#1102 shared owner-mutation lock)
# ---------------------------------------------------------------------------


class TestLockWorkspaceForUpdate:
    @pytest.mark.asyncio
    async def test_returns_live_workspace(self, db_session) -> None:
        ws = Workspace(id=uuid4(), name="WLock", owner_user_id="o", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        locked = await lock_workspace_for_update(db_session, ws.id)
        assert locked.id == ws.id

    @pytest.mark.asyncio
    async def test_missing_workspace_raises_notfound(self, db_session) -> None:
        with pytest.raises(NotFoundException):
            await lock_workspace_for_update(db_session, uuid4())

    @pytest.mark.asyncio
    async def test_soft_deleted_workspace_raises_notfound(self, db_session) -> None:
        ws = Workspace(
            id=uuid4(), name="WLockX", owner_user_id="o", plan_name="free", deleted_at=utcnow()
        )
        db_session.add(ws)
        await db_session.flush()

        with pytest.raises(NotFoundException):
            await lock_workspace_for_update(db_session, ws.id)

    @pytest.mark.asyncio
    async def test_populate_existing_refreshes_already_loaded_row(self, db_session) -> None:
        # Keystone of the #1102 erasure fix: when the row is ALREADY in the session
        # (e.g. loaded by account_erasure's unlocked SELECT), the locked re-SELECT
        # MUST refresh its attributes (populate_existing), not return stale cached
        # values — otherwise the under-lock owner re-check and the epoch
        # read-modify-write operate on a stale base.
        from sqlalchemy import update as sa_update

        ws = Workspace(id=uuid4(), name="WLockR", owner_user_id="orig", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        # Mutate the DB row out-of-band (stands in for a committed concurrent
        # transfer) WITHOUT touching the cached ORM instance — synchronize_session
        # =False keeps the in-session instance stale, exactly the identity-map
        # situation account_erasure hits.
        await db_session.execute(
            sa_update(Workspace)
            .where(Workspace.id == ws.id)
            .values(owner_user_id="moved")
            .execution_options(synchronize_session=False)
        )
        assert ws.owner_user_id == "orig"  # cached instance still stale

        locked = await lock_workspace_for_update(db_session, ws.id)
        assert locked is ws  # same identity-mapped instance
        assert locked.owner_user_id == "moved"  # ...but refreshed from the locked row


# ---------------------------------------------------------------------------
# update_member_context_access
# ---------------------------------------------------------------------------


class TestUpdateMemberContextAccess:
    @pytest.mark.asyncio
    async def test_set_allowed_contexts(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W11", owner_user_id="u19", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        db_session.add(
            WorkspaceMember(workspace_id=ws.id, user_id="u19", role=WorkspaceRole.MEMBER)
        )
        await db_session.flush()

        cid = uuid4()
        updated = await service.update_member_context_access(
            ws.id, "u19", allowed_context_ids=[cid]
        )
        assert updated.allowed_context_ids == [cid]


# ---------------------------------------------------------------------------
# get_workspace_stats
# ---------------------------------------------------------------------------


class TestGetWorkspaceStats:
    @pytest.mark.asyncio
    async def test_empty_workspace_stats(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W12", owner_user_id="u20", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id="u20", role=WorkspaceRole.OWNER))
        await db_session.flush()

        stats = await service.get_workspace_stats(ws.id)
        assert stats["context_count"] == 0
        assert stats["member_count"] == 1
        assert stats["total_memories"] == 0

    @pytest.mark.asyncio
    async def test_with_context_and_memories(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W13", owner_user_id="u21", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id="u21", role=WorkspaceRole.OWNER))
        await db_session.flush()

        ctx = Context(
            id=uuid4(),
            workspace_id=ws.id,
            name="ctx1",
            display_name="Ctx 1",
        )
        db_session.add(ctx)
        await db_session.flush()

        mem = Memory(
            id=uuid4(),
            user_id="u21",
            workspace_id=ws.id,
            context_id=ctx.id,
            summary="s",
            content="c",
            type="note",
            client="test",
            client_version="1.0",
        )
        db_session.add(mem)
        await db_session.flush()

        stats = await service.get_workspace_stats(ws.id)
        assert stats["context_count"] == 1
        assert stats["member_count"] == 1
        assert stats["total_memories"] == 1

    @pytest.mark.asyncio
    async def test_counts_by_workspace_not_by_member(self, db_session) -> None:
        """#1946: a member's memories in another workspace and soft-deleted rows
        stay out; a departed author's row in this workspace stays in. (A row
        without a workspace cannot exist since e95 / #1951.)"""
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W14", owner_user_id="u22", plan_name="free")
        other = Workspace(id=uuid4(), name="W15", owner_user_id="u22", plan_name="free")
        db_session.add_all([ws, other])
        await db_session.flush()
        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id="u22", role=WorkspaceRole.OWNER))
        db_session.add(
            WorkspaceMember(workspace_id=other.id, user_id="u22", role=WorkspaceRole.OWNER)
        )
        await db_session.flush()

        def _mem(user_id: str, workspace_id, **kwargs) -> Memory:
            return Memory(
                id=uuid4(),
                user_id=user_id,
                workspace_id=workspace_id,
                summary="s",
                content="c",
                type="note",
                client="test",
                client_version="1.0",
                **kwargs,
            )

        db_session.add_all(
            [
                _mem("u22", ws.id),  # counted
                _mem("left-the-workspace", ws.id),  # counted: not a member any more
                _mem("u22", other.id),  # other workspace
                _mem("u22", ws.id, deleted_at=utcnow()),  # soft-deleted
            ]
        )
        await db_session.flush()

        stats = await service.get_workspace_stats(ws.id)
        assert stats["total_memories"] == 2


# ---------------------------------------------------------------------------
# ensure_personal_workspace
# ---------------------------------------------------------------------------


class TestEnsurePersonalWorkspace:
    @pytest.mark.asyncio
    async def test_creates_when_no_workspace(self, db_session) -> None:
        service = WorkspaceService(db_session)
        user = User(
            user_id="u22",
            email="u22@example.com",
            name="User 22",
            role="user",
        )
        db_session.add(user)
        await db_session.flush()

        ws = await service.ensure_personal_workspace("u22", "u22@example.com")
        assert ws is not None
        assert ws.name == "Personal Workspace"

    @pytest.mark.asyncio
    async def test_skips_when_already_has_workspace(self, db_session) -> None:
        service = WorkspaceService(db_session)
        ws = Workspace(id=uuid4(), name="W14", owner_user_id="u23", plan_name="free")
        db_session.add(ws)
        await db_session.flush()

        user = User(
            user_id="u23",
            email="u23@example.com",
            name="User 23",
            role="user",
            current_workspace_id=ws.id,
        )
        db_session.add(user)
        await db_session.flush()

        result = await service.ensure_personal_workspace("u23", "u23@example.com")
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_user_not_found(self, db_session) -> None:
        service = WorkspaceService(db_session)
        result = await service.ensure_personal_workspace("ghost", "ghost@example.com")
        assert result is None

    # ---- Issue #660 — three-branch decision ----

    @pytest.mark.asyncio
    async def test_branch_2_first_login_creates_workspace(self, db_session) -> None:
        """Branch (2): zero historical WorkspaceMember rows → create.

        First-login discriminator is `count(WorkspaceMember WHERE user_id=...) == 0`,
        NOT `last_login_at IS None`. `auth.roles.RoleManager.ensure_user` writes
        `last_login_at` whenever a User row is touched (creation or sync) — this
        runs BEFORE `ensure_personal_workspace` in every OAuth callback, so
        `last_login_at` is never None by the time we evaluate it.
        """
        from utils.datetime import utcnow

        service = WorkspaceService(db_session)
        user = User(
            user_id="u660-1",
            email="u660-1@example.com",
            name="First Login",
            role="user",
            # Simulate roles.py:326 having already written last_login_at.
            # The fix must NOT rely on this being None.
            last_login_at=utcnow(),
        )
        db_session.add(user)
        await db_session.flush()
        # No WorkspaceMember rows for this user — true first-ever login.

        ws = await service.ensure_personal_workspace("u660-1", "u660-1@example.com")
        assert ws is not None
        assert ws.name == "Personal Workspace"

    @pytest.mark.asyncio
    async def test_branch_3_returning_user_with_no_live_memberships_skipped(
        self, db_session
    ) -> None:
        """Branch (3): historical WorkspaceMember rows on soft-deleted workspaces
        but none on a live workspace → return None.

        This is the issue #660 core fix: existing user who deleted everything on
        purpose must not get a workspace silently recreated. The "has been part
        of the system before" signal is the orphan WorkspaceMember row that
        `delete_workspace` leaves behind when it soft-deletes the workspace.
        """
        from utils.datetime import utcnow

        service = WorkspaceService(db_session)
        # Soft-deleted workspace that the user used to belong to.
        dead_ws = Workspace(
            id=uuid4(),
            name="Old",
            owner_user_id="u660-2",
            plan_name="free",
            deleted_at=utcnow(),
        )
        db_session.add(dead_ws)
        await db_session.flush()
        # delete_workspace soft-deletes the workspace but leaves WorkspaceMember
        # rows intact — that is the "historical membership" signal.
        db_session.add(
            WorkspaceMember(workspace_id=dead_ws.id, user_id="u660-2", role=WorkspaceRole.OWNER)
        )

        user = User(
            user_id="u660-2",
            email="u660-2@example.com",
            name="Returning User",
            role="user",
            last_login_at=utcnow(),  # set by ensure_user, immaterial to the fix
        )
        db_session.add(user)
        await db_session.flush()

        result = await service.ensure_personal_workspace("u660-2", "u660-2@example.com")
        assert result is None
        # Crucially: user.current_workspace_id must remain None — no recreation.
        await db_session.refresh(user)
        assert user.current_workspace_id is None

    @pytest.mark.asyncio
    async def test_branch_1_picks_remaining_membership_and_skips_creation(self, db_session) -> None:
        """Branch (1): user is still a member of a non-deleted workspace.

        Sets current_workspace_id to that workspace and does NOT create a new
        Personal Workspace. Returns the selected workspace.
        """
        from utils.datetime import utcnow

        service = WorkspaceService(db_session)
        ws_remaining = Workspace(
            id=uuid4(), name="Remaining", owner_user_id="u660-3", plan_name="free"
        )
        db_session.add(ws_remaining)
        await db_session.flush()
        db_session.add(
            WorkspaceMember(
                workspace_id=ws_remaining.id, user_id="u660-3", role=WorkspaceRole.OWNER
            )
        )

        user = User(
            user_id="u660-3",
            email="u660-3@example.com",
            name="Has Memberships",
            role="user",
            last_login_at=utcnow(),
            # current_workspace_id intentionally None to model post-delete state
        )
        db_session.add(user)
        await db_session.flush()

        ws = await service.ensure_personal_workspace("u660-3", "u660-3@example.com")
        assert ws is not None
        assert ws.id == ws_remaining.id
        # No new "Personal Workspace" was created
        assert ws.name == "Remaining"
        await db_session.refresh(user)
        assert user.current_workspace_id == ws_remaining.id

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "memberships, expected_workspace_name",
        [
            # Mixed roles: owner wins over member regardless of recency
            (
                [
                    ("owner_old", "owner", -86400 * 30),
                    ("member_new", "member", -3600),
                    ("owner_newer", "owner", -86400),
                ],
                "owner_newer",
            ),
            # Tied roles: most recent joined_at wins
            (
                [
                    ("m_old", "member", -86400 * 7),
                    ("m_new", "member", -3600),
                ],
                "m_new",
            ),
            # Admin beats member, even if member is more recent
            (
                [
                    ("admin_old", "admin", -86400 * 30),
                    ("member_recent", "member", -60),
                ],
                "admin_old",
            ),
            # Viewer is the lowest priority
            (
                [
                    ("viewer_recent", "viewer", -60),
                    ("member_old", "member", -86400 * 30),
                ],
                "member_old",
            ),
        ],
    )
    async def test_branch_1_role_preferring_selection_order(
        self,
        db_session,
        memberships: list[tuple[str, str, int]],
        expected_workspace_name: str,
    ) -> None:
        """AC #3: deterministic, role-preferring selection.

        Covers the #389 / PR #391 lesson — role-imprecise selection caused a
        cross-tenant leak. Order must be: owner > admin > member > viewer,
        tied by joined_at desc.
        """
        from datetime import timedelta

        from utils.datetime import utcnow

        service = WorkspaceService(db_session)
        now = utcnow()
        user_id = f"u660-order-{expected_workspace_name}"

        for ws_name, role, joined_at_offset_seconds in memberships:
            ws = Workspace(id=uuid4(), name=ws_name, owner_user_id=user_id, plan_name="free")
            db_session.add(ws)
            await db_session.flush()
            db_session.add(
                WorkspaceMember(
                    workspace_id=ws.id,
                    user_id=user_id,
                    role=role,
                    joined_at=now + timedelta(seconds=joined_at_offset_seconds),
                )
            )

        user = User(
            user_id=user_id,
            email=f"{user_id}@example.com",
            name="Selection Test",
            role="user",
            last_login_at=now,
        )
        db_session.add(user)
        await db_session.flush()

        selected = await service.ensure_personal_workspace(user_id, f"{user_id}@example.com")
        assert selected is not None
        assert selected.name == expected_workspace_name

    @pytest.mark.asyncio
    async def test_branch_1_skips_soft_deleted_workspaces(self, db_session) -> None:
        """Branch (1) must not select a soft-deleted workspace.

        Defense in depth — PermissionService.check_workspace_access already
        filters deleted workspaces (#276 / PR #329), but ensure_personal_workspace
        should not even set current_workspace_id to a deleted one.
        """
        from utils.datetime import utcnow

        service = WorkspaceService(db_session)
        live_ws = Workspace(id=uuid4(), name="Live", owner_user_id="u660-4", plan_name="free")
        dead_ws = Workspace(
            id=uuid4(),
            name="Dead",
            owner_user_id="u660-4",
            plan_name="free",
            deleted_at=utcnow(),
        )
        db_session.add_all([live_ws, dead_ws])
        await db_session.flush()
        db_session.add_all(
            [
                WorkspaceMember(
                    workspace_id=live_ws.id, user_id="u660-4", role=WorkspaceRole.MEMBER
                ),
                # Membership row on a soft-deleted workspace can exist — Workspace.deleted_at IS NULL filter is what excludes it.
                WorkspaceMember(
                    workspace_id=dead_ws.id, user_id="u660-4", role=WorkspaceRole.OWNER
                ),
            ]
        )

        user = User(
            user_id="u660-4",
            email="u660-4@example.com",
            name="Mixed",
            role="user",
            last_login_at=utcnow(),
        )
        db_session.add(user)
        await db_session.flush()

        ws = await service.ensure_personal_workspace("u660-4", "u660-4@example.com")
        assert ws is not None
        assert ws.id == live_ws.id  # NOT dead_ws even though dead_ws has owner role

    @pytest.mark.asyncio
    async def test_branch_1_deterministic_when_joined_at_all_null(self, db_session) -> None:
        """Selection stays deterministic when every membership ties on role
        AND `joined_at IS NULL`. WorkspaceMember.joined_at is nullable on the
        model — legacy or backfilled rows can lack it. The final UUID tiebreaker
        guarantees the same workspace is picked every time."""
        from utils.datetime import utcnow

        service = WorkspaceService(db_session)
        ws_a = Workspace(id=uuid4(), name="A", owner_user_id="u660-5", plan_name="free")
        ws_b = Workspace(id=uuid4(), name="B", owner_user_id="u660-5", plan_name="free")
        db_session.add_all([ws_a, ws_b])
        await db_session.flush()
        # Both memberships have role=member and joined_at=None — without the
        # UUID tiebreaker, sort order depends on DB row order which has no ORDER BY.
        db_session.add_all(
            [
                WorkspaceMember(
                    workspace_id=ws_a.id,
                    user_id="u660-5",
                    role=WorkspaceRole.MEMBER,
                    joined_at=None,
                ),
                WorkspaceMember(
                    workspace_id=ws_b.id,
                    user_id="u660-5",
                    role=WorkspaceRole.MEMBER,
                    joined_at=None,
                ),
            ]
        )

        user = User(
            user_id="u660-5",
            email="u660-5@example.com",
            name="Tied",
            role="user",
            last_login_at=utcnow(),
        )
        db_session.add(user)
        await db_session.flush()

        # Two invocations must pick the same workspace; reset current_workspace_id
        # between calls to ensure both runs traverse branch (1) afresh.
        first = await service.ensure_personal_workspace("u660-5", "u660-5@example.com")
        assert first is not None
        await db_session.refresh(user)
        user.current_workspace_id = None
        await db_session.commit()
        second = await service.ensure_personal_workspace("u660-5", "u660-5@example.com")
        assert second is not None
        assert first.id == second.id

    # ---- #3378: only workspaces of the standard kind count ----
    #
    # The method swallows every exception, so these assert on rows and on the
    # mocks. The seeds are committed: a rollback on error would discard them.

    @staticmethod
    async def _account(db_session) -> User:
        uid = f"k{uuid4().hex[:8]}"
        user = User(user_id=uid, email=f"{uid}@example.com", name="Kind", role="user")
        db_session.add(user)
        await db_session.flush()
        return user

    @staticmethod
    async def _workspace(
        db_session,
        user: User,
        *,
        host_profile_id: str | None = None,
        role: WorkspaceRole = WorkspaceRole.OWNER,
        deleted: bool = False,
        current: bool = False,
    ) -> UUID:
        """A workspace with a membership row of ``user`` in ``role`` (another
        account's unless ``OWNER``). No code path creates a workspace of a host
        profile; the test builds the row."""
        ws = Workspace(
            id=uuid4(),
            name="P" if host_profile_id else "S",
            owner_user_id=user.user_id if role == WorkspaceRole.OWNER else f"o{uuid4().hex[:8]}",
            plan_name="free",
            host_profile_id=host_profile_id,
            deleted_at=utcnow() if deleted else None,
        )
        db_session.add(ws)
        await db_session.flush()
        db_session.add(WorkspaceMember(workspace_id=ws.id, user_id=user.user_id, role=role))
        if current:
            user.current_workspace_id = ws.id
        await db_session.flush()
        return ws.id

    @staticmethod
    async def _owned(db_session, user_id: str) -> dict[UUID, tuple[str | None, bool]]:
        """Every workspace the account owns: id -> (profile, soft-deleted)."""
        rows = await db_session.execute(
            select(Workspace.id, Workspace.host_profile_id, Workspace.deleted_at).where(
                Workspace.owner_user_id == user_id
            )
        )
        return {row.id: (row.host_profile_id, row.deleted_at is not None) for row in rows}

    @staticmethod
    async def _current_of(db_session, user_id: str) -> UUID | None:
        return await db_session.scalar(
            select(User.current_workspace_id).where(User.user_id == user_id)
        )

    async def _personal_beside_a_profile_workspace(self, db_session, *, current: bool) -> None:
        user = await self._account(db_session)
        uid = user.user_id
        profile_id = await self._workspace(
            db_session, user, host_profile_id="second", current=current
        )
        await db_session.commit()

        ws = await WorkspaceService(db_session).ensure_personal_workspace(uid, "x")

        assert ws is not None and ws.id != profile_id
        assert ws.name == "Personal Workspace"
        assert ws.host_profile_id is None
        assert await self._current_of(db_session, uid) == ws.id
        assert await self._owned(db_session, uid) == {
            ws.id: (None, False),
            profile_id: ("second", False),
        }

    @pytest.mark.asyncio
    async def test_a_profile_workspace_alone_does_not_stand_in_for_the_personal_one(
        self, db_session
    ) -> None:
        await self._personal_beside_a_profile_workspace(db_session, current=False)

    @pytest.mark.asyncio
    async def test_a_profile_current_workspace_is_replaced_by_the_new_personal_one(
        self, db_session
    ) -> None:
        await self._personal_beside_a_profile_workspace(db_session, current=True)

    @pytest.mark.asyncio
    async def test_a_failed_creation_keeps_the_profile_current_workspace(
        self, db_session, monkeypatch
    ) -> None:
        """The cleared current workspace is never committed on its own."""
        user = await self._account(db_session)
        uid = user.user_id
        profile_id = await self._workspace(db_session, user, host_profile_id="second", current=True)
        await db_session.commit()
        create = AsyncMock(side_effect=RuntimeError("boom"))
        monkeypatch.setattr(WorkspaceService, "create_workspace", create)

        assert await WorkspaceService(db_session).ensure_personal_workspace(uid, "x") is None

        create.assert_awaited_once()
        await db_session.refresh(user)
        assert user.current_workspace_id == profile_id
        assert await self._owned(db_session, uid) == {profile_id: ("second", False)}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("deleted", [False, True])
    async def test_a_profile_current_workspace_with_standard_history_is_left_alone(
        self, db_session, monkeypatch, deleted: bool
    ) -> None:
        """The account made it current; that is kept, and no lock is taken."""
        user = await self._account(db_session)
        uid = user.user_id
        standard_id = await self._workspace(db_session, user, deleted=deleted)
        profile_id = await self._workspace(db_session, user, host_profile_id="second", current=True)
        await db_session.commit()
        lock = AsyncMock(side_effect=AssertionError)
        monkeypatch.setattr("services.workspace_slots.owner_slot_lock", lock)

        assert await WorkspaceService(db_session).ensure_personal_workspace(uid, "x") is None

        lock.assert_not_awaited()
        assert await self._current_of(db_session, uid) == profile_id
        assert await self._owned(db_session, uid) == {
            standard_id: (None, deleted),
            profile_id: ("second", False),
        }

    @pytest.mark.asyncio
    async def test_deleted_standard_history_beside_a_profile_workspace_creates_nothing(
        self, db_session
    ) -> None:
        """Branch (3): the profile workspace is not selected either."""
        user = await self._account(db_session)
        uid = user.user_id
        standard_id = await self._workspace(db_session, user, deleted=True)
        profile_id = await self._workspace(db_session, user, host_profile_id="second")
        await db_session.commit()

        assert await WorkspaceService(db_session).ensure_personal_workspace(uid, "x") is None

        assert await self._current_of(db_session, uid) is None
        assert await self._owned(db_session, uid) == {
            standard_id: (None, True),
            profile_id: ("second", False),
        }

    @pytest.mark.asyncio
    async def test_a_standard_membership_is_picked_over_a_profile_workspace(
        self, db_session
    ) -> None:
        """The higher role on the profile workspace does not win."""
        user = await self._account(db_session)
        uid = user.user_id
        standard_id = await self._workspace(db_session, user, role=WorkspaceRole.VIEWER)
        await self._workspace(db_session, user, host_profile_id="second")
        await db_session.commit()

        ws = await WorkspaceService(db_session).ensure_personal_workspace(uid, "x")

        assert ws is not None and ws.id == standard_id
        assert await self._current_of(db_session, uid) == standard_id
