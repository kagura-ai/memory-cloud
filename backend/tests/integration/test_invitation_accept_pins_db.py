"""What accepting a workspace invitation does while no host profile is listed (#3390).

Written before the acceptance asked the host profile access decision, and not
edited since: the number of statements, the refusals and the answers of the
route, on real rows. Every expected value is a literal.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.main import memory_cloud_exception_handler
from api.routes import invitations
from auth.dependencies import get_current_user
from db.base import get_db
from models.auth import AuditLog, User, Workspace, WorkspaceInvitation, WorkspaceMember
from services.invitation_service import InvitationService
from tests.auth._host_profiles import no_access_read
from tests.integration._slot_world import StatementRecorder
from utils.datetime import utcnow
from utils.exceptions import MemoryCloudException, NotFoundException, ValidationError

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

Maker = async_sessionmaker[AsyncSession]

# A successful accept and its commit.
ACCEPT_STATEMENTS = 13

UNKNOWN_TOKEN = "no-such-invitation-token"


@dataclass
class InvitationWorld:
    """Committed accounts, workspaces and invitations; ``cleanup`` deletes them."""

    maker: Maker
    users: list[str] = field(default_factory=list)
    workspaces: list[UUID] = field(default_factory=list)

    async def account(self) -> tuple[str, str]:
        """(account id, address) of an account whose address is verified."""
        user_id = f"u_{uuid4().hex[:10]}"
        email = f"{user_id}@example.org"
        async with self.maker() as db:
            db.add(User(user_id=user_id, email=email, role="user", email_verified_at=utcnow()))
            await db.commit()
        self.users.append(user_id)
        return user_id, email

    async def invite(self, email: str, **columns: Any) -> tuple[str, UUID]:
        """(token, workspace id) of an invitation to a workspace of its own."""
        owner, _ = await self.account()
        workspace_id = uuid4()
        token = uuid4().hex
        async with self.maker() as db:
            db.add(
                Workspace(
                    id=workspace_id,
                    name=f"ws-{workspace_id.hex[:8]}",
                    owner_user_id=owner,
                    plan_name="pro",
                )
            )
            await db.flush()
            db.add(WorkspaceMember(workspace_id=workspace_id, user_id=owner, role="owner"))
            values: dict[str, Any] = {"role": "member", "expires_at": utcnow() + timedelta(days=7)}
            values.update(columns)
            db.add(
                WorkspaceInvitation(
                    workspace_id=workspace_id, token=token, email=email, invited_by=owner, **values
                )
            )
            await db.commit()
        self.workspaces.append(workspace_id)
        return token, workspace_id

    async def join(self, workspace_id: UUID, user_id: str) -> None:
        async with self.maker() as db:
            db.add(WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role="member"))
            await db.commit()

    async def outcome(self, token: str, user_id: str) -> tuple[bool, bool]:
        """(the invitation is accepted, the account is a member)."""
        async with self.maker() as db:
            invitation = (
                await db.scalars(
                    select(WorkspaceInvitation).where(WorkspaceInvitation.token == token)
                )
            ).one()
            member = await db.scalar(
                select(WorkspaceMember.id).where(
                    WorkspaceMember.workspace_id == invitation.workspace_id,
                    WorkspaceMember.user_id == user_id,
                )
            )
        return invitation.accepted_at is not None, member is not None

    async def cleanup(self) -> None:
        async with self.maker() as db:
            await db.execute(delete(AuditLog).where(AuditLog.user_id.in_(self.users)))
            await db.execute(delete(Workspace).where(Workspace.id.in_(self.workspaces)))
            await db.execute(delete(User).where(User.user_id.in_(self.users)))
            await db.commit()


@pytest.fixture
def maker(async_engine) -> Maker:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture(loop_scope="session")
async def world(maker: Maker) -> AsyncIterator[InvitationWorld]:
    made = InvitationWorld(maker)
    yield made
    await made.cleanup()


async def _accept(maker: Maker, token: str, user_id: str | None, email: str) -> UUID:
    async with maker() as db:
        workspace, _member = await InvitationService(db).accept_invitation(
            token=token,
            user_id=user_id,  # type: ignore[arg-type]
            user_email=email,
        )
        await db.commit()
        return workspace.id


# ------------------------------------------------------------------- the service


async def test_a_successful_accept_runs_todays_statements(
    async_engine, maker: Maker, world: InvitationWorld
) -> None:
    user_id, email = await world.account()
    token, workspace_id = await world.invite(email)
    with StatementRecorder(async_engine) as recorded:
        assert await _accept(maker, token, user_id, email) == workspace_id
    assert len(recorded.statements) == ACCEPT_STATEMENTS, "\n".join(recorded.statements)
    first = recorded.statements[0]
    assert first.startswith("SELECT") and "FROM workspace_invitations" in first, first
    for statement in recorded.statements:
        assert "account_host_profiles" not in statement and "SAVEPOINT" not in statement
    assert await world.outcome(token, user_id) == (True, True)


@pytest.mark.parametrize(
    ("case", "error", "message"),
    [
        ("unknown", NotFoundException, "Invitation not found"),
        (
            "accepted",
            ValidationError,
            "This invitation has already been accepted and cannot be reused",
        ),
        (
            "expired",
            ValidationError,
            "This invitation has expired. Please request a new invitation.",
        ),
        (
            "owner",
            ValidationError,
            "Invitations cannot grant the owner role. "
            "Use the ownership transfer flow to change the workspace owner.",
        ),
        (
            "address",
            ValidationError,
            "This invitation is restricted to someone@example.org. You are logged in as EMAIL.",
        ),
        ("member", ValidationError, "You are already a member of this workspace"),
    ],
)
async def test_the_refusals_are_todays(
    async_engine,
    maker: Maker,
    world: InvitationWorld,
    case: str,
    error: type[MemoryCloudException],
    message: str,
) -> None:
    user_id, email = await world.account()
    token = UNKNOWN_TOKEN
    if case == "accepted":
        token, _ = await world.invite(email, accepted_at=utcnow(), accepted_by="someone")
    elif case == "expired":
        token, _ = await world.invite(email, expires_at=utcnow() - timedelta(days=1))
    elif case == "owner":
        token, _ = await world.invite(email, role="owner")
    elif case == "address":
        token, _ = await world.invite("someone@example.org")
    elif case == "member":
        token, workspace_id = await world.invite(email)
        await world.join(workspace_id, user_id)
    with StatementRecorder(async_engine) as recorded:
        with pytest.raises(error) as refused:
            await _accept(maker, token, user_id, email)
    assert type(refused.value) is error
    assert refused.value.message == message.replace("EMAIL", email)
    if case == "unknown":
        assert len(recorded.statements) == 1, recorded.statements


async def test_an_accepter_without_an_account_id_gets_todays_answer(
    async_engine, maker: Maker
) -> None:
    with StatementRecorder(async_engine) as recorded:
        with pytest.raises(NotFoundException, match="Invitation not found"):
            await _accept(maker, UNKNOWN_TOKEN, None, "nobody@example.org")
    assert len(recorded.statements) == 1, recorded.statements


# --------------------------------------------------------------------- the route


async def test_the_route_answers_are_todays(maker: Maker, world: InvitationWorld) -> None:
    user_id, email = await world.account()
    token, _ = await world.invite(email)
    expired, _ = await world.invite(email, expires_at=utcnow() - timedelta(days=1))

    async def _db() -> AsyncIterator[AsyncSession]:
        async with maker() as db:
            yield db

    app = FastAPI()
    app.include_router(invitations.router, prefix="/api/v1")
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": user_id,
        "sub": user_id,
        "email": email,
        "role": "user",
    }

    answers = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://app.example.org"
    ) as client:
        for value in (UNKNOWN_TOKEN, expired, token):
            response = await client.post("/api/v1/invitations/accept", json={"token": value})
            answers.append((response.status_code, response.json()))

    assert answers[0] == (404, {"detail": "Invitation not found"})
    assert answers[1] == (
        400,
        {"detail": "This invitation has expired. Please request a new invitation."},
    )
    status, body = answers[2]
    assert (status, sorted(body)) == (200, ["member", "success", "workspace"])
    assert body["success"] is True
    assert sorted(body["workspace"]) == ["id", "name", "plan_name"]
    assert sorted(body["member"]) == ["joined_at", "role", "user_id"]
    assert await world.outcome(token, user_id) == (True, True)


# ------------------------------------------------- the access decision is not read


async def test_the_access_seam_is_never_entered_on_accept(
    monkeypatch, async_engine, maker: Maker, world: InvitationWorld
) -> None:
    entered = no_access_read(monkeypatch)
    user_id, email = await world.account()
    token, _ = await world.invite(email)
    with StatementRecorder(async_engine) as recorded:
        await _accept(maker, token, user_id, email)
    assert len(recorded.statements) == ACCEPT_STATEMENTS, "\n".join(recorded.statements)
    assert entered == []
