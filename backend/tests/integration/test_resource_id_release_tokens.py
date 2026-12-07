"""A resource ID given up by its context takes every token of the ID with it.

Ingest is routed to whichever live context holds a resource ID, and the
``resources`` row of the ID outlives the context that held it. A token left
active on that row would write into the next context given the ID. So every
path by which a context gives the ID up revokes all active tokens of the row,
whoever minted them: the ID changed (REST ``PUT /contexts/{id}``, MCP
``update_context``), cleared by unpublishing, the context deleted (REST, MCP,
the capacity purge, account deletion) or merged away. A context taking an ID
no live context holds also revokes tokens left on the row from before.

A connector's resource keeps its tokens, and an already revoked token gets no
second record.

Not executed in the local unit run: needs the DB container.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.main import app
from auth.dependencies import (
    get_user_from_api_key_or_session,
    require_session_auth,
    require_workspace_owner,
    require_workspace_owner_for_revocation,
)
from auth.resource_tokens import ResourceTokenManager
from auth.workspace_roles import WorkspaceRole
from db.base import get_db
from mcp_server.tools.context import handle_delete_context, handle_update_context
from models.auth import AuditLog, Context, User, Workspace, WorkspaceMember
from models.memory import Memory
from models.operation_history import OperationHistory
from models.resource import Resource, ResourceSchema, ResourceToken, WorkspaceConnector
from services.context_service import CAPACITY_PURGE_ACTOR, ContextService
from services.resource_lookup import upsert_resource

# "resources" (token minting) and "public_contexts" are on this tier.
PLAN = "promax"


def _session_maker(engine):
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture
async def world(async_engine, db_session):
    """A promax workspace with two owners and two public contexts with no ID."""
    tag = uuid4().hex[:8]
    owner, member = f"owner_rel_{tag}", f"member_rel_{tag}"
    ws_id, ctx_a, ctx_b = uuid4(), uuid4(), uuid4()
    db_session.add(
        Workspace(
            id=ws_id,
            name=f"ws-rel-{tag}",
            plan_name=PLAN,
            owner_user_id=owner,
            daily_api_limit=50000,
            weekly_api_limit=250000,
        )
    )
    await db_session.flush()
    db_session.add_all(
        [
            WorkspaceMember(workspace_id=ws_id, user_id=owner, role=WorkspaceRole.OWNER),
            WorkspaceMember(workspace_id=ws_id, user_id=member, role=WorkspaceRole.OWNER),
            *(
                Context(
                    id=ctx_id,
                    workspace_id=ws_id,
                    name=f"docs-{label}-{tag}",
                    display_name=f"Docs {label}",
                    is_private=False,
                    is_public=True,
                    created_by=owner,
                )
                for ctx_id, label in ((ctx_a, "a"), (ctx_b, "b"))
            ),
        ]
    )
    await db_session.commit()

    async def override_auth():
        return {
            "user_id": owner,
            "email": f"{owner}@test.com",
            "role": "user",
            "current_workspace_id": ws_id,
            "workspace_role": "owner",
        }

    async def override_owner():
        return (owner, ws_id)

    maker = _session_maker(async_engine)

    async def override_get_db():
        async with maker() as session:
            try:
                yield session
            finally:
                await session.rollback()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_user_from_api_key_or_session] = override_auth
    app.dependency_overrides[require_session_auth] = override_auth
    app.dependency_overrides[require_workspace_owner] = override_owner
    app.dependency_overrides[require_workspace_owner_for_revocation] = override_owner

    world = {
        "tag": tag,
        "owner": owner,
        "member": member,
        "ws_id": ws_id,
        "a": ctx_a,
        "b": ctx_b,
        "engine": async_engine,
        "users": [],
    }
    with (
        patch("db.qdrant.delete_context_points_everywhere", AsyncMock(return_value={})),
        patch("db.qdrant.copy_context_points", AsyncMock(return_value=0)),
        patch("services.storage_quota_service.release_storage_bytes", AsyncMock()),
    ):
        yield world

    app.dependency_overrides.clear()
    try:
        await db_session.rollback()
        await db_session.execute(delete(ResourceToken).where(ResourceToken.workspace_id == ws_id))
        resources = select(Resource.id).where(Resource.workspace_id == ws_id)
        await db_session.execute(
            delete(ResourceSchema).where(ResourceSchema.resource_pk.in_(resources))
        )
        await db_session.execute(
            delete(WorkspaceConnector).where(WorkspaceConnector.workspace_id == ws_id)
        )
        await db_session.execute(
            text("DELETE FROM workspace_operation_history WHERE workspace_id = :ws"),
            {"ws": ws_id},
        )
        await db_session.execute(delete(Memory).where(Memory.workspace_id == ws_id))
        await db_session.execute(
            delete(AuditLog).where(
                AuditLog.resource.in_(
                    select(func.concat("context:", Context.id)).where(Context.workspace_id == ws_id)
                )
            )
        )
        await db_session.execute(delete(Context).where(Context.workspace_id == ws_id))
        await db_session.execute(delete(Resource).where(Resource.workspace_id == ws_id))
        await db_session.execute(
            delete(WorkspaceMember).where(WorkspaceMember.workspace_id == ws_id)
        )
        await db_session.execute(delete(Workspace).where(Workspace.id == ws_id))
        if world["users"]:
            await db_session.execute(delete(User).where(User.user_id.in_(world["users"])))
        await db_session.commit()
    except Exception:
        await db_session.rollback()
        raise


def _mcp_db(engine):
    """``db.base.get_db`` stand-in for MCP handlers, bound to the test engine."""
    maker = _session_maker(engine)

    async def get_db_override():
        async with maker() as session:
            yield session

    return get_db_override


def _mcp(world):
    return (
        patch("db.base.get_db", new=_mcp_db(world["engine"])),
        patch("mcp_server.tools.context._log_tool_usage", new=AsyncMock()),
    )


async def _bind(db_session: AsyncSession, world, ctx_id: UUID, slug: str) -> UUID:
    """Give ``ctx_id`` the ID ``slug`` and its ``resources`` row, committed."""
    pk = await upsert_resource(db_session, world["ws_id"], slug, created_by=world["owner"])
    await db_session.execute(update(Context).where(Context.id == ctx_id).values(resource_id=slug))
    await db_session.commit()
    return pk


async def _mint(db_session: AsyncSession, world, slug: str, pk: UUID, minter: str):
    plaintext, token = await ResourceTokenManager(db_session).create_token(
        slug, resource_pk=pk, workspace_id=world["ws_id"], created_by=minter
    )
    await db_session.commit()
    return plaintext, token.id, token.public_id


async def _active(db_session: AsyncSession, token_id: int) -> bool:
    db_session.expire_all()
    return (
        await db_session.execute(
            select(ResourceToken.is_active).where(ResourceToken.id == token_id)
        )
    ).scalar_one()


async def _authenticates(db_session: AsyncSession, plaintext: str, slug: str) -> bool:
    record = await ResourceTokenManager(db_session).verify_token(plaintext, slug)
    await db_session.rollback()
    return record is not None


async def _revocations(db_session: AsyncSession, world, public_id: str) -> list[OperationHistory]:
    db_session.expire_all()
    return list(
        (
            await db_session.execute(
                select(OperationHistory).where(
                    OperationHistory.workspace_id == world["ws_id"],
                    OperationHistory.operation == "credential.revoked",
                    OperationHistory.target_id == public_id,
                )
            )
        ).scalars()
    )


def _put(world, ctx_id: UUID, body: dict) -> None:
    with TestClient(app) as client:
        response = client.put(f"/api/v1/contexts/{ctx_id}", json=body)
    assert response.status_code == 200, response.text


async def _mcp_update(world, ctx_id: UUID, slug: str) -> None:
    db_patch, log_patch = _mcp(world)
    with db_patch, log_patch:
        result = await handle_update_context(
            {"context_id": str(ctx_id), "resource_id": slug}, world["owner"], world["ws_id"]
        )
    assert json.loads(result[0].text)["status"] == "success", result[0].text


# ------------------------------------------------------------ ID changed


@pytest.mark.asyncio
async def test_rest_change_revokes_another_members_token(world, db_session):
    old, new = f"old-{world['tag']}", f"new-{world['tag']}"
    pk = await _bind(db_session, world, world["a"], old)
    _, mine, _ = await _mint(db_session, world, old, pk, world["owner"])
    plaintext, theirs, public_id = await _mint(db_session, world, old, pk, world["member"])

    _put(world, world["a"], {"resource_id": new})

    assert await _active(db_session, mine) is False
    assert await _active(db_session, theirs) is False
    assert not await _authenticates(db_session, plaintext, old)
    [record] = await _revocations(db_session, world, public_id)
    assert record.actor_user_id == world["owner"]
    assert record.subject_user_id == world["member"]


@pytest.mark.asyncio
async def test_mcp_change_revokes_another_members_token(world, db_session):
    old, new = f"old_{world['tag']}", f"new_{world['tag']}"
    pk = await _bind(db_session, world, world["a"], old)
    plaintext, theirs, public_id = await _mint(db_session, world, old, pk, world["member"])

    await _mcp_update(world, world["a"], new)

    assert await _active(db_session, theirs) is False
    assert not await _authenticates(db_session, plaintext, old)
    [record] = await _revocations(db_session, world, public_id)
    assert record.actor_user_id == world["owner"]
    assert record.subject_user_id == world["member"]


@pytest.mark.asyncio
async def test_change_leaves_the_tokens_of_other_ids(world, db_session):
    old, new, other = (f"{p}-{world['tag']}" for p in ("old", "new", "other"))
    await _bind(db_session, world, world["a"], old)
    other_pk = await _bind(db_session, world, world["b"], other)
    _, kept, _ = await _mint(db_session, world, other, other_pk, world["member"])

    _put(world, world["a"], {"resource_id": new})

    assert await _active(db_session, kept) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_a_later_context_taking_the_id_has_no_token_from_before(world, db_session, surface):
    old, new = f"old-{world['tag']}", f"new-{world['tag']}"
    pk = await _bind(db_session, world, world["a"], old)
    plaintext, _, _ = await _mint(db_session, world, old, pk, world["member"])

    if surface == "rest":
        _put(world, world["a"], {"resource_id": new})
        _put(world, world["b"], {"resource_id": old})
    else:
        await _mcp_update(world, world["a"], new)
        await _mcp_update(world, world["b"], old)

    assert await _authenticates(db_session, plaintext, old) is False
    db_session.expire_all()
    live = (
        await db_session.execute(
            select(func.count(ResourceToken.id)).where(
                ResourceToken.resource_pk == pk,
                ResourceToken.is_active.is_(True),
            )
        )
    ).scalar_one()
    assert live == 0


# ------------------------------------------------------------ ID cleared


@pytest.mark.asyncio
async def test_rest_unpublish_revokes_the_tokens(world, db_session):
    slug = f"pub-{world['tag']}"
    pk = await _bind(db_session, world, world["a"], slug)
    plaintext, theirs, public_id = await _mint(db_session, world, slug, pk, world["member"])

    _put(world, world["a"], {"is_public": False})

    db_session.expire_all()
    assert (await db_session.get(Context, world["a"])).resource_id is None
    assert await _active(db_session, theirs) is False
    assert not await _authenticates(db_session, plaintext, slug)
    assert len(await _revocations(db_session, world, public_id)) == 1


# ------------------------------------------------------------ context deleted


@pytest.mark.asyncio
async def test_mcp_delete_revokes_the_tokens(world, db_session):
    slug = f"del-{world['tag']}"
    pk = await _bind(db_session, world, world["a"], slug)
    _, theirs, public_id = await _mint(db_session, world, slug, pk, world["member"])

    db_patch, log_patch = _mcp(world)
    with db_patch, log_patch:
        result = await handle_delete_context(
            {"context_id": str(world["a"])}, world["owner"], world["ws_id"]
        )
    assert json.loads(result[0].text)["status"] == "success", result[0].text

    assert await _active(db_session, theirs) is False
    [record] = await _revocations(db_session, world, public_id)
    assert record.actor_user_id == world["owner"]


@pytest.mark.asyncio
async def test_rest_delete_still_revokes_once(world, db_session):
    slug = f"rdel-{world['tag']}"
    pk = await _bind(db_session, world, world["a"], slug)
    _, theirs, public_id = await _mint(db_session, world, slug, pk, world["member"])

    with TestClient(app) as client:
        response = client.delete(f"/api/v1/contexts/{world['a']}")
    assert response.status_code == 204, response.text

    assert await _active(db_session, theirs) is False
    assert len(await _revocations(db_session, world, public_id)) == 1


@pytest.mark.asyncio
async def test_merge_with_delete_source_revokes_the_sources_tokens(world, db_session):
    slug = f"merge-{world['tag']}"
    pk = await _bind(db_session, world, world["a"], slug)
    _, theirs, _ = await _mint(db_session, world, slug, pk, world["member"])

    await ContextService(db_session).merge_contexts(
        world["owner"], world["a"], world["b"], delete_source=True
    )

    db_session.expire_all()
    assert (await db_session.get(Context, world["a"])).deleted_at is not None
    assert await _active(db_session, theirs) is False


@pytest.mark.asyncio
async def test_capacity_purge_revokes_the_tokens(world, db_session):
    slug = f"purge-{world['tag']}"
    pk = await _bind(db_session, world, world["a"], slug)
    _, theirs, public_id = await _mint(db_session, world, slug, pk, world["member"])

    with patch.object(ContextService, "_remove_context_points", new=AsyncMock()):
        await ContextService(db_session).purge_workspace_data(
            world["ws_id"], actor=CAPACITY_PURGE_ACTOR
        )

    assert await _active(db_session, theirs) is False
    [record] = await _revocations(db_session, world, public_id)
    assert record.actor_user_id is None


@pytest.mark.asyncio
async def test_account_deletion_revokes_the_tokens_of_its_private_context(world, db_session):
    """The member's own private context goes with the account (hard delete);
    the workspace and the ``resources`` row stay."""
    from services.user_deletion_service import delete_user_rows

    leaver = f"leaver_rel_{world['tag']}"
    world["users"].append(leaver)
    db_session.add(
        User(
            user_id=leaver,
            email=f"{leaver}@test.invalid",
            name="Leaver",
            role="user",
            is_initial_admin=False,
            auth_method="oauth",
            auth_provider="google",
        )
    )
    await db_session.flush()
    private_id = uuid4()
    db_session.add_all(
        [
            WorkspaceMember(workspace_id=world["ws_id"], user_id=leaver, role=WorkspaceRole.MEMBER),
            Context(
                id=private_id,
                workspace_id=world["ws_id"],
                name=f"private-{world['tag']}",
                is_private=True,
                created_by=leaver,
            ),
        ]
    )
    await db_session.commit()
    slug = f"private-{world['tag']}"
    pk = await _bind(db_session, world, private_id, slug)
    _, theirs, _ = await _mint(db_session, world, slug, pk, world["owner"])

    await delete_user_rows(db_session, leaver, preserve_created_contexts=True)
    await db_session.commit()

    assert await db_session.get(Context, private_id) is None
    assert await _active(db_session, theirs) is False


# ------------------------------------------------------------ taking an ID


async def _left_over(db_session: AsyncSession, world, slug: str):
    """A token left active on a row no live context holds (state before the fix)."""
    pk = await _bind(db_session, world, world["a"], slug)
    token = await _mint(db_session, world, slug, pk, world["member"])
    await db_session.execute(
        update(Context).where(Context.id == world["a"]).values(resource_id=None)
    )
    await db_session.commit()
    return token


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_taking_an_id_revokes_tokens_left_from_before(world, db_session, surface):
    slug = f"left-{world['tag']}"
    plaintext, token_id, public_id = await _left_over(db_session, world, slug)

    if surface == "rest":
        _put(world, world["b"], {"resource_id": slug})
    else:
        await _mcp_update(world, world["b"], slug)

    assert await _active(db_session, token_id) is False
    assert not await _authenticates(db_session, plaintext, slug)
    [record] = await _revocations(db_session, world, public_id)
    assert record.actor_user_id == world["owner"]


@pytest.mark.asyncio
async def test_restore_revokes_tokens_left_from_before(world, db_session):
    from services.context_restore import restore_deleted_context

    slug = f"rest-{world['tag']}"
    pk = await _bind(db_session, world, world["a"], slug)
    # A deletion that left the token active (state before the fix).
    _, token_id, public_id = await _mint(db_session, world, slug, pk, world["member"])
    await db_session.execute(
        update(Context).where(Context.id == world["a"]).values(deleted_at=func.now())
    )
    await db_session.commit()
    assert await _active(db_session, token_id) is True

    # The CLI's default actor, without the CLI's system history scope.
    await restore_deleted_context(db_session, world["a"], dry_run=False)

    db_session.expire_all()
    assert (await db_session.get(Context, world["a"])).deleted_at is None
    assert await _active(db_session, token_id) is False
    [record] = await _revocations(db_session, world, public_id)
    assert record.actor_user_id is None


@pytest.mark.asyncio
async def test_same_id_again_keeps_the_tokens(world, db_session):
    slug = f"same-{world['tag']}"
    pk = await _bind(db_session, world, world["a"], slug)
    _, theirs, _ = await _mint(db_session, world, slug, pk, world["member"])

    _put(world, world["a"], {"resource_id": slug})
    await _mcp_update(world, world["a"], slug)

    assert await _active(db_session, theirs) is True


# ------------------------------------------------------------ what stays


@pytest.mark.asyncio
async def test_an_already_revoked_token_stays_revoked_with_one_record(world, db_session):
    old, new = f"old-{world['tag']}", f"new-{world['tag']}"
    pk = await _bind(db_session, world, world["a"], old)
    _, token_id, public_id = await _mint(db_session, world, old, pk, world["member"])
    await ResourceTokenManager(db_session).revoke_token(token_id, actor_user_id=world["member"])
    await db_session.commit()

    _put(world, world["a"], {"resource_id": new})

    assert await _active(db_session, token_id) is False
    [record] = await _revocations(db_session, world, public_id)
    assert record.actor_user_id == world["member"]


@pytest.mark.asyncio
async def test_a_connector_resource_keeps_only_the_connectors_tokens(world, db_session):
    """A context given a connector's ID before such IDs were refused: when it
    gives the ID up, the tokens minted for it go and the connector's stays."""
    slug = f"conn-{world['tag']}"
    _, connector_token = await _connector_id(db_session, world, slug)
    await db_session.execute(
        update(Context).where(Context.id == world["a"]).values(resource_id=slug)
    )
    await db_session.commit()
    pk = await upsert_resource(db_session, world["ws_id"], slug)
    _, context_token, _ = await _mint(db_session, world, slug, pk, world["member"])

    _put(world, world["a"], {"resource_id": f"moved-{world['tag']}"})

    assert await _active(db_session, connector_token) is True
    assert await _active(db_session, context_token) is False


@pytest.mark.asyncio
async def test_an_id_another_live_context_holds_keeps_its_tokens(world, db_session):
    """``ux_contexts_resource_id_active`` lets one live context hold an ID, so
    the case only arises for a caller naming another context (a refused take)."""
    slug = f"held-{world['tag']}"
    pk = await _bind(db_session, world, world["a"], slug)
    _, token_id, _ = await _mint(db_session, world, slug, pk, world["member"])

    revoked = await ResourceTokenManager(db_session).revoke_tokens_of_unheld_resource(
        world["ws_id"], slug, context_id=world["b"], actor_user_id=world["owner"]
    )
    await db_session.commit()

    assert revoked == 0
    assert await _active(db_session, token_id) is True


@pytest.mark.asyncio
async def test_setup_resource_on_a_left_over_id_revokes_its_tokens(world, db_session):
    from mcp_server.tools.resource import handle_setup_resource

    slug = f"setup_{world['tag']}"
    _, token_id, _ = await _left_over(db_session, world, slug)

    with (
        patch("db.base.get_db", new=_mcp_db(world["engine"])),
        patch("mcp_server.tools.resource._log_tool_usage", new=AsyncMock(), create=True),
    ):
        result = await handle_setup_resource(
            {"name": f"ctx-setup-{world['tag']}", "resource_id": slug},
            world["owner"],
            world["ws_id"],
        )
    assert json.loads(result[0].text)["status"] == "success", result[0].text

    assert await _active(db_session, token_id) is False


# ------------------------------------------------------------ a connector's ID


async def _connector_id(db_session: AsyncSession, world, slug: str):
    """A connector's ``resources`` row (no context holds it) and its token,
    minted in the connector's transaction as connector provisioning does."""
    pk = await upsert_resource(db_session, world["ws_id"], slug, created_by=world["owner"])
    db_session.add(
        WorkspaceConnector(
            resource_pk=pk, workspace_id=world["ws_id"], connector_type="slack", app_key="default"
        )
    )
    await db_session.flush()
    _, token_id, _ = await _mint(db_session, world, slug, pk, world["owner"])
    return pk, token_id


async def _resource_id_of(db_session: AsyncSession, ctx_id: UUID) -> str | None:
    db_session.expire_all()
    return (await db_session.get(Context, ctx_id)).resource_id


@pytest.mark.asyncio
async def test_rest_refuses_a_connectors_id(world, db_session):
    slug = f"conn-rest-{world['tag']}"
    _, token_id = await _connector_id(db_session, world, slug)

    with TestClient(app) as client:
        response = client.put(f"/api/v1/contexts/{world['b']}", json={"resource_id": slug})

    # The answer a slug another context holds gets (``HTTP-400`` envelope).
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"] == "HTTP-400"
    assert f"Resource ID '{slug}' is already used" in body["message"]
    assert await _resource_id_of(db_session, world["b"]) is None
    assert await _active(db_session, token_id) is True


@pytest.mark.asyncio
async def test_mcp_update_refuses_a_connectors_id(world, db_session):
    slug = f"conn_mcp_{world['tag']}"
    _, token_id = await _connector_id(db_session, world, slug)

    db_patch, log_patch = _mcp(world)
    with db_patch, log_patch:
        result = await handle_update_context(
            {"context_id": str(world["b"]), "resource_id": slug}, world["owner"], world["ws_id"]
        )

    assert json.loads(result[0].text)["error"] == "resource_id_conflict", result[0].text
    assert await _resource_id_of(db_session, world["b"]) is None
    assert await _active(db_session, token_id) is True


@pytest.mark.asyncio
async def test_setup_resource_refuses_a_connectors_id(world, db_session):
    from mcp_server.tools.resource import handle_setup_resource

    slug = f"conn_setup_{world['tag']}"
    _, token_id = await _connector_id(db_session, world, slug)

    with patch("db.base.get_db", new=_mcp_db(world["engine"])):
        result = await handle_setup_resource(
            {"name": f"ctx-conn-{world['tag']}", "resource_id": slug},
            world["owner"],
            world["ws_id"],
        )

    assert json.loads(result[0].text)["error"] == "resource_id_conflict", result[0].text
    db_session.expire_all()
    taken = await db_session.scalar(
        select(func.count(Context.id)).where(
            Context.workspace_id == world["ws_id"], Context.resource_id == slug
        )
    )
    assert taken == 0
    assert await _active(db_session, token_id) is True


@pytest.mark.asyncio
async def test_restore_refuses_an_id_a_connector_took(world, db_session):
    """A context deleted with an ID whose row a connector owns now."""
    from api.routes.admin import list_deleted_contexts
    from services.context_restore import restore_deleted_context
    from utils.exceptions import ConflictError

    slug = f"conn-restore-{world['tag']}"
    await db_session.execute(
        update(Context)
        .where(Context.id == world["a"])
        .values(resource_id=slug, deleted_at=func.now())
    )
    await db_session.commit()
    _, token_id = await _connector_id(db_session, world, slug)

    listed = await list_deleted_contexts(
        admin={"user_id": "admin_runner", "email": "admin@test.invalid", "role": "admin"},
        db=db_session,
        workspace_id=world["ws_id"],
        created_by=None,
        deleted_by=None,
        limit=50,
        offset=0,
    )
    [item] = [i for i in listed.items if i.context_id == world["a"]]
    assert item.resource_taken is True

    with pytest.raises(ConflictError):
        await restore_deleted_context(db_session, world["a"], dry_run=True)
    await db_session.rollback()

    db_session.expire_all()
    assert (await db_session.get(Context, world["a"])).deleted_at is not None
    assert await _active(db_session, token_id) is True


# ------------------------------------------------------------ concurrent takes


async def _waiting_for_a_lock(db_session: AsyncSession) -> bool:
    """Whether some session waits for a lock (the second writer is blocked)."""
    for _ in range(100):
        waiting = await db_session.scalar(text("SELECT count(*) FROM pg_locks WHERE NOT granted"))
        await db_session.rollback()
        if waiting:
            return True
        await asyncio.sleep(0.05)
    return False


async def _provision(world, slug: str):
    from services.connector_provisioning import ConnectorProvisioningService

    async with _session_maker(world["engine"])() as session:
        try:
            result = await ConnectorProvisioningService(session).provision_connector(
                workspace_id=world["ws_id"],
                user_id=world["owner"],
                connector_type="slack",
                resource_id=slug,
            )
            await session.commit()
            return result
        except Exception as exc:
            await session.rollback()
            return exc


async def _owner_user(db_session: AsyncSession, world) -> None:
    """Provisioning share-locks the minter's ``users`` row."""
    world["users"].append(world["owner"])
    db_session.add(
        User(
            user_id=world["owner"],
            email=f"{world['owner']}@test.invalid",
            name="Owner",
            role="user",
            is_initial_admin=False,
            auth_method="oauth",
            auth_provider="google",
        )
    )
    await db_session.commit()


@pytest.mark.asyncio
async def test_a_connector_provisioned_while_a_context_takes_the_id_is_refused(world, db_session):
    """The context update holds its transaction open after its check; the
    provisioning of the same ID waits for it and then finds the row taken."""
    from utils.exceptions import ConflictError

    await _owner_user(db_session, world)
    slug = f"race_ctx_{world['tag']}"
    release, reached = asyncio.Event(), asyncio.Event()

    async with _session_maker(world["engine"])() as session:
        commit = session.commit

        async def held_commit():
            reached.set()
            await release.wait()
            await commit()

        session.commit = held_commit  # type: ignore[method-assign]
        update_task = asyncio.create_task(
            ContextService(session).update_context(world["owner"], world["b"], resource_id=slug)
        )
        await asyncio.wait_for(reached.wait(), timeout=10)
        provision_task = asyncio.create_task(_provision(world, slug))
        assert await _waiting_for_a_lock(db_session), "the provisioning did not wait"
        release.set()
        await update_task
    provisioned = await provision_task

    assert isinstance(provisioned, ConflictError), provisioned
    pk = await db_session.scalar(
        select(Resource.id).where(
            Resource.workspace_id == world["ws_id"], Resource.resource_id == slug
        )
    )
    assert provisioned.details["resource_pk"] == str(pk)
    assert await _resource_id_of(db_session, world["b"]) == slug
    db_session.expire_all()
    connectors = await db_session.scalar(
        select(func.count(WorkspaceConnector.id)).where(
            WorkspaceConnector.workspace_id == world["ws_id"]
        )
    )
    assert connectors == 0


@pytest.mark.asyncio
async def test_a_context_taking_an_id_while_a_connector_is_provisioned_is_refused(
    world, db_session
):
    """The provisioning holds its transaction open after its check; the
    context update of the same ID waits for it and then finds the connector."""
    from services.connector_provisioning import ConnectorProvisioningService

    await _owner_user(db_session, world)
    slug = f"race_conn_{world['tag']}"

    async with _session_maker(world["engine"])() as session:
        await ConnectorProvisioningService(session).provision_connector(
            workspace_id=world["ws_id"],
            user_id=world["owner"],
            connector_type="slack",
            resource_id=slug,
        )
        update_task = asyncio.create_task(_mcp_update_result(world, world["b"], slug))
        assert await _waiting_for_a_lock(db_session), "the context update did not wait"
        await session.commit()
    result = await update_task

    assert result["error"] == "resource_id_conflict", result
    assert await _resource_id_of(db_session, world["b"]) is None


async def _mcp_update_result(world, ctx_id: UUID, slug: str) -> dict:
    db_patch, log_patch = _mcp(world)
    with db_patch, log_patch:
        result = await handle_update_context(
            {"context_id": str(ctx_id), "resource_id": slug}, world["owner"], world["ws_id"]
        )
    return json.loads(result[0].text)


@pytest.mark.asyncio
async def test_setup_resource_while_a_connector_is_provisioned_is_refused(world, db_session):
    """``setup_resource`` passes its preflight while the provisioning is not
    committed; its upsert waits for it and the check after it refuses."""
    from mcp_server.tools.resource import handle_setup_resource
    from services.connector_provisioning import ConnectorProvisioningService

    await _owner_user(db_session, world)
    slug = f"race_setup_{world['tag']}"

    async def setup() -> dict:
        with patch("db.base.get_db", new=_mcp_db(world["engine"])):
            result = await handle_setup_resource(
                {"name": f"ctx-race-{world['tag']}", "resource_id": slug},
                world["owner"],
                world["ws_id"],
            )
        return json.loads(result[0].text)

    async with _session_maker(world["engine"])() as session:
        await ConnectorProvisioningService(session).provision_connector(
            workspace_id=world["ws_id"],
            user_id=world["owner"],
            connector_type="slack",
            resource_id=slug,
        )
        setup_task = asyncio.create_task(setup())
        assert await _waiting_for_a_lock(db_session), "setup_resource did not wait"
        await session.commit()
    result = await setup_task

    assert result.get("error") == "resource_id_conflict", result
    db_session.expire_all()
    taken = await db_session.scalar(
        select(func.count(Context.id)).where(
            Context.workspace_id == world["ws_id"], Context.resource_id == slug
        )
    )
    assert taken == 0


@pytest.mark.asyncio
async def test_a_legacy_token_without_resource_pk_on_a_connectors_id_is_revoked(world, db_session):
    """A token of the ID with no ``resource_pk`` (it never authenticates, but
    is listed) is not the connector's and goes with the context's."""
    slug = f"conn-legacy-{world['tag']}"
    await _connector_id(db_session, world, slug)
    await db_session.execute(
        update(Context).where(Context.id == world["a"]).values(resource_id=slug)
    )
    await db_session.commit()
    pk = await upsert_resource(db_session, world["ws_id"], slug)
    _, legacy_id, _ = await _mint(db_session, world, slug, pk, world["member"])
    # A legacy row: no ``resource_pk`` (the ORM refuses to write one), and
    # older than the connector, so only the missing pk sets it apart.
    await db_session.execute(
        ResourceToken.__table__.update()
        .where(ResourceToken.id == legacy_id)
        .values(resource_pk=None, created_at=text("now() - interval '1 day'"))
    )
    await db_session.commit()

    _put(world, world["a"], {"resource_id": f"moved-legacy-{world['tag']}"})

    assert await _active(db_session, legacy_id) is False


# ------------------------------------------------------------ MCP unpublish


@pytest.mark.asyncio
async def test_mcp_unpublish_clears_the_id_and_revokes_its_tokens(world, db_session):
    slug = f"mcp-pub-{world['tag']}"
    pk = await _bind(db_session, world, world["a"], slug)
    _, theirs, public_id = await _mint(db_session, world, slug, pk, world["member"])

    db_patch, log_patch = _mcp(world)
    with db_patch, log_patch:
        result = await handle_update_context(
            {"context_id": str(world["a"]), "is_public": False}, world["owner"], world["ws_id"]
        )
    assert json.loads(result[0].text)["status"] == "success", result[0].text

    db_session.expire_all()
    context = await db_session.get(Context, world["a"])
    assert (context.is_public, context.resource_id) == (False, None)
    assert await _active(db_session, theirs) is False
    [record] = await _revocations(db_session, world, public_id)
    assert record.actor_user_id == world["owner"]


# ------------------------------------------------------------ a mint racing a release


async def _mint_through_the_policy(world, slug: str, session: AsyncSession):
    """The REST/management mint: the live-holder check, then the token."""
    from services.resource_token_policy import authorize_resource_token_mint

    pk = await authorize_resource_token_mint(session, world["ws_id"], slug)
    _, token = await ResourceTokenManager(session).create_token(
        slug, resource_pk=pk, workspace_id=world["ws_id"], created_by=world["member"]
    )
    return token.id


async def _release(world, ctx_id: UUID, new_slug: str) -> None:
    async with _session_maker(world["engine"])() as session:
        await ContextService(session).update_context(world["owner"], ctx_id, resource_id=new_slug)


@pytest.mark.asyncio
async def test_a_mint_before_a_release_is_revoked_by_it(world, db_session):
    """The mint holds its transaction open after its check; the release of
    the ID waits for it and then revokes the new token too."""
    await _owner_user(db_session, world)
    slug = f"mint-first-{world['tag']}"
    await _bind(db_session, world, world["a"], slug)

    async with _session_maker(world["engine"])() as session:
        token_id = await _mint_through_the_policy(world, slug, session)
        release = asyncio.create_task(_release(world, world["a"], f"moved-{world['tag']}"))
        assert await _waiting_for_a_lock(db_session), "the release did not wait"
        await session.commit()
    await release

    assert await _active(db_session, token_id) is False


@pytest.mark.asyncio
async def test_a_mint_after_a_release_is_refused(world, db_session):
    """The release holds its transaction open after its revocation; the mint
    waits for it and then finds no live context holding the ID."""
    from fastapi import HTTPException

    await _owner_user(db_session, world)
    slug = f"release-first-{world['tag']}"
    await _bind(db_session, world, world["a"], slug)
    release, reached = asyncio.Event(), asyncio.Event()

    async with _session_maker(world["engine"])() as session:
        commit = session.commit

        async def held_commit():
            reached.set()
            await release.wait()
            await commit()

        session.commit = held_commit  # type: ignore[method-assign]
        update_task = asyncio.create_task(
            ContextService(session).update_context(
                world["owner"], world["a"], resource_id=f"moved-{world['tag']}"
            )
        )
        await asyncio.wait_for(reached.wait(), timeout=10)

        async def mint():
            async with _session_maker(world["engine"])() as mint_session:
                try:
                    token_id = await _mint_through_the_policy(world, slug, mint_session)
                    await mint_session.commit()
                    return token_id
                except HTTPException as exc:
                    await mint_session.rollback()
                    return exc

        mint_task = asyncio.create_task(mint())
        assert await _waiting_for_a_lock(db_session), "the mint did not wait"
        release.set()
        await update_task
    minted = await mint_task

    assert isinstance(minted, HTTPException), minted
    assert minted.status_code == 403
