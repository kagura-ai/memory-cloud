"""#3118: a resource ID set on a context gets its ``resources`` row.

``PUT /api/v1/contexts/{id}`` (``ContextService.update_context``) and MCP
``update_context`` (``_apply_resource_id``) wrote ``contexts.resource_id``
only. The token routes and the schema routes resolve the slug through the
``resources`` row (#1863), so the token list, token creation and schema save
answered "not found" for a context whose ID was set in its settings.

Each path here sets the ID, then lists the tokens filtered by it, creates a
token and saves a schema over HTTP. A change of the ID creates the row of the
new slug and keeps the token revocation of the old one.

Not executed in the local unit run: needs the DB container.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select, text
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
from mcp_server.tools.context import handle_update_context
from models.auth import Context, Workspace, WorkspaceMember
from models.resource import Resource, ResourceSchema, ResourceToken

# "resources" (token minting) and "public_contexts" are on this tier.
PLAN = "promax"


def _session_maker(engine):
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture
async def world(async_engine, db_session):
    """A promax workspace, its owner and a shared public context with no ID."""
    tag = uuid4().hex[:8]
    owner = f"owner_3118_{tag}"
    ws_id, ctx_id = uuid4(), uuid4()
    db_session.add(
        Workspace(
            id=ws_id,
            name=f"ws-3118-{tag}",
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
            Context(
                id=ctx_id,
                workspace_id=ws_id,
                name=f"docs-3118-{tag}",
                display_name="Docs 3118",
                is_private=False,
                is_public=True,
                created_by=owner,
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

    yield {"tag": tag, "owner": owner, "ws_id": ws_id, "ctx_id": ctx_id, "engine": async_engine}

    app.dependency_overrides.clear()
    try:
        await db_session.rollback()
        await db_session.execute(
            ResourceToken.__table__.delete().where(ResourceToken.workspace_id == ws_id)
        )
        await db_session.execute(
            ResourceSchema.__table__.delete().where(
                ResourceSchema.resource_pk.in_(
                    select(Resource.id).where(Resource.workspace_id == ws_id)
                )
            )
        )
        await db_session.execute(
            text("DELETE FROM workspace_operation_history WHERE workspace_id = :ws"),
            {"ws": ws_id},
        )
        await db_session.execute(Context.__table__.delete().where(Context.workspace_id == ws_id))
        await db_session.execute(Resource.__table__.delete().where(Resource.workspace_id == ws_id))
        await db_session.execute(
            WorkspaceMember.__table__.delete().where(WorkspaceMember.workspace_id == ws_id)
        )
        await db_session.execute(Workspace.__table__.delete().where(Workspace.id == ws_id))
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


async def _resource_row(db_session: AsyncSession, ws_id: UUID, slug: str) -> Resource | None:
    db_session.expire_all()
    return (
        await db_session.execute(
            select(Resource).where(Resource.workspace_id == ws_id, Resource.resource_id == slug)
        )
    ).scalar_one_or_none()


def _assert_usable_as_resource(slug: str) -> None:
    """List tokens filtered by the slug, create one, save a schema."""
    with TestClient(app) as client:
        listed = client.get("/api/v1/resource-tokens", params={"resource_id": slug})
        assert listed.status_code == 200, listed.text
        assert listed.json()["total"] == 0

        created = client.post("/api/v1/resource-tokens", json={"resource_id": slug})
        assert created.status_code == 201, created.text

        listed = client.get("/api/v1/resource-tokens", params={"resource_id": slug})
        assert listed.status_code == 200, listed.text
        assert listed.json()["total"] == 1

        schema = client.post(
            f"/api/v1/resources/{slug}/schema",
            json={
                "resource_id": slug,
                "field_definitions": [{"name": "title", "type": "text", "description": "Title"}],
            },
        )
        assert schema.status_code == 201, schema.text
        assert schema.json()["schema_version"] == 1


@pytest.mark.asyncio
async def test_rest_put_creates_the_resources_row(world, db_session):
    slug = f"docs-{world['tag']}"
    assert await _resource_row(db_session, world["ws_id"], slug) is None

    with TestClient(app) as client:
        response = client.put(f"/api/v1/contexts/{world['ctx_id']}", json={"resource_id": slug})
    assert response.status_code == 200, response.text
    assert response.json()["resource_id"] == slug

    row = await _resource_row(db_session, world["ws_id"], slug)
    assert row is not None
    assert row.created_by == world["owner"]
    assert row.name == "Docs 3118"

    _assert_usable_as_resource(slug)


@pytest.mark.asyncio
async def test_mcp_update_context_creates_the_resources_row(world, db_session):
    slug = f"docs_{world['tag']}"
    with (
        patch("db.base.get_db", new=_mcp_db(world["engine"])),
        patch("mcp_server.tools.context._log_tool_usage", new=AsyncMock()),
    ):
        result = await handle_update_context(
            {"context_id": str(world["ctx_id"]), "resource_id": slug},
            world["owner"],
            world["ws_id"],
        )
    assert json.loads(result[0].text)["status"] == "success", result[0].text

    row = await _resource_row(db_session, world["ws_id"], slug)
    assert row is not None
    assert row.created_by == world["owner"]
    assert row.name == "Docs 3118"

    _assert_usable_as_resource(slug)


@pytest.mark.asyncio
async def test_rest_change_creates_the_new_row_and_revokes_the_old_tokens(world, db_session):
    old, new = f"old-{world['tag']}", f"new-{world['tag']}"
    with TestClient(app) as client:
        response = client.put(f"/api/v1/contexts/{world['ctx_id']}", json={"resource_id": old})
        assert response.status_code == 200, response.text
        minted = client.post("/api/v1/resource-tokens", json={"resource_id": old})
        assert minted.status_code == 201, minted.text

        response = client.put(f"/api/v1/contexts/{world['ctx_id']}", json={"resource_id": new})
        assert response.status_code == 200, response.text

    old_row = await _resource_row(db_session, world["ws_id"], old)
    assert old_row is not None, "the old row stays (#1863 keeps its tokens listed)"
    old_pk = old_row.id
    assert await _resource_row(db_session, world["ws_id"], new) is not None
    active = (
        await db_session.execute(
            select(ResourceToken.is_active).where(ResourceToken.resource_pk == old_pk)
        )
    ).scalar_one()
    assert active is False

    _assert_usable_as_resource(new)


@pytest.mark.asyncio
async def test_mcp_change_creates_the_new_row_and_revokes_the_old_tokens(world, db_session):
    old, new = f"old_{world['tag']}", f"new_{world['tag']}"
    with (
        patch("db.base.get_db", new=_mcp_db(world["engine"])),
        patch("mcp_server.tools.context._log_tool_usage", new=AsyncMock()),
    ):
        for slug in (old, new):
            if slug == new:
                old_pk = (await _resource_row(db_session, world["ws_id"], old)).id
                await ResourceTokenManager(db_session).create_token(
                    old, resource_pk=old_pk, workspace_id=world["ws_id"], created_by=world["owner"]
                )
                await db_session.commit()
            result = await handle_update_context(
                {"context_id": str(world["ctx_id"]), "resource_id": slug},
                world["owner"],
                world["ws_id"],
            )
            assert json.loads(result[0].text)["status"] == "success", result[0].text

    old_row = await _resource_row(db_session, world["ws_id"], old)
    assert old_row is not None
    active = (
        await db_session.execute(
            select(ResourceToken.is_active).where(ResourceToken.resource_pk == old_row.id)
        )
    ).scalar_one()
    assert active is False
    assert await _resource_row(db_session, world["ws_id"], new) is not None

    _assert_usable_as_resource(new)


@pytest.mark.asyncio
async def test_existing_row_is_reused_not_duplicated(world, db_session):
    """A row left by an earlier context of the slug is bound, not duplicated."""
    slug = f"kept-{world['tag']}"
    kept = Resource(workspace_id=world["ws_id"], resource_id=slug, name="Earlier", created_by="x")
    db_session.add(kept)
    await db_session.commit()

    with TestClient(app) as client:
        response = client.put(f"/api/v1/contexts/{world['ctx_id']}", json={"resource_id": slug})
    assert response.status_code == 200, response.text

    row = await _resource_row(db_session, world["ws_id"], slug)
    assert row is not None and row.id == kept.id
    assert row.name == "Earlier"


async def _id_without_row(world, db_session, slug: str) -> None:
    """A context that got its ID before the fix: the slug, no ``resources`` row."""
    await db_session.execute(
        Context.__table__.update().where(Context.id == world["ctx_id"]).values(resource_id=slug)
    )
    await db_session.commit()
    assert await _resource_row(db_session, world["ws_id"], slug) is None


@pytest.mark.asyncio
async def test_rest_same_slug_again_repairs_the_missing_row(world, db_session):
    slug = f"same-{world['tag']}"
    await _id_without_row(world, db_session, slug)

    with TestClient(app) as client:
        response = client.put(f"/api/v1/contexts/{world['ctx_id']}", json={"resource_id": slug})
    assert response.status_code == 200, response.text

    row = await _resource_row(db_session, world["ws_id"], slug)
    assert row is not None
    assert row.created_by == world["owner"]
    _assert_usable_as_resource(slug)


@pytest.mark.asyncio
async def test_mcp_same_slug_again_repairs_the_missing_row(world, db_session):
    slug = f"same_{world['tag']}"
    await _id_without_row(world, db_session, slug)

    with (
        patch("db.base.get_db", new=_mcp_db(world["engine"])),
        patch("mcp_server.tools.context._log_tool_usage", new=AsyncMock()),
    ):
        result = await handle_update_context(
            {"context_id": str(world["ctx_id"]), "resource_id": slug},
            world["owner"],
            world["ws_id"],
        )
    assert json.loads(result[0].text)["status"] == "success", result[0].text

    assert await _resource_row(db_session, world["ws_id"], slug) is not None
    _assert_usable_as_resource(slug)


@pytest.mark.asyncio
async def test_same_slug_again_keeps_the_tokens(world, db_session):
    """Re-sending the stored slug revokes nothing (only a change does)."""
    slug = f"keep-{world['tag']}"
    with TestClient(app) as client:
        assert (
            client.put(
                f"/api/v1/contexts/{world['ctx_id']}", json={"resource_id": slug}
            ).status_code
            == 200
        )
        assert client.post("/api/v1/resource-tokens", json={"resource_id": slug}).status_code == 201
        response = client.put(f"/api/v1/contexts/{world['ctx_id']}", json={"resource_id": slug})
        assert response.status_code == 200, response.text
        listed = client.get("/api/v1/resource-tokens", params={"resource_id": slug})
    assert listed.status_code == 200, listed.text
    assert [t["status"] for t in listed.json()["tokens"]] == ["active"]
