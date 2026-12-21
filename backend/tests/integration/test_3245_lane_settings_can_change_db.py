"""#3245: ``lane_settings_can_change`` on the search config, on Postgres.

The GET answers, for each role, whether the caller may change the user facts
lane's caps and the experimental Sleep job switches, and the PUT agrees:
the workspace owner, a workspace admin and the context owner may (true, and a
cap change is written); a context editor may not (false, and a cap change is
refused with ``lane_settings_owner_only``); a viewer reads no search config at
all (403 on the GET). Real ``PermissionService`` over real membership rows.

Not executed in the local unit run — needs the DB container.

These tests commit, so the fixture deletes what it wrote.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.workspace_roles import ContextRole, WorkspaceRole
from models.auth import Context, ContextMember, User, Workspace, WorkspaceMember
from models.config import ContextSearchConfig
from models.schemas import ContextSearchConfigUpdate
from utils.exceptions import AuthorizationError

pytestmark = pytest.mark.asyncio(loop_scope="session")

_BASE = {
    "semantic_weight": 0.6,
    "bm25_weight": 0.4,
    "fetch_factor": 3,
    "use_rerank": False,
    "reranker_provider": "voyage",
    "reranker_model": "rerank-2",
}


@dataclass
class World:
    session: AsyncSession
    ctx: UUID
    users: dict[str, str]


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[World]:
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid4().hex[:8]
    roles = ("ws_owner", "ws_admin", "ctx_owner", "editor", "viewer", "ws_viewer")
    users = {role: f"lsc-{role}-{tag}" for role in roles}
    async with factory() as session:
        for user_id in users.values():
            session.add(
                User(email=f"{user_id}@example.test", user_id=user_id, name=user_id, role="user")
            )
        await session.flush()
        ws = Workspace(
            id=uuid4(),
            name=f"lsc-{tag}",
            plan_name="pro",
            owner_user_id=users["ws_owner"],
            daily_api_limit=50000,
            weekly_api_limit=250000,
        )
        session.add(ws)
        await session.flush()
        ctx = Context(
            id=uuid4(),
            workspace_id=ws.id,
            name=f"lsc-ctx-{tag}",
            created_by=users["ws_owner"],
            is_private=False,
        )
        session.add(ctx)
        await session.flush()

        def member(role: str, ws_role: WorkspaceRole, allowed: bool = True) -> WorkspaceMember:
            return WorkspaceMember(
                workspace_id=ws.id,
                user_id=users[role],
                role=ws_role,
                allowed_context_ids=[ctx.id] if allowed else None,
            )

        session.add_all(
            [
                WorkspaceMember(
                    workspace_id=ws.id, user_id=users["ws_owner"], role=WorkspaceRole.OWNER
                ),
                WorkspaceMember(
                    workspace_id=ws.id, user_id=users["ws_admin"], role=WorkspaceRole.ADMIN
                ),
                member("ctx_owner", WorkspaceRole.MEMBER),
                member("editor", WorkspaceRole.MEMBER),
                member("viewer", WorkspaceRole.MEMBER),
                member("ws_viewer", WorkspaceRole.VIEWER),
                ContextMember(
                    context_id=ctx.id, user_id=users["ctx_owner"], role=ContextRole.OWNER
                ),
                ContextMember(context_id=ctx.id, user_id=users["editor"], role=ContextRole.EDITOR),
                ContextMember(context_id=ctx.id, user_id=users["viewer"], role=ContextRole.VIEWER),
            ]
        )
        await session.commit()
        ws_id, ctx_id = ws.id, ctx.id
        try:
            yield World(session=session, ctx=ctx_id, users=users)
        finally:
            await session.rollback()
            for stmt in (
                delete(ContextSearchConfig).where(ContextSearchConfig.context_id == ctx_id),
                delete(Workspace).where(Workspace.id == ws_id),
                delete(User).where(User.user_id.in_(list(users.values()))),
            ):
                try:
                    await session.execute(stmt)
                    await session.commit()
                except Exception:  # noqa: BLE001 - cleanup is best effort
                    await session.rollback()


async def _get(world: World, role: str):
    from api.routes.context_search_config import get_context_search_config

    return await get_context_search_config(
        world.ctx, {"user_id": world.users[role]}, db=world.session
    )


async def _put_rows(world: World, role: str, rows: int):
    from api.routes.context_search_config import update_context_search_config

    return await update_context_search_config(
        world.ctx,
        ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=rows),
        {"user_id": world.users[role]},
        db=world.session,
    )


async def _stored_rows(world: World) -> int | None:
    world.session.expire_all()
    return (
        await world.session.execute(
            select(ContextSearchConfig.user_facts_lane_rows).where(
                ContextSearchConfig.context_id == world.ctx
            )
        )
    ).scalar_one_or_none()


@pytest.mark.parametrize(("role", "rows"), [("ws_owner", 3), ("ws_admin", 4), ("ctx_owner", 5)])
async def test_an_owner_or_admin_reads_true_and_the_put_writes(world, role, rows):
    response = await _get(world, role)
    assert response.lane_settings_can_change is True

    saved = await _put_rows(world, role, rows)
    assert saved.user_facts_lane_rows == rows
    assert saved.lane_settings_can_change is True
    assert await _stored_rows(world) == rows


async def test_an_editor_reads_false_and_the_put_refuses(world):
    response = await _get(world, "editor")
    assert response.lane_settings_can_change is False
    # The rest of the search config is the editor's to read and change.
    assert response.content_chunks_can_change is False

    with pytest.raises(AuthorizationError) as exc:
        await _put_rows(world, "editor", 6)
    assert exc.value.reason == "lane_settings_owner_only"
    await world.session.rollback()
    assert await _stored_rows(world) is None


@pytest.mark.parametrize("role", ["viewer", "ws_viewer"])
async def test_a_viewer_reads_no_search_config(world, role):
    with pytest.raises(AuthorizationError) as exc:
        await _get(world, role)
    assert exc.value.status_code == 403
