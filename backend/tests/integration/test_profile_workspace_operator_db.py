"""Operator and billing operations by workspace kind, on PostgreSQL (#3394).

The answer and the number of statements of each operation on a standard
workspace, next to the refusal on a workspace of a host profile. The profile
row is written directly; no code path creates one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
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
from models.workspace_billing_schemas import BILLING_V1_ADDON_KEYS
from services import integration_entitlements
from tests.auth._billing_handoff_helpers import ed25519_keypair, token_payload
from tests.integration import sync_installation_fixtures as fixtures
from tests.integration import test_sync_setup_handoff_db as handoff
from tests.integration._kind_checks import (
    KindWorld,
    kind_reads,
    kind_world,  # noqa: F401
)
from tests.integration._slot_world import SlotWorld, StatementRecorder
from tests.integration.sync_installation_fixtures import approval_body, http
from tests.integration.test_integration_entitlements_db import NOW, snapshot
from utils.exceptions import AuthorizationError, MemoryCloudException

pytestmark = pytest.mark.asyncio(loop_scope="session")

# The feed control fixture (owner, roles, tokens) with the set-up signing keys.
store = fixtures.store
setup = handoff.setup

ADMIN_ID = "kind-admin"
BILLING_TOKEN = "kind-billing-token"
CALLERS: dict[str, dict[str, Any]] = {
    "session": {"user_id": ADMIN_ID, "email": "admin@example.com", "role": "admin"},
    "service": build_operator_principal("ops@example.org"),
}


@pytest_asyncio.fixture(autouse=True)
async def _acting_admin_account(acting_accounts) -> None:
    """The session administrator is a real account; a service caller has none."""
    await acting_accounts(ADMIN_ID)


# --- operator routes ------------------------------------------------------------------


@dataclass(frozen=True)
class OperatorCase:
    """One operator route: the call, its standard answer and its statements."""

    call: Callable[[UUID, dict[str, Any], AsyncSession], Awaitable[Any]]
    answer: dict[str, Any]  # "{name}" stands for the workspace's name
    statements: dict[str, int]  # by caller


OPERATOR: dict[str, OperatorCase] = {
    "plan": OperatorCase(
        call=lambda wid, caller, db: update_workspace_plan(
            wid, AdminUpdatePlanRequest(plan_name="pro", reason="comp"), caller, db
        ),
        answer={"message": "Plan changed from free to pro", "content_chunks_deactivated": []},
        statements={"session": 4, "service": 3},
    ),
    "eligibility": OperatorCase(
        call=lambda wid, caller, db: update_workspace_eligible_on_grant(
            wid, AdminUpdateEligibleOnGrantRequest(eligible_on_grant=True), caller, db
        ),
        answer={"message": "Permission set", "eligible_on_grant": True, "changed": True},
        statements={"session": 4, "service": 3},
    ),
    "addon": OperatorCase(
        call=lambda wid, caller, db: update_workspace_quotas(
            wid, UpdateAddonRequest(addon_member_bonus=5), caller, db
        ),
        answer={"message": "Quota addons updated for workspace {name}", "warnings": []},
        statements={"session": 9, "service": 8},
    ),
    "spend_cap": OperatorCase(
        call=lambda wid, caller, db: update_workspace_spend_cap(
            wid, UpdateSpendCapRequest(embedding_daily_cap_usd=0.01), caller, db
        ),
        answer={"message": "Spend cap updated for workspace {name}"},
        statements={"session": 2, "service": 2},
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
        with StatementRecorder(async_engine) as recorder:
            answer = await case.call(kind_world.standard, CALLERS[caller], db)
    expected = {k: v.format(name=name) if k == "message" else v for k, v in case.answer.items()}
    assert _literal(answer) == expected
    assert (len(recorder.statements), kind_reads(recorder)) == (case.statements[caller], [])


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
    assert (len(recorder.statements), kind_reads(recorder)) == (3, [])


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
