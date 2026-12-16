"""#3176: account erasure and dual-control force-transfer requests.

``workspace_ownership_force_transfer_requests`` names two admins (who
initiated a request, who decided it) by account id and address, and the
target account by id. Against Postgres:

- the live erasure (``AccountErasureService._delete_postgres``) of an
  initiator and of a decider leaves neither's account id nor address in the
  table; the other admins' values and the request itself stay;
- a request still pending when its initiator is erased is cancelled by that
  erasure, so nobody approves it afterwards: the four-eyes check could no
  longer recognise the initiator behind the pseudonyms (#2767); the admin
  list route answers the pseudonyms;
- an approval that locked the request first copies the initiator's values
  into its audit row, which the erasure then rewrites;
- ``initiate_force_transfer`` key-share-locks the target's user row, so a
  request for an account being erased waits for the erasure and is refused;
- the acting admin's user row is key-share-locked too (initiate, approve,
  cancel, and the single-control force transfer, #3198), before the
  workspace and the request: an action of an admin being erased waits for
  that erasure and is refused, and an approval of a
  request whose initiator is being erased neither deadlocks with that
  erasure nor writes the initiator's raw values;
- the re-run's sweep reads which account ids are in use again after it
  locked the requests;
- ``cli.reprocess_erasures`` rewrites the rows an erasure before the fix left
  raw (the plan counts them, the apply writes them, a second run finds
  nothing), cancels a pending request the subject initiated, and leaves the
  rows of an account id that is in use again, also one signed up again
  while the run was going; an approval of a request whose raw initiator
  the run found only on the requests leaves no raw account id in its audit
  row.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import Text, cast, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.routes.admin import list_force_transfer_requests
from auth.workspace_roles import WorkspaceRole
from cli import reprocess_erasures as cli
from models.auth import (
    FORCE_TRANSFER_STATUS_CANCELLED,
    FORCE_TRANSFER_STATUS_PENDING,
    FORCE_TRANSFER_STATUS_SUPERSEDED,
    AuditLog,
    User,
    Workspace,
    WorkspaceMember,
)
from models.auth import WorkspaceOwnershipForceTransferRequest as Request
from models.erasure import ErasureRequest
from services.account_erasure_service import AccountErasureService
from services.erasure_details import erasure_pseudonym
from services.force_transfer_erasure import erase_force_transfer_requests, subject_ids
from services.workspace_ownership_service import (
    FORCE_OWNERSHIP_TRANSFER_ACTION,
    WorkspaceOwnershipService,
)
from utils.datetime import utcnow
from utils.exceptions import AuthenticationError, BadRequestError, ConflictError
from utils.hashing import sha256_hex

pytestmark = pytest.mark.asyncio(loop_scope="session")

COLUMNS = (
    Request.target_user_id,
    Request.initiated_by_user_id,
    Request.initiated_by_email,
    Request.decided_by_user_id,
    Request.decided_by_email,
    Request.reason,
)


@pytest_asyncio.fixture(loop_scope="session")
async def maker(async_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture(loop_scope="session")
async def world(maker: async_sessionmaker[AsyncSession]) -> AsyncIterator[SimpleNamespace]:
    """A workspace with its owner, a target and three system admins (a, b, c)."""
    tag = uuid4().hex[:8]
    names = ("owner", "target", "a", "b", "c")
    ids = {name: f"google-oauth2|{name}-{tag}" for name in names}
    emails = {name: f"{name}-{tag}@example.com" for name in names}
    workspace_id = uuid4()
    requests: list[UUID] = []
    async with maker() as s:
        for name in names:
            s.add(
                User(
                    user_id=ids[name],
                    email=emails[name],
                    name=name,
                    role="admin" if name in ("a", "b", "c") else "user",
                    auth_method="oauth",
                    auth_provider="google",
                )
            )
        await s.flush()
        s.add(
            Workspace(
                id=workspace_id,
                name=f"ft-3176-{tag}",
                plan_name="pro",
                owner_user_id=ids["owner"],
                daily_api_limit=500,
                weekly_api_limit=2500,
            )
        )
        await s.flush()
        s.add(
            WorkspaceMember(
                workspace_id=workspace_id, user_id=ids["owner"], role=WorkspaceRole.OWNER
            )
        )
        await s.commit()

    async def request(
        initiator: str,
        *,
        status: str = FORCE_TRANSFER_STATUS_PENDING,
        decider: str | None = None,
        target: str = "target",
        initiator_email: str | None = None,
    ) -> UUID:
        request_id = uuid4()
        async with maker() as s:
            s.add(
                Request(
                    id=request_id,
                    workspace_id=workspace_id,
                    target_user_id=ids[target],
                    reason="owner unreachable",
                    ownership_epoch_at_initiation=0,
                    initiated_by_user_id=ids[initiator],
                    initiated_by_email=initiator_email or emails[initiator],
                    status=status,
                    decided_by_user_id=ids[decider] if decider else None,
                    decided_by_email=emails[decider] if decider else None,
                    decided_at=utcnow() if decider else None,
                )
            )
            await s.commit()
        requests.append(request_id)
        return request_id

    async def rows() -> dict[UUID, dict[str, Any]]:
        async with maker() as s:
            found = (
                await s.execute(
                    select(Request.id, *COLUMNS).where(Request.workspace_id == workspace_id)
                )
            ).all()
        return {row.id: {c.key: getattr(row, c.key) for c in COLUMNS} for row in found}

    async def carriers(*values: str) -> list[UUID]:
        """The requests whose columns contain one of ``values``, any casing."""
        text = func.lower(func.concat_ws("|", *(cast(c, Text) for c in COLUMNS)))
        named = or_(*(func.strpos(text, value.lower()) > 0 for value in values))
        async with maker() as s:
            return sorted(
                (
                    await s.execute(
                        select(Request.id).where(Request.workspace_id == workspace_id, named)
                    )
                ).scalars()
            )

    async def state(request_id: UUID) -> tuple[str, str | None, Any]:
        """The request's status, decider and decision time."""
        async with maker() as s:
            row = (
                await s.execute(
                    select(Request.status, Request.decided_by_user_id, Request.decided_at).where(
                        Request.id == request_id
                    )
                )
            ).one()
        return row.status, row.decided_by_user_id, row.decided_at

    async def erase(name: str) -> dict[str, int]:
        async with maker() as s:
            target = await s.scalar(select(User).where(User.user_id == ids[name]))
            return (await AccountErasureService(s)._delete_postgres(target)).counts

    yield SimpleNamespace(
        ids=ids,
        emails=emails,
        workspace_id=workspace_id,
        requests=requests,
        request=request,
        rows=rows,
        carriers=carriers,
        state=state,
        erase=erase,
    )

    pseudonyms = [erasure_pseudonym(v) for v in ids.values()]
    async with maker() as s:
        await s.execute(delete(Request).where(Request.workspace_id == workspace_id))
        await s.execute(
            delete(AuditLog).where(
                (AuditLog.resource == f"workspace:{workspace_id}")
                | AuditLog.user_id.in_([*ids.values(), *pseudonyms])
            )
        )
        await s.execute(delete(ErasureRequest).where(ErasureRequest.user_id.in_(pseudonyms)))
        await s.execute(delete(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id))
        await s.execute(delete(Workspace).where(Workspace.id == workspace_id))
        await s.execute(delete(User).where(User.user_id.in_(list(ids.values()))))
        await s.commit()


def _p(value: str) -> str:
    return erasure_pseudonym(value)


# ---------------------------------------------------------------------------
# the live erasure
# ---------------------------------------------------------------------------


async def test_an_erased_initiator_and_an_erased_decider_leave_nothing_in_the_table(
    world: SimpleNamespace,
) -> None:
    ids, emails = world.ids, world.emails
    pending = await world.request("a")
    cancelled = await world.request("c", status=FORCE_TRANSFER_STATUS_CANCELLED, decider="b")
    # superseded: b's later request decided a's
    superseded = await world.request("a", status=FORCE_TRANSFER_STATUS_SUPERSEDED, decider="b")
    # the session had no address: the account id is stored in its place
    no_address = await world.request(
        "b", status=FORCE_TRANSFER_STATUS_CANCELLED, decider="c", initiator_email=ids["b"]
    )
    before = await world.rows()

    counts = await world.erase("a")
    assert counts["force_transfer_requests_pseudonymized"] == 2
    assert await world.carriers(ids["a"]) == []
    assert await world.carriers(emails["a"]) == []

    counts = await world.erase("b")
    assert counts["force_transfer_requests_pseudonymized"] == 3
    for value in (ids["a"], emails["a"], ids["b"], emails["b"]):
        assert await world.carriers(value) == [], value

    after = await world.rows()
    assert after[pending] == {
        **before[pending],
        "initiated_by_user_id": _p(ids["a"]),
        "initiated_by_email": _p(emails["a"]),
    }
    # c's values stay: only b's are rewritten
    assert after[cancelled] == {
        **before[cancelled],
        "decided_by_user_id": _p(ids["b"]),
        "decided_by_email": _p(emails["b"]),
    }
    assert after[superseded] == {
        **before[superseded],
        "initiated_by_user_id": _p(ids["a"]),
        "initiated_by_email": _p(emails["a"]),
        "decided_by_user_id": _p(ids["b"]),
        "decided_by_email": _p(emails["b"]),
    }
    assert after[no_address] == {
        **before[no_address],
        "initiated_by_user_id": _p(ids["b"]),
        "initiated_by_email": _p(ids["b"]),
    }
    assert await world.carriers(ids["c"]) == sorted([cancelled, no_address])
    # a's pending request is cancelled by a's erasure (no decider: nobody
    # decided it); the others keep their status and decider
    status, decider, decided_at = await world.state(pending)
    assert (status, decider) == (FORCE_TRANSFER_STATUS_CANCELLED, None)
    assert decided_at is not None
    assert (await world.state(cancelled))[:2] == (FORCE_TRANSFER_STATUS_CANCELLED, _p(ids["b"]))
    assert (await world.state(superseded))[:2] == (
        FORCE_TRANSFER_STATUS_SUPERSEDED,
        _p(ids["b"]),
    )


async def test_an_erased_target_leaves_no_account_id(world: SimpleNamespace) -> None:
    ids = world.ids
    pending = await world.request("a")
    counts = await world.erase("target")
    assert counts["force_transfer_requests_pseudonymized"] == 1
    assert await world.carriers(ids["target"]) == []
    assert (await world.rows())[pending]["target_user_id"] == _p(ids["target"])
    # only the initiator's erasure cancels a request
    assert (await world.state(pending))[0] == FORCE_TRANSFER_STATUS_PENDING


async def test_the_initiators_erasure_cancels_their_pending_request(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession]
) -> None:
    """The issue's scenario: a requests, a is erased. The admin list route
    answers a's pseudonyms, and nobody approves the request afterwards: not
    another admin, and not a under another principal, which the four-eyes
    check could no longer tell from the pseudonyms (#2767)."""
    ids, emails = world.ids, world.emails
    async with maker() as s:
        filed = await WorkspaceOwnershipService(s).initiate_force_transfer(
            workspace_id=world.workspace_id,
            target_user_id=ids["target"],
            performed_by_user_id=ids["a"],
            performed_by_email=emails["a"],
            reason="owner unreachable",
        )
        request_id = filed.id
    world.requests.append(request_id)

    await world.erase("a")

    async with maker() as s:
        listed = await list_force_transfer_requests(
            admin={"user_id": ids["c"], "email": emails["c"], "role": "admin"},
            db=s,
            status_filter=None,
            workspace_id=world.workspace_id,
            limit=50,
            offset=0,
        )
    (item,) = listed.items
    assert item.status == FORCE_TRANSFER_STATUS_CANCELLED
    assert item.initiated_by_user_id == _p(ids["a"])
    assert item.initiated_by_email == _p(emails["a"])
    assert item.decided_by_user_id is None

    # a through the operator console (service mode), another admin, and an
    # account signed up again with a's IdP subject
    for approver_id, approver_email in (
        (f"operator:{emails['a']}", f"operator:{emails['a']}"),
        (ids["b"], emails["b"]),
        (ids["a"], emails["a"]),
    ):
        async with maker() as s:
            with pytest.raises(ConflictError):
                await WorkspaceOwnershipService(s).approve_force_transfer(
                    request_id=request_id,
                    approver_user_id=approver_id,
                    approver_email=approver_email,
                )

    async with maker() as s:
        owner = await s.scalar(
            select(Workspace.owner_user_id).where(Workspace.id == world.workspace_id)
        )
        audit = (
            await s.execute(
                select(AuditLog.id).where(
                    AuditLog.action == FORCE_OWNERSHIP_TRANSFER_ACTION,
                    AuditLog.resource == f"workspace:{world.workspace_id}",
                )
            )
        ).all()
    assert owner == ids["owner"]
    assert audit == []
    assert await world.carriers(ids["a"], emails["a"]) == []


async def test_an_approval_before_the_initiators_erasure_leaves_no_address(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession]
) -> None:
    """b approved a's request, then a is erased: the request row and the
    approval's audit row carry a's pseudonyms only."""
    ids, emails = world.ids, world.emails
    request_id = await world.request("a")
    async with maker() as s:
        result = await WorkspaceOwnershipService(s).approve_force_transfer(
            request_id=request_id, approver_user_id=ids["b"], approver_email=emails["b"]
        )
    assert result.changed

    await world.erase("a")

    async with maker() as s:
        audit = (
            await s.execute(
                select(AuditLog).where(
                    AuditLog.action == FORCE_OWNERSHIP_TRANSFER_ACTION,
                    AuditLog.resource == f"workspace:{world.workspace_id}",
                )
            )
        ).scalar_one()
        written = " ".join(
            str(v)
            for v in (
                audit.user_id,
                audit.user_email,
                audit.resource,
                audit.ip_address,
                audit.user_agent,
                audit.user_metadata,
            )
        ).lower()
    assert audit.user_metadata["initiated_by_user_id"] == _p(ids["a"])
    assert audit.user_metadata["initiated_by_email"] == _p(emails["a"])
    assert ids["a"].lower() not in written and emails["a"].lower() not in written
    # the approver is not erased: their values stay
    assert audit.user_id == ids["b"] and audit.user_email == emails["b"]
    status, decider, _ = await world.state(request_id)
    assert (status, decider) == ("approved", ids["b"])
    assert await world.carriers(ids["a"], emails["a"]) == []


async def test_the_approver_still_cannot_be_the_initiator(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession]
) -> None:
    """The four-eyes check still reads the stored initiator (locked now)."""
    ids, emails = world.ids, world.emails
    request_id = await world.request("a")
    async with maker() as s:
        with pytest.raises(BadRequestError):
            await WorkspaceOwnershipService(s).approve_force_transfer(
                request_id=request_id, approver_user_id=ids["a"], approver_email=emails["a"]
            )


async def test_the_four_eyes_check_is_repeated_under_the_lock(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession]
) -> None:
    """The check before the lock reads the row unlocked; the values the
    locked re-read returns are checked again."""
    ids, emails = world.ids, world.emails
    request_id = await world.request("a")
    service_class = WorkspaceOwnershipService
    original = service_class._lock_transfer_workspace

    async def lock_after_a_change(
        self: Any, workspace_id: UUID, target_user_id: str, **kwargs: Any
    ) -> Any:
        # between the unlocked read and the lock, the stored initiator
        # becomes the approver's principal
        async with maker() as other:
            row = await other.get(Request, request_id)
            assert row is not None
            row.initiated_by_user_id = ids["b"]
            row.initiated_by_email = emails["b"]
            await other.commit()
        return await original(self, workspace_id, target_user_id, **kwargs)

    with patch.object(service_class, "_lock_transfer_workspace", lock_after_a_change):
        async with maker() as s:
            with pytest.raises(BadRequestError) as raised:
                await WorkspaceOwnershipService(s).approve_force_transfer(
                    request_id=request_id, approver_user_id=ids["b"], approver_email=emails["b"]
                )
    assert raised.value.error_code == "WS-OWNER-DUAL-001"
    assert (await world.state(request_id))[0] == FORCE_TRANSFER_STATUS_PENDING


async def test_a_request_for_an_account_being_erased_waits_and_is_refused(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession]
) -> None:
    """The erasure holds the subject's user row FOR UPDATE; filing a request
    that targets it key-share-locks that row, so it waits for the erasure's
    commit and then finds no account (no request keeps the raw id)."""
    ids, emails = world.ids, world.emails
    async with maker() as erasure:
        await erasure.execute(
            select(User.id).where(User.user_id == ids["target"]).with_for_update()
        )

        async def initiate() -> None:
            async with maker() as s:
                await WorkspaceOwnershipService(s).initiate_force_transfer(
                    workspace_id=world.workspace_id,
                    target_user_id=ids["target"],
                    performed_by_user_id=ids["a"],
                    performed_by_email=emails["a"],
                    reason="owner unreachable",
                )

        filing = asyncio.create_task(initiate())
        await asyncio.sleep(0.5)
        assert not filing.done(), "the request was filed past the erasure's row lock"
        await erasure.execute(delete(User).where(User.user_id == ids["target"]))
        await erasure.commit()

    with pytest.raises(BadRequestError) as raised:
        await filing
    assert raised.value.error_code == "WS-OWNER-002"
    assert await world.carriers(ids["target"]) == []


@pytest.mark.parametrize("action", ["initiate", "approve", "cancel", "force"])
async def test_an_action_of_an_admin_being_erased_waits_and_is_refused(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession], action: str
) -> None:
    """The acting admin passed ``require_admin`` before their erasure
    committed: the action key-share-locks their user row before the
    workspace, waits for the erasure, then finds no account and writes
    nothing (no request keeps the raw id or address). ``force`` is the
    single-control break-glass transfer (#3198): no audit row is written."""
    ids, emails = world.ids, world.emails
    request_id = await world.request("c") if action in ("approve", "cancel") else None
    actor = "a" if action in ("initiate", "force") else "b"
    async with maker() as erasure:
        await erasure.execute(select(User.id).where(User.user_id == ids[actor]).with_for_update())

        async def act() -> None:
            async with maker() as s:
                service = WorkspaceOwnershipService(s)
                if action == "initiate":
                    await service.initiate_force_transfer(
                        workspace_id=world.workspace_id,
                        target_user_id=ids["target"],
                        performed_by_user_id=ids[actor],
                        performed_by_email=emails[actor],
                        reason="owner unreachable",
                    )
                elif action == "force":
                    await service.force_transfer_ownership(
                        workspace_id=world.workspace_id,
                        target_user_id=ids["target"],
                        performed_by_user_id=ids[actor],
                        performed_by_email=emails[actor],
                        reason="owner unreachable",
                    )
                elif action == "approve":
                    assert request_id is not None
                    await service.approve_force_transfer(
                        request_id=request_id,
                        approver_user_id=ids[actor],
                        approver_email=emails[actor],
                    )
                else:
                    assert request_id is not None
                    await service.cancel_force_transfer(
                        request_id=request_id,
                        cancelled_by_user_id=ids[actor],
                        cancelled_by_email=emails[actor],
                    )

        acting = asyncio.create_task(act())
        await asyncio.sleep(0.5)
        assert not acting.done(), "the action went past the erasure's row lock"
        await erasure.execute(delete(User).where(User.user_id == ids[actor]))
        await erasure.commit()

    with pytest.raises(AuthenticationError) as raised:
        await acting
    assert raised.value.error_code == "WS-OWNER-003"
    assert await world.carriers(ids[actor], emails[actor]) == []
    async with maker() as s:
        assert not await s.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(or_(AuditLog.user_id == ids[actor], AuditLog.user_email == emails[actor]))
        )
    if request_id is not None:
        assert (await world.state(request_id))[:2] == (FORCE_TRANSFER_STATUS_PENDING, None)
    async with maker() as s:
        owner = await s.scalar(
            select(Workspace.owner_user_id).where(Workspace.id == world.workspace_id)
        )
    assert owner == ids["owner"]


async def test_an_operator_principal_needs_no_account(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession]
) -> None:
    """Service mode (#2767): ``operator:<address>`` has no user row and acts."""
    ids = world.ids
    operator = f"operator:{world.emails['c']}"
    async with maker() as s:
        filed = await WorkspaceOwnershipService(s).initiate_force_transfer(
            workspace_id=world.workspace_id,
            target_user_id=ids["target"],
            performed_by_user_id=operator,
            performed_by_email=operator,
            reason="owner unreachable",
        )
    world.requests.append(filed.id)
    async with maker() as s:
        result = await WorkspaceOwnershipService(s).approve_force_transfer(
            request_id=filed.id, approver_user_id=ids["b"], approver_email=world.emails["b"]
        )
    assert result.changed
    second = await world.request("b", target="owner")
    async with maker() as s:
        cancelled = await WorkspaceOwnershipService(s).cancel_force_transfer(
            request_id=second, cancelled_by_user_id=operator, cancelled_by_email=operator
        )
    assert cancelled.status == FORCE_TRANSFER_STATUS_CANCELLED


async def test_an_approval_and_the_initiators_erasure_do_not_deadlock(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession]
) -> None:
    """a invited the target into the workspace. a's erasure holds a's user
    row, then the target's membership (its ``invited_by`` sweep), then locks
    a's requests; the approval of a's request updates that membership. The
    approval key-share-locks a's user row before the workspace and the
    request, so it waits for the erasure instead of holding the request the
    erasure needs, and then refuses the request the erasure cancelled."""
    ids, emails = world.ids, world.emails
    async with maker() as s:
        s.add(
            WorkspaceMember(
                workspace_id=world.workspace_id,
                user_id=ids["target"],
                role=WorkspaceRole.ADMIN,
                invited_by=ids["a"],
            )
        )
        await s.commit()
    request_id = await world.request("a")

    async with maker() as erasure:
        # the erasure's order: the subject's user row, the memberships it
        # invited (``authorship_sweeps``), then the requests
        await erasure.execute(select(User.id).where(User.user_id == ids["a"]).with_for_update())
        await erasure.execute(
            update(WorkspaceMember)
            .where(WorkspaceMember.invited_by == ids["a"])
            .values(invited_by=_p(ids["a"]))
        )

        async def approve() -> None:
            async with maker() as s:
                await WorkspaceOwnershipService(s).approve_force_transfer(
                    request_id=request_id, approver_user_id=ids["b"], approver_email=emails["b"]
                )

        approving = asyncio.create_task(approve())
        await asyncio.sleep(0.5)
        assert not approving.done()
        changed = await erase_force_transfer_requests(erasure, subject_ids(ids["a"]))
        assert changed == 1
        await erasure.execute(delete(User).where(User.user_id == ids["a"]))
        await erasure.commit()

    with pytest.raises(ConflictError):
        await approving
    assert (await world.state(request_id))[:2] == (FORCE_TRANSFER_STATUS_CANCELLED, None)
    assert await world.carriers(ids["a"], emails["a"]) == []
    async with maker() as s:
        audit = (
            await s.execute(
                select(AuditLog.id).where(
                    AuditLog.action == FORCE_OWNERSHIP_TRANSFER_ACTION,
                    AuditLog.resource == f"workspace:{world.workspace_id}",
                )
            )
        ).all()
    assert audit == []


# ---------------------------------------------------------------------------
# the re-run over erasures before the fix
# ---------------------------------------------------------------------------


async def _erased_before_the_fix(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession], name: str
) -> UUID:
    """What an erasure before #3176 left: the user row gone, a finalized
    request under the pseudonym, the force-transfer rows raw."""
    sub, email = world.ids[name], world.emails[name]
    request_id = uuid4()
    async with maker() as s:
        await s.execute(delete(WorkspaceMember).where(WorkspaceMember.user_id == sub))
        await s.execute(delete(User).where(User.user_id == sub))
        s.add(
            ErasureRequest(
                id=request_id,
                user_id=_p(sub),
                user_email_hash=sha256_hex(email),
                initiated_by="admin-x",
                is_self_service=False,
                reason_code="other",
                status="complete",
                completed_at=(utcnow() + timedelta(seconds=1)).replace(tzinfo=UTC),
                deleted_data_summary={"postgres": {"memories_scrubbed": 0}},
            )
        )
        await s.commit()
    return request_id


async def _run(maker: async_sessionmaker[AsyncSession], argv: list[str]) -> int:
    async def get_db() -> AsyncIterator[AsyncSession]:
        async with maker() as session:
            yield session

    with (
        patch("cli._oneshot.get_db", get_db),
        patch.object(cli, "configure_logging", lambda level: None),
        patch("services.erasure_details.update_memory_payload_in_qdrant", AsyncMock()),
    ):
        return await cli._main(cli._parse(argv))


async def test_reprocess_covers_an_erasure_before_the_fix(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession], capsys
) -> None:
    ids, emails = world.ids, world.emails
    initiated = await world.request("a")
    decided = await world.request("c", status=FORCE_TRANSFER_STATUS_CANCELLED, decider="a")
    other = await world.request("b", status=FORCE_TRANSFER_STATUS_CANCELLED, decider="c")
    before = await world.rows()
    request_id = await _erased_before_the_fix(world, maker, "a")
    capsys.readouterr()

    # the plan: counts only, nothing written
    assert await _run(maker, ["--request", str(request_id)]) == 0
    out = capsys.readouterr().out
    assert f"would pseudonymize force-transfer requests  {request_id}  2 row(s)" in out
    assert ids["a"] not in out and emails["a"] not in out
    assert await world.rows() == before

    assert await _run(maker, ["--request", str(request_id), "--apply", "--yes"]) == 0
    out = capsys.readouterr().out
    assert f"pseudonymized force-transfer requests  {request_id}  2 row(s)" in out
    after = await world.rows()
    assert after[initiated] == {
        **before[initiated],
        "initiated_by_user_id": _p(ids["a"]),
        "initiated_by_email": _p(emails["a"]),
    }
    assert after[decided] == {
        **before[decided],
        "decided_by_user_id": _p(ids["a"]),
        "decided_by_email": _p(emails["a"]),
    }
    assert after[other] == before[other]
    assert await world.carriers(ids["a"], emails["a"]) == []
    # a's pending request is cancelled, the decided ones keep their status
    assert (await world.state(initiated))[:2] == (FORCE_TRANSFER_STATUS_CANCELLED, None)
    assert (await world.state(decided))[0] == FORCE_TRANSFER_STATUS_CANCELLED
    assert (await world.state(other))[0] == FORCE_TRANSFER_STATUS_CANCELLED
    async with maker() as s:
        metadata = await s.scalar(
            select(AuditLog.user_metadata).where(
                AuditLog.user_id == _p(ids["a"]), AuditLog.action == cli.AUDIT_ACTION
            )
        )
    assert metadata is not None
    assert metadata["force_transfer_requests_pseudonymized"] == 2

    # a second run finds nothing
    assert await _run(maker, ["--request", str(request_id)]) == 0
    assert "force-transfer" not in capsys.readouterr().out
    assert await world.rows() == after


async def test_reprocess_leaves_an_account_id_in_use_again(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession], capsys
) -> None:
    initiated = await world.request("a")
    before = await world.rows()
    request_id = await _erased_before_the_fix(world, maker, "a")
    async with maker() as s:
        s.add(
            User(
                user_id=world.ids["a"],
                email=f"again-{world.emails['a']}",
                name="again",
                role="user",
                auth_method="oauth",
                auth_provider="google",
            )
        )
        await s.commit()
    capsys.readouterr()

    assert await _run(maker, ["--request", str(request_id), "--apply", "--yes"]) == 0
    assert "force-transfer" not in capsys.readouterr().out
    assert (await world.rows())[initiated] == before[initiated]


async def test_reprocess_rechecks_the_account_id_when_it_writes(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession], capsys
) -> None:
    """The run reads the orphaned account ids once at its start; one signed
    up again before the request's transaction is the new account's, and its
    rows are left."""
    initiated = await world.request("a")
    before = await world.rows()
    request_id = await _erased_before_the_fix(world, maker, "a")
    found = cli.orphaned_force_transfer_subs

    async def found_then_signed_up_again(db: AsyncSession, pseudonyms: Any) -> dict[str, str]:
        subs = await found(db, pseudonyms)
        assert world.ids["a"] in subs.values()
        async with maker() as s:
            s.add(
                User(
                    user_id=world.ids["a"],
                    email=f"again-{world.emails['a']}",
                    name="again",
                    role="admin",
                    auth_method="oauth",
                    auth_provider="google",
                )
            )
            await s.commit()
        return subs

    capsys.readouterr()
    with patch.object(cli, "orphaned_force_transfer_subs", found_then_signed_up_again):
        assert await _run(maker, ["--request", str(request_id), "--apply", "--yes"]) == 0
    assert "force-transfer" not in capsys.readouterr().out
    assert (await world.rows())[initiated] == before[initiated]
    assert (await world.state(initiated))[0] == FORCE_TRANSFER_STATUS_PENDING


async def test_the_sweep_reads_the_accounts_in_use_after_its_locks(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession]
) -> None:
    """a signs up again, and a request naming the new account commits,
    between the sweep's check of the accounts in use and its row locks.
    The check runs after the locks: a request the locks return was committed
    after the account it names, so its raw id is found in use and stays."""
    ids = world.ids
    await world.request("a")
    await _erased_before_the_fix(world, maker, "a")
    later: list[UUID] = []

    async with maker() as s:
        read = s.scalars

        async def read_then_signed_up_again(*args: Any, **kwargs: Any) -> Any:
            result = await read(*args, **kwargs)
            if not later:
                async with maker() as other:
                    other.add(
                        User(
                            user_id=ids["a"],
                            email=f"again-{world.emails['a']}",
                            name="again",
                            role="user",
                            auth_method="oauth",
                            auth_provider="google",
                        )
                    )
                    await other.commit()
                later.append(
                    await world.request(
                        "b", target="a", status=FORCE_TRANSFER_STATUS_CANCELLED, decider="c"
                    )
                )
            return result

        with patch.object(s, "scalars", read_then_signed_up_again):
            await erase_force_transfer_requests(
                s, subject_ids(ids["a"]), live_account_ids_stay=True
            )
        await s.commit()

    assert later, "the sweep never read the accounts in use"
    assert (await world.rows())[later[0]]["target_user_id"] == ids["a"]
    assert (await world.state(later[0]))[0] == FORCE_TRANSFER_STATUS_CANCELLED


async def test_reprocess_scrubs_an_approval_of_a_request_found_raw(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession], capsys
) -> None:
    """a was erased before the fix and wrote no audit row; a's pending
    request is approved after the run's audit scan. The account id the run
    found only on the requests is passed to the audit step of the same
    transaction, which runs after the sweep locked the request: the
    approval's audit row keeps no raw account id of a's."""
    ids, emails = world.ids, world.emails
    request_id = await world.request("a")
    erasure_id = await _erased_before_the_fix(world, maker, "a")
    found = cli.orphaned_force_transfer_subs
    scans: list[bool] = []

    async def found_then_approved(db: AsyncSession, pseudonyms: Any) -> dict[str, str]:
        subs = await found(db, pseudonyms)
        scans.append(True)
        if len(scans) == 2:
            # ``--apply`` runs the plan first, then the apply: approve after
            # the apply's audit scan
            async with maker() as s:
                await WorkspaceOwnershipService(s).approve_force_transfer(
                    request_id=request_id, approver_user_id=ids["b"], approver_email=emails["b"]
                )
        return subs

    capsys.readouterr()
    with patch.object(cli, "orphaned_force_transfer_subs", found_then_approved):
        assert await _run(maker, ["--request", str(erasure_id), "--apply", "--yes"]) == 0
    out = capsys.readouterr().out
    assert len(scans) == 2

    async with maker() as s:
        audit = (
            await s.execute(
                select(AuditLog).where(
                    AuditLog.action == FORCE_OWNERSHIP_TRANSFER_ACTION,
                    AuditLog.resource == f"workspace:{world.workspace_id}",
                )
            )
        ).scalar_one()
    assert audit.user_metadata["initiated_by_user_id"] == _p(ids["a"])
    # the address follows the address rules (#3168): here the run knows no
    # start of a's holding, so it leaves the row's address and says so
    # (fail closed, a count)
    assert audit.user_metadata["initiated_by_email"] == _p(emails["a"]) or (
        f"audit addresses  {erasure_id}  1 address holding(s) not recovered" in out
    )
    assert ids["a"] not in str(audit.user_metadata)
    assert audit.user_id == ids["b"]
    assert (await world.state(request_id))[:2] == ("approved", ids["b"])
    assert await world.carriers(ids["a"], emails["a"]) == []
