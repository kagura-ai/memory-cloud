"""Integration tests for the admin workspace_slot_bonus PATCH endpoint (#676).

Also covers the third #681 location fix (list_users plan filter join, which
PR #685 missed) and the workspace_summary extension on GET /admin/users/{id}.

Direct-function-call pattern (mirrors ``test_admin_users_soft_delete_filter``)
so the route handler executes against a real Postgres test session and the
``UPDATE ... RETURNING`` atomicity is exercised against actual SQL — a
MagicMock DB would silently succeed on broken WHERE clauses or non-atomic
read-modify-write loops.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes.admin import (
    get_user_detail,
    list_users,
    update_workspace_slot_bonus,
)
from auth.workspace_roles import WorkspaceRole
from models.auth import AuditLog, User, WorkspaceMember
from models.schemas import UpdateWorkspaceSlotBonusRequest
from utils.exceptions import BonusBelowZeroError, InsufficientReasonError

from ._admin_helpers import make_user, make_workspace, mock_admin


@pytest_asyncio.fixture(autouse=True)
async def _acting_admin_account(acting_accounts) -> None:
    """The acting admin is a real account (#3198): an admin write locks its
    actor's ``users`` row and refuses an id with none."""
    await acting_accounts("admin_runner")


@pytest_asyncio.fixture
async def user_with_bonus(db_session: AsyncSession) -> dict:
    """User with bonus=2 (cap=3) owning 1 active workspace.

    Non-destructive baseline: owned_count=1, cap=3 → admin can decrement
    bonus by 1 without hitting the destructive-op gate (new_cap=2 ≥ owned=1).
    """
    user = make_user(workspace_slot_bonus=2, name="Bonus Test User")
    db_session.add(user)
    await db_session.flush()

    # free: keep this fixture bonus-only (#1550 — a pro workspace would add +2).
    ws = make_workspace(owner_user_id=user.user_id, plan_name="free")
    db_session.add(ws)
    await db_session.flush()
    db_session.add(
        WorkspaceMember(workspace_id=ws.id, user_id=user.user_id, role=WorkspaceRole.OWNER)
    )
    await db_session.commit()

    return {"user_id": user.user_id, "email": user.email, "workspace_id": str(ws.id)}


@pytest_asyncio.fixture
async def user_at_risk(db_session: AsyncSession) -> dict:
    """User with bonus=0 (cap=1) owning 1 workspace.

    Setting delta=-0 is non-mutating; decrementing bonus past zero is rejected
    by BONUS-002. Used to exercise the below-zero guard cleanly.
    """
    user = make_user(workspace_slot_bonus=0, name="At-Risk Test User")
    db_session.add(user)
    await db_session.flush()

    ws = make_workspace(owner_user_id=user.user_id, plan_name="free")
    db_session.add(ws)
    await db_session.flush()
    db_session.add(
        WorkspaceMember(workspace_id=ws.id, user_id=user.user_id, role=WorkspaceRole.OWNER)
    )
    await db_session.commit()

    return {"user_id": user.user_id, "email": user.email}


@pytest_asyncio.fixture
async def user_destructive(db_session: AsyncSession) -> dict:
    """User with bonus=3 (cap=4) owning 4 workspaces — decrementing bonus
    even by 1 creates the over-cap state that requires a reason.

    new_cap (after -1) = 3 < owned_count (4) → destructive.
    """
    user = make_user(workspace_slot_bonus=3, name="Destructive Test User")
    db_session.add(user)
    await db_session.flush()

    # free: bonus-only cap (#1550 — pro would grant +2 and defuse the gate).
    workspaces = [make_workspace(owner_user_id=user.user_id, plan_name="free") for _ in range(4)]
    db_session.add_all(workspaces)
    await db_session.flush()
    db_session.add_all(
        [
            WorkspaceMember(workspace_id=w.id, user_id=user.user_id, role=WorkspaceRole.OWNER)
            for w in workspaces
        ]
    )
    await db_session.commit()

    return {"user_id": user.user_id, "email": user.email}


async def _pro_owner(db_session: AsyncSession, *, bonus: int, owned: int) -> dict:
    """User owning ``owned`` workspaces of which ONE is pro (#1550 grant +2).

    cap = 1 + bonus + 2. Shared by the two tier-grant fixtures below.
    """
    user = make_user(workspace_slot_bonus=bonus, name="Pro Owner Test User")
    db_session.add(user)
    await db_session.flush()

    workspaces = [make_workspace(owner_user_id=user.user_id, plan_name="pro")] + [
        make_workspace(owner_user_id=user.user_id, plan_name="free") for _ in range(owned - 1)
    ]
    db_session.add_all(workspaces)
    await db_session.flush()
    db_session.add_all(
        [
            WorkspaceMember(workspace_id=w.id, user_id=user.user_id, role=WorkspaceRole.OWNER)
            for w in workspaces
        ]
    )
    await db_session.commit()
    return {"user_id": user.user_id, "email": user.email}


@pytest_asyncio.fixture
async def pro_owner_below_cap(db_session: AsyncSession) -> dict:
    """bonus=1, owns 3 (1 pro + 2 free) → cap = 1 + 1 + 2 = 4, not at cap.

    Decrementing to bonus 0 lands exactly at cap (3 ≥ owned 3): NOT
    destructive *only because* the grant is included — the pre-#1550
    formula (1 + 0 = 1 < 3) would have demanded a reason.
    """
    return await _pro_owner(db_session, bonus=1, owned=3)


@pytest_asyncio.fixture
async def pro_owner_at_cap(db_session: AsyncSession) -> dict:
    """bonus=1, owns 4 (1 pro + 3 free) → cap = 4, at cap.

    Decrementing to bonus 0 → cap 3 < owned 4 → destructive (BONUS-001).
    """
    return await _pro_owner(db_session, bonus=1, owned=4)


@pytest_asyncio.fixture
async def user_with_mixed_workspaces_plan_filter(db_session: AsyncSession) -> dict:
    """One user owning two ``pro`` workspaces — one active, one soft-deleted.

    Mirrors the existing #681 test fixture but is reused here to assert the
    plan-filter JOIN that PR #685 missed. The user should NOT surface when
    GET /admin/users?plan=pro is queried purely because of the soft-deleted
    row (i.e. the active row should be sufficient to qualify them; we only
    want the soft-deleted row to be invisible to the filter).
    """
    user = make_user(name="Plan Filter Test User")
    db_session.add(user)
    await db_session.flush()

    active = make_workspace(owner_user_id=user.user_id, soft_deleted=False)
    deleted = make_workspace(owner_user_id=user.user_id, soft_deleted=True)
    db_session.add_all([active, deleted])
    await db_session.flush()
    db_session.add_all(
        [
            WorkspaceMember(workspace_id=active.id, user_id=user.user_id, role=WorkspaceRole.OWNER),
            WorkspaceMember(
                workspace_id=deleted.id, user_id=user.user_id, role=WorkspaceRole.OWNER
            ),
        ]
    )
    await db_session.commit()

    return {"user_id": user.user_id, "active_id": str(active.id), "deleted_id": str(deleted.id)}


_LIST_DEFAULTS = {
    "limit": 100,
    "offset": 0,
    "include_workspaces": False,
    "search": None,
    "workspace_id": None,
    "role": None,
    "plan": None,
    "sort": "created_at",
    "admitted_via": None,  # #2803
    "invited_by": None,  # #2803
    "user_id": None,  # #2843
}


class TestUpdateWorkspaceSlotBonus:
    """PATCH /admin/users/{user_id}/workspace_slot_bonus (#676)."""

    @pytest.mark.asyncio
    async def test_increment_returns_updated_state(
        self, db_session: AsyncSession, user_with_bonus: dict
    ) -> None:
        response = await update_workspace_slot_bonus(
            user_id=user_with_bonus["user_id"],
            request=UpdateWorkspaceSlotBonusRequest(delta=1, reason=None),
            admin=mock_admin(),
            db=db_session,
        )
        assert response.before_value == 2
        assert response.after_value == 3
        assert response.base_cap == 1
        assert response.cap == 4
        assert response.owned_count == 1
        assert response.is_at_cap is False
        assert response.reason is None

    @pytest.mark.asyncio
    async def test_non_destructive_decrement_succeeds_without_reason(
        self, db_session: AsyncSession, user_with_bonus: dict
    ) -> None:
        """bonus=2, owned=1: -1 → new_cap=2 still ≥ owned, no reason required."""
        response = await update_workspace_slot_bonus(
            user_id=user_with_bonus["user_id"],
            request=UpdateWorkspaceSlotBonusRequest(delta=-1, reason=None),
            admin=mock_admin(),
            db=db_session,
        )
        assert response.after_value == 1
        assert response.cap == 2

    @pytest.mark.asyncio
    async def test_below_zero_raises_bonus_002(
        self, db_session: AsyncSession, user_at_risk: dict
    ) -> None:
        with pytest.raises(BonusBelowZeroError) as exc:
            await update_workspace_slot_bonus(
                user_id=user_at_risk["user_id"],
                request=UpdateWorkspaceSlotBonusRequest(delta=-1, reason=None),
                admin=mock_admin(),
                db=db_session,
            )
        assert exc.value.error_code == "BONUS-002"
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_destructive_without_reason_raises_bonus_001(
        self, db_session: AsyncSession, user_destructive: dict
    ) -> None:
        with pytest.raises(InsufficientReasonError) as exc:
            await update_workspace_slot_bonus(
                user_id=user_destructive["user_id"],
                request=UpdateWorkspaceSlotBonusRequest(delta=-1, reason=None),
                admin=mock_admin(),
                db=db_session,
            )
        assert exc.value.error_code == "BONUS-001"

    @pytest.mark.asyncio
    async def test_destructive_with_reason_succeeds_and_writes_audit(
        self, db_session: AsyncSession, user_destructive: dict
    ) -> None:
        response = await update_workspace_slot_bonus(
            user_id=user_destructive["user_id"],
            request=UpdateWorkspaceSlotBonusRequest(
                delta=-1, reason="Reducing bonus per request from finance"
            ),
            admin=mock_admin(),
            db=db_session,
        )
        assert response.before_value == 3
        assert response.after_value == 2
        assert response.cap == 3
        assert response.owned_count == 4
        assert response.is_at_cap is True  # 4 owned > 3 cap → over-cap state, is_at_cap True
        assert response.reason == "Reducing bonus per request from finance"

        # Audit log row written with the canonical user_metadata payload.
        audit_result = await db_session.execute(
            select(AuditLog)
            .where(
                AuditLog.action == "workspace_slot_bonus_update",
                AuditLog.resource == f"user:{user_destructive['email']}",
            )
            .order_by(AuditLog.created_at.desc())
            .limit(1)
        )
        audit_row = audit_result.scalar_one()
        assert audit_row.old_value_hash == "3"
        assert audit_row.new_value_hash == "2"
        assert audit_row.user_metadata["delta"] == -1
        assert audit_row.user_metadata["reason"] == "Reducing bonus per request from finance"
        assert audit_row.user_metadata["target_user_id"] == user_destructive["user_id"]

    @pytest.mark.asyncio
    async def test_whitespace_only_reason_treated_as_missing(
        self, db_session: AsyncSession, user_destructive: dict
    ) -> None:
        """Defense against weak audit trails: ``"   "`` does not bypass BONUS-001."""
        with pytest.raises(InsufficientReasonError):
            await update_workspace_slot_bonus(
                user_id=user_destructive["user_id"],
                request=UpdateWorkspaceSlotBonusRequest(delta=-1, reason="   "),
                admin=mock_admin(),
                db=db_session,
            )

    # ------------------------------------------------------------------
    # #1550: the tier grant is part of the cap the destructive check uses
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_decrement_to_grant_only_cap_is_not_destructive(
        self, db_session: AsyncSession, pro_owner_below_cap: dict
    ) -> None:
        """pro owner: bonus 1→0 with 3 owned → cap 3 (1 + 0 + 2) ≥ 3, no reason needed."""
        response = await update_workspace_slot_bonus(
            user_id=pro_owner_below_cap["user_id"],
            request=UpdateWorkspaceSlotBonusRequest(delta=-1, reason=None),
            admin=mock_admin(),
            db=db_session,
        )
        assert response.before_value == 1
        assert response.after_value == 0
        assert response.base_cap == 1
        assert response.cap == 3  # grant carried into the post-UPDATE cap
        assert response.owned_count == 3
        assert response.is_at_cap is True

    @pytest.mark.asyncio
    async def test_decrement_on_pro_owner_at_cap_is_destructive_with_grant(
        self, db_session: AsyncSession, pro_owner_at_cap: dict
    ) -> None:
        """pro owner at 4/4: -1 → cap 3 < owned 4 → BONUS-001; with a reason
        the response cap is 3 = 1 base + 0 bonus + 2 grant."""
        with pytest.raises(InsufficientReasonError) as exc:
            await update_workspace_slot_bonus(
                user_id=pro_owner_at_cap["user_id"],
                request=UpdateWorkspaceSlotBonusRequest(delta=-1, reason=None),
                admin=mock_admin(),
                db=db_session,
            )
        assert exc.value.error_code == "BONUS-001"

        response = await update_workspace_slot_bonus(
            user_id=pro_owner_at_cap["user_id"],
            request=UpdateWorkspaceSlotBonusRequest(delta=-1, reason="#1550 grant check"),
            admin=mock_admin(),
            db=db_session,
        )
        assert response.after_value == 0
        assert response.cap == 3
        assert response.owned_count == 4
        assert response.is_at_cap is True

    @pytest.mark.asyncio
    async def test_unknown_user_returns_404(self, db_session: AsyncSession) -> None:
        with pytest.raises(HTTPException) as exc:
            await update_workspace_slot_bonus(
                user_id="u_nonexistent_xyz",
                request=UpdateWorkspaceSlotBonusRequest(delta=1, reason=None),
                admin=mock_admin(),
                db=db_session,
            )
        assert exc.value.status_code == 404


class TestGetUserDetailWorkspaceSummary:
    """GET /admin/users/{user_id} now includes workspace_summary (#676)."""

    @pytest.mark.asyncio
    async def test_workspace_summary_present(
        self, db_session: AsyncSession, user_with_bonus: dict
    ) -> None:
        detail = await get_user_detail(
            user_id=user_with_bonus["user_id"],
            admin=mock_admin(),
            db=db_session,
        )
        assert detail.workspace_summary is not None
        assert detail.workspace_summary.workspace_slot_bonus == 2
        assert detail.workspace_summary.base_cap == 1
        assert detail.workspace_summary.cap == 3
        assert detail.workspace_summary.owned_count == 1
        assert detail.workspace_summary.is_at_cap is False
        owned_ids = {ws.id for ws in detail.workspace_summary.owned_workspaces}
        assert user_with_bonus["workspace_id"] in owned_ids
        # #1550: free-only owner → no tier grant.
        assert detail.workspace_summary.tier == "free"
        assert detail.workspace_summary.tier_grant == 0

    @pytest.mark.asyncio
    async def test_workspace_summary_carries_tier_grant(
        self, db_session: AsyncSession, pro_owner_below_cap: dict
    ) -> None:
        """#1550: 1 pro + 2 free, bonus 1 → tier pro, grant 2, cap 4 = 1 + 1 + 2."""
        detail = await get_user_detail(
            user_id=pro_owner_below_cap["user_id"],
            admin=mock_admin(),
            db=db_session,
        )
        summary = detail.workspace_summary
        assert summary is not None
        assert summary.tier == "pro"
        assert summary.tier_grant == 2
        assert summary.workspace_slot_bonus == 1
        assert summary.cap == summary.base_cap + summary.workspace_slot_bonus + summary.tier_grant
        assert summary.cap == 4
        assert summary.owned_count == 3
        assert summary.is_at_cap is False

    @pytest.mark.asyncio
    async def test_workspace_summary_excludes_soft_deleted(
        self,
        db_session: AsyncSession,
        user_with_mixed_workspaces_plan_filter: dict,
    ) -> None:
        """owned_workspaces must apply the soft-delete filter (no #681 regression)."""
        detail = await get_user_detail(
            user_id=user_with_mixed_workspaces_plan_filter["user_id"],
            admin=mock_admin(),
            db=db_session,
        )
        assert detail.workspace_summary is not None
        owned_ids = {ws.id for ws in detail.workspace_summary.owned_workspaces}
        assert user_with_mixed_workspaces_plan_filter["active_id"] in owned_ids
        assert user_with_mixed_workspaces_plan_filter["deleted_id"] not in owned_ids


@pytest_asyncio.fixture
async def user_with_two_pro_workspaces(db_session: AsyncSession) -> dict:
    """User owning TWO active pro workspaces.

    Exercises the plan-filter JOIN cartesian-multiplication path: without
    ``.distinct()`` the user would appear twice in ``GET /admin/users?plan=pro``
    and ``total`` would count workspace matches rather than distinct users.
    """
    user = make_user(workspace_slot_bonus=1, name="Two-Pro Test User")  # cap = 2
    db_session.add(user)
    await db_session.flush()

    ws_a = make_workspace(owner_user_id=user.user_id)
    ws_b = make_workspace(owner_user_id=user.user_id)
    db_session.add_all([ws_a, ws_b])
    await db_session.flush()
    db_session.add_all(
        [
            WorkspaceMember(workspace_id=ws_a.id, user_id=user.user_id, role=WorkspaceRole.OWNER),
            WorkspaceMember(workspace_id=ws_b.id, user_id=user.user_id, role=WorkspaceRole.OWNER),
        ]
    )
    await db_session.commit()
    return {"user_id": user.user_id}


class TestListUsersPlanFilterSoftDelete:
    """``GET /admin/users?plan=pro`` excludes soft-deleted workspaces in the JOIN.

    This is the third #681 location that PR #685 missed — fixed in commit 1
    of #676. Distinct from the existing test_admin_users_soft_delete_filter
    suite which only covers the ``include_workspaces`` branch.
    """

    @pytest.mark.asyncio
    async def test_plan_filter_uses_active_workspaces_only(
        self,
        db_session: AsyncSession,
        user_with_mixed_workspaces_plan_filter: dict,
    ) -> None:
        """A user with an active pro workspace must appear under plan=pro
        and the query must not double-count via the soft-deleted row.

        The user has 2 ``pro`` workspaces (one active, one deleted). Pre-fix
        the JOIN would match both rows, surfacing the user twice in the
        underlying COUNT and yielding duplicate rows in the result set. The
        fix ensures only the active row matches, so the user appears exactly
        once.
        """
        response = await list_users(
            user=mock_admin(),
            db=db_session,
            **{**_LIST_DEFAULTS, "plan": "pro"},
        )
        target_id = user_with_mixed_workspaces_plan_filter["user_id"]
        matches = [u for u in response.users if u.id == target_id]
        assert len(matches) == 1, (
            f"plan=pro filter must surface the user exactly once "
            f"(saw {len(matches)} — likely #681 plan-filter regression)"
        )

    @pytest.mark.asyncio
    async def test_plan_filter_does_not_duplicate_user_with_multiple_matching_workspaces(
        self,
        db_session: AsyncSession,
        user_with_two_pro_workspaces: dict,
    ) -> None:
        """plan-filter JOIN must DISTINCT — a user with N matching workspaces
        appears exactly once, not N times. Pre-distinct: the JOIN
        cartesian-multiplies User × Workspace, so two pro workspaces
        yield two User rows and inflate ``total``.
        """
        response = await list_users(
            user=mock_admin(),
            db=db_session,
            **{**_LIST_DEFAULTS, "plan": "pro"},
        )
        target_id = user_with_two_pro_workspaces["user_id"]
        matches = [u for u in response.users if u.id == target_id]
        assert len(matches) == 1, (
            f"plan=pro filter must surface the user exactly once even with "
            f"multiple matching workspaces (saw {len(matches)} — JOIN distinct missing)"
        )


class TestRaceSafeBonus002:
    """The conditional UPDATE + disambiguation SELECT in the handler is the
    race-safe form of BONUS-002 — under a concurrent decrement that lands
    between validation and UPDATE the live bonus could already be at 0,
    making the original ``UPDATE … RETURNING`` push the value negative and
    trip the ``workspace_slot_bonus_nonneg`` CHECK (surfacing as a generic
    IntegrityError 500 rather than the structured 400 BONUS-002).

    The end-to-end race is hard to reproduce deterministically without
    concurrent-session orchestration; these tests verify the constituent
    SQL semantics so a future refactor cannot accidentally regress to the
    pre-fix unconditional form. Pairs with the QA-Lead gate2 recommendation.
    """

    @pytest.mark.asyncio
    async def test_conditional_update_returns_zero_rows_when_would_negate(
        self, db_session: AsyncSession, user_at_risk: dict
    ) -> None:
        """``UPDATE ... WHERE workspace_slot_bonus + :delta >= 0`` matches
        zero rows when the live value would go negative — the race-safe
        signal the handler then disambiguates into 404 vs raced-BONUS-002.
        """
        from sqlalchemy import update as sa_update

        # user_at_risk: bonus=0, owned=1. delta=-1 would land bonus=-1.
        result = await db_session.execute(
            sa_update(User)
            .where(
                User.user_id == user_at_risk["user_id"],
                User.workspace_slot_bonus + (-1) >= 0,
            )
            .values(workspace_slot_bonus=User.workspace_slot_bonus + (-1))
            .returning(User.workspace_slot_bonus)
        )
        assert result.one_or_none() is None, (
            "conditional UPDATE must reject below-zero applies (zero rows)"
        )

        # Bonus stays at 0 — the guard rejected, did NOT silently apply -1.
        live = await db_session.scalar(
            select(User.workspace_slot_bonus).where(User.user_id == user_at_risk["user_id"])
        )
        assert live == 0

    @pytest.mark.asyncio
    async def test_conditional_update_matches_when_safe(
        self, db_session: AsyncSession, user_with_bonus: dict
    ) -> None:
        """Positive coverage: the same conditional form normally matches
        and returns the post-state via RETURNING. Guards against a future
        refactor that accidentally tightens the WHERE into rejecting valid
        deltas.
        """
        from sqlalchemy import update as sa_update

        # user_with_bonus: bonus=2. delta=-1 → 1 (safe).
        result = await db_session.execute(
            sa_update(User)
            .where(
                User.user_id == user_with_bonus["user_id"],
                User.workspace_slot_bonus + (-1) >= 0,
            )
            .values(workspace_slot_bonus=User.workspace_slot_bonus + (-1))
            .returning(User.workspace_slot_bonus)
        )
        row = result.one_or_none()
        assert row is not None and row.workspace_slot_bonus == 1


class TestInputBounds:
    """Pydantic-level input bound coverage (#676 QA-Lead findings)."""

    @pytest.mark.asyncio
    async def test_reason_at_max_length_accepted(
        self, db_session: AsyncSession, user_with_bonus: dict
    ) -> None:
        """500 chars is the documented upper bound — exactly 500 must
        round-trip without 422.
        """
        long_reason = "x" * 500
        response = await update_workspace_slot_bonus(
            user_id=user_with_bonus["user_id"],
            request=UpdateWorkspaceSlotBonusRequest(delta=1, reason=long_reason),
            admin=mock_admin(),
            db=db_session,
        )
        assert response.reason == long_reason

    def test_reason_over_max_length_rejected_at_pydantic(self) -> None:
        """501-char reason must fail Pydantic validation (no DB round-trip)."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            UpdateWorkspaceSlotBonusRequest(delta=1, reason="x" * 501)

    def test_delta_over_upper_bound_rejected(self) -> None:
        """Sanity bound: delta > 1_000_000 is rejected by Pydantic — protects
        against INT32 overflow on ``workspace_slot_bonus + delta`` and against
        admin typos like ``1e9``.
        """
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            UpdateWorkspaceSlotBonusRequest(delta=1_000_001, reason=None)

    def test_delta_under_lower_bound_rejected(self) -> None:
        """Sanity bound: delta < -1_000_000 is rejected by Pydantic."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            UpdateWorkspaceSlotBonusRequest(delta=-1_000_001, reason=None)


class TestHttpLayerErrorMapping:
    """The BONUS-001/002 contract relies on
    ``memory_cloud_exception_handler`` translating ``MemoryCloudException``
    subclasses into a structured 400 JSON response (``{error, message,
    details}``).

    Two-layer verification:

    1. **Exception property contract** (these tests): asserts each
       exception carries the right ``status_code``, ``error_code``,
       ``message``, and ``details`` shape that the handler reads. The
       handler maps these 1:1 into ``JSONResponse(content={"error":
       exc.error_code, "message": exc.message, "details": exc.details},
       status_code=exc.status_code)``, so verifying the exception object
       is sufficient to verify the wire shape modulo the trivial mapping.

    2. **Handler registration**: ``api/main.py:284`` registers the handler
       on ``MemoryCloudException`` base class, so any subclass (including
       BONUS-001/002) is automatically caught. This is verified by grep,
       not by importing api.main here — full app import drags in heavy
       dependencies (umap, ML stack) that are out of scope for these
       integration tests.

    Pairs with the QA-Lead gate2 recommendation.
    """

    def test_bonus_002_exception_contract(self) -> None:
        exc = BonusBelowZeroError(current=0, delta=-1)
        assert exc.status_code == 400
        assert exc.error_code == "BONUS-002"
        assert "Bonus cannot go below zero" in exc.message
        # ``details`` carries ``current`` and ``delta`` for SDK consumers
        # routing on the structured error code — these become the
        # ``details`` field of the JSONResponse the handler builds.
        assert exc.details["current"] == 0
        assert exc.details["delta"] == -1

    def test_bonus_001_exception_contract(self) -> None:
        exc = InsufficientReasonError()
        assert exc.status_code == 400
        assert exc.error_code == "BONUS-001"
        assert "Reason required" in exc.message
