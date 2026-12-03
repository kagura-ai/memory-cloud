"""rollback_session on stored conversation turns (#3091), against Postgres.

A stored turn the session forgot is un-forgotten only while its context
still passes the stored-turn private-target rule (private, not public, no
resource id, not a connector target, trusted, no live share key) and while
the workspace's turn pool has room; otherwise the turn stays deleted and is
listed as skipped (``turn_not_private`` / ``turn_pool_full``). The ordinary
rows of the same session are restored as before. The un-forget statement
itself refuses a turn row in a context that fails the rule.

Every seeded row goes with its workspace. Needs the DB container.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from auth.agent_scope import set_agent_scope
from models.auth import Context, ShareKey, User, Workspace
from models.memory import TURN_SOURCE
from services import session_rollback as sr
from services.write_provenance import SessionPrincipal
from tests.integration.test_session_rollback_db import World
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine: AsyncEngine) -> AsyncIterator[World]:
    tag = uuid.uuid4().hex[:8]
    owner, member = f"owner-{tag}", f"member-{tag}"
    ws_id, ctx_id = uuid.uuid4(), uuid.uuid4()
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        session.add(User(user_id=owner, email=f"{owner}@example.com"))
        await session.flush()
        session.add(Workspace(id=ws_id, name=f"ws-{tag}", owner_user_id=owner))
        await session.flush()
        session.add(
            Context(id=ctx_id, workspace_id=ws_id, name="turns", created_by=owner, is_private=True)
        )
        await session.commit()
        try:
            yield World(
                workspace_id=ws_id,
                context_id=ctx_id,
                owner=owner,
                member=member,
                agent=uuid.uuid4(),
                session=session,
            )
        finally:
            set_agent_scope(None)
            await session.rollback()
            await session.execute(delete(ShareKey).where(ShareKey.context_id == ctx_id))
            await session.execute(delete(Workspace).where(Workspace.id == ws_id))
            await session.execute(delete(User).where(User.user_id == owner))
            await session.commit()


@pytest.fixture(autouse=True)
def _stubs() -> Any:
    with (
        patch(
            "services.permission_service.PermissionService.can_access_memory",
            AsyncMock(return_value=True),
        ),
        patch("db.qdrant.delete_points_from_qdrant", AsyncMock()),
        patch("services.sleep.undo.re_embed_memory_to_qdrant", AsyncMock(return_value=None)),
        patch("services.embedding_service.EmbeddingService", MagicMock()),
        patch("db.qdrant.update_memory_payload_in_qdrant", AsyncMock()),
    ):
        yield


async def _rollback(world: World, *, dry_run: bool = False) -> sr.RollbackResult:
    return await sr.rollback_session(
        world.session,
        scope=sr.SessionScope(world.context_id, "S1", SessionPrincipal(world.owner, None)),
        workspace_id=world.workspace_id,
        requested_by=world.owner,
        dry_run=dry_run,
        classify=lambda exc: "internal_error",
        new_correlation_id=lambda: "corr-test",
    )


async def _forget_turn_and_note(world: World) -> tuple[uuid.UUID, uuid.UUID]:
    """A stored turn and an ordinary note, both written earlier, forgotten by S1."""
    turn = await world.create(world.owner, None, type="conversation", source=TURN_SOURCE)
    note = await world.create(world.owner, None)
    await world.forget(turn, world.owner, "S1")
    await world.forget(note, world.owner, "S1")
    await world.session.commit()
    return turn, note


def _skips(result: sr.RollbackResult) -> dict[str, str]:
    return {item["memory_id"]: item["cause"] for item in result.summary["skipped_items"]}


async def test_private_context_restores_the_forgotten_turn(world: World) -> None:
    turn, note = await _forget_turn_and_note(world)

    result = await _rollback(world)
    await world.session.commit()

    assert result.status == "completed" and result.errors == []
    assert result.summary["restored"] == 2 and result.summary["skipped"] == 0
    assert (await world.row(turn))["deleted_at"] is None
    assert (await world.row(note))["deleted_at"] is None


@pytest.mark.parametrize("change", ["shared", "public", "resource", "share_key"])
async def test_a_context_no_longer_private_keeps_the_turn_deleted(
    world: World, change: str
) -> None:
    turn, note = await _forget_turn_and_note(world)
    if change == "share_key":
        world.session.add(
            ShareKey(
                key_hash=uuid.uuid4().hex + uuid.uuid4().hex,
                key_prefix="sk_test",
                name=f"k-{uuid.uuid4().hex[:6]}",
                user_id=world.owner,
                context_id=world.context_id,
                expires_at=utcnow() + timedelta(days=7),
            )
        )
    else:
        values: dict[str, Any] = {
            "shared": {"is_private": False},
            "public": {"is_private": False, "is_public": True},
            "resource": {"resource_id": "res-1"},
        }[change]
        await world.session.execute(
            update(Context).where(Context.id == world.context_id).values(**values)
        )
    await world.session.commit()

    plan = await _rollback(world, dry_run=True)
    planned = {item.memory_id: (item.action, item.cause) for item in plan.items}
    assert planned[turn] == (sr.ACTION_SKIP, "turn_not_private")
    assert planned[note] == (sr.ACTION_UNFORGET, None)

    result = await _rollback(world)
    await world.session.commit()

    assert result.status == "completed" and result.errors == []
    assert _skips(result) == {str(turn): "turn_not_private"}
    assert result.summary["restored"] == 1
    assert (await world.row(turn))["deleted_at"] is not None
    assert (await world.row(note))["deleted_at"] is None


async def test_a_full_turn_pool_keeps_the_turn_deleted(world: World) -> None:
    turn, note = await _forget_turn_and_note(world)
    # One live turn already fills a pool of one.
    await world.create(world.owner, None, type="conversation", source=TURN_SOURCE)
    await world.session.commit()

    with patch.object(
        Workspace, "effective_turn_memory_limit", new_callable=PropertyMock, return_value=1
    ):
        result = await _rollback(world)
    await world.session.commit()

    assert _skips(result) == {str(turn): "turn_pool_full"}
    assert (await world.row(turn))["deleted_at"] is not None
    assert (await world.row(note))["deleted_at"] is None


async def test_the_unforget_statement_refuses_a_turn_in_a_shared_context(world: World) -> None:
    from services.sleep.merge_retention import restore_forget_tombstone_stmt

    turn, note = await _forget_turn_and_note(world)
    await world.session.execute(
        update(Context).where(Context.id == world.context_id).values(is_private=False)
    )
    await world.session.commit()

    def stmt(memory_id: uuid.UUID) -> Any:
        return restore_forget_tombstone_stmt(
            memory_id,
            context_id=world.context_id,
            deleted_by=world.owner,
            agent_id=None,
            session_id=None,
        )

    assert (await world.session.execute(stmt(turn))).rowcount == 0  # type: ignore[attr-defined]
    assert (await world.session.execute(stmt(note))).rowcount == 1  # type: ignore[attr-defined]
    await world.session.rollback()

    await world.session.execute(
        update(Context).where(Context.id == world.context_id).values(is_private=True)
    )
    await world.session.commit()
    assert (await world.session.execute(stmt(turn))).rowcount == 1  # type: ignore[attr-defined]
    await world.session.rollback()


async def test_the_rollback_takes_the_workspace_lock_before_an_unforget_of_a_turn(
    world: World,
) -> None:
    """The sharing guards take the workspace row lock: a rollback that may
    un-forget a stored turn holds it until its commit, so a guard counts the
    turn it made live."""
    await _forget_turn_and_note(world)
    await _rollback(world)
    locked = await world.session.scalar(
        text(
            "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
            "WHERE l.pid = pg_backend_pid() AND c.relname = 'workspaces' "
            "AND l.mode = 'RowShareLock'"
        )
    )
    await world.session.commit()
    assert locked and locked >= 1
