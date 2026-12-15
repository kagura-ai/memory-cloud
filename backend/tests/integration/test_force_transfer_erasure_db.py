"""#3176: account erasure and dual-control force-transfer requests.

``workspace_ownership_force_transfer_requests`` names two admins (who
initiated a request, who decided it) by account id and address, and the
target account by id. Against Postgres:

- the live erasure (``AccountErasureService._delete_postgres``) of an
  initiator and of a decider leaves neither's account id nor address in the
  table; the other admins' values and the request itself stay;
- a request approved after its initiator's erasure copies the pseudonyms,
  not the address, into the new audit row, and the admin list route answers
  the pseudonyms;
- ``cli.reprocess_erasures`` rewrites the rows an erasure before the fix left
  raw (the plan counts them, the apply writes them, a second run finds
  nothing), and leaves the rows of an account id that is in use again.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import Text, cast, delete, func, or_, select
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
from services.workspace_ownership_service import (
    FORCE_OWNERSHIP_TRANSFER_ACTION,
    WorkspaceOwnershipService,
)
from utils.datetime import utcnow
from utils.exceptions import BadRequestError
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


async def test_an_erased_target_leaves_no_account_id(world: SimpleNamespace) -> None:
    ids = world.ids
    pending = await world.request("a")
    counts = await world.erase("target")
    assert counts["force_transfer_requests_pseudonymized"] == 1
    assert await world.carriers(ids["target"]) == []
    assert (await world.rows())[pending]["target_user_id"] == _p(ids["target"])


async def test_an_approval_after_the_initiators_erasure_copies_no_address(
    world: SimpleNamespace, maker: async_sessionmaker[AsyncSession]
) -> None:
    """The issue's scenario: a requests, a is erased, b approves. The new
    audit row and the admin list route carry a's pseudonyms only."""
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
    assert item.initiated_by_user_id == _p(ids["a"])
    assert item.initiated_by_email == _p(emails["a"])

    async with maker() as s:
        result = await WorkspaceOwnershipService(s).approve_force_transfer(
            request_id=request_id, approver_user_id=ids["b"], approver_email=emails["b"]
        )
    assert result.changed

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
    row = (await world.rows())[request_id]
    assert row["decided_by_user_id"] == ids["b"]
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
