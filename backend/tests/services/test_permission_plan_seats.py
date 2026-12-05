"""#1943: where the seat and slot checks sit in PermissionService.

* ``check_workspace_access`` refuses a member without a seat AFTER the
  membership and role checks (a non-member keeps its uniform refusal).
* ``_check_context_access_rbac`` does the same right after it reads the
  membership row (before the owner/admin bypass).
* The context resolvers refuse a write into a context without a slot after the
  #1941 capacity lock, only for ``CapacityPolicy.BLOCKED`` + write access.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import structlog

from auth.workspace_roles import ContextRole, WorkspaceRole
from services.capacity_lock import CapacityPolicy
from services.permission_service import PermissionService
from utils.exceptions import AuthorizationError, FeatureNotAvailableError, NotFoundException

pytestmark = pytest.mark.usefixtures("no_identity_links")

WS = uuid4()
CTX = uuid4()
USER = "u1"


def _refused() -> FeatureNotAvailableError:
    return FeatureNotAvailableError("Feature 'members' is paused", gate="plan", feature="members")


def _seat(side_effect=None):
    return patch(
        "services.permission_service.ensure_member_seated", AsyncMock(side_effect=side_effect)
    )


def _slot(side_effect=None):
    return patch(
        "services.permission_service.ensure_context_writable", AsyncMock(side_effect=side_effect)
    )


def _context(*, is_private: bool = False) -> SimpleNamespace:
    return SimpleNamespace(id=CTX, workspace_id=WS, is_private=is_private, created_by=USER)


class TestWorkspaceAccess:
    @pytest.fixture
    def service(self):
        db = MagicMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = SimpleNamespace(id=WS, deleted_at=None)
        db.execute = AsyncMock(return_value=result)
        svc = PermissionService(db)
        svc.workspace_service.get_member = AsyncMock(
            return_value=SimpleNamespace(id=7, role=WorkspaceRole.MEMBER, allowed_context_ids=[])
        )
        return svc

    @pytest.mark.asyncio
    async def test_a_member_without_a_seat_is_refused_after_the_role_check(self, service) -> None:
        with _seat(_refused()) as seat, pytest.raises(FeatureNotAvailableError):
            await service.check_workspace_access(USER, WS, required_role=WorkspaceRole.MEMBER)
        workspace, member = seat.await_args.args[1], seat.await_args.args[2]
        assert workspace.id == WS and member.id == 7

    @pytest.mark.asyncio
    async def test_a_role_too_low_is_refused_before_the_seat_is_read(self, service) -> None:
        with _seat(_refused()) as seat, pytest.raises(AuthorizationError):
            await service.check_workspace_access(USER, WS, required_role=WorkspaceRole.ADMIN)
        seat.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_non_member_never_reaches_the_seat(self, service) -> None:
        service.workspace_service.get_member = AsyncMock(return_value=None)
        with _seat(_refused()) as seat, pytest.raises(AuthorizationError):
            await service.check_workspace_access(USER, WS)
        seat.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_seated_member_passes(self, service) -> None:
        with _seat() as seat:
            member = await service.check_workspace_access(USER, WS)
        assert member.id == 7
        seat.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_require_seat_false_skips_only_the_seat(self, service) -> None:
        # #2714 / #2632: the usage readouts admit a seat-suspended member ...
        with _seat(_refused()) as seat:
            member = await service.check_workspace_access(USER, WS, require_seat=False)
        assert member.id == 7
        seat.assert_not_awaited()
        # ... but still refuse a non-member.
        service.workspace_service.get_member = AsyncMock(return_value=None)
        with pytest.raises(AuthorizationError):
            await service.check_workspace_access(USER, WS, require_seat=False)


class TestContextRbac:
    @pytest.fixture
    def service(self):
        db = MagicMock()
        ctx_result = MagicMock()
        ctx_result.scalar_one_or_none.return_value = _context()
        db.execute = AsyncMock(return_value=ctx_result)
        svc = PermissionService(db)
        svc.workspace_service.get_member = AsyncMock(
            return_value=SimpleNamespace(id=7, role=WorkspaceRole.ADMIN, allowed_context_ids=None)
        )
        return svc

    @pytest.mark.asyncio
    async def test_the_seat_is_checked_before_the_admin_bypass(self, service) -> None:
        with _seat(_refused()) as seat, pytest.raises(FeatureNotAvailableError):
            await service._check_context_access_rbac(USER, CTX, ContextRole.VIEWER)
        assert seat.await_args.args[1] == WS  # the workspace id; loaded inside the helper

    @pytest.mark.asyncio
    async def test_a_creator_without_a_seat_is_refused_on_their_private_context(
        self, service
    ) -> None:
        """#1957: the creator shortcut reads membership and the seat like every
        other path, so REST ``check_context_access`` callers (feedback, graph)
        answer the seat-less creator the same way the context resolvers and
        MCP already did."""
        service.db.execute.return_value.scalar_one_or_none.return_value = _context(is_private=True)
        with _seat(_refused()) as seat, pytest.raises(FeatureNotAvailableError) as exc:
            await service._check_context_access_rbac(USER, CTX, ContextRole.OWNER)
        assert seat.await_args.args[1] == WS
        assert seat.await_args.args[2].id == 7
        assert (exc.value.details["gate"], exc.value.details["feature"]) == ("plan", "members")

    @pytest.mark.asyncio
    async def test_a_seated_creator_keeps_owner_access_to_their_private_context(
        self, service
    ) -> None:
        service.db.execute.return_value.scalar_one_or_none.return_value = _context(is_private=True)
        with _seat() as seat:
            context, role = await service._check_context_access_rbac(USER, CTX, ContextRole.OWNER)
        assert role is ContextRole.OWNER
        seat.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_creator_with_no_membership_row_is_refused_like_a_non_member(
        self, service
    ) -> None:
        """Not expected (removing a member hands their contexts to the owner,
        #275). Refused — as ``ContextService.get_context`` and MCP already do
        for the same caller — and logged so a real occurrence is visible."""
        service.db.execute.return_value.scalar_one_or_none.return_value = _context(is_private=True)
        service.workspace_service.get_member = AsyncMock(return_value=None)
        service.db.get = AsyncMock(return_value=SimpleNamespace(owner_user_id="someone-else"))
        with (
            _seat(_refused()) as seat,
            structlog.testing.capture_logs() as logs,
            pytest.raises(NotFoundException),
        ):
            await service._check_context_access_rbac(USER, CTX, ContextRole.OWNER)
        seat.assert_not_awaited()
        warned = [e for e in logs if e.get("event") == "private_context_creator_without_membership"]
        assert len(warned) == 1 and warned[0]["workspace_id"] == str(WS)

    @pytest.mark.asyncio
    async def test_the_owner_user_id_holder_passes_without_a_membership_row(self, service) -> None:
        """A workspace whose owner has no OWNER row (#1108 desync) still lets
        the owner into their own private context — the same exception
        ``member_seat_suspended`` makes for ``owner_user_id``."""
        service.db.execute.return_value.scalar_one_or_none.return_value = _context(is_private=True)
        service.workspace_service.get_member = AsyncMock(return_value=None)
        service.db.get = AsyncMock(return_value=SimpleNamespace(owner_user_id=USER))
        with _seat(_refused()) as seat, structlog.testing.capture_logs() as logs:
            _, role = await service._check_context_access_rbac(USER, CTX, ContextRole.OWNER)
        assert role is ContextRole.OWNER
        seat.assert_not_awaited()
        assert not [
            e for e in logs if e.get("event") == "private_context_creator_without_membership"
        ]

    @pytest.mark.asyncio
    async def test_a_non_creator_is_refused_before_membership_or_seat_is_read(
        self, service
    ) -> None:
        """The #394 ordering holds: a stranger to a private context learns
        nothing from the seat check, because it never runs for them."""
        ctx = _context(is_private=True)
        ctx.created_by = "someone-else"
        service.db.execute.return_value.scalar_one_or_none.return_value = ctx
        with _seat(_refused()) as seat, pytest.raises(NotFoundException):
            await service._check_context_access_rbac(USER, CTX, ContextRole.VIEWER)
        seat.assert_not_awaited()
        service.workspace_service.get_member.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_linked_account_of_the_creator_gets_the_same_seat_refusal(
        self, service
    ) -> None:
        """#1784 linked accounts already went through membership and the seat;
        the direct creator now takes the same road, so both answer alike."""
        ctx = _context(is_private=True)
        ctx.created_by = "the-creators-other-account"
        service.db.execute.return_value.scalar_one_or_none.return_value = ctx
        with (
            # The private-context gate asks through ``opens_private_context``.
            patch("services.identity_link_service.is_same_owner", AsyncMock(return_value=True)),
            _seat(_refused()),
            pytest.raises(FeatureNotAvailableError) as exc,
        ):
            await service._check_context_access_rbac(USER, CTX, ContextRole.VIEWER)
        # Identical envelope to the direct creator's refusal above.
        assert (exc.value.details["gate"], exc.value.details["feature"]) == ("plan", "members")


class TestWriteSlots:
    @pytest.fixture
    def service(self):
        db = MagicMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = _context()
        db.execute = AsyncMock(return_value=result)
        svc = PermissionService(db)
        svc.check_workspace_access = AsyncMock(
            return_value=SimpleNamespace(role=WorkspaceRole.OWNER, allowed_context_ids=None)
        )
        svc._apply_agent_binding_filter = AsyncMock(return_value=None)
        svc._check_context_access_rbac = AsyncMock(return_value=(_context(), ContextRole.OWNER))
        return svc

    @pytest.mark.asyncio
    async def test_a_blocked_write_checks_the_slot_after_the_lock(self, service) -> None:
        order: list[str] = []

        async def lock(*_a, **_k):
            order.append("capacity")

        async def slot(*_a, **_k):
            order.append("slot")
            raise _refused()

        with (
            patch(
                "services.permission_service.ensure_not_capacity_locked",
                AsyncMock(side_effect=lock),
            ),
            _slot(slot),
            pytest.raises(FeatureNotAvailableError),
        ):
            await service.resolve_context_for_workspace_read(
                user_id=USER,
                context_id=CTX,
                required_role=WorkspaceRole.MEMBER,  # write access
                capacity=CapacityPolicy.BLOCKED,
            )
        assert order == ["capacity", "slot"]

    @pytest.mark.asyncio
    async def test_a_blocked_read_never_asks_for_a_slot(self, service) -> None:
        with (
            patch("services.permission_service.ensure_not_capacity_locked", AsyncMock()),
            _slot(_refused()) as slot,
        ):
            await service.resolve_context_for_workspace_read(
                user_id=USER, context_id=CTX, capacity=CapacityPolicy.BLOCKED
            )
            await service.check_context_access(USER, CTX, capacity=CapacityPolicy.BLOCKED)
        slot.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_allowed_write_never_asks_for_a_slot(self, service) -> None:
        with _slot(_refused()) as slot:
            await service.check_context_write(USER, CTX, capacity=CapacityPolicy.ALLOWED)
        slot.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_check_context_write_blocked_asks_for_a_slot(self, service) -> None:
        with (
            patch("services.permission_service.ensure_not_capacity_locked", AsyncMock()),
            _slot(_refused()),
            pytest.raises(FeatureNotAvailableError),
        ):
            await service.check_context_write(USER, CTX, capacity=CapacityPolicy.BLOCKED)

    @pytest.mark.asyncio
    async def test_a_denied_caller_never_reaches_the_slot(self, service) -> None:
        service.check_workspace_access = AsyncMock(side_effect=AuthorizationError("no"))
        with _slot(_refused()) as slot, pytest.raises(NotFoundException):
            await service.resolve_context_for_workspace_read(
                user_id=USER,
                context_id=CTX,
                required_role=WorkspaceRole.MEMBER,
                capacity=CapacityPolicy.BLOCKED,
            )
        slot.assert_not_awaited()


class TestCanAccessMemory:
    """The REST memory-id routes (reference / patch / explore) authorize through
    ``can_access_memory`` alone — it reads the seat too (#1943)."""

    @pytest.fixture
    def service(self):
        svc = PermissionService(MagicMock())
        svc.workspace_service.get_member = AsyncMock(
            return_value=SimpleNamespace(
                id=7, user_id=USER, role=WorkspaceRole.MEMBER, allowed_context_ids=[CTX]
            )
        )
        return svc

    @pytest.mark.asyncio
    async def test_the_author_shortcut_still_needs_a_seat(self, service) -> None:
        with (
            _seat(_refused()),
            patch(
                "services.agent_binding_service.agent_binding_permits", AsyncMock(return_value=True)
            ),
            pytest.raises(FeatureNotAvailableError),
        ):
            await service.can_access_memory(
                user_id=USER, memory_user_id=USER, workspace_id=WS, context_id=CTX
            )

    @pytest.mark.asyncio
    async def test_a_shared_context_needs_a_seat(self, service) -> None:
        with (
            _seat(_refused()),
            patch(
                "services.context_service.ContextService.is_context_shared",
                AsyncMock(return_value=True),
            ),
            pytest.raises(FeatureNotAvailableError),
        ):
            await service.can_access_memory(
                user_id=USER, memory_user_id="someone-else", workspace_id=WS, context_id=CTX
            )

    @pytest.mark.asyncio
    async def test_a_seated_member_reads_a_shared_memory(self, service) -> None:
        with (
            _seat() as seat,
            patch(
                "services.context_service.ContextService.is_context_shared",
                AsyncMock(return_value=True),
            ),
            patch(
                "services.agent_binding_service.agent_binding_permits", AsyncMock(return_value=True)
            ),
        ):
            assert (
                await service.can_access_memory(
                    user_id=USER, memory_user_id="someone-else", workspace_id=WS, context_id=CTX
                )
                is True
            )
        seat.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_owner_user_id_holder_reads_its_memory_without_a_row(self, service) -> None:
        """The #1108 desync: the workspace's owner_user_id holder with no OWNER
        row still reaches its own memories, as in the RBAC core."""
        service.workspace_service.get_member = AsyncMock(return_value=None)
        service.db.get = AsyncMock(return_value=SimpleNamespace(owner_user_id=USER))
        with patch(
            "services.agent_binding_service.agent_binding_permits", AsyncMock(return_value=True)
        ):
            assert (
                await service.can_access_memory(
                    user_id=USER, memory_user_id=USER, workspace_id=WS, context_id=CTX
                )
                is True
            )

    @pytest.mark.asyncio
    async def test_an_author_who_left_the_workspace_is_refused(self, service) -> None:
        """Writing a memory does not keep the context reachable: an author with
        no membership row reaches nothing in the workspace."""
        service.workspace_service.get_member = AsyncMock(return_value=None)
        service.db.get = AsyncMock(return_value=SimpleNamespace(owner_user_id="someone-else"))
        with (
            _seat(_refused()) as seat,
            patch(
                "services.agent_binding_service.agent_binding_permits", AsyncMock(return_value=True)
            ),
        ):
            assert (
                await service.can_access_memory(
                    user_id=USER, memory_user_id=USER, workspace_id=WS, context_id=CTX
                )
                is False
            )
        seat.assert_not_awaited()
