"""Operator and billing operations by workspace kind, on PostgreSQL (#3394).

The answer and the number of statements of each operation on a standard
workspace, next to the refusal on a workspace of a host profile. The profile
row is written directly; no code path creates one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.main import memory_cloud_exception_handler
from api.routes import billing_handoff, internal_integrations
from api.routes.admin_plans import (
    AdminUpdateEligibleOnGrantRequest,
    AdminUpdatePlanRequest,
    UpdateAddonRequest,
    UpdateSpendCapRequest,
    update_workspace_eligible_on_grant,
    update_workspace_plan,
    update_workspace_quotas,
    update_workspace_spend_cap,
)
from api.routes.billing_handoff import BillingHandoffRequest, mint_billing_handoff
from api.routes.internal_billing import (
    BillingPlanPush,
    CapacityLockNoticeRequest,
    send_capacity_lock_notice,
    set_workspace_plan_from_billing,
)
from auth.system_admin_mode import build_operator_principal
from config.settings import get_settings
from db.base import get_db
from models.auth import AuditLog, Context, PlanChange, Workspace
from models.integration_entitlement import (
    WorkspaceIntegrationEvent,
    WorkspaceIntegrationLicense,
    WorkspaceIntegrationState,
)
from models.integration_entitlement_schemas import IntegrationEntitlementPush
from models.resource import WorkspaceAddon
from models.sync_installation import SyncAuthorization
from models.workspace_billing_schemas import BILLING_V1_ADDON_KEYS, WorkspaceBillingPush
from services import integration_entitlements, sync_setup_handoff
from tests.auth._billing_handoff_helpers import ed25519_keypair, token_payload
from tests.integration import sync_installation_fixtures as fixtures
from tests.integration import test_sync_setup_handoff_db as handoff
from tests.integration._kind_checks import (
    KIND_READ,
    KindWorld,
    kind_reads,
    kind_world,  # noqa: F401
)
from tests.integration._slot_world import SlotWorld, StatementRecorder, slot_mode
from tests.integration.sync_installation_fixtures import approval_body, change, http
from tests.integration.test_integration_entitlements_db import NOW, snapshot
from utils.exceptions import (
    ActingAdminGoneError,
    AuthorizationError,
    MemoryCloudException,
    NotFoundException,
    WorkspaceKindRestrictedError,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

# The feed control fixture (owner, roles, tokens) with the set-up signing keys.
store = fixtures.store
signed_setup = handoff.setup

ADMIN_ID = "kind-admin"
BILLING_TOKEN = "kind-billing-token"
CALLERS: dict[str, dict[str, Any]] = {
    "session": {"user_id": ADMIN_ID, "email": "admin@example.com", "role": "admin"},
    "service": build_operator_principal("ops@example.org"),
}


@pytest_asyncio.fixture(loop_scope="session")
async def setup(signed_setup) -> AsyncIterator[Any]:
    """The set-up fixture, with the audit rows of its callers deleted afterwards."""
    yield signed_setup
    async with signed_setup.factory() as db:
        users = list(signed_setup.users.values())
        await db.execute(delete(AuditLog).where(AuditLog.user_id.in_(users)))
        await db.commit()


@pytest_asyncio.fixture(autouse=True)
async def _acting_admin_account(acting_accounts) -> None:
    """The session administrator is a real account; a service caller has none."""
    await acting_accounts(ADMIN_ID)


# --- what a refusal leaves behind ------------------------------------------------------

# Tables an operation of this file writes, by their workspace column.
WRITTEN = (
    PlanChange,
    WorkspaceAddon,
    WorkspaceIntegrationState,
    WorkspaceIntegrationEvent,
    WorkspaceIntegrationLicense,
    SyncAuthorization,
)
NOTHING_WRITTEN = {model.__tablename__: 0 for model in WRITTEN}


async def _stored(
    maker: async_sessionmaker[AsyncSession], wid: UUID, *actors: str
) -> dict[str, Any]:
    """Every column of the workspace and its contexts, the row counts of
    ``WRITTEN`` and the audit rows of ``actors``."""
    async with maker() as db:
        return {
            "workspace": dict(
                (await db.execute(select(Workspace.__table__).where(Workspace.id == wid)))
                .mappings()
                .one()
            ),
            "contexts": [
                dict(row)
                for row in (
                    await db.execute(
                        select(Context.__table__)
                        .where(Context.workspace_id == wid)
                        .order_by(Context.id)
                    )
                ).mappings()
            ],
            "written": {
                model.__tablename__: await db.scalar(
                    select(func.count()).select_from(model).where(model.workspace_id == wid)
                )
                for model in WRITTEN
            },
            "audit": await db.scalar(
                select(func.count()).select_from(AuditLog).where(AuditLog.user_id.in_(actors))
            ),
        }


async def _assert_unlocked(maker: async_sessionmaker[AsyncSession], wid: UUID) -> None:
    """No transaction holds the workspace row: another session locks it at once."""
    async with maker() as other:
        stmt = select(Workspace.id).where(Workspace.id == wid).with_for_update(nowait=True)
        assert await other.scalar(stmt) == wid


def _assert_refused(exc: WorkspaceKindRestrictedError, action: str) -> None:
    assert (exc.status_code, exc.error_code) == (409, "WS-KIND-001")
    assert exc.details == {"reason": "workspace_kind", "action": action}


# --- operator routes ------------------------------------------------------------------


@dataclass(frozen=True)
class OperatorCase:
    """One operator route: the call, its standard answer and its statements."""

    call: Callable[[UUID, dict[str, Any], AsyncSession], Awaitable[Any]]
    answer: dict[str, Any]  # "{name}" stands for the workspace's name
    statements: dict[str, int]  # by caller
    action: str
    event: str  # logged after the change


OPERATOR: dict[str, OperatorCase] = {
    "plan": OperatorCase(
        call=lambda wid, caller, db: update_workspace_plan(
            wid, AdminUpdatePlanRequest(plan_name="pro", reason="comp"), caller, db
        ),
        answer={"message": "Plan changed from free to pro", "content_chunks_deactivated": []},
        statements={"session": 4, "service": 3},
        action="plan_change",
        event="admin_plan_changed",
    ),
    "eligibility": OperatorCase(
        call=lambda wid, caller, db: update_workspace_eligible_on_grant(
            wid, AdminUpdateEligibleOnGrantRequest(eligible_on_grant=True), caller, db
        ),
        answer={"message": "Permission set", "eligible_on_grant": True, "changed": True},
        statements={"session": 4, "service": 3},
        action="integration_eligibility_change",
        event="admin_eligible_on_grant_changed",
    ),
    "addon": OperatorCase(
        call=lambda wid, caller, db: update_workspace_quotas(
            wid, UpdateAddonRequest(addon_member_bonus=5), caller, db
        ),
        answer={"message": "Quota addons updated for workspace {name}", "warnings": []},
        statements={"session": 9, "service": 8},
        action="addon_grant",
        event="workspace_addon_updated",
    ),
    "spend_cap": OperatorCase(
        call=lambda wid, caller, db: update_workspace_spend_cap(
            wid, UpdateSpendCapRequest(embedding_daily_cap_usd=0.01), caller, db
        ),
        answer={"message": "Spend cap updated for workspace {name}"},
        statements={"session": 2, "service": 2},
        action="spend_cap_change",
        event="workspace_spend_cap_updated",
    ),
}


def _literal(answer: Any) -> dict[str, Any]:
    return answer if isinstance(answer, dict) else answer.model_dump()


@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("operation", OPERATOR)
async def test_an_operator_changes_a_standard_workspace(
    kind_world: KindWorld,  # noqa: F811
    async_engine,
    operation: str,
    caller: str,
) -> None:
    case = OPERATOR[operation]
    name = f"slots-{kind_world.standard.hex[:8]}"
    async with kind_world.maker() as db:
        with (
            StatementRecorder(async_engine) as recorder,
            structlog.testing.capture_logs() as logs,
        ):
            answer = await case.call(kind_world.standard, CALLERS[caller], db)
    expected = {k: v.format(name=name) if k == "message" else v for k, v in case.answer.items()}
    assert _literal(answer) == expected
    assert (len(recorder.statements), kind_reads(recorder)) == (case.statements[caller], [])
    assert case.event in [entry["event"] for entry in logs]


@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("operation", OPERATOR)
async def test_no_operator_changes_a_workspace_of_a_host_profile(
    kind_world: KindWorld,  # noqa: F811
    async_engine,
    operation: str,
    caller: str,
) -> None:
    case, wid = OPERATOR[operation], kind_world.profile
    before = await _stored(kind_world.maker, wid, CALLERS[caller]["user_id"])
    async with kind_world.maker() as db:
        with (
            slot_mode("enforce"),
            StatementRecorder(async_engine) as recorder,
            structlog.testing.capture_logs() as logs,
            pytest.raises(WorkspaceKindRestrictedError) as raised,
        ):
            await case.call(wid, CALLERS[caller], db)
        _assert_refused(raised.value, case.action)
        await _assert_unlocked(kind_world.maker, wid)
        assert await db.scalar(select(Workspace.id).where(Workspace.id == wid)) == wid
    assert kind_reads(recorder) == [] == recorder.touching_slot_tables()
    assert case.event not in [entry["event"] for entry in logs]
    after = await _stored(kind_world.maker, wid, CALLERS[caller]["user_id"])
    assert after == before
    assert after["written"] == NOTHING_WRITTEN


@pytest.mark.parametrize(
    ("operation", "refusal"),
    [
        ("plan", WorkspaceKindRestrictedError),
        ("eligibility", WorkspaceKindRestrictedError),
        ("addon", ActingAdminGoneError),
        ("spend_cap", WorkspaceKindRestrictedError),
    ],
)
async def test_an_administrator_whose_account_is_gone(
    kind_world: KindWorld,  # noqa: F811
    operation: str,
    refusal: type[MemoryCloudException],
) -> None:
    """The add-on route holds the caller's row before it loads the workspace."""
    gone = {**CALLERS["session"], "user_id": "kind-admin-gone"}
    async with kind_world.maker() as db:
        with pytest.raises(refusal):
            await OPERATOR[operation].call(kind_world.profile, gone, db)


async def test_the_kind_answers_before_the_plan_name_is_validated(
    kind_world: KindWorld,  # noqa: F811
) -> None:
    unknown = AdminUpdatePlanRequest.model_construct(plan_name="no-such-plan", reason=None)
    async with kind_world.maker() as db:
        with pytest.raises(WorkspaceKindRestrictedError):
            await update_workspace_plan(kind_world.profile, unknown, CALLERS["session"], db)


# --- plan push ------------------------------------------------------------------------


async def _push_plan(maker: async_sessionmaker[AsyncSession], wid: UUID, plan: str):
    async with maker() as db:
        return await set_workspace_plan_from_billing(
            workspace_id=str(wid), body=BillingPlanPush(plan_name=plan), _=None, db=db
        )


@pytest.mark.parametrize(("plan", "deleted", "statements"), [("pro", False, 3), ("free", True, 3)])
async def test_a_plan_push_to_a_standard_workspace(
    kind_world: KindWorld,  # noqa: F811
    slot_world: SlotWorld,
    async_engine,
    plan: str,
    deleted: bool,
    statements: int,
) -> None:
    if deleted:
        await slot_world.soft_delete(kind_world.standard)
    with StatementRecorder(async_engine) as recorder:
        answer = await _push_plan(kind_world.maker, kind_world.standard, plan)
    assert answer.model_dump() == {
        "workspace_id": str(kind_world.standard),
        "plan_name": plan,
        "addons": dict.fromkeys(BILLING_V1_ADDON_KEYS, 0),
        "entitlement_source": "external_billing",
        "status": None,
        "current_period_end": None,
        "applied": True,
    }
    assert (len(recorder.statements), kind_reads(recorder)) == (statements, [])


@pytest.mark.parametrize(("plan", "deleted"), [("pro", False), ("free", False), ("free", True)])
async def test_no_plan_push_to_a_workspace_of_a_host_profile(
    kind_world: KindWorld,  # noqa: F811
    slot_world: SlotWorld,
    async_engine,
    plan: str,
    deleted: bool,
) -> None:
    """``free`` for a soft-deleted workspace too, which a standard one accepts."""
    wid = kind_world.profile
    if deleted:
        await slot_world.soft_delete(wid)
    before = await _stored(kind_world.maker, wid, kind_world.owner)
    with (
        slot_mode("enforce"),
        StatementRecorder(async_engine) as recorder,
        structlog.testing.capture_logs() as logs,
        pytest.raises(WorkspaceKindRestrictedError) as raised,
    ):
        await _push_plan(kind_world.maker, wid, plan)
    _assert_refused(raised.value, "plan_change")
    # The locked load of the workspace, and nothing after it.
    assert len(recorder.statements) == 1
    assert recorder.statements[0].endswith("FOR UPDATE")
    assert "billing_plan_pushed" not in [entry["event"] for entry in logs]
    await _assert_unlocked(kind_world.maker, wid)
    after = await _stored(kind_world.maker, wid, kind_world.owner)
    assert after == before
    assert after["written"] == NOTHING_WRITTEN


async def test_a_paid_plan_push_to_a_deleted_workspace_of_a_host_profile_is_not_found(
    kind_world: KindWorld,  # noqa: F811
    slot_world: SlotWorld,
) -> None:
    await slot_world.soft_delete(kind_world.profile)
    with pytest.raises(NotFoundException):
        await _push_plan(kind_world.maker, kind_world.profile, "pro")


# --- entitlement and billing snapshots ------------------------------------------------


@pytest.fixture
def billing_app(kind_world: KindWorld, monkeypatch) -> FastAPI:  # noqa: F811
    """The internal routes with the application's own exception handler."""
    monkeypatch.setattr(get_settings(), "billing_service_token", BILLING_TOKEN)
    monkeypatch.setattr(integration_entitlements, "utcnow", lambda: NOW)
    app = FastAPI()
    app.include_router(internal_integrations.router)
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)

    async def sessions() -> AsyncIterator[AsyncSession]:
        async with kind_world.maker() as db:
            yield db

    app.dependency_overrides[get_db] = sessions
    return app


def _billing_snapshot(plan: str = "pro") -> dict[str, Any]:
    return {
        **snapshot(1, services=[]),
        "contract_version": "workspace-billing-snapshot-v1",
        "plan": {"plan_name": plan, "addons": dict.fromkeys(BILLING_V1_ADDON_KEYS, 0)},
    }


# Route suffix -> the body it takes.
PUSHES: dict[str, Callable[[], dict[str, Any]]] = {
    "integration-entitlements": lambda: snapshot(1),
    "billing-snapshot": _billing_snapshot,
}


async def _put(app: FastAPI, wid: UUID, suffix: str) -> Response:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test.example.org"
    ) as client:
        return await client.put(
            f"/internal/workspaces/{wid}/{suffix}",
            json=PUSHES[suffix](),
            headers={"Authorization": f"Bearer {BILLING_TOKEN}"},
        )


_WINDOW = {
    "valid_from": "2026-11-13T00:00:00Z",
    "valid_until": "2026-11-21T00:00:00Z",
    "evidence_ref": "paid-base-term",
}
_APPLIED = {
    "revision": 1,
    "event_id": "delivery-1",
    "source": "external_billing",
    "source_ref": "workspace-snapshot",
    "max_access": _WINDOW,
    "updated_at": "2026-11-14T00:00:00Z",
    "applied": True,
    "outcome": "applied",
}


@pytest.mark.parametrize(
    ("suffix", "statements", "own"),
    [
        (
            "integration-entitlements",
            12,
            {
                "plan_name": "free",
                "services": [
                    {**_WINDOW, "evidence_ref": "paid-service-term", "service_id": "catalog-sync"}
                ],
            },
        ),
        (
            "billing-snapshot",
            17,
            {
                "plan_name": "pro",
                "services": [],
                "contract_version": "workspace-billing-snapshot-v1",
                "plan": {
                    "plan_name": "pro",
                    "addons": dict.fromkeys(BILLING_V1_ADDON_KEYS, 0),
                },
                "ordered_billing": True,
                "entitlement_source": "external_billing",
            },
        ),
    ],
)
async def test_a_snapshot_for_a_standard_workspace(
    kind_world: KindWorld,  # noqa: F811
    billing_app: FastAPI,
    async_engine,
    suffix: str,
    statements: int,
    own: dict[str, Any],
) -> None:
    with StatementRecorder(async_engine) as recorder:
        response = await _put(billing_app, kind_world.standard, suffix)
    assert (response.status_code, response.json()) == (
        200,
        {"workspace_id": str(kind_world.standard), **_APPLIED, **own},
    )
    assert (len(recorder.statements), kind_reads(recorder)) == (statements, [])


@pytest.mark.parametrize("suffix", PUSHES)
async def test_no_snapshot_for_a_workspace_of_a_host_profile(
    kind_world: KindWorld,  # noqa: F811
    billing_app: FastAPI,
    async_engine,
    suffix: str,
) -> None:
    """No receipt is stored, so a repeated delivery gets the same answer."""
    wid = kind_world.profile
    before = await _stored(kind_world.maker, wid, kind_world.owner)
    for _delivery in range(2):
        with slot_mode("enforce"), StatementRecorder(async_engine) as recorder:
            response = await _put(billing_app, wid, suffix)
        assert (response.status_code, response.json()) == (
            409,
            {
                "error": "WS-KIND-001",
                "message": "This operation is not available in a workspace of a host profile.",
                "details": {"reason": "workspace_kind", "action": "billing_entitlement_change"},
            },
        )
        # The locked load of the workspace, and nothing after it.
        assert len(recorder.statements) == 1
        assert recorder.statements[0].endswith("FOR UPDATE")
    await _assert_unlocked(kind_world.maker, wid)
    after = await _stored(kind_world.maker, wid, kind_world.owner)
    assert after == before
    assert after["written"] == NOTHING_WRITTEN


@pytest.mark.parametrize(
    "body",
    [
        IntegrationEntitlementPush.model_validate(snapshot(1)),
        WorkspaceBillingPush.model_validate({**_billing_snapshot(), "plan": None}),
    ],
    ids=["entitlements", "snapshot-without-a-plan"],
)
async def test_the_snapshot_service_refuses_too(
    kind_world: KindWorld,  # noqa: F811
    body: IntegrationEntitlementPush,
) -> None:
    async with kind_world.maker() as db:
        with pytest.raises(WorkspaceKindRestrictedError) as raised:
            await integration_entitlements.apply_integration_entitlements(
                db, kind_world.profile, body
            )
        assert not db.new and not db.dirty
    _assert_refused(raised.value, "billing_entitlement_change")


# --- billing handoff ------------------------------------------------------------------


@pytest.fixture
def mint_counter(monkeypatch) -> AsyncMock:
    """A signing key, and the rate-limit counter without Redis."""
    private, _public = ed25519_keypair()
    settings = get_settings()
    monkeypatch.setattr(settings, "billing_handoff_signing_key", private)
    monkeypatch.setattr(settings, "billing_handoff_key_id", "kind-key")
    monkeypatch.setattr(settings, "payment_public_base_url", "")
    counter = AsyncMock(return_value=1)
    monkeypatch.setattr(billing_handoff, "incrby_counter", counter)
    return counter


async def _mint(maker: async_sessionmaker[AsyncSession], wid: UUID, user_id: str):
    user = {"user_id": user_id, "email": f"{user_id}@example.com", "current_workspace_id": wid}
    async with maker() as db:
        return await mint_billing_handoff(BillingHandoffRequest(workspace_id=wid), user, db)


async def test_the_owner_of_a_standard_workspace_gets_a_handoff_token(
    kind_world: KindWorld,  # noqa: F811
    async_engine,
    mint_counter: AsyncMock,
) -> None:
    with StatementRecorder(async_engine) as recorder:
        answer = await _mint(kind_world.maker, kind_world.standard, kind_world.owner)
    assert (answer.token_type, answer.kid, answer.url) == ("billing_handoff", "kind-key", None)
    claims = token_payload(answer.token)
    assert (claims["sub"], claims["workspace_id"], claims["epoch"], claims["jti"]) == (
        kind_world.owner,
        str(kind_world.standard),
        0,
        answer.jti,
    )
    mint_counter.assert_awaited_once()
    assert (len(recorder.statements), kind_reads(recorder)) == (4, [KIND_READ])


@pytest.mark.parametrize("kind", ["standard", "profile"])
async def test_another_user_gets_no_handoff_and_no_kind_read(
    kind_world: KindWorld,  # noqa: F811
    slot_world: SlotWorld,
    async_engine,
    mint_counter: AsyncMock,
    kind: str,
) -> None:
    other = await slot_world.user("kind-other")
    with (
        StatementRecorder(async_engine) as recorder,
        pytest.raises(AuthorizationError) as raised,
    ):
        await _mint(kind_world.maker, getattr(kind_world, kind), other)
    assert raised.value.status_code == 403
    assert kind_reads(recorder) == []
    mint_counter.assert_not_awaited()


async def test_the_owner_of_a_workspace_of_a_host_profile_gets_no_handoff_token(
    kind_world: KindWorld,  # noqa: F811
    async_engine,
    monkeypatch,
    mint_counter: AsyncMock,
) -> None:
    signer = MagicMock()
    monkeypatch.setattr(billing_handoff, "BillingHandoffSigner", signer)
    before = await _stored(kind_world.maker, kind_world.profile, kind_world.owner)
    with (
        StatementRecorder(async_engine) as recorder,
        pytest.raises(WorkspaceKindRestrictedError) as raised,
    ):
        await _mint(kind_world.maker, kind_world.profile, kind_world.owner)
    _assert_refused(raised.value, "billing_handoff")
    assert kind_reads(recorder) == [KIND_READ]
    # Refused before the rate limit counts the request and before the mint.
    mint_counter.assert_not_awaited()
    signer.assert_not_called()
    after = await _stored(kind_world.maker, kind_world.profile, kind_world.owner)
    assert after == before
    assert after["written"] == NOTHING_WRITTEN


# --- feed set-up ----------------------------------------------------------------------


def _feed_body(setup, suffix: str) -> dict[str, Any]:  # noqa: F811
    return setup.setup_body if suffix == "sync-billing-handoffs" else approval_body()


async def test_the_owner_of_a_standard_workspace_gets_a_feed_setup_token(
    setup,  # noqa: F811
    async_engine,
) -> None:
    with StatementRecorder(async_engine) as recorder:
        response = await http(setup, "POST", "sync-billing-handoffs", body=setup.setup_body)
    body = response.json()
    varying = {name: body.pop(name) for name in ("token", "jti", "expires_at", "url")}
    assert (response.status_code, response.headers["cache-control"]) == (200, "no-store")
    assert body == {
        "contract_version": handoff.CONTRACT["contract_version"],
        "token_type": handoff.CONTRACT["response"]["token_type"],
        "kid": "fixture-setup-key",
    }
    assert varying["url"] == (
        "https://payment.example.test/addons/sync/enter?t=" + varying["token"]
    )
    assert (len(recorder.statements), kind_reads(recorder)) == (13, [])


async def test_the_owner_of_a_standard_workspace_authorizes_a_feed(
    setup,  # noqa: F811
    async_engine,
) -> None:
    with StatementRecorder(async_engine) as recorder:
        response = await http(setup, "POST", "sync-authorizations", body=approval_body())
    body = response.json()
    varying = {name: body.pop(name) for name in ("authorization_id", "created_at", "expires_at")}
    assert (response.status_code, response.headers["cache-control"]) == (201, "no-store")
    assert UUID(varying["authorization_id"])
    assert body == {
        "workspace_id": str(setup.wid),
        "application_id": "application-1",
        "service_id": setup.service_id,
        "operations": ["schema:read", "records:write", "results:read"],
        "ownership_epoch": 0,
        "revoked_at": None,
        "used_at": None,
    }
    assert (len(recorder.statements), kind_reads(recorder)) == (16, [])


@pytest.mark.parametrize("suffix", ["sync-billing-handoffs", "sync-authorizations"])
async def test_no_feed_is_set_up_in_a_workspace_of_a_host_profile(
    setup,  # noqa: F811
    async_engine,
    monkeypatch,
    suffix: str,
) -> None:
    mint = MagicMock()
    monkeypatch.setattr(sync_setup_handoff.SyncSetupHandoffSigner, "mint", mint)
    await change(setup, Workspace, setup.wid, host_profile_id="second")
    owner = setup.users["owner"]
    before = await _stored(setup.factory, setup.wid, owner)
    for _request in range(2):
        with StatementRecorder(async_engine) as recorder:
            response = await http(setup, "POST", suffix, body=_feed_body(setup, suffix))
        assert (response.status_code, response.json()) == (409, {"error": "WS-KIND-001"})
        assert response.headers["cache-control"] == "no-store"
        assert kind_reads(recorder) == []
        await _assert_unlocked(setup.factory, setup.wid)
    mint.assert_not_called()
    # No consent, no installation row and no audit row, a denial included.
    after = await _stored(setup.factory, setup.wid, owner)
    assert after == before
    assert (after["written"], after["audit"]) == (NOTHING_WRITTEN, 0)


@pytest.mark.parametrize("role", ["admin", "member", "viewer", "outsider", "next"])
@pytest.mark.parametrize("suffix", ["sync-billing-handoffs", "sync-authorizations"])
async def test_a_non_owner_learns_nothing_about_the_kind(
    setup,  # noqa: F811
    suffix: str,
    role: str,
) -> None:
    standard = await http(setup, "POST", suffix, role=role, body=_feed_body(setup, suffix))
    await change(setup, Workspace, setup.wid, host_profile_id="second")
    profile = await http(setup, "POST", suffix, role=role, body=_feed_body(setup, suffix))
    for response in (standard, profile):
        assert (response.status_code, response.json()) == (404, {"error": "not_found"})
        assert response.headers["cache-control"] == "no-store"


# --- no check -------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["standard", "profile"])
async def test_a_granted_workspace_gets_no_capacity_notice(
    kind_world: KindWorld,  # noqa: F811
    kind: str,
) -> None:
    async with kind_world.maker() as db:
        answer = await send_capacity_lock_notice(
            str(getattr(kind_world, kind)), CapacityLockNoticeRequest(period_end=NOW), None, db
        )
    assert answer.model_dump() == {
        "sent": False,
        "reason": "not_billing_managed",
        "over_memories": 0,
        "over_bytes": 0,
    }
