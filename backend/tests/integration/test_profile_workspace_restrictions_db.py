"""Membership, ownership, deletion and sharing on a workspace of a host profile (#3396).

- Standard workspace: the literal answer of each entry and the number of
  statements it runs, measured on a session of its own.

Every row is committed through sessions of its own and deleted by id
afterwards. A workspace of a host profile is always a row written directly.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.routes import invitations as invitation_routes
from api.routes import share_keys as share_key_routes
from auth.share_keys import ShareKeyManager
from models.auth import (
    FORCE_TRANSFER_STATUS_PENDING,
    APIKey,
    AuditLog,
    Context,
    Workspace,
    WorkspaceInvitation,
    WorkspaceMember,
    WorkspaceOwnershipForceTransferRequest,
)
from models.operation_history import OperationHistory
from models.schemas import WorkspaceInvitationCreate
from services.account_erasure_service import AccountErasureService
from services.agent_registry_service import AgentRegistryService
from services.connector_provisioning import ConnectorProvisioningService
from services.invitation_service import InvitationService
from services.resource_lookup import upsert_resource
from services.resource_token_policy import authorize_resource_token_mint
from services.workspace_ownership_service import OwnershipTransferResult, WorkspaceOwnershipService
from services.workspace_service import WorkspaceService
from tests.integration._kind_checks import KIND_READ, kind_reads
from tests.integration._slot_world import SlotWorld, StatementRecorder
from utils.exceptions import FeatureNotAvailableError, WorkspaceTransferRequiredError

pytestmark = pytest.mark.asyncio(loop_scope="session")

# Statements one call runs on a standard workspace, measured on a fresh session.
EXPECTED_STATEMENTS: dict[str, int] = {
    "add_member": 9,
    "add_member_free": 2,
    "member_role_change": 5,
    "workspace_delete": 6,
    "invitation_create_route": 14,
    "invitation_create_route_free": 3,
    "invitation_create": 6,
    "invitation_accept": 13,
    "invitation_accept_free": 2,
    "ownership_transfer": 9,
    "ownership_force": 11,
    "ownership_initiate": 5,
    "ownership_approve": 14,
    "share_key_create": 10,
    "resource_token_mint": 6,
    "resource_token_mint_unknown": 1,
    "resource_token_mint_free": 4,
    "connector_create": 35,
    "connector_create_free": 1,
    "agent_register": 3,
    "erasure_precheck": 2,
    "erasure_precheck_blocked": 2,
    "erasure_handover": 8,
}
# How many of them are the read of the workspace kind.
EXPECTED_KIND_READS: dict[str, int] = dict.fromkeys(EXPECTED_STATEMENTS, 0)


class Rows:
    """``slot_world`` plus the other rows these tests write, deleted by id."""

    def __init__(self, world: SlotWorld, engine: Any) -> None:
        self.world = world
        self.engine = engine
        self.maker: async_sessionmaker[AsyncSession] = world.maker
        self.operators: list[str] = []
        self.user = world.user
        self.workspace = world.workspace

    async def add(self, row: Any) -> Any:
        async with self.maker() as db:
            db.add(row)
            await db.commit()
        return row

    async def context(self, workspace_id: UUID, creator: str, **columns: Any) -> UUID:
        context_id = uuid4()
        values = {"name": f"kind-{context_id.hex[:8]}", "is_private": True, **columns}
        await self.add(
            Context(id=context_id, workspace_id=workspace_id, created_by=creator, **values)
        )
        return context_id

    async def invitation(self, workspace_id: UUID, inviter: str, **columns: Any) -> str:
        token = f"kind-{uuid4().hex}"
        values = {"email": None, "role": "member", **columns}
        await self.add(
            WorkspaceInvitation(
                workspace_id=workspace_id, token=token, invited_by=inviter, **values
            )
        )
        return token

    async def transfer_request(self, workspace_id: UUID, target: str, initiator: str) -> UUID:
        request_id = uuid4()
        await self.add(
            WorkspaceOwnershipForceTransferRequest(
                id=request_id,
                workspace_id=workspace_id,
                target_user_id=target,
                reason="owner unavailable",
                ownership_epoch_at_initiation=0,
                initiated_by_user_id=initiator,
                initiated_by_email=f"{initiator}@example.com",
                status=FORCE_TRANSFER_STATUS_PENDING,
            )
        )
        return request_id

    async def resource(self, workspace_id: UUID, creator: str) -> tuple[str, UUID]:
        """A resource with a live public context: (resource id, primary key)."""
        slug = f"products-{uuid4().hex[:8]}"
        async with self.maker() as db:
            resource_pk = await upsert_resource(db, workspace_id, slug, created_by=creator)
            await db.commit()
        await self.context(
            workspace_id, creator, is_private=False, is_public=True, resource_id=slug
        )
        return slug, resource_pk

    async def cleanup(self) -> None:
        workspaces, users = self.world.workspaces, [*self.world.users, *self.operators]
        resources = [f"workspace:{workspace_id}" for workspace_id in workspaces]
        requests = WorkspaceOwnershipForceTransferRequest
        async with self.maker() as db:
            await db.execute(delete(AuditLog).where(AuditLog.user_id.in_(users)))
            await db.execute(delete(AuditLog).where(AuditLog.resource.in_(resources)))
            await db.execute(delete(requests).where(requests.workspace_id.in_(workspaces)))
            await db.execute(delete(APIKey).where(APIKey.user_id.in_(users)))
            # No foreign key: the history outlives its workspace.
            await db.execute(
                delete(OperationHistory).where(OperationHistory.workspace_id.in_(workspaces))
            )
            await db.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def rows(slot_world: SlotWorld, async_engine: Any) -> AsyncIterator[Rows]:
    made = Rows(slot_world, async_engine)
    yield made
    await made.cleanup()


@pytest.fixture
def collection() -> Any:
    """The vector collection a new context asks for."""
    with patch(
        "services.context_service.ContextService._ensure_context_collection",
        new=AsyncMock(return_value=None),
    ) as ensured:
        yield ensured


@pytest.fixture
def mail() -> Any:
    """The mail service an invitation is sent through."""
    service = AsyncMock()
    with patch("services.invitation_service.get_email_service", return_value=service):
        yield service


def _session(user_id: str, workspace_id: UUID | None = None) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "sub": user_id,
        "email": f"{user_id}@example.com",
        "current_workspace_id": workspace_id,
    }


async def _measured(rows: Rows, key: str, call: Callable[[AsyncSession], Awaitable[Any]]) -> Any:
    """``call`` on a fresh session: its result, or the exception it raised."""
    async with rows.maker() as db:
        with StatementRecorder(rows.engine) as recorder:
            try:
                answer = await call(db)
            except Exception as exc:  # noqa: BLE001 - the caller asserts the literal refusal
                answer = exc
        db.expunge_all()  # the returned rows stay readable
        await db.rollback()
    listing = "\n".join([repr(answer), *recorder.statements])
    assert len(recorder.statements) == EXPECTED_STATEMENTS[key], listing
    assert kind_reads(recorder) == [KIND_READ] * EXPECTED_KIND_READS[key], listing
    return answer


def _assert_plan_gate(error: Any, feature: str, required_plan: str, display: str) -> None:
    assert type(error) is FeatureNotAvailableError
    assert (error.status_code, error.error_code) == (403, "FEAT-001")
    assert error.details == {
        "feature": feature,
        "gate": "plan",
        "current_plan": "free",
        "required_plan": required_plan,
        "required_plan_display": display,
    }


# ---------------------------------------------------------------------------
# A standard workspace: literal answers and statement counts
# ---------------------------------------------------------------------------


async def test_standard_add_member(rows: Rows) -> None:
    owner, other = await rows.user("own"), await rows.user("oth")
    ws = await rows.workspace(owner, plan="pro")
    member = await _measured(
        rows,
        "add_member",
        lambda db: WorkspaceService(db).add_member(ws, other, "member", invited_by=owner),
    )
    assert isinstance(member, WorkspaceMember)
    assert (member.workspace_id, member.user_id, member.role) == (ws, other, "member")
    assert (member.invited_by, member.allowed_context_ids) == (owner, None)


async def test_standard_add_member_without_the_feature(rows: Rows) -> None:
    owner, other = await rows.user("own"), await rows.user("oth")
    ws = await rows.workspace(owner)
    error = await _measured(
        rows,
        "add_member_free",
        lambda db: WorkspaceService(db).add_member(ws, other, "member", invited_by=owner),
    )
    _assert_plan_gate(error, "team_invitations", "pro", "L")


async def test_standard_role_change(rows: Rows) -> None:
    owner, other = await rows.user("own"), await rows.user("oth")
    ws = await rows.workspace(owner, plan="pro", members={other: "member"})
    member = await _measured(
        rows,
        "member_role_change",
        lambda db: WorkspaceService(db).update_member_role(ws, other, "admin", actor_user_id=owner),
    )
    assert isinstance(member, WorkspaceMember)
    assert (member.workspace_id, member.user_id, member.role) == (ws, other, "admin")


async def test_standard_deletion(rows: Rows, vectors: AsyncMock) -> None:
    owner = await rows.user("own")
    ws = await rows.workspace(owner)
    answer = await _measured(
        rows, "workspace_delete", lambda db: WorkspaceService(db).delete_workspace(ws, owner)
    )
    assert answer is None
    async with rows.maker() as db:
        deleted_at = await db.scalar(select(Workspace.deleted_at).where(Workspace.id == ws))
    assert deleted_at is not None


@pytest.mark.parametrize("plan", ["pro", "free"])
async def test_standard_invitation_by_the_route(rows: Rows, mail: AsyncMock, plan: str) -> None:
    owner = await rows.user("own")
    ws = await rows.workspace(owner, plan=plan)
    answer = await _measured(
        rows,
        "invitation_create_route" if plan == "pro" else "invitation_create_route_free",
        lambda db: invitation_routes.create_invitation(
            workspace_id=ws,
            request=WorkspaceInvitationCreate(email="invitee@example.org", role="admin"),
            current_user=_session(owner, ws),
            db=db,
        ),
    )
    if plan == "free":
        _assert_plan_gate(answer, "team_invitations", "pro", "L")
        mail.send_workspace_invitation.assert_not_awaited()
        return
    body = answer.model_dump()
    token = body.pop("token")
    assert body.pop("id").startswith("winv_")
    assert body.pop("created_at") is not None
    assert body.pop("invitation_url").endswith(token)
    assert body == {
        "workspace_id": ws,
        "email": "invitee@example.org",
        "role": "admin",
        "invited_by": owner,
        "expires_at": None,
        "accepted_at": None,
        "accepted_by": None,
        "is_expired": False,
        "is_accepted": False,
        "allowed_context_ids": None,
    }
    mail.send_workspace_invitation.assert_awaited_once()


async def test_standard_invitation_by_the_service(rows: Rows, mail: AsyncMock) -> None:
    owner = await rows.user("own")
    ws = await rows.workspace(owner, plan="pro")
    invitation = await _measured(
        rows,
        "invitation_create",
        lambda db: InvitationService(db).create_invitation(
            ws, invited_by=owner, role="admin", email="invitee2@example.org"
        ),
    )
    assert isinstance(invitation, WorkspaceInvitation)
    assert (invitation.workspace_id, invitation.email) == (ws, "invitee2@example.org")
    assert (invitation.role, invitation.invited_by) == ("admin", owner)
    assert invitation.accepted_at is None


@pytest.mark.parametrize("plan", ["pro", "free"])
async def test_standard_acceptance(rows: Rows, plan: str) -> None:
    owner, other = await rows.user("own"), await rows.user("oth")
    ws = await rows.workspace(owner, plan=plan)
    token = await rows.invitation(ws, owner)
    answer = await _measured(
        rows,
        "invitation_accept" if plan == "pro" else "invitation_accept_free",
        lambda db: InvitationService(db).accept_invitation(
            token=token, user_id=other, user_email=f"{other}@example.com"
        ),
    )
    if plan == "free":
        _assert_plan_gate(answer, "team_invitations", "pro", "L")
        return
    workspace, member = answer
    assert workspace.id == ws
    assert (member.workspace_id, member.user_id, member.role) == (ws, other, "member")


async def test_standard_transfer_by_the_owner(rows: Rows) -> None:
    owner, other = await rows.user("own"), await rows.user("oth")
    ws = await rows.workspace(owner, plan="pro", members={other: "admin"})
    result = await _measured(
        rows,
        "ownership_transfer",
        lambda db: WorkspaceOwnershipService(db).transfer_ownership(
            workspace_id=ws,
            current_owner_id=owner,
            target_user_id=other,
            performed_by_email=f"{owner}@example.com",
        ),
    )
    assert result == OwnershipTransferResult(ws, owner, other, 1, True)


async def test_standard_forced_transfer(rows: Rows) -> None:
    owner, other, admin = [await rows.user(name) for name in ("own", "oth", "adm")]
    ws = await rows.workspace(owner, plan="pro")
    result = await _measured(
        rows,
        "ownership_force",
        lambda db: WorkspaceOwnershipService(db).force_transfer_ownership(
            workspace_id=ws,
            target_user_id=other,
            performed_by_user_id=admin,
            performed_by_email=f"{admin}@example.com",
            reason="owner unavailable",
        ),
    )
    assert result == OwnershipTransferResult(ws, owner, other, 1, True)


async def test_standard_forced_transfer_request(rows: Rows) -> None:
    owner, other, admin = [await rows.user(name) for name in ("own", "oth", "adm")]
    ws = await rows.workspace(owner, plan="pro")
    request = await _measured(
        rows,
        "ownership_initiate",
        lambda db: WorkspaceOwnershipService(db).initiate_force_transfer(
            workspace_id=ws,
            target_user_id=other,
            performed_by_user_id=admin,
            performed_by_email=f"{admin}@example.com",
            reason="owner unavailable",
        ),
    )
    assert isinstance(request, WorkspaceOwnershipForceTransferRequest)
    assert (request.workspace_id, request.target_user_id) == (ws, other)
    assert (request.initiated_by_user_id, request.status) == (admin, "pending")


async def test_standard_approval_of_a_forced_transfer(rows: Rows) -> None:
    owner, other, admin, second = [await rows.user(n) for n in ("own", "oth", "adm", "adm2")]
    ws = await rows.workspace(owner, plan="pro")
    request_id = await rows.transfer_request(ws, other, admin)
    result = await _measured(
        rows,
        "ownership_approve",
        lambda db: WorkspaceOwnershipService(db).approve_force_transfer(
            request_id=request_id,
            approver_user_id=second,
            approver_email=f"{second}@example.com",
        ),
    )
    assert result == OwnershipTransferResult(ws, owner, other, 1, True)


async def test_standard_share_key(rows: Rows) -> None:
    owner = await rows.user("own")
    ws = await rows.workspace(owner)
    context_id = await rows.context(ws, owner)
    response = await _measured(
        rows,
        "share_key_create",
        lambda db: share_key_routes.create_share_key(
            data=share_key_routes.ShareKeyCreate(name="pin", context_id=context_id, ttl_days=None),
            user=_session(owner, ws),
            manager=ShareKeyManager(db),
            db=db,
        ),
    )
    assert (response.name, response.user_id, response.context_id) == ("pin", owner, context_id)
    assert (response.scope, response.status) == ("memory:read", "active")
    assert response.share_key.startswith("kagura_sk_")


async def test_standard_resource_token_mint(rows: Rows) -> None:
    owner = await rows.user("own")
    ws = await rows.workspace(owner, plan="promax")
    slug, resource_pk = await rows.resource(ws, owner)
    answer = await _measured(
        rows, "resource_token_mint", lambda db: authorize_resource_token_mint(db, ws, slug)
    )
    assert answer == resource_pk


async def test_standard_resource_token_mint_of_an_unknown_resource(rows: Rows) -> None:
    owner = await rows.user("own")
    ws = await rows.workspace(owner, plan="promax")
    error = await _measured(
        rows,
        "resource_token_mint_unknown",
        lambda db: authorize_resource_token_mint(db, ws, "products"),
    )
    assert isinstance(error, HTTPException)
    assert (error.status_code, error.detail) == (
        403,
        "Resource ID 'products' not found in your workspace or you don't have access to it.",
    )


async def test_standard_resource_token_mint_without_the_feature(rows: Rows) -> None:
    owner = await rows.user("own")
    ws = await rows.workspace(owner)
    slug, _ = await rows.resource(ws, owner)
    error = await _measured(
        rows, "resource_token_mint_free", lambda db: authorize_resource_token_mint(db, ws, slug)
    )
    _assert_plan_gate(error, "resources", "promax", "XL")


@pytest.mark.parametrize("plan", ["promax", "free"])
async def test_standard_connector(
    rows: Rows, collection: AsyncMock, fernet_api_key_secret: str, plan: str
) -> None:
    owner = await rows.user("own")
    ws = await rows.workspace(owner, plan=plan)
    answer = await _measured(
        rows,
        "connector_create" if plan == "promax" else "connector_create_free",
        lambda db: ConnectorProvisioningService(db).provision_connector(
            workspace_id=ws,
            user_id=owner,
            connector_type="slack",
            resource_id="slack_pin",
            auto_create_context_name="slack-pin",
        ),
    )
    if plan == "free":
        _assert_plan_gate(answer, "connectors", "promax", "XL")
        collection.assert_not_awaited()
        return
    assert (answer.connector.workspace_id, answer.connector.connector_type) == (ws, "slack")
    assert answer.resource_id == "slack_pin"


async def test_standard_agent(rows: Rows) -> None:
    owner = await rows.user("own")
    ws = await rows.workspace(owner)
    agent = await _measured(
        rows,
        "agent_register",
        lambda db: AgentRegistryService(db).create_agent(
            workspace_id=ws, name="pin-agent", owner_user_id=owner
        ),
    )
    assert (agent.workspace_id, agent.name) == (ws, "pin-agent")
    assert (agent.owner_user_id, agent.status) == (owner, "active")


@pytest.mark.parametrize("role", ["admin", "member"])
async def test_standard_erasure_precheck(rows: Rows, role: str) -> None:
    owner, other = await rows.user("own"), await rows.user("oth")
    ws = await rows.workspace(owner, plan="pro", members={other: role})
    answer = await _measured(
        rows,
        "erasure_precheck" if role == "admin" else "erasure_precheck_blocked",
        lambda db: AccountErasureService(db)._check_no_blocking_workspace_transfers(owner),
    )
    if role == "admin":
        assert answer is None
        return
    assert type(answer) is WorkspaceTransferRequiredError
    assert (answer.status_code, answer.error_code) == (409, "ERASURE-005")
    assert answer.details == {"workspace_id": str(ws), "member_count": 1}


async def test_standard_erasure_handover(rows: Rows) -> None:
    owner, other = await rows.user("own"), await rows.user("oth")
    ws = await rows.workspace(owner, plan="pro", members={other: "admin"})
    answer = await _measured(
        rows,
        "erasure_handover",
        lambda db: AccountErasureService(db)._handle_owned_workspaces(owner),
    )
    assert answer == {
        "transferred": [{"workspace_id": str(ws), "new_owner_user_id": other}],
        "sole_owner_workspaces": 0,
    }
