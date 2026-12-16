"""Account erasure deletes every private context of the person.

In a workspace the subject does not solely own, a private context the subject
created used to survive the erasure with its text, under a pseudonymous
creator. Now every private context of the subject that does not pass to a
linked account of the same person (#1784) is deleted with its memories, in
every workspace. Memories in shared contexts stay under the pseudonym, and a
connector's write target still goes to the workspace's owner (#2422).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.workspace_roles import WorkspaceRole
from models.auth import Context, IdentityLink, Workspace
from models.memory import TURN_SOURCE, Memory


@pytest_asyncio.fixture(autouse=True)
async def _acting_admin_account(acting_accounts) -> None:
    """The acting admin is a real account (#3198): an admin write locks its
    actor's ``users`` row and refuses an id with none."""
    await acting_accounts("admin-runner", "operator")


pytestmark = pytest.mark.asyncio


@pytest.fixture
def external_stores():
    """No vector store or Redis: the Postgres pipeline only. Yields the mock
    of the post-commit per-context point delete."""
    points = AsyncMock(return_value=0)
    with (
        patch(
            "services.account_erasure_service.delete_user_points",
            new=AsyncMock(return_value={"kagura_memories": 0}),
        ),
        patch(
            "services.account_erasure_service.clear_co_activations", new=AsyncMock(return_value=0)
        ),
        patch(
            "services.account_erasure_service.clear_user_rate_limits",
            new=AsyncMock(return_value=0),
        ),
        patch(
            "services.account_erasure_service.get_redis_client",
            new=lambda: AsyncMock(setex=AsyncMock(), delete=AsyncMock()),
        ),
        patch("services.account_erasure_service.get_session_manager", new=lambda: None),
        patch(
            "services.security_notification_service.purge_user_notification_state",
            AsyncMock(return_value=0),
        ),
        patch("db.qdrant.delete_context_points_everywhere", new=points),
    ):
        yield points


async def _context(
    db: AsyncSession, workspace: Workspace, creator: str, *, private: bool, turns: bool = False
) -> UUID:
    context = Context(
        id=uuid4(),
        workspace_id=workspace.id,
        name=f"ctx_{uuid4().hex[:8]}",
        created_by=creator,
        is_private=private,
        store_turns=turns,
    )
    db.add(context)
    await db.flush()
    return context.id


async def _memory(
    db: AsyncSession, workspace: Workspace, context_id: UUID, author: str, *, turn: bool = False
) -> UUID:
    memory = Memory(
        id=uuid4(),
        user_id=author,
        workspace_id=workspace.id,
        context_id=context_id,
        summary="a summary long enough",
        content="text only its author has read",
        type="conversation" if turn else "note",
        client="pytest",
        **({"source": TURN_SOURCE} if turn else {}),
    )
    db.add(memory)
    await db.flush()
    return memory.id


async def _context_exists(db: AsyncSession, context_id: UUID) -> bool:
    return await db.scalar(select(Context.id).where(Context.id == context_id)) is not None


async def _memory_author(db: AsyncSession, memory_id: UUID) -> str | None:
    return await db.scalar(select(Memory.user_id).where(Memory.id == memory_id))


async def test_private_contexts_in_someone_elses_workspace_are_deleted(
    db_session: AsyncSession, connector_world, external_stores
):
    world = connector_world
    target = await world.user("target")
    other = await world.user("other")
    owner = f"owner_{uuid4().hex[:8]}"
    ws = await world.workspace(owner, **{target: WorkspaceRole.MEMBER, other: WorkspaceRole.MEMBER})
    ws_id = ws.id

    private_ctx = await _context(db_session, ws, target, private=True, turns=True)
    note = await _memory(db_session, ws, private_ctx, target)
    turn = await _memory(db_session, ws, private_ctx, target, turn=True)
    # A row another account wrote while the context was shared: nobody but
    # the creator could open the context since.
    others_row = await _memory(db_session, ws, private_ctx, other)

    shared_ctx = await _context(db_session, ws, target, private=False)
    shared_note = await _memory(db_session, ws, shared_ctx, target)

    # The subject's own deleted private context goes too.
    deleted_ctx = await _context(db_session, ws, target, private=True)
    context = await db_session.get(Context, deleted_ctx)
    assert context is not None
    from utils.datetime import utcnow

    context.deleted_at = utcnow()
    await db_session.flush()

    counts = await world.erase(target)

    assert not await _context_exists(db_session, private_ctx)
    assert not await _context_exists(db_session, deleted_ctx)
    for memory_id in (note, turn, others_row):
        assert await _memory_author(db_session, memory_id) is None
    # A shared context stays, under the pseudonym, as before.
    assert await _context_exists(db_session, shared_ctx)
    pseudonymous = await db_session.scalar(
        select(Context.created_by).where(Context.id == shared_ctx)
    )
    assert pseudonymous not in (None, target)
    shared_author = await _memory_author(db_session, shared_note)
    assert shared_author not in (None, target)

    assert counts["private_contexts_deleted"] == 2
    assert counts["private_context_memories_deleted"] == 3
    deleted_points = {call.args for call in external_stores.await_args_list}
    assert deleted_points == {(str(ws_id), str(private_ctx)), (str(ws_id), str(deleted_ctx))}


async def test_a_linked_account_still_takes_the_context(
    db_session: AsyncSession, connector_world, external_stores
):
    world = connector_world
    target = await world.user("target")
    linked = await world.user("linked")
    owner = f"owner_{uuid4().hex[:8]}"
    ws = await world.workspace(owner, **{target: WorkspaceRole.ADMIN, linked: WorkspaceRole.ADMIN})
    taken = await _context(db_session, ws, target, private=True)
    theirs = await _memory(db_session, ws, taken, linked)
    mine = await _memory(db_session, ws, taken, target)
    # No linked author: deleted.
    alone = await _context(db_session, ws, target, private=True)
    await _memory(db_session, ws, alone, target)
    group = uuid4()
    db_session.add_all(
        [
            IdentityLink(group_id=group, user_id=target, linked_by=target),
            IdentityLink(group_id=group, user_id=linked, linked_by=target),
        ]
    )
    await db_session.flush()

    counts = await world.erase(target)

    assert await db_session.scalar(select(Context.created_by).where(Context.id == taken)) == linked
    assert await _memory_author(db_session, theirs) == linked
    # The hand-over deletes the subject's own rows in it, as before.
    assert await _memory_author(db_session, mine) is None
    assert not await _context_exists(db_session, alone)
    assert counts["contexts_handed_over"] == 1
    assert counts["private_contexts_deleted"] == 1


async def test_a_connector_write_target_still_goes_to_the_owner(
    db_session: AsyncSession, connector_world, external_stores
):
    from sqlalchemy import update

    from models.resource import WorkspaceConnector

    world = connector_world
    target = await world.user("target")
    owner = f"owner_{uuid4().hex[:8]}"
    ws = await world.workspace(owner, **{target: WorkspaceRole.ADMIN})
    connector_id = (await world.connector(ws, by=target)).connector.id
    target_ctx = await _context(db_session, ws, target, private=True)
    await db_session.execute(
        update(WorkspaceConnector)
        .where(WorkspaceConnector.id == connector_id)
        .values(context_id=target_ctx)
    )
    await db_session.flush()

    counts = await world.erase(target)

    assert (
        await db_session.scalar(select(Context.created_by).where(Context.id == target_ctx)) == owner
    )
    assert counts["private_contexts_deleted"] == 0


async def test_rows_in_someone_elses_private_context_are_deleted(
    db_session: AsyncSession, connector_world, external_stores
):
    """The subject's rows in a private context another member created (written
    while it was shared) go with the subject, not under a pseudonym."""
    world = connector_world
    target = await world.user("target")
    other = await world.user("other")
    owner = f"owner_{uuid4().hex[:8]}"
    ws = await world.workspace(owner, **{target: WorkspaceRole.MEMBER, other: WorkspaceRole.MEMBER})
    others_ctx = await _context(db_session, ws, other, private=True)
    mine = await _memory(db_session, ws, others_ctx, target)
    theirs = await _memory(db_session, ws, others_ctx, other)
    shared_ctx = await _context(db_session, ws, other, private=False)
    shared_mine = await _memory(db_session, ws, shared_ctx, target)

    counts = await world.erase(target)

    assert await _memory_author(db_session, mine) is None
    assert await _memory_author(db_session, theirs) == other
    assert await _memory_author(db_session, shared_mine) not in (None, target)
    assert counts["memories_in_others_private_contexts_deleted"] == 1


async def test_resource_tokens_of_a_deleted_private_context_are_revoked(
    db_session: AsyncSession, connector_world, external_stores
):
    from models.resource import Resource, ResourceToken

    world = connector_world
    target = await world.user("target")
    owner = f"owner_{uuid4().hex[:8]}"
    ws = await world.workspace(owner, **{target: WorkspaceRole.MEMBER})
    slug = f"res-{uuid4().hex[:8]}"
    context = Context(
        id=uuid4(),
        workspace_id=ws.id,
        name=f"ctx_{uuid4().hex[:8]}",
        created_by=target,
        is_private=True,
        resource_id=slug,
    )
    resource = Resource(
        id=uuid4(), workspace_id=ws.id, resource_id=slug, name="r", created_by=target
    )
    db_session.add_all([context, resource])
    await db_session.flush()
    token = ResourceToken(
        resource_pk=resource.id,
        resource_id=slug,
        workspace_id=ws.id,
        token_hash=uuid4().hex,
        created_by=target,
        description="target's token",
    )
    db_session.add(token)
    await db_session.flush()
    token_id, context_id = token.id, context.id

    counts = await world.erase(target)

    assert not await _context_exists(db_session, context_id)
    active = await db_session.scalar(
        select(ResourceToken.is_active).where(ResourceToken.id == token_id)
    )
    assert active is False
    assert counts["private_context_resource_tokens_revoked"] == 1


async def _private_context_on(db_session: AsyncSession, ws: Workspace, creator: str, slug: str):
    context = Context(
        id=uuid4(),
        workspace_id=ws.id,
        name=f"ctx_{uuid4().hex[:8]}",
        created_by=creator,
        is_private=True,
        resource_id=slug,
    )
    db_session.add(context)
    await db_session.flush()
    return context.id


async def _token_on(db_session: AsyncSession, ws: Workspace, slug: str, creator: str):
    from models.resource import Resource, ResourceToken

    resource = Resource(
        id=uuid4(), workspace_id=ws.id, resource_id=slug, name="r", created_by=creator
    )
    db_session.add(resource)
    await db_session.flush()
    token = ResourceToken(
        resource_pk=resource.id,
        resource_id=slug,
        workspace_id=ws.id,
        token_hash=uuid4().hex,
        created_by=creator,
    )
    db_session.add(token)
    await db_session.flush()
    return resource.id, token.id


async def _token_active(db_session: AsyncSession, token_id: int) -> bool | None:
    from models.resource import ResourceToken

    return await db_session.scalar(
        select(ResourceToken.is_active).where(ResourceToken.id == token_id)
    )


async def test_a_connectors_tokens_survive_the_erasure(
    db_session: AsyncSession, connector_world, external_stores
):
    """A private context given a connector's ID (possible before such IDs
    were refused): erasing its creator leaves the connector's token."""
    from models.resource import WorkspaceConnector

    world = connector_world
    target = await world.user("target")
    owner = f"owner_{uuid4().hex[:8]}"
    ws = await world.workspace(owner, **{target: WorkspaceRole.MEMBER})
    slug = f"conn-{uuid4().hex[:8]}"
    resource_pk, token_id = await _token_on(db_session, ws, slug, owner)
    db_session.add(
        WorkspaceConnector(resource_pk=resource_pk, workspace_id=ws.id, connector_type="slack")
    )
    context_id = await _private_context_on(db_session, ws, target, slug)

    counts = await world.erase(target)

    assert not await _context_exists(db_session, context_id)
    assert await _token_active(db_session, token_id) is True
    assert counts["private_context_resource_tokens_revoked"] == 0


async def test_a_live_holders_tokens_survive_the_erasure(
    db_session: AsyncSession, connector_world, external_stores
):
    """A deleted private context keeps its ID; another live context of the
    workspace holds it now. Its tokens are the live holder's."""
    from utils.datetime import utcnow

    world = connector_world
    target = await world.user("target")
    owner = f"owner_{uuid4().hex[:8]}"
    ws = await world.workspace(owner, **{target: WorkspaceRole.MEMBER})
    slug = f"held-{uuid4().hex[:8]}"
    _, token_id = await _token_on(db_session, ws, slug, owner)
    deleted_id = await _private_context_on(db_session, ws, target, slug)
    await db_session.execute(
        Context.__table__.update().where(Context.id == deleted_id).values(deleted_at=utcnow())
    )
    db_session.add(
        Context(
            id=uuid4(),
            workspace_id=ws.id,
            name=f"ctx_{uuid4().hex[:8]}",
            created_by=owner,
            is_private=False,
            is_public=True,
            resource_id=slug,
        )
    )
    await db_session.flush()

    counts = await world.erase(target)

    assert not await _context_exists(db_session, deleted_id)
    assert await _token_active(db_session, token_id) is True
    assert counts["private_context_resource_tokens_revoked"] == 0
