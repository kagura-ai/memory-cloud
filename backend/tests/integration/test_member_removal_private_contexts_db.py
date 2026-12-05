"""Member removal deletes the member's private contexts; it never hands them over.

``WorkspaceService.remove_member``: the removed member's private contexts in
the workspace are deleted the way an ordinary context deletion does it (every
memory tombstoned, stored conversation turns included), the member's rows in
someone else's private context are tombstoned, and nothing in a private
context passes to the workspace owner. Shared contexts and the member's
memories in them still move to the owner. A private context a linked account
of the same person wrote in passes to that account (#1784). The removal
leaves one ``audit_logs`` row with counts only.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.workspace_roles import WorkspaceRole
from models.auth import AuditLog, Context, IdentityLink, Workspace
from models.deferred_point_delete import DeferredPointDelete
from models.memory import TURN_SOURCE, Memory

# Literal values (``services.context_service.MEMBER_REMOVAL_ACTOR``,
# ``services.workspace_service.MEMBER_REMOVAL_SETTLED_ACTION``), so the module
# also imports on a base without them and ``test_nothing_in_a_private_context_
# reaches_the_owner`` fails there on its assertions.
MEMBER_REMOVAL_ACTOR = "system:member-removal"
MEMBER_REMOVAL_SETTLED_ACTION = "workspace_member_removed_data"


def test_the_literals_match_the_code():
    from services.context_service import MEMBER_REMOVAL_ACTOR as actor
    from services.workspace_service import MEMBER_REMOVAL_SETTLED_ACTION as action

    assert (actor, action) == (MEMBER_REMOVAL_ACTOR, MEMBER_REMOVAL_SETTLED_ACTION)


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
    db: AsyncSession,
    workspace: Workspace,
    context_id: UUID,
    author: str,
    *,
    turn: bool = False,
    tombstoned: bool = False,
) -> UUID:
    from utils.datetime import utcnow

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
        **({"deleted_at": utcnow(), "deleted_by": author} if tombstoned else {}),
    )
    db.add(memory)
    await db.flush()
    return memory.id


async def _rows(db: AsyncSession, ids: list[UUID]) -> dict[UUID, tuple[str, bool, str | None]]:
    """``{id: (user_id, tombstoned, deleted_by)}`` read fresh."""
    rows = await db.execute(
        select(Memory.id, Memory.user_id, Memory.deleted_at, Memory.deleted_by).where(
            Memory.id.in_(ids)
        )
    )
    return {r.id: (r.user_id, r.deleted_at is not None, r.deleted_by) for r in rows}


async def _context_row(db: AsyncSession, context_id: UUID) -> tuple[str, bool, str | None]:
    row = (
        await db.execute(
            select(Context.created_by, Context.deleted_at, Context.deleted_by).where(
                Context.id == context_id
            )
        )
    ).one()
    return row.created_by, row.deleted_at is not None, row.deleted_by


async def _settled_audits(db: AsyncSession, workspace_id: UUID) -> list[AuditLog]:
    return list(
        (
            await db.execute(
                select(AuditLog).where(
                    AuditLog.action == MEMBER_REMOVAL_SETTLED_ACTION,
                    AuditLog.resource == f"workspace:{workspace_id}",
                )
            )
        ).scalars()
    )


@pytest.fixture
async def queued_points(db_session: AsyncSession):
    """Collects memory ids whose deferred point deletes the test asserts on,
    and deletes those queue rows afterwards (no foreign key takes them)."""
    ids: list[UUID] = []
    yield ids
    await db_session.rollback()
    if ids:
        await db_session.execute(
            delete(DeferredPointDelete).where(DeferredPointDelete.memory_id.in_(ids))
        )
        await db_session.commit()


async def test_private_contexts_are_deleted_and_shared_ones_move(
    db_session: AsyncSession, connector_world, queued_points
):
    world = connector_world
    owner = await world.user("owner")
    member = await world.user("member")
    ws = await world.workspace(owner, **{member: WorkspaceRole.MEMBER})

    private_ctx = await _context(db_session, ws, member, private=True, turns=True)
    note = await _memory(db_session, ws, private_ctx, member)
    turn = await _memory(db_session, ws, private_ctx, member, turn=True)
    old_turn = await _memory(db_session, ws, private_ctx, member, turn=True, tombstoned=True)

    shared_ctx = await _context(db_session, ws, member, private=False)
    shared_note = await _memory(db_session, ws, shared_ctx, member)

    # The owner's private context holds a row the member wrote while it was
    # shared: the owner never saw it there (a private context lists its
    # creator's own rows) and must not get it now.
    owners_private = await _context(db_session, ws, owner, private=True)
    written_in_owners = await _memory(db_session, ws, owners_private, member)
    owners_own = await _memory(db_session, ws, owners_private, owner)
    queued_points.append(written_in_owners)

    ws_id = ws.id
    await world.remove(ws_id, member)

    assert await _context_row(db_session, private_ctx) == (member, True, MEMBER_REMOVAL_ACTOR)
    rows = await _rows(
        db_session, [note, turn, old_turn, shared_note, written_in_owners, owners_own]
    )
    # Nothing in a private context passes to the owner.
    assert rows[note] == (member, True, MEMBER_REMOVAL_ACTOR)
    assert rows[turn] == (member, True, MEMBER_REMOVAL_ACTOR)
    # (the removal clears a departing member's id from ``deleted_by``, as before)
    assert rows[old_turn] == (member, True, None)
    assert rows[written_in_owners] == (member, True, MEMBER_REMOVAL_ACTOR)
    assert rows[owners_own] == (owner, False, None)
    # Shared contexts and the memories in them still move.
    assert await _context_row(db_session, shared_ctx) == (owner, False, None)
    assert rows[shared_note] == (owner, False, None)

    queued = (
        await db_session.execute(
            select(DeferredPointDelete.point_id).where(
                DeferredPointDelete.memory_id == written_in_owners
            )
        )
    ).scalars()
    assert list(queued) == [written_in_owners]

    [audit] = await _settled_audits(db_session, ws_id)
    assert audit.user_id == "system:member-removal"
    assert audit.user_metadata == {
        "private_contexts_deleted": 1,
        "private_contexts_to_linked_account": 0,
        "private_memories_deleted": 3,
        "shared_contexts_moved": 1,
        "memories_moved": 1,
    }


async def test_the_record_names_the_acting_owner_and_no_member(
    db_session: AsyncSession, connector_world
):
    from services.workspace_service import WorkspaceService

    world = connector_world
    owner = await world.user("owner")
    member = await world.user("member")
    ws = await world.workspace(owner, **{member: WorkspaceRole.MEMBER})
    await _memory(db_session, ws, await _context(db_session, ws, member, private=True), member)
    await db_session.commit()

    ws_id = ws.id
    await WorkspaceService(db_session).remove_member(ws_id, member, actor_user_id=owner)

    [audit] = await _settled_audits(db_session, ws_id)
    assert (audit.user_id, audit.user_email) == (owner, f"{owner}@example.com")
    assert member not in str(audit.user_metadata)
    assert audit.user_metadata["private_contexts_deleted"] == 1
    assert audit.user_metadata["memories_moved"] == 0


async def test_a_linked_account_of_the_same_person_takes_the_context(
    db_session: AsyncSession, connector_world
):
    world = connector_world
    owner = await world.user("owner")
    member = await world.user("member")
    linked = await world.user("linked")
    ws = await world.workspace(owner, **{member: WorkspaceRole.MEMBER, linked: WorkspaceRole.ADMIN})
    private_ctx = await _context(db_session, ws, member, private=True)
    mine = await _memory(db_session, ws, private_ctx, member)
    theirs = await _memory(db_session, ws, private_ctx, linked)
    # A private context the linked account created, where the member wrote.
    linked_ctx = await _context(db_session, ws, linked, private=True)
    mine_in_linked = await _memory(db_session, ws, linked_ctx, member)
    group = uuid4()
    db_session.add_all(
        [
            IdentityLink(group_id=group, user_id=member, linked_by=member),
            IdentityLink(group_id=group, user_id=linked, linked_by=member),
        ]
    )
    await db_session.flush()

    ws_id = ws.id
    await world.remove(ws_id, member)

    assert await _context_row(db_session, private_ctx) == (linked, False, None)
    rows = await _rows(db_session, [mine, theirs, mine_in_linked])
    # Same person: the rows stay readable through the link, none goes to the owner.
    assert rows[mine] == (member, False, None)
    assert rows[theirs] == (linked, False, None)
    assert rows[mine_in_linked] == (member, False, None)
    [audit] = await _settled_audits(db_session, ws_id)
    assert audit.user_metadata["private_contexts_deleted"] == 0
    assert audit.user_metadata["private_contexts_to_linked_account"] == 1
    assert audit.user_metadata["memories_moved"] == 0


async def test_a_deleted_private_context_keeps_its_creator(
    db_session: AsyncSession, connector_world
):
    """A private context deleted before the removal is not re-owned either:
    the tombstone sweep erases it where it is."""
    from utils.datetime import utcnow

    world = connector_world
    owner = await world.user("owner")
    member = await world.user("member")
    ws = await world.workspace(owner, **{member: WorkspaceRole.MEMBER})
    ctx = await _context(db_session, ws, member, private=True)
    row = await _memory(db_session, ws, ctx, member, tombstoned=True)
    context = await db_session.get(Context, ctx)
    assert context is not None
    context.deleted_at = utcnow()
    context.deleted_by = member
    await db_session.flush()

    ws_id = ws.id
    await world.remove(ws_id, member)

    assert (await _context_row(db_session, ctx))[:2] == (member, True)
    assert (await _rows(db_session, [row]))[row][0] == member
    [audit] = await _settled_audits(db_session, ws_id)
    assert audit.user_metadata["private_contexts_deleted"] == 0
    assert audit.user_metadata["shared_contexts_moved"] == 0


async def test_nothing_in_a_private_context_reaches_the_owner(
    db_session: AsyncSession, connector_world
):
    """The proof for the base: before the change the owner became the creator
    of the member's private context and the author of every row in it."""
    world = connector_world
    owner = await world.user("owner")
    member = await world.user("member")
    ws = await world.workspace(owner, **{member: WorkspaceRole.MEMBER})
    ctx = await _context(db_session, ws, member, private=True)
    row = await _memory(db_session, ws, ctx, member, turn=True)

    await world.remove(ws.id, member)

    created_by, deleted, _ = await _context_row(db_session, ctx)
    assert created_by != owner
    assert deleted
    author, tombstoned, _ = (await _rows(db_session, [row]))[row]
    assert author != owner
    assert tombstoned


async def test_another_authors_row_goes_with_the_private_context(
    db_session: AsyncSession, connector_world
):
    """A row someone else wrote while the member's context was shared is
    deleted with the context, under its own author, never re-owned."""
    world = connector_world
    owner = await world.user("owner")
    member = await world.user("member")
    other = await world.user("other")
    ws = await world.workspace(owner, **{member: WorkspaceRole.MEMBER, other: WorkspaceRole.MEMBER})
    ctx = await _context(db_session, ws, member, private=True)
    others_row = await _memory(db_session, ws, ctx, other)
    owners_row = await _memory(db_session, ws, ctx, owner)
    ws_id = ws.id

    await world.remove(ws_id, member)

    rows = await _rows(db_session, [others_row, owners_row])
    assert rows[others_row] == (other, True, MEMBER_REMOVAL_ACTOR)
    assert rows[owners_row] == (owner, True, MEMBER_REMOVAL_ACTOR)
    [audit] = await _settled_audits(db_session, ws_id)
    assert audit.user_metadata["private_memories_deleted"] == 2
    assert audit.user_metadata["memories_moved"] == 0


async def test_a_connector_write_target_moves_but_no_stored_turn_does(
    db_session: AsyncSession, connector_world
):
    """A connector's write target is the workspace's (#2422), private or not:
    it and the member's rows in it pass to the owner, as the route dialog
    says. A stored turn left in it (deleted, waiting for erasure) never moves."""
    from sqlalchemy import update

    from models.resource import WorkspaceConnector

    world = connector_world
    owner = await world.user("owner")
    member = await world.user("member")
    ws = await world.workspace(owner, **{member: WorkspaceRole.ADMIN})
    connector_id = (await world.connector(ws, by=member)).connector.id
    ctx = await _context(db_session, ws, member, private=True)
    await db_session.execute(
        update(WorkspaceConnector)
        .where(WorkspaceConnector.id == connector_id)
        .values(context_id=ctx)
    )
    ingested = await _memory(db_session, ws, ctx, member)
    old_turn = await _memory(db_session, ws, ctx, member, turn=True, tombstoned=True)
    ws_id = ws.id

    await world.remove(ws_id, member)

    assert await _context_row(db_session, ctx) == (owner, False, None)
    rows = await _rows(db_session, [ingested, old_turn])
    assert rows[ingested] == (owner, False, None)
    assert rows[old_turn][:2] == (member, True)
    [audit] = await _settled_audits(db_session, ws_id)
    assert audit.user_metadata["private_contexts_deleted"] == 0
    assert audit.user_metadata["shared_contexts_moved"] == 1


async def test_resource_tokens_of_a_deleted_private_context_are_revoked(
    db_session: AsyncSession, connector_world
):
    """As the REST delete does: a later context that takes the freed slug must
    not accept the ex-member's token, and the token is not re-owned."""
    from models.resource import Resource, ResourceToken

    world = connector_world
    owner = await world.user("owner")
    member = await world.user("member")
    ws = await world.workspace(owner, **{member: WorkspaceRole.MEMBER})
    slug = f"res-{uuid4().hex[:8]}"
    context = Context(
        id=uuid4(),
        workspace_id=ws.id,
        name=f"ctx_{uuid4().hex[:8]}",
        created_by=member,
        is_private=True,
        resource_id=slug,
    )
    resource = Resource(
        id=uuid4(), workspace_id=ws.id, resource_id=slug, name="r", created_by=member
    )
    db_session.add_all([context, resource])
    await db_session.flush()
    token = ResourceToken(
        resource_pk=resource.id,
        resource_id=slug,
        workspace_id=ws.id,
        token_hash=uuid4().hex,
        created_by=member,
        description="member's token",
    )
    db_session.add(token)
    await db_session.flush()
    token_id = token.id

    await world.remove(ws.id, member)

    row = (
        await db_session.execute(
            select(ResourceToken.is_active, ResourceToken.created_by).where(
                ResourceToken.id == token_id
            )
        )
    ).one()
    assert (row.is_active, row.created_by) == (False, member)
