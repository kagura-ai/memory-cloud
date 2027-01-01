"""Membership, ownership, deletion and sharing on a workspace of a host profile (#3396).

- Standard workspace: the literal answer of each entry and the number of
  statements it runs, measured on a session of its own.
- Workspace of a host profile: what stays allowed, each entry that needs no
  check of its own included.
- Workspace of a host profile: each refused operation, for every caller that
  reaches it, on the free plan and on the highest one. Nothing is written and
  nothing is sent.
- Account erasure: a workspace of a host profile with another member is never
  handed on; the erasure stops with its existing answer.
- MCP ``register_agent`` and ``setup_connector`` through the tool dispatcher.

Every row is committed through sessions of its own and deleted by id
afterwards. A workspace of a host profile is always a row written directly.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.main import app
from api.routes import invitations as invitation_routes
from api.routes import observation_credentials as observation_routes
from api.routes import share_keys as share_key_routes
from auth.dependencies import (
    get_current_user,
    get_user_from_api_key_or_session,
    require_admin,
    require_session_auth,
)
from auth.host_profile_access import add_account_host_profile
from auth.share_keys import ShareKeyManager
from auth.system_admin_mode import build_operator_principal
from config.settings import get_settings
from db.base import get_db
from mcp_server.tools import execute_tool_call
from models.agent import Agent
from models.auth import (
    FORCE_TRANSFER_STATUS_PENDING,
    APIKey,
    AuditLog,
    Context,
    ContextMember,
    ShareKey,
    User,
    Workspace,
    WorkspaceInvitation,
    WorkspaceMember,
    WorkspaceOwnershipForceTransferRequest,
)
from models.erasure import (
    FAILURE_PREFIX_WORKSPACE_TRANSFER,
    REASON_USER_REQUEST_VIA_SUPPORT,
    STATUS_FAILED,
    ErasureRequest,
)
from models.management_grant import ManagementGrant
from models.observation_credential import ObservationCredential
from models.operation_history import OperationHistory
from models.resource import ResourceToken, WorkspaceConnector
from models.schemas import WorkspaceInvitationCreate
from services.account_erasure_service import AccountErasureService
from services.agent_registry_service import AgentRegistryService
from services.connector_provisioning import ConnectorProvisioningService
from services.invitation_service import InvitationService
from services.resource_lookup import upsert_resource
from services.resource_token_policy import authorize_resource_token_mint
from services.workspace_ownership_service import OwnershipTransferResult, WorkspaceOwnershipService
from services.workspace_service import WorkspaceService
from tests.auth._host_profiles import SECOND, use_profiles
from tests.integration._kind_checks import KIND_READ, kind_reads
from tests.integration._slot_world import SlotWorld, StatementRecorder, slot_mode
from utils.exceptions import (
    FeatureNotAvailableError,
    HostProfileAccessRefusedError,
    NotFoundException,
    ValidationError,
    WorkspaceKindRestrictedError,
    WorkspaceSlotTransferRefusedError,
    WorkspaceTransferRequiredError,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

# Statements one call runs on a standard workspace, measured on a fresh session.
EXPECTED_STATEMENTS: dict[str, int] = {
    "add_member": 9,
    "add_member_free": 2,
    "member_role_change": 5,
    "workspace_delete": 7,
    "invitation_create_route": 14,
    "invitation_create_route_free": 3,
    "invitation_create": 6,
    "invitation_accept": 13,
    "invitation_accept_free": 2,
    "ownership_transfer": 9,
    "ownership_force": 11,
    "ownership_initiate": 5,
    "ownership_approve": 14,
    "share_key_create": 11,
    "resource_token_mint": 7,
    "resource_token_mint_unknown": 2,
    "resource_token_mint_free": 5,
    "connector_create": 35,
    "connector_create_free": 1,
    "agent_register": 4,
    "erasure_precheck": 2,
    "erasure_precheck_blocked": 2,
    "erasure_handover": 8,
}
# How many of them are the read of the workspace kind.
EXPECTED_KIND_READS: dict[str, int] = dict.fromkeys(EXPECTED_STATEMENTS, 0) | {
    "share_key_create": 1,
    "resource_token_mint": 1,
    "resource_token_mint_unknown": 1,
    "resource_token_mint_free": 1,
    "agent_register": 1,
}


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


def _owner_key(user_id: str, workspace_id: UUID) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "email": f"{user_id}@example.com",
        "current_workspace_id": workspace_id,
        "api_key_workspace_id": workspace_id,
        "api_key_prefix": "kagura_test",
    }


def _admin(user_id: str) -> dict[str, Any]:
    return {"user_id": user_id, "email": f"{user_id}@example.com", "role": "admin"}


def _operator(rows: Rows) -> dict[str, Any]:
    """Service authentication: an acting administrator without an account."""
    principal = build_operator_principal(f"ops-{uuid4().hex[:8]}@example.com")
    rows.operators.append(principal["user_id"])
    return principal


@asynccontextmanager
async def _http(
    maker: async_sessionmaker[AsyncSession], principals: dict[Any, dict[str, Any]]
) -> AsyncIterator[httpx.AsyncClient]:
    """The app with ``principals`` answering the named dependencies.

    Each request has a session of its own that commits on success and rolls
    back on an exception, as ``db.base.get_db`` does.
    """

    async def _db() -> AsyncIterator[AsyncSession]:
        async with maker() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    app.dependency_overrides[get_db] = _db
    for dependency, principal in principals.items():
        app.dependency_overrides[dependency] = lambda principal=principal: principal
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


async def _snapshot(
    maker: async_sessionmaker[AsyncSession], workspace_id: UUID, user_ids: list[str]
) -> dict[str, Any]:
    """Everything the entries of this file write, for ``==`` before and after a call."""
    contexts = select(Context.id).where(Context.workspace_id == workspace_id)
    counted: dict[str, tuple[Any, Any]] = {
        "share_keys": (ShareKey, ShareKey.context_id.in_(contexts)),
        "resource_tokens": (ResourceToken, ResourceToken.workspace_id == workspace_id),
        "connectors": (WorkspaceConnector, WorkspaceConnector.workspace_id == workspace_id),
        "agents": (Agent, Agent.workspace_id == workspace_id),
        "contexts": (Context, Context.workspace_id == workspace_id),
        "context_members": (ContextMember, ContextMember.context_id.in_(contexts)),
        "api_keys": (APIKey, APIKey.user_id.in_(user_ids)),
        "history": (OperationHistory, OperationHistory.workspace_id == workspace_id),
        "management_grants": (ManagementGrant, ManagementGrant.workspace_id == workspace_id),
        "observation_credentials": (
            ObservationCredential,
            ObservationCredential.workspace_id == workspace_id,
        ),
    }
    requests = WorkspaceOwnershipForceTransferRequest
    async with maker() as db:
        found: dict[str, Any] = {
            name: await db.scalar(select(func.count()).select_from(model).where(condition))
            for name, (model, condition) in counted.items()
        }
        found["workspace"] = (
            await db.execute(
                select(
                    Workspace.owner_user_id,
                    Workspace.ownership_epoch,
                    Workspace.deleted_at,
                    Workspace.plan_name,
                    Workspace.name,
                    Workspace.updated_at,
                ).where(Workspace.id == workspace_id)
            )
        ).one_or_none()
        members = await db.execute(
            select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id)
        )
        found["members"] = {m.user_id: (m.role, m.allowed_context_ids) for m in members.scalars()}
        invitations = await db.execute(
            select(WorkspaceInvitation).where(WorkspaceInvitation.workspace_id == workspace_id)
        )
        found["invitations"] = {
            i.token: (i.accepted_at, i.accepted_by) for i in invitations.scalars()
        }
        pending = await db.execute(select(requests).where(requests.workspace_id == workspace_id))
        found["transfer_requests"] = {r.id: r.status for r in pending.scalars()}
        audits = await db.execute(select(AuditLog.id).where(AuditLog.user_id.in_(user_ids)))
        found["audit_rows"] = set(audits.scalars())
        users = await db.execute(
            select(User.user_id, User.current_workspace_id).where(User.user_id.in_(user_ids))
        )
        found["current_workspaces"] = {row.user_id: row.current_workspace_id for row in users}
    return found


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


# ---------------------------------------------------------------------------
# A workspace of a host profile: what stays allowed
# ---------------------------------------------------------------------------


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The security notices of the key routes."""
    from api.routes import api_keys, member_credentials

    scheduled = MagicMock()
    monkeypatch.setattr(api_keys, "schedule_security_notification", scheduled)
    monkeypatch.setattr(member_credentials, "schedule_security_notification", scheduled)
    return scheduled


async def _profile_workspace(rows: Rows, **columns: Any) -> tuple[str, UUID, UUID]:
    """(owner, workspace of a host profile, its private context)."""
    owner = await rows.user("own")
    ws = await rows.workspace(owner, profile="second", **columns)
    return owner, ws, await rows.context(ws, owner)


#: The default host answers the owner like an account that is no member (#3423).
NO_ACCESS = {"error": "AUTH-101", "message": "Insufficient permissions", "details": {}}


def _current_user(module: str, user_id: str, workspace_id: UUID) -> Any:
    """Routes that read the session themselves."""
    return patch(
        f"api.routes.{module}.get_current_user",
        AsyncMock(return_value=_session(user_id, workspace_id)),
    )


async def test_profile_rename_and_switch_are_refused_on_the_default_host(rows: Rows) -> None:
    owner, ws, _ = await _profile_workspace(rows)
    before = await _snapshot(rows.maker, ws, [owner])
    with _current_user("workspaces", owner, ws):
        async with _http(rows.maker, {}) as client:
            renamed = await client.put(f"/api/v1/workspaces/{ws}", json={"name": "renamed"})
            switched = await client.put(f"/api/v1/workspaces/{ws}/switch")
    for response in (renamed, switched):
        assert (response.status_code, response.json()) == (403, NO_ACCESS)
    assert await _snapshot(rows.maker, ws, [owner]) == before


async def test_profile_owner_issues_a_global_key_only(
    rows: Rows, notices: MagicMock, fernet_api_key_secret: str
) -> None:
    owner, ws, _ = await _profile_workspace(rows)
    principals = {
        require_session_auth: _session(owner, ws),
        get_user_from_api_key_or_session: _session(owner, ws),
    }
    async with _http(rows.maker, principals) as client:
        key = await client.post("/api/v1/config/api-keys", json={"name": "global"})
        assert key.status_code == 201, key.text
        assert (await _snapshot(rows.maker, ws, [owner]))["api_keys"] == 1
        credential = await client.post(
            f"/api/v1/workspaces/{ws}/members/{owner}/credentials/api-keys",
            json={"name": "scoped"},
        )
    assert (credential.status_code, credential.json()) == (403, NO_ACCESS)
    assert (await _snapshot(rows.maker, ws, [owner]))["api_keys"] == 1


async def test_profile_owner_key_mints_for_nobody(rows: Rows, notices: MagicMock) -> None:
    owner, ws, _ = await _profile_workspace(rows)
    stranger = await rows.user("str")
    before = await _snapshot(rows.maker, ws, [owner, stranger])
    body = {"name": "service", "expires_days": 30}
    async with _http(
        rows.maker, {get_user_from_api_key_or_session: _owner_key(owner, ws)}
    ) as client:
        path = f"/api/v1/workspaces/{ws}/members/{{}}/credentials/api-keys"
        own = await client.post(path.format(owner), json=body)
        others = await client.post(path.format(stranger), json=body)
    for response in (own, others):
        assert (response.status_code, response.json()) == (403, NO_ACCESS)
    assert await _snapshot(rows.maker, ws, [owner, stranger]) == before


async def test_profile_context_binds_no_public_key(rows: Rows, notices: MagicMock) -> None:
    owner, ws, context_id = await _profile_workspace(rows)
    before = await _snapshot(rows.maker, ws, [owner])
    async with _http(rows.maker, {get_user_from_api_key_or_session: _session(owner, ws)}) as client:
        response = await client.post(
            f"/api/v1/workspaces/{ws}/members/{owner}/credentials/api-keys",
            json={"name": "public", "bound_context_id": str(context_id)},
        )
    assert (response.status_code, response.json()) == (403, NO_ACCESS)
    assert await _snapshot(rows.maker, ws, [owner]) == before


async def test_profile_context_takes_no_member(rows: Rows) -> None:
    owner, ws, context_id = await _profile_workspace(rows)
    other = await rows.user("oth")
    before = await _snapshot(rows.maker, ws, [owner, other])
    with _current_user("contexts", owner, ws):
        async with _http(rows.maker, {}) as client:
            response = await client.post(
                f"/api/v1/contexts/{context_id}/members",
                json={"user_id": other, "role": "viewer"},
            )
    assert (response.status_code, response.json()["message"]) == (
        400,
        "Cannot add members to a private context. Change to Shared first.",
    )
    assert await _snapshot(rows.maker, ws, [owner, other]) == before


async def test_profile_owner_issues_no_observation_credential_over_rest(rows: Rows) -> None:
    owner, ws, _ = await _profile_workspace(rows)
    path = "/api/v1/observation-credentials"
    before = await _snapshot(rows.maker, ws, [owner])
    for principal in (_session(owner, ws), _owner_key(owner, ws)):
        async with _http(rows.maker, {get_user_from_api_key_or_session: principal}) as client:
            issued = await client.post(path, json={"name": "dash"})
            unknown = await client.post(
                path, json={"name": "dash", "scope": "resource", "resource_id": "products"}
            )
        for response in (issued, unknown):
            assert (response.status_code, response.json()) == (403, NO_ACCESS)
        assert await _snapshot(rows.maker, ws, [owner]) == before

    # The function itself has no condition on the kind: the check before it has.
    async with rows.maker() as db:
        with StatementRecorder(rows.engine) as recorder:
            answer = await observation_routes.create_observation_credential(
                body=observation_routes.ObservationCredentialCreate(name="dash"),
                owner=(owner, ws),
                db=db,
            )
    assert (answer.scope, answer.created_by, answer.status) == ("workspace", owner, "active")
    assert kind_reads(recorder) == []


async def test_profile_workspace_has_no_resource_to_delegate(rows: Rows) -> None:
    owner, ws, context_id = await _profile_workspace(rows)
    before = await _snapshot(rows.maker, ws, [owner])
    async with _http(rows.maker, {get_user_from_api_key_or_session: _session(owner, ws)}) as client:
        response = await client.post(
            "/api/v1/resource-management-grants",
            json={
                "resource_pk": str(uuid4()),
                "endpoint_id": str(uuid4()),
                "context_id": str(context_id),
                "operations": ["tokens:read"],
                "approved_fields": ["title"],
            },
        )
    assert (response.status_code, response.json()) == (403, NO_ACCESS)
    assert await _snapshot(rows.maker, ws, [owner]) == before


async def test_profile_member_removal(rows: Rows) -> None:
    owner, other = await rows.user("own"), await rows.user("oth")
    ws = await rows.workspace(owner, profile="second", members={other: "member"})
    async with rows.maker() as db:
        with pytest.raises(ValidationError, match="Cannot remove workspace owner"):
            await WorkspaceService(db).remove_member(ws, owner, actor_user_id=owner)
    async with rows.maker() as db:
        await WorkspaceService(db).remove_member(ws, other, actor_user_id=owner)
        await db.commit()
    after = await _snapshot(rows.maker, ws, [owner, other])
    assert after["members"] == {owner: ("owner", None)}


@pytest.mark.parametrize("caller", ["administrator", "service"])
async def test_profile_transfer_request_can_be_cancelled(rows: Rows, caller: str) -> None:
    owner, ws, _ = await _profile_workspace(rows)
    other, admin = await rows.user("oth"), await rows.user("adm")
    request_id = await rows.transfer_request(ws, other, admin)
    principal = _admin(admin) if caller == "administrator" else _operator(rows)
    async with _http(rows.maker, {require_admin: principal}) as client:
        response = await client.post(f"/api/v1/admin/force-transfer-requests/{request_id}/cancel")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"
    after = await _snapshot(rows.maker, ws, [owner])
    assert after["transfer_requests"] == {request_id: "cancelled"}


@pytest.fixture
def erased_points() -> Any:
    """The first step of an erasure: the subject's points in the vector store."""
    with patch(
        "services.vector_erasure.delete_subject_points", new=AsyncMock(return_value={})
    ) as erased:
        yield erased


async def _assert_gone(maker: async_sessionmaker[AsyncSession], workspace_id: UUID) -> None:
    async with maker() as db:
        for model, column in (
            (Workspace, Workspace.id),
            (WorkspaceMember, WorkspaceMember.workspace_id),
            (Context, Context.workspace_id),
        ):
            count = await db.scalar(
                select(func.count()).select_from(model).where(column == workspace_id)
            )
            assert count == 0, model.__tablename__


async def test_profile_workspace_goes_with_a_deleted_user(rows: Rows, vectors: AsyncMock) -> None:
    owner, ws, _ = await _profile_workspace(rows)
    admin = await rows.user("adm")
    async with _http(rows.maker, {require_admin: _admin(admin)}) as client:
        response = await client.request(
            "DELETE", f"/api/v1/admin/users/{owner}", json={"delete_workspaces": [str(ws)]}
        )
    assert response.status_code == 200, response.text
    assert [w["id"] for w in response.json()["purged_workspaces"]] == [str(ws)]
    await _assert_gone(rows.maker, ws)


async def test_profile_workspace_goes_with_an_erased_owner(
    connector_world: Any, rows: Rows, erased_points: AsyncMock
) -> None:
    owner = await connector_world.user("own")
    workspace = await connector_world.workspace(owner)
    workspace_id = workspace.id
    await connector_world.db.commit()
    async with rows.maker() as db:
        await db.execute(
            update(Workspace).where(Workspace.id == workspace_id).values(host_profile_id="second")
        )
        await db.commit()
    await rows.context(workspace_id, owner)
    await connector_world.erase(owner)
    await _assert_gone(rows.maker, workspace_id)
    async with rows.maker() as db:
        left = await db.scalar(
            select(func.count())
            .select_from(Workspace)
            .where(Workspace.host_profile_id == "second", Workspace.owner_user_id == owner)
        )
    assert left == 0


# ---------------------------------------------------------------------------
# A workspace of a host profile: what is refused
# ---------------------------------------------------------------------------


def _refusal(action: str) -> dict[str, Any]:
    return {
        "error": "WS-KIND-001",
        "message": "This operation is not available in a workspace of a host profile.",
        "details": {"reason": "workspace_kind", "action": action},
    }


@dataclass
class Target:
    """A workspace of a host profile and what the refused calls name."""

    rows: Rows
    ws: UUID
    context_id: UUID
    owner: str
    other: str  # the member, invitee or successor of the call
    initiator: str  # the administrator who filed the pending transfer request
    admin: str
    operator: dict[str, Any]
    token: str
    request_id: UUID | None

    def principals(self, caller: str) -> dict[Any, dict[str, Any]]:
        """The dependencies ``caller`` answers."""
        if caller == "administrator":
            return {require_admin: _admin(self.admin)}
        if caller == "service":
            return {require_admin: self.operator}
        if caller == "owner key":
            return {get_user_from_api_key_or_session: _owner_key(self.owner, self.ws)}
        user_id = self.owner if caller == "owner session" else self.other
        session = _session(user_id, self.ws)
        return dict.fromkeys(
            (get_user_from_api_key_or_session, require_session_auth, get_current_user), session
        )

    async def snapshot(self) -> dict[str, Any]:
        users = [self.owner, self.other, self.initiator, self.admin, self.operator["user_id"]]
        return await _snapshot(self.rows.maker, self.ws, users)


@pytest_asyncio.fixture(loop_scope="session")
async def target(rows: Rows) -> Callable[..., Awaitable[Target]]:
    async def _make(plan: str, *, member: str | None = None, pending: bool = False) -> Target:
        owner, other, initiator, admin = [
            await rows.user(name) for name in ("own", "oth", "ini", "adm")
        ]
        ws = await rows.workspace(
            owner,
            plan=plan,
            profile="second",
            current=True,
            members={other: member} if member else None,
        )
        return Target(
            rows=rows,
            ws=ws,
            context_id=await rows.context(ws, owner),
            owner=owner,
            other=other,
            initiator=initiator,
            admin=admin,
            operator=_operator(rows),
            token=await rows.invitation(ws, owner),
            request_id=await rows.transfer_request(ws, other, initiator) if pending else None,
        )

    return _make


@pytest.fixture
def sent(mail: AsyncMock, collection: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Everything a passing call would send or create outside the database."""
    from api.routes import admin, workspaces

    new_owner, displaced_owner = AsyncMock(), AsyncMock()
    monkeypatch.setattr(workspaces, "_notify_new_owner_best_effort", new_owner)
    monkeypatch.setattr(admin, "_notify_force_transfer_best_effort", displaced_owner)
    return [mail.send_workspace_invitation, collection, new_owner, displaced_owner]


@dataclass(frozen=True)
class RestCase:
    action: str
    caller: str
    method: str
    path: str  # formatted with the Target's fields
    body: dict[str, Any] | None = None
    member: str | None = None  # the other user's role in the workspace
    pending: bool = False  # a pending forced transfer request exists
    dual_control: bool = False

    @property
    def answer(self) -> tuple[int, dict[str, Any]]:
        """An owner fails the access check, which comes first (#3423); a share
        key finds its context by id, and no profile is listed here."""
        if self.caller in OWNER and self.action != "share_key_create":
            return 403, NO_ACCESS
        return 409, _refusal(self.action)

    def __str__(self) -> str:
        suffix = "-dual_control" if self.dual_control else ""
        return f"{self.method} {self.path}-{self.caller}{suffix}"


def _filled(value: Any, target: Target) -> Any:
    return value.format(**vars(target)) if isinstance(value, str) else value


def _for_each(callers: tuple[str, ...], *case: Any, **options: Any) -> list[RestCase]:
    action, method, path, *body = case
    return [RestCase(action, caller, method, path, *body, **options) for caller in callers]


OWNER = ("owner session", "owner key")
ADMINS = ("administrator", "service")
MEMBERS = "/api/v1/workspaces/{ws}/members"
FORCE_TRANSFER = "/api/v1/admin/workspaces/{ws}/force-transfer-ownership"
FORCED = {"target_user_id": "{other}", "reason": "owner unavailable"}

REST_CASES: list[RestCase] = [
    *_for_each(OWNER, "member_add", "POST", MEMBERS, {"user_id": "{other}", "role": "member"}),
    *_for_each(
        OWNER,
        "invitation_create",
        "POST",
        "/api/v1/workspaces/{ws}/invitations",
        {"email": "invitee@example.org", "role": "admin"},
    ),
    *_for_each(
        ("other session",),
        "invitation_accept",
        "POST",
        "/api/v1/invitations/accept",
        {"token": "{token}"},
    ),
    *_for_each(
        OWNER,
        "member_role_change",
        "PUT",
        MEMBERS + "/{other}",
        {"role": "admin"},
        member="member",
    ),
    *_for_each(
        ("owner session",),
        "ownership_transfer",
        "POST",
        "/api/v1/workspaces/{ws}/transfer-ownership",
        {"target_user_id": "{other}"},
        member="admin",
    ),
    *_for_each(ADMINS, "ownership_transfer", "POST", FORCE_TRANSFER, FORCED),
    *_for_each(ADMINS, "ownership_transfer", "POST", FORCE_TRANSFER, FORCED, dual_control=True),
    *_for_each(
        ADMINS,
        "ownership_transfer",
        "POST",
        "/api/v1/admin/force-transfer-requests/{request_id}/approve",
        pending=True,
    ),
    *_for_each(("owner session",), "workspace_delete", "DELETE", "/api/v1/workspaces/{ws}"),
    *_for_each(
        ("owner session",),
        "share_key_create",
        "POST",
        "/api/v1/config/share-keys",
        {"name": "k", "context_id": "{context_id}"},
    ),
    *_for_each(
        OWNER,
        "resource_token_create",
        "POST",
        "/api/v1/resource-tokens",
        {"resource_id": "products"},
    ),
    *_for_each(
        OWNER,
        "connector_create",
        "POST",
        "/api/v1/workspace-connectors",
        {
            "connector_type": "slack",
            "resource_id": "slack_team",
            "auto_create_context_name": "slack-team",
        },
    ),
    *_for_each(OWNER, "agent_register", "POST", "/api/v1/agents", {"name": "ci-bot"}),
]


@pytest.mark.parametrize("plan", ["free", "promax"])
@pytest.mark.parametrize("case", REST_CASES, ids=str)
async def test_profile_refusal_over_rest(
    target: Callable[..., Awaitable[Target]],
    sent: list[AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    case: RestCase,
    plan: str,
) -> None:
    made = await target(plan, member=case.member, pending=case.pending)
    monkeypatch.setattr(get_settings(), "require_dual_control_force_transfer", case.dual_control)
    monkeypatch.setattr(
        "api.routes.workspaces.get_current_user",
        AsyncMock(return_value=_session(made.owner, made.ws)),
    )
    body = {name: _filled(value, made) for name, value in case.body.items()} if case.body else None
    before = await made.snapshot()
    async with _http(made.rows.maker, made.principals(case.caller)) as client:
        response = await client.request(case.method, _filled(case.path, made), json=body)
    assert (response.status_code, response.json()) == case.answer
    assert await made.snapshot() == before
    for call in sent:
        call.assert_not_awaited()


async def test_a_share_key_finds_no_context_while_a_profile_is_listed(
    target: Callable[..., Awaitable[Target]], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_profiles(monkeypatch, replace(SECOND, enabled=False))
    made = await target("free")
    before = await made.snapshot()
    async with _http(made.rows.maker, made.principals("owner session")) as client:
        response = await client.post(
            "/api/v1/config/share-keys", json={"name": "k", "context_id": str(made.context_id)}
        )
    assert response.status_code == 404, response.text
    assert await made.snapshot() == before


Call = Callable[[AsyncSession, Target], Awaitable[Any]]


@dataclass(frozen=True)
class DirectCase:
    action: str
    call: Call
    member: str | None = None
    by_id: bool = False  # the check reads the kind by id and is the last statement
    only_the_read: bool = False  # and the first one


async def _direct_refusal(db: AsyncSession, made: Target, call: Call, action: str) -> list[str]:
    """The statements of ``call``, which is refused and writes nothing."""
    before = await made.snapshot()
    with StatementRecorder(made.rows.engine) as recorder:
        with pytest.raises(WorkspaceKindRestrictedError) as refused:
            await call(db, made)
    await db.rollback()
    error = refused.value
    assert (error.status_code, error.error_code) == (409, "WS-KIND-001")
    assert error.message == WorkspaceKindRestrictedError.MESSAGE
    assert error.details == {"reason": "workspace_kind", "action": action}
    writes = ("INSERT", "UPDATE", "DELETE")
    assert [s for s in recorder.statements if s.startswith(writes)] == []
    assert await made.snapshot() == before
    return recorder.statements


DIRECT_CASES: dict[str, DirectCase] = {
    "add_member": DirectCase(
        "member_add",
        lambda db, t: WorkspaceService(db).add_member(t.ws, t.other, "member", invited_by=t.owner),
    ),
    "create_invitation": DirectCase(
        "invitation_create",
        lambda db, t: InvitationService(db).create_invitation(
            t.ws, invited_by=t.owner, role="admin", email="invitee@example.org"
        ),
    ),
    "accept_invitation": DirectCase(
        "invitation_accept",
        lambda db, t: InvitationService(db).accept_invitation(
            token=t.token, user_id=t.other, user_email=f"{t.other}@example.com"
        ),
    ),
    "update_member_role": DirectCase(
        "member_role_change",
        lambda db, t: WorkspaceService(db).update_member_role(
            t.ws, t.other, "admin", actor_user_id=t.owner
        ),
        member="member",
    ),
    "delete_workspace": DirectCase(
        "workspace_delete",
        lambda db, t: WorkspaceService(db).delete_workspace(t.ws, deleted_by=t.owner),
    ),
    "create_share_key": DirectCase(
        "share_key_create",
        lambda db, t: share_key_routes.create_share_key(
            data=share_key_routes.ShareKeyCreate(name="k", context_id=t.context_id, ttl_days=None),
            user=_session(t.owner, t.ws),
            manager=ShareKeyManager(db),
            db=db,
        ),
        by_id=True,
    ),
    "authorize_resource_token_mint": DirectCase(
        "resource_token_create",
        lambda db, t: authorize_resource_token_mint(db, t.ws, "products"),
        by_id=True,
        only_the_read=True,
    ),
    "provision_connector": DirectCase(
        "connector_create",
        lambda db, t: ConnectorProvisioningService(db).provision_connector(
            workspace_id=t.ws,
            user_id=t.owner,
            connector_type="slack",
            resource_id="slack_team",
            auto_create_context_name="slack-team",
        ),
    ),
    "create_agent": DirectCase(
        "agent_register",
        lambda db, t: AgentRegistryService(db).create_agent(
            workspace_id=t.ws, name="ci-bot", owner_user_id=t.owner
        ),
        by_id=True,
        only_the_read=True,
    ),
}


@pytest.mark.parametrize("plan", ["free", "promax"])
@pytest.mark.parametrize("name", DIRECT_CASES)
async def test_profile_refusal_by_the_service(
    target: Callable[..., Awaitable[Target]], sent: list[AsyncMock], name: str, plan: str
) -> None:
    case = DIRECT_CASES[name]
    made = await target(plan, member=case.member)
    async with made.rows.maker() as db:
        statements = await _direct_refusal(db, made, case.call, case.action)
    if case.by_id:
        assert statements[-1] == KIND_READ
        assert not case.only_the_read or statements == [KIND_READ]
        # No lock was taken: a share key stops before the turn guard.
        assert not any("FOR UPDATE" in statement for statement in statements)
    else:
        assert " FROM workspaces WHERE " in statements[-1]
        assert KIND_READ not in statements
    for call in sent:
        call.assert_not_awaited()


async def test_the_answers_of_an_acceptance_come_in_order(
    target: Callable[..., Awaitable[Target]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Profile access, then the token and its address, then the workspace's kind."""
    use_profiles(monkeypatch, SECOND)
    made = await target("promax")
    addressed = await made.rows.invitation(made.ws, made.owner, email="someone@example.org")

    async def _accept(user_id: str, token: str) -> tuple[Any, list[str]]:
        async with made.rows.maker() as db:
            with StatementRecorder(made.rows.engine) as recorder:
                with pytest.raises(Exception) as refused:  # noqa: PT011 - the type is asserted
                    await InvitationService(db).accept_invitation(
                        token=token, user_id=user_id, user_email=f"{user_id}@example.com"
                    )
        return refused.value, recorder.statements

    async with made.rows.maker() as db:
        assert await add_account_host_profile(db, made.initiator, "second", via="signup")
        await db.commit()
    before = await made.snapshot()

    # An account without access to the default profile: nothing about the token is read.
    for token in (made.token, "unknown-" + "t" * 24):
        error, statements = await _accept(made.initiator, token)
        assert type(error) is HostProfileAccessRefusedError
        assert not any("workspace_invitations" in s for s in statements)

    error, _ = await _accept(made.other, "unknown-" + "t" * 24)
    assert type(error) is NotFoundException
    error, _ = await _accept(made.other, addressed)
    assert type(error) is ValidationError
    error, statements = await _accept(made.other, made.token)
    assert type(error) is WorkspaceKindRestrictedError
    assert "FROM workspace_invitations" in statements[-2]
    assert " FROM workspaces " in statements[-1] and statements[-1].endswith("FOR UPDATE")
    assert await made.snapshot() == before


async def test_a_refused_transfer_asks_nothing_about_the_recipients_slots(
    target: Callable[..., Awaitable[Target]],
) -> None:
    """The recipient owns as many workspaces as their allowance: the kind answers first."""
    made = await target("free", member="admin")
    await made.rows.workspace(made.other)
    standard = await made.rows.workspace(made.owner, members={made.other: "admin"})

    async def _transfer(db: AsyncSession, workspace_id: UUID) -> Any:
        return await WorkspaceOwnershipService(db).transfer_ownership(
            workspace_id=workspace_id,
            current_owner_id=made.owner,
            target_user_id=made.other,
            performed_by_email=f"{made.owner}@example.com",
        )

    before = await made.snapshot()
    with slot_mode("enforce"):
        async with made.rows.maker() as db:
            with pytest.raises(WorkspaceSlotTransferRefusedError):
                await _transfer(db, standard)
        async with made.rows.maker() as db:
            with StatementRecorder(made.rows.engine) as recorder:
                with pytest.raises(WorkspaceKindRestrictedError) as refused:
                    await _transfer(db, made.ws)
    assert refused.value.details["action"] == "ownership_transfer"
    assert recorder.advisory_locks() == []
    assert recorder.touching_slot_tables() == []
    assert await made.snapshot() == before


@pytest.mark.parametrize("plan", ["free", "promax"])
@pytest.mark.parametrize("caller", ["administrator", "service"])
async def test_a_user_deletion_hands_no_workspace_on_when_one_is_refused(
    rows: Rows, vectors: AsyncMock, caller: str, plan: str
) -> None:
    """Workspaces are handed on in id order: the standard one goes first and
    comes back with the rollback."""
    owner, other, admin = [await rows.user(name) for name in ("own", "oth", "adm")]
    pair = [await rows.workspace(owner, plan=plan, members={other: "admin"}) for _ in range(2)]
    standard, profile = sorted(pair)
    async with rows.maker() as db:
        await db.execute(
            update(Workspace).where(Workspace.id == profile).values(host_profile_id="second")
        )
        await db.commit()
    principal = _admin(admin) if caller == "administrator" else _operator(rows)
    users = [owner, other, principal["user_id"]]
    before = [await _snapshot(rows.maker, ws, users) for ws in (standard, profile)]
    with patch(
        "services.ownership_notifications.notify_new_owner_best_effort", new=AsyncMock()
    ) as notified:
        with StatementRecorder(rows.engine) as recorder:
            async with _http(rows.maker, {require_admin: principal}) as client:
                response = await client.request(
                    "DELETE",
                    f"/api/v1/admin/users/{owner}",
                    json={"workspace_transfers": {str(standard): other, str(profile): other}},
                )
    assert response.status_code == 409, response.text
    assert response.json() == _refusal("ownership_transfer")
    # The standard workspace was handed on in this transaction before the refusal.
    assert any(s.startswith("UPDATE workspaces SET owner_user_id") for s in recorder.statements)
    assert [await _snapshot(rows.maker, ws, users) for ws in (standard, profile)] == before
    async with rows.maker() as db:
        assert await db.scalar(select(User.user_id).where(User.user_id == owner)) == owner
    notified.assert_not_awaited()
    vectors.assert_not_awaited()


# ---------------------------------------------------------------------------
# Account erasure with another member in the workspace of a host profile
# ---------------------------------------------------------------------------


def _assert_transfer_required(error: Any, workspace_id: UUID) -> None:
    assert type(error) is WorkspaceTransferRequiredError
    assert (error.status_code, error.error_code) == (409, "ERASURE-005")
    assert error.details == {"workspace_id": str(workspace_id), "member_count": 1}


@pytest.mark.parametrize("role", ["admin", "member"])
@pytest.mark.parametrize(
    "entry", ["_check_no_blocking_workspace_transfers", "_handle_owned_workspaces"]
)
async def test_an_erasure_never_hands_a_profile_workspace_on(
    rows: Rows, entry: str, role: str
) -> None:
    owner, other = await rows.user("own"), await rows.user("oth")
    ws = await rows.workspace(owner, profile="second", members={other: role})
    async with rows.maker() as db:
        with StatementRecorder(rows.engine) as recorder:
            with pytest.raises(WorkspaceTransferRequiredError) as stopped:
                await getattr(AccountErasureService(db), entry)(owner)
        await db.rollback()
    _assert_transfer_required(stopped.value, ws)
    assert kind_reads(recorder) == []


async def test_a_stopped_erasure_hands_nothing_on(
    connector_world: Any, rows: Rows, erased_points: AsyncMock
) -> None:
    """The standard workspace comes first, in id order: its hand-over is undone."""
    owner, other = await connector_world.user("own"), await connector_world.user("oth")
    pair = [(await connector_world.workspace(owner, **{other: "admin"})).id for _ in range(2)]
    standard, profile = sorted(pair)
    await connector_world.db.commit()
    async with rows.maker() as db:
        await db.execute(
            update(Workspace).where(Workspace.id == profile).values(host_profile_id="second")
        )
        await db.commit()
    before = [await _snapshot(rows.maker, ws, [owner, other]) for ws in (standard, profile)]

    async with rows.maker() as db:
        with StatementRecorder(rows.engine) as recorder:
            with pytest.raises(WorkspaceTransferRequiredError) as stopped:
                await AccountErasureService(db).admin_force_erase(
                    target_user_id=owner,
                    initiator_user_id="admin-runner",
                    reason_code=REASON_USER_REQUEST_VIA_SUPPORT,
                    reason_detail="integration test",
                )
    _assert_transfer_required(stopped.value, profile)
    assert kind_reads(recorder) == []

    async with rows.maker() as db:
        request = (
            await db.execute(select(ErasureRequest).where(ErasureRequest.user_id == owner))
        ).scalar_one()
        assert await db.scalar(select(User.user_id).where(User.user_id == owner)) == owner
    assert request.status == STATUS_FAILED
    assert request.failure_reason == (
        f"{FAILURE_PREFIX_WORKSPACE_TRANSFER}workspace_id={profile} member_count=1. "
        "Promote another member to admin (or remove members), then create a new erasure request."
    )
    after = [await _snapshot(rows.maker, ws, [owner, other]) for ws in (standard, profile)]
    for state in (*before, *after):
        state.pop("audit_rows")  # the request itself is recorded
    assert after == before
    for state in after:
        assert state["workspace"].owner_user_id == owner
        assert state["members"] == {owner: ("owner", None), other: ("admin", None)}


# ------------------------------------------------ MCP, through the dispatcher


@pytest.mark.parametrize("plan", ["free", "promax"])
@pytest.mark.parametrize(
    ("tool", "arguments", "action"),
    [
        ("register_agent", {"name": "ci-bot"}, "agent_register"),
        (
            "setup_connector",
            {"connector_type": "slack", "resource_id": "slack-general"},
            "connector_create",
        ),
    ],
)
async def test_profile_refusal_of_an_mcp_tool(
    target: Callable[..., Awaitable[Target]],
    rows: Rows,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    action: str,
    plan: str,
) -> None:
    """The whole call: dispatcher, handler and service, on the committed rows."""
    made = await target(plan)

    async def own_db() -> AsyncIterator[AsyncSession]:
        async with rows.maker() as db:
            yield db

    monkeypatch.setattr("db.base.get_db", own_db)
    # The usage row is committed and names no workspace: nothing would delete it.
    monkeypatch.setattr("mcp_server.tools.resource._log_tool_usage", AsyncMock())
    before = await made.snapshot()
    reply = await execute_tool_call(tool, arguments, made.owner, made.ws)
    answer = json.loads(reply[0].text)
    assert answer == {
        "status": "error",
        "error": "conflict",
        "message": "This operation is not available in a workspace of a host profile.",
        "help": "A workspace of a host profile does not allow this. "
        "Repeating the call gives the same answer.",
        "reason": "workspace_kind",
        "action": action,
    }
    assert await made.snapshot() == before
