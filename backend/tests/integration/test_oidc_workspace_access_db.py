"""Real PostgreSQL HTTP checks for live identity membership and access (#2793)."""

from __future__ import annotations

import secrets
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.routes import me_workspaces
from auth import oidc_limits
from auth.oauth2_bearer import find_active_oauth_token
from auth.oauth_token_storage import hash_oauth_token
from auth.oidc_server import credential_hash
from config.settings import get_settings
from db.base import get_db
from models.auth import (
    Context,
    ContextMember,
    IdentityLink,
    OAuth2Client,
    OAuth2Token,
    User,
    Workspace,
    WorkspaceMember,
)
from models.oidc import OIDCClient, OIDCGrant, OIDCToken
from tests.api.test_me_workspaces import assert_private
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def store(async_engine, monkeypatch):
    """Persist private fixture rows and give each HTTP request a fresh async session."""
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    prefix = "workspace-oidc-" + uuid4().hex
    users = {
        role: prefix + "-" + role for role in ("owner", "admin", "member", "viewer", "outsider")
    }
    wid, other_wid = uuid4(), uuid4()
    shared, private, foreign = uuid4(), uuid4(), uuid4()
    tokens, token_ids, grant_ids, member_ids = {}, {}, {}, {}
    async with factory() as db:
        db.add_all(
            [
                User(
                    user_id=uid,
                    email=uid + "@example.test",
                    role="admin" if role == "outsider" else "user",
                )
                for role, uid in users.items()
            ]
        )
        await db.flush()
        db.add_all(
            [
                Workspace(
                    id=wid,
                    name="Primary",
                    owner_user_id=users["owner"],
                    plan_name="promax",
                    addon_member_bonus=20,
                    # #3114: a granted Max counts only with the permission.
                    eligible_on_grant=True,
                ),
                Workspace(
                    id=other_wid,
                    name="Other",
                    owner_user_id=users["owner"],
                    plan_name="promax",
                    eligible_on_grant=True,
                ),
                OIDCClient(
                    client_id=prefix,
                    client_name="Workspace access fixture",
                    client_secret_hash="unused-verifier",
                    redirect_uris=["https://client.example.test/callback"],
                    scope="openid workspaces:read",
                ),
            ]
        )
        await db.flush()
        db.add_all(
            [
                Context(
                    id=shared,
                    workspace_id=wid,
                    name="shared",
                    created_by=users["owner"],
                    is_private=False,
                    created_at=utcnow() - timedelta(days=2),
                ),
                Context(
                    id=private,
                    workspace_id=wid,
                    name="private",
                    created_by=users["member"],
                    is_private=True,
                ),
                Context(
                    id=foreign,
                    workspace_id=other_wid,
                    name="foreign",
                    created_by=users["owner"],
                    is_private=False,
                ),
            ]
        )
        await db.flush()
        for role, uid in users.items():
            if role != "outsider":
                member = WorkspaceMember(
                    workspace_id=wid,
                    user_id=uid,
                    role=role,
                    allowed_context_ids=[shared, private] if role == "member" else None,
                )
                db.add(member)
                await db.flush()
                member_ids[role] = member.id
            grant = OIDCGrant(
                client_id=prefix,
                user_id=uid,
                scope="openid workspaces:read",
                nonce=uuid4().hex,
                auth_time=int(time.time()),
                expires_at=utcnow() + timedelta(hours=8),
            )
            db.add(grant)
            await db.flush()
            token = "kmc_oidc_at_" + secrets.token_urlsafe(32)
            pair = OIDCToken(
                grant_id=grant.id,
                access_token_hash=credential_hash(token),
                refresh_token_hash=credential_hash(secrets.token_urlsafe(32)),
                scope="openid workspaces:read",
                issued_at=int(time.time()),
                expires_in=300,
            )
            db.add(pair)
            await db.flush()
            tokens[role], token_ids[role], grant_ids[role] = token, pair.id, grant.id
        db.add(ContextMember(context_id=shared, user_id=users["member"], role="editor"))
        db.add(WorkspaceMember(workspace_id=other_wid, user_id=users["owner"], role="owner"))
        await db.commit()
    monkeypatch.setattr(get_settings(), "oidc_enabled", True)
    monkeypatch.setattr(oidc_limits, "increment_counter", AsyncMock(return_value=1))
    app = FastAPI()
    app.include_router(me_workspaces.router, prefix="/api/v1")

    async def request_db():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_db] = request_db
    fixture = SimpleNamespace(
        factory=factory,
        app=app,
        wid=wid,
        other_wid=other_wid,
        shared=shared,
        private=private,
        foreign=foreign,
        users=users,
        tokens=tokens,
        token_ids=token_ids,
        grant_ids=grant_ids,
        member_ids=member_ids,
        client_id=prefix,
    )
    try:
        yield fixture
    finally:
        async with factory() as db:
            await db.execute(delete(Workspace).where(Workspace.id.in_([wid, other_wid])))
            await db.execute(delete(OIDCClient).where(OIDCClient.client_id == prefix))
            await db.execute(delete(User).where(User.user_id.in_(users.values())))
            await db.commit()


async def request(store, role="owner", *, path=None, context=None, workspace=None):
    if path is None:
        path = f"/api/v1/me/workspaces/{workspace or store.wid}/access"
        if context is not None:
            path += f"?context_id={context}"
    async with AsyncClient(
        transport=ASGITransport(app=store.app), base_url="https://testserver"
    ) as client:
        return await client.get(path, headers={"Authorization": "Bearer " + store.tokens[role]})


async def change(store, model, key, **values):
    async with store.factory() as db:
        row = (
            (await db.execute(select(User).where(User.user_id == key))).scalar_one()
            if model is User
            else await db.get(model, key)
        )
        for name, value in values.items():
            setattr(row, name, value)
        await db.commit()


@pytest.mark.parametrize(
    "role,billing,sync",
    [
        ("owner", True, True),
        ("admin", False, True),
        ("member", False, True),
        ("viewer", False, False),
    ],
)
async def test_roles_and_explicit_workspace_ignore_ui_selection(store, role, billing, sync):
    await change(store, User, store.users[role], current_workspace_id=store.other_wid)
    response = await request(store, role, context=store.shared)
    assert_private(response, 200)
    assert response.json() == {
        "subject": store.users[role],
        "workspace_id": str(store.wid),
        "workspace_role": role,
        "workspace_permissions": {"billing.manage": billing, "usage.read": True},
        "resource": {
            "context_id": str(store.shared),
            "permissions": {"read": True, "sync.manage": sync},
        },
    }


async def test_owner_requires_both_canonical_owner_and_membership_role(store):
    await change(store, WorkspaceMember, store.member_ids["admin"], role="owner")
    assert (await request(store, "admin")).json()["workspace_permissions"][
        "billing.manage"
    ] is False
    await change(store, Workspace, store.wid, owner_user_id=store.users["admin"])
    assert (await request(store, "owner")).json()["workspace_permissions"][
        "billing.manage"
    ] is False
    assert (await request(store, "admin")).json()["workspace_permissions"]["billing.manage"] is True
    await change(store, WorkspaceMember, store.member_ids["admin"], role="admin")
    assert (await request(store, "admin")).json()["workspace_permissions"][
        "billing.manage"
    ] is False


async def test_public_eligibility_filters_before_pagination_and_rechecks_access(store):
    path = "/api/v1/me/workspaces"
    eligible = "?eligible_for=kagura-public"
    await change(store, Workspace, store.other_wid, plan_name="free")
    page = (await request(store, path=path + eligible + "&limit=1")).json()
    assert [item["workspace_id"] for item in page["workspaces"]] == [str(store.wid)]
    assert page["next_cursor"] is None
    assert len((await request(store, path=path)).json()["workspaces"]) == 2
    access = f"{path}/{store.wid}/access"
    assert_private(await request(store, path=access + eligible), 200)
    for role in ("admin", "member", "viewer"):
        assert (await request(store, role, path=path + eligible)).json()["workspaces"] == []
        assert_private(await request(store, role, path=access + eligible), 404)
    await change(store, Workspace, store.wid, plan_name="pro")
    assert_private(await request(store, path=access + eligible), 404)
    assert_private(await request(store, path=access), 200)
    assert (await request(store, path=path + eligible)).json()["workspaces"] == []


PUBLIC = "eligible_for=kagura-public"


async def test_public_eligibility_pages_are_full_and_the_cursor_walks_only_eligible_rows(store):
    """The filter is part of the query: no page is short because rows were dropped after paging."""
    extra = [uuid4() for _ in range(6)]
    plans = ["pro", "promax", "free", "promax", "basic", "promax"]
    async with store.factory() as db:
        db.add_all(
            [
                Workspace(
                    id=wid,
                    name=f"Extra {i}",
                    owner_user_id=store.users["owner"],
                    plan_name=plan,
                    eligible_on_grant=True,
                )
                for i, (wid, plan) in enumerate(zip(extra, plans, strict=True))
            ]
        )
        await db.flush()
        db.add_all(
            [
                WorkspaceMember(workspace_id=wid, user_id=store.users["owner"], role="owner")
                for wid in extra
            ]
        )
        await db.commit()
    try:
        eligible = sorted(
            [store.wid, store.other_wid]
            + [wid for wid, plan in zip(extra, plans, strict=True) if plan == "promax"]
        )
        seen, pages, cursor = [], [], None
        while True:
            path = "/api/v1/me/workspaces?limit=2&" + PUBLIC
            if cursor is not None:
                path += "&cursor=" + cursor
            response = await request(store, path=path)
            assert_private(response, 200)
            body = response.json()
            pages.append(len(body["workspaces"]))
            seen += [item["workspace_id"] for item in body["workspaces"]]
            cursor = body["next_cursor"]
            if cursor is None:
                break
            assert cursor == body["workspaces"][-1]["workspace_id"]
        assert seen == [str(wid) for wid in eligible]
        assert pages == [2, 2, 1]
        everything = (await request(store, path="/api/v1/me/workspaces")).json()["workspaces"]
        assert len(everything) == 8
    finally:
        async with store.factory() as db:
            await db.execute(delete(Workspace).where(Workspace.id.in_(extra)))
            await db.commit()


async def test_public_eligibility_requires_max_plan_canonical_owner_and_owner_membership(store):
    listing = "/api/v1/me/workspaces?" + PUBLIC
    access = f"/api/v1/me/workspaces/{store.wid}/access?" + PUBLIC

    async def listed(role="owner"):
        return [
            item["workspace_id"]
            for item in (await request(store, role, path=listing)).json()["workspaces"]
        ]

    assert str(store.wid) in await listed()
    # Plan: every tier below Max is refused.
    for plan in ("free", "basic", "pro"):
        await change(store, Workspace, store.wid, plan_name=plan)
        assert str(store.wid) not in await listed()
        assert_private(await request(store, path=access), 404)
    await change(store, Workspace, store.wid, plan_name="promax")
    # Canonical owner whose own membership is not the owner role, while another
    # member holds the owner role: the owner role must be the caller's own.
    await change(store, WorkspaceMember, store.member_ids["admin"], role="owner")
    await change(store, WorkspaceMember, store.member_ids["owner"], role="admin")
    assert str(store.wid) not in await listed()
    assert_private(await request(store, path=access), 404)
    assert_private(await request(store, path=access.split("?")[0]), 200)
    await change(store, WorkspaceMember, store.member_ids["owner"], role="owner")
    await change(store, WorkspaceMember, store.member_ids["admin"], role="admin")
    # Owner-role membership without being the canonical owner.
    await change(store, WorkspaceMember, store.member_ids["admin"], role="owner")
    assert await listed("admin") == []
    assert_private(await request(store, "admin", path=access), 404)
    await change(store, WorkspaceMember, store.member_ids["admin"], role="admin")
    # Canonical owner without a membership row: neither listed nor accessible,
    # with or without the filter (the membership check comes first).
    async with store.factory() as db:
        await db.execute(
            delete(WorkspaceMember).where(
                WorkspaceMember.workspace_id == store.other_wid,
                WorkspaceMember.user_id == store.users["owner"],
            )
        )
        await db.commit()
    assert str(store.other_wid) not in await listed()
    other = f"/api/v1/me/workspaces/{store.other_wid}/access"
    for path in (other, other + "?" + PUBLIC):
        assert_private(await request(store, path=path), 404)
    # Soft-deleted.
    await change(store, Workspace, store.wid, deleted_at=utcnow())
    assert await listed() == []
    assert_private(await request(store, path=access), 404)


@pytest.mark.parametrize("plan", ["promax", "pro"])
@pytest.mark.parametrize("source", ["admin_grant", "external_billing"])
@pytest.mark.parametrize("permitted", [True, False])
async def test_public_eligibility_matrix_of_plan_source_and_permission(
    store, plan, source, permitted
):
    """#3114: Max counts when billed, or when granted with the permission set.

    A billed Max answers the same whatever the permission; below Max nothing
    counts. The listing and the access check give the same answer.
    """
    await change(
        store,
        Workspace,
        store.wid,
        plan_name=plan,
        entitlement_source=source,
        eligible_on_grant=permitted,
    )
    expected = plan == "promax" and (source == "external_billing" or permitted)
    listing = (await request(store, path="/api/v1/me/workspaces?" + PUBLIC)).json()
    assert (str(store.wid) in [item["workspace_id"] for item in listing["workspaces"]]) is expected
    access = await request(store, path=f"/api/v1/me/workspaces/{store.wid}/access?" + PUBLIC)
    assert_private(access, 200 if expected else 404)
    # Without the filter the permission changes nothing.
    assert_private(await request(store, path=f"/api/v1/me/workspaces/{store.wid}/access"), 200)


async def test_public_eligibility_leaves_out_a_workspace_of_a_host_profile(store):
    """#3383: never eligible, in the listing and in the access check; without
    the filter both are unchanged. The column is written directly: no code path
    makes such a workspace."""
    listing = "/api/v1/me/workspaces"
    access = f"{listing}/{store.wid}/access"

    async def listed(path: str) -> bool:
        rows = (await request(store, path=path)).json()["workspaces"]
        return str(store.wid) in [item["workspace_id"] for item in rows]

    assert await listed(f"{listing}?{PUBLIC}")
    await change(store, Workspace, store.wid, host_profile_id="second")
    assert not await listed(f"{listing}?{PUBLIC}")
    assert_private(await request(store, path=f"{access}?{PUBLIC}"), 404)
    assert await listed(listing)
    assert_private(await request(store, path=access), 200)


async def test_cleared_permission_answers_like_a_workspace_off_max(store):
    """#3114: no new response shape; the answer is byte-equal to leaving Max."""
    access = f"/api/v1/me/workspaces/{store.wid}/access?" + PUBLIC

    async def answer():
        response = await request(store, path=access)
        headers = {k: v for k, v in response.headers.items() if k != "date"}
        return response.status_code, response.content, headers

    await change(store, Workspace, store.wid, eligible_on_grant=False)
    cleared = await answer()
    await change(store, Workspace, store.wid, eligible_on_grant=True, plan_name="pro")
    assert cleared == await answer()
    assert cleared[0] == 404 and cleared[1] == b'{"error":"not_found"}'


async def test_ineligible_workspace_answers_exactly_like_an_unknown_one(store):
    await change(store, Workspace, store.wid, plan_name="pro")
    answers = []
    for workspace in (store.wid, uuid4()):
        response = await request(store, path=f"/api/v1/me/workspaces/{workspace}/access?" + PUBLIC)
        answers.append(
            (
                response.status_code,
                response.content,
                {k: v for k, v in response.headers.items() if k != "date"},
            )
        )
    assert answers[0] == answers[1]
    assert answers[0][0] == 404 and answers[0][1] == b'{"error":"not_found"}'


async def test_public_eligibility_keeps_reporting_a_slot_suspended_workspace(store):
    """#2918's access contract holds under the filter: 200, nothing usable, billing kept."""
    from models.workspace_slots import WorkspaceSlotSuspension
    from tests.integration._slot_world import T0, slot_mode

    async with store.factory() as db:
        db.add(
            WorkspaceSlotSuspension(
                workspace_id=store.wid,
                owner_user_id=store.users["owner"],
                cause="admin_plan",
                suspended_at=T0,
            )
        )
        await db.commit()
    access = f"/api/v1/me/workspaces/{store.wid}/access?context_id={store.shared}&" + PUBLIC
    listing = "/api/v1/me/workspaces?" + PUBLIC
    try:
        for mode, usable in (("enforce", False), ("off", True)):
            with slot_mode(mode):
                listed = (await request(store, path=listing)).json()["workspaces"]
                assert str(store.wid) in [item["workspace_id"] for item in listed]
                response = await request(store, path=access)
                assert_private(response, 200)
                body = response.json()
                assert body["workspace_permissions"] == {
                    "billing.manage": True,
                    "usage.read": usable,
                }
                assert body["resource"]["permissions"] == {"read": usable, "sync.manage": usable}
    finally:
        async with store.factory() as db:
            await db.execute(
                delete(WorkspaceSlotSuspension).where(
                    WorkspaceSlotSuspension.workspace_id == store.wid
                )
            )
            await db.commit()


async def test_listing_keyset_pagination_and_current_membership(store):
    path = "/api/v1/me/workspaces?limit=1"
    first = await request(store, path=path)
    assert_private(first, 200)
    assert len(first.json()["workspaces"]) == 1
    cursor = first.json()["next_cursor"]
    second = await request(store, path=path + "&cursor=" + cursor)
    assert_private(second, 200)
    assert second.json()["next_cursor"] is None
    assert (
        first.json()["workspaces"][0]["workspace_id"]
        < second.json()["workspaces"][0]["workspace_id"]
    )
    await change(store, Workspace, store.other_wid, deleted_at=utcnow())
    current = await request(store, path="/api/v1/me/workspaces")
    assert [item["workspace_id"] for item in current.json()["workspaces"]] == [str(store.wid)]
    empty = await request(store, "outsider", path="/api/v1/me/workspaces")
    assert empty.json() == {
        "subject": store.users["outsider"],
        "workspaces": [],
        "next_cursor": None,
    }


async def test_nonmember_system_admin_deleted_and_missing_workspace_are_identical(store):
    for workspace in (store.wid, uuid4()):
        response = await request(store, "outsider", workspace=workspace)
        assert_private(response, 404)
        assert response.json() == {"error": "not_found"}
    await change(store, Workspace, store.wid, deleted_at=utcnow())
    assert_private(await request(store), 404)


async def test_resource_privacy_explicit_workspace_and_deletion(store):
    assert_private(await request(store, "owner", context=store.private), 404)
    assert_private(await request(store, "admin", context=store.private), 404)
    assert_private(await request(store, "member", context=store.private), 200)
    assert_private(await request(store, "owner", context=store.foreign), 404)
    assert_private(await request(store, "owner", context=uuid4()), 404)
    await change(store, Context, store.shared, deleted_at=utcnow())
    assert_private(await request(store, context=store.shared), 404)


async def test_context_role_reach_and_membership_changes_take_effect_on_next_request(store):
    async with store.factory() as db:
        cm = (
            await db.execute(select(ContextMember).where(ContextMember.context_id == store.shared))
        ).scalar_one()
        context_member_id = cm.id
    await change(store, ContextMember, context_member_id, role="viewer")
    response = await request(store, "member", context=store.shared)
    assert response.json()["resource"]["permissions"] == {"read": True, "sync.manage": False}
    await change(store, ContextMember, context_member_id, role="editor")
    assert (await request(store, "member", context=store.shared)).json()["resource"]["permissions"][
        "sync.manage"
    ] is True
    for allowed in ([], None):
        await change(
            store, WorkspaceMember, store.member_ids["member"], allowed_context_ids=allowed
        )
        assert_private(await request(store, "member", context=store.shared), 404)
    await change(
        store, WorkspaceMember, store.member_ids["member"], allowed_context_ids=[store.shared]
    )
    async with store.factory() as db:
        await db.execute(delete(ContextMember).where(ContextMember.id == context_member_id))
        await db.commit()
    assert_private(await request(store, "member", context=store.shared), 404)
    async with store.factory() as db:
        await db.execute(
            delete(WorkspaceMember).where(WorkspaceMember.id == store.member_ids["member"])
        )
        await db.commit()
    assert_private(await request(store, "member"), 404)
    assert (await request(store, "member", path="/api/v1/me/workspaces")).json()["workspaces"] == []


async def test_viewer_cannot_gain_sync_from_explicit_context_role(store):
    async with store.factory() as db:
        db.add(ContextMember(context_id=store.shared, user_id=store.users["viewer"], role="editor"))
        await db.commit()
    assert (await request(store, "viewer", context=store.shared)).json()["resource"]["permissions"][
        "sync.manage"
    ] is False
    await change(store, WorkspaceMember, store.member_ids["viewer"], allowed_context_ids=[])
    assert_private(await request(store, "viewer", context=store.shared), 404)


@pytest.mark.parametrize(
    "kind", ["token", "grant", "client", "access_expiry", "grant_expiry", "user"]
)
async def test_live_credential_revocation_expiry_and_account_removal(store, kind):
    assert_private(await request(store), 200)
    if kind == "token":
        await change(store, OIDCToken, store.token_ids["owner"], revoked_at=utcnow())
    elif kind == "grant":
        await change(store, OIDCGrant, store.grant_ids["owner"], revoked_at=utcnow())
    elif kind == "client":
        await change(store, OIDCClient, store.client_id, revoked_at=utcnow())
    elif kind == "access_expiry":
        await change(store, OIDCToken, store.token_ids["owner"], issued_at=int(time.time()) - 600)
    elif kind == "grant_expiry":
        await change(
            store,
            OIDCGrant,
            store.grant_ids["owner"],
            created_at=utcnow() - timedelta(hours=2),
            expires_at=utcnow() - timedelta(hours=1),
        )
    else:
        async with store.factory() as db:
            await db.execute(delete(User).where(User.user_id == store.users["owner"]))
            await db.commit()
    assert_private(await request(store), 401)


@pytest.mark.parametrize("kind", ["token", "grant", "client"])
async def test_narrowed_authority_never_uses_old_grant_scopes(store, kind):
    model, key = {
        "token": (OIDCToken, store.token_ids["owner"]),
        "grant": (OIDCGrant, store.grant_ids["owner"]),
        "client": (OIDCClient, store.client_id),
    }[kind]
    await change(store, model, key, scope="openid")
    response = await request(store)
    assert_private(response, 403)
    assert 'scope="workspaces:read"' in response.headers["www-authenticate"]


async def test_seat_and_writable_slot_plan_changes_preserve_usage_inspection(store):
    await change(store, Workspace, store.wid, plan_name="free", addon_member_bonus=0)
    suspended = await request(store, "member")
    assert_private(suspended, 200)
    assert suspended.json()["workspace_permissions"] == {
        "billing.manage": False,
        "usage.read": True,
    }
    assert_private(await request(store, "member", context=store.shared), 404)
    first = await request(store, "owner", context=store.shared)
    assert first.json()["resource"]["permissions"] == {"read": True, "sync.manage": True}
    await change(store, Context, store.private, is_private=False)
    later = await request(store, "owner", context=store.private)
    assert later.json()["resource"]["permissions"] == {"read": True, "sync.manage": False}
    await change(store, Workspace, store.wid, plan_name="promax", addon_member_bonus=20)
    assert (await request(store, "member", context=store.shared)).json()["resource"]["permissions"][
        "sync.manage"
    ] is True


async def test_capacity_lock_suppresses_content_permissions_but_preserves_inspection(
    store, monkeypatch
):
    from services.capacity_lock import CapacityLock

    lock = CapacityLock(1001, 1000, 1, 0, 100, 0, "https://example.test/plan")
    monkeypatch.setattr(me_workspaces, "capacity_lock_state", AsyncMock(return_value=lock))
    response = await request(store, context=store.shared)
    assert_private(response, 200)
    assert response.json()["resource"]["permissions"] == {"read": False, "sync.manage": False}
    assert response.json()["workspace_permissions"]["billing.manage"] is True


async def test_memory_credential_with_same_client_id_never_becomes_an_identity(store):
    # Even a credential with the correct wire shape must exist in the OIDC
    # token table; a valid Memory OAuth row cannot authenticate this API.
    legacy = "kmc_oidc_at_" + secrets.token_urlsafe(32)
    async with store.factory() as db:
        db.add(
            OAuth2Client(
                client_id=store.client_id,
                client_name="Separate memory client",
                client_secret_hash="unused",
                redirect_uris=["https://client.example.test/callback"],
                grant_types=["authorization_code"],
                response_types=["code"],
                scope="memory:read",
                provider="custom",
            )
        )
        await db.flush()
        db.add(
            OAuth2Token(
                client_id=store.client_id,
                user_id=store.users["owner"],
                access_token=hash_oauth_token(legacy),
                scope="memory:read",
                issued_at=utcnow(),
                expires_in=3600,
            )
        )
        await db.commit()
    try:
        async with store.factory() as db:
            assert await find_active_oauth_token(legacy, db, host_profile="default") is not None
            assert (
                await find_active_oauth_token(store.tokens["owner"], db, host_profile="default")
                is None
            )
        store.tokens["legacy"] = legacy
        assert_private(await request(store, "legacy"), 401)
        assert_private(await request(store, "owner"), 200)
    finally:
        async with store.factory() as db:
            await db.execute(delete(OAuth2Client).where(OAuth2Client.client_id == store.client_id))
            await db.commit()


async def test_linked_ownership_preserves_account_membership_and_viewer_role(store):
    group = uuid4()
    async with store.factory() as db:
        db.add_all([IdentityLink(group_id=group, user_id=uid) for uid in store.users.values()])
        await db.commit()
    assert_private(await request(store, "owner", context=store.private), 200)
    viewer = await request(store, "viewer", context=store.private)
    assert_private(viewer, 200)
    assert viewer.json()["resource"]["permissions"] == {"read": True, "sync.manage": False}
    assert_private(await request(store, "outsider", context=store.private), 404)
    async with store.factory() as db:
        await db.execute(delete(IdentityLink).where(IdentityLink.user_id == store.users["owner"]))
        await db.commit()
    assert_private(await request(store, "owner", context=store.private), 404)
