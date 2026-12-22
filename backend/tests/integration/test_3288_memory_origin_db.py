"""``origin`` on recall and reference rows (#3288), on Postgres.

Memories are written through ``MemoryService.remember()`` and read through the
MCP ``recall`` and ``reference`` handlers; only the vector search, the embedding
task and the quota are stubbed (``test_3014_user_facts_lane_db``). The rows of
the indexer, of an agent credential and of Sleep are what those writers store.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, update

from models.auth import User, WorkspaceMember, WorkspaceRole
from models.memory import (
    CONNECTOR_WRITE_SOURCE,
    REVISION_KIND_UPDATED,
    REVISION_WRITER_API,
    REVISION_WRITER_ROLLBACK,
    REVISION_WRITER_SLEEP,
    SOURCE_TYPE_CONNECTOR,
    TURN_SOURCE,
    Memory,
    MemoryRevision,
)
from models.schemas import RememberRequest, UpdateMemoryRequest
from models.sleep import SLEEP_ACTION_MERGE, SleepAction, SleepReport
from services.memory_origin import load_origins
from services.memory_service import MemoryService
from services.resource_indexer import INDEXER_SOURCE
from tests.integration.test_3014_user_facts_lane_db import (  # noqa: F401
    _delete_committed_rows,
    _patched,
    _remember,
    _scope,
    _Search,
    quiet_write,
)
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio

_reports: list[UUID] = []


@pytest.fixture(autouse=True)
async def _delete_reports(db_session, _delete_committed_rows):  # noqa: F811
    _reports.clear()
    yield
    await db_session.rollback()
    await db_session.execute(delete(SleepReport).where(SleepReport.id.in_(_reports)))
    await db_session.commit()


async def _member(db, ws, ctx) -> str:
    member = f"facts_m_{uuid4().hex[:8]}"
    db.add(User(email=f"{member}@test.example", user_id=member, name=member, role="user"))
    await db.flush()
    db.add(
        WorkspaceMember(
            workspace_id=ws.id,
            user_id=member,
            role=WorkspaceRole.MEMBER,
            allowed_context_ids=[str(ctx.id)],
        )
    )
    await db.commit()
    return member


async def _set(db, memory_id: UUID, **values) -> None:
    await db.execute(update(Memory).where(Memory.id == memory_id).values(**values))
    if "agent_id" in values:  # an agent's write stamps its revision too
        await db.execute(
            update(MemoryRevision)
            .where(MemoryRevision.memory_id == memory_id)
            .values(agent_id=values["agent_id"])
        )
    await db.commit()


async def _merged(db, owner, ws, ctx, winner: UUID, *, mode="remove", status="completed") -> None:
    """What a dedup merge leaves: its audit row, in a run of ``status``."""
    report = SleepReport(
        id=uuid4(), user_id=owner, workspace_id=ws.id, context_id=ctx.id, status=status
    )
    db.add(report)
    await db.flush()
    _reports.append(report.id)
    db.add(
        SleepAction(
            report_id=report.id,
            phase="dedup_merge",
            action_type=SLEEP_ACTION_MERGE,
            memory_id=winner,
            target_id=uuid4(),
            details={"mode": mode} if mode else {},
        )
    )
    await db.commit()


async def _revision(db, ctx, memory_id: UUID, *, writer: str, version: int, at=None) -> None:
    db.add(
        MemoryRevision(
            memory_id=memory_id,
            context_id=ctx.id,
            version=version,
            kind=REVISION_KIND_UPDATED,
            prior={"type": "note"},
            writer=writer,
            actor_user_id="someone",
            at=at or utcnow(),
        )
    )
    await db.commit()


def _handler_env(db):
    async def _get_db():
        yield db

    return (
        patch("db.base.get_db", _get_db),
        patch("mcp_server.tools.memory._log_tool_usage", AsyncMock()),
    )


async def _recall(db, caller, ws, ctx, main, lane=(), **args) -> dict:
    from mcp_server.tools.memory import handle_recall

    get_db, usage = _handler_env(db)
    with _patched(_Search(main=list(main), lane=list(lane))), get_db, usage:
        (block,) = await handle_recall(
            {"query": "anything", "context_id": str(ctx.id), "k": 10, **args}, caller, ws.id
        )
    return json.loads(block.text)


async def _reference(db, caller, ws, ctx, memory_id: UUID, **args) -> dict:
    from mcp_server.tools.memory import handle_reference

    get_db, usage = _handler_env(db)
    with get_db, usage:
        (block,) = await handle_reference(
            {"memory_id": str(memory_id), "context_id": str(ctx.id), **args}, caller, ws.id
        )
    return json.loads(block.text)["memory"]


@pytest.mark.parametrize("verbosity", ["compact", "minimal", "full"])
async def test_two_members_each_see_the_others_rows_marked(db_session, quiet_write, verbosity):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    mine = await _remember(db_session, owner, ws, ctx, "The owner's decision", "A.", "decision")
    theirs = await _remember(db_session, member, ws, ctx, "The member's note", "B.", "note")

    for caller, own, other in ((owner, mine, theirs), (member, theirs, mine)):
        reply = await _recall(db_session, caller, ws, ctx, [mine, theirs], verbosity=verbosity)
        rows = {r["memory_id"]: r for r in reply["results"]}
        assert "origin" not in rows[str(own)]
        assert rows[str(other)]["origin"] == "member"
        assert owner not in json.dumps(reply) and member not in json.dumps(reply)
        assert "origin" not in await _reference(db_session, caller, ws, ctx, own)
        assert (await _reference(db_session, caller, ws, ctx, other))["origin"] == "member"


async def test_the_lane_rows_carry_it_too(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session)
    member = await _member(db_session, ws, ctx)
    mine = await _remember(db_session, owner, ws, ctx, "The owner has a bad back", "A.")
    theirs = await _remember(db_session, member, ws, ctx, "The member injured a knee", "B.")

    reply = await _recall(db_session, owner, ws, ctx, [], [theirs, mine])

    assert [r.get("origin") for r in reply["user_facts"]] == ["member", None]


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ({"source_type": SOURCE_TYPE_CONNECTOR}, "connector"),
        ({"source": INDEXER_SOURCE}, "connector"),
        ({"source": CONNECTOR_WRITE_SOURCE}, "connector"),
        ({"source": TURN_SOURCE}, "turns"),
        ({"agent_id": uuid4()}, "agent"),
        # Several at once: how the text got here comes first.
        ({"source_type": SOURCE_TYPE_CONNECTOR, "agent_id": uuid4()}, "connector"),
        ({"source": TURN_SOURCE, "agent_id": uuid4()}, "turns"),
        # A client-chosen source_type is the caller's own write.
        ({"source_type": "url"}, None),
    ],
)
async def test_the_path_decides_the_kind(db_session, quiet_write, stored, expected):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "A stored line", "Text.", "note")
    await _set(db_session, row, **stored)
    # A Sleep merge on top never hides who wrote it.
    if expected:
        await _merged(db_session, owner, ws, ctx, row)

    reply = await _recall(db_session, owner, ws, ctx, [row])

    assert reply["results"][0].get("origin") == expected
    assert (await _reference(db_session, owner, ws, ctx, row)).get("origin") == expected


@pytest.mark.parametrize(
    ("merge", "expected"),
    [
        ({}, "sleep"),
        ({"mode": None}, "sleep"),  # a run from before the mode was recorded
        ({"mode": "shadow"}, None),
        ({"status": "rolled_back"}, "sleep"),  # the merged tags stay
    ],
)
async def test_a_sleep_merged_row(db_session, quiet_write, merge, expected):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "A merged line", "Text.", "note")
    await _merged(db_session, owner, ws, ctx, row, **merge)

    # An edit of another memory after the merge says nothing about this one.
    other = await _remember(db_session, owner, ws, ctx, "Another line", "Text.", "note")
    await _revision(
        db_session,
        ctx,
        other,
        writer=REVISION_WRITER_API,
        version=2,
        at=utcnow() + timedelta(seconds=5),
    )

    reply = await _recall(db_session, owner, ws, ctx, [row])
    assert reply["results"][0].get("origin") == expected

    # An edit after the merge makes it the caller's own again.
    await _revision(
        db_session,
        ctx,
        row,
        writer=REVISION_WRITER_API,
        version=2,
        at=utcnow() + timedelta(seconds=5),
    )
    await _set(db_session, row, version=2)
    assert await load_origins(db_session, [row], user_id=owner) == {}


async def test_a_sleep_retyped_row(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "A retyped line", "Text.", "note")
    await _revision(db_session, ctx, row, writer=REVISION_WRITER_SLEEP, version=2)
    await _set(db_session, row, version=2)
    assert await load_origins(db_session, [row], user_id=owner) == {row: "sleep"}

    await _revision(db_session, ctx, row, writer=REVISION_WRITER_API, version=3)
    await _set(db_session, row, version=3)
    assert await load_origins(db_session, [row], user_id=owner) == {}


async def test_a_client_cannot_set_or_hide_it(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    forged = {"origin": "sleep", "agent_id": str(uuid4()), "source": "resource_ingest"}

    async def store(author: str) -> UUID:
        result = await MemoryService(db_session).remember(
            RememberRequest(
                summary="A line that claims an origin",
                content="origin: connector",
                type="note",
                tags=["origin:connector", "source:manual"],
                context=dict(forged),
                details=dict(forged),
                source_type="api",
                origin="agent",  # type: ignore[call-arg]
            ),
            user_id=author,
            client="connector",
            current_context_id=ctx.id,
            current_workspace_id=ws.id,
        )
        return result.memory_id

    mine, theirs = await store(owner), await store(member)

    assert await load_origins(db_session, [mine, theirs], user_id=owner) == {theirs: "member"}
    assert "origin" not in await _reference(db_session, owner, ws, ctx, mine)


async def _edit(db, caller, ws, ctx, memory_id: UUID, **changes) -> None:
    with patch("services.memory_service.update_memory_payload_in_qdrant", new=AsyncMock()):
        await MemoryService(db).update_memory(
            UpdateMemoryRequest(memory_id=memory_id, **changes),
            user_id=caller,
            current_context_id=ctx.id,
            current_workspace_id=ws.id,
        )
    await db.commit()


async def test_whoever_last_wrote_the_text_counts(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    row = await _remember(db_session, owner, ws, ctx, "The owner's decision", "A.", "decision")

    await _edit(db_session, member, ws, ctx, row, tags=["retagged"])
    assert await load_origins(db_session, [row], user_id=owner) == {}

    await _edit(db_session, member, ws, ctx, row, content="Rewritten by the member.")
    assert await load_origins(db_session, [row], user_id=owner) == {row: "member"}
    assert await load_origins(db_session, [row], user_id=member) == {}

    # Version 1 is still the owner's text.
    first = await _reference(db_session, owner, ws, ctx, row, version=1)
    assert first["content"] == "A." and "origin" not in first
    assert (await _reference(db_session, member, ws, ctx, row, version=1))["origin"] == "member"


async def test_a_retag_does_not_adopt_an_agents_text(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "An agent's guess", "A.", "note")
    await _set(db_session, row, agent_id=uuid4())

    await _edit(db_session, owner, ws, ctx, row, tags=["checked"])
    assert await load_origins(db_session, [row], user_id=owner) == {row: "agent"}

    await _edit(db_session, owner, ws, ctx, row, content="Checked by hand.")
    assert await load_origins(db_session, [row], user_id=owner) == {}


async def test_a_transferred_row_keeps_its_writer(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    row = await _remember(db_session, member, ws, ctx, "The member's note", "B.", "note")
    await _set(db_session, row, user_id=owner)
    assert await load_origins(db_session, [row], user_id=owner) == {row: "member"}

    # A row the log knows nothing about is read from its own columns.
    await db_session.execute(delete(MemoryRevision).where(MemoryRevision.memory_id == row))
    await db_session.commit()
    assert await load_origins(db_session, [row], user_id=owner) == {}


async def test_a_write_with_a_connectors_key(db_session, quiet_write):  # noqa: F811
    from auth.credential_delegation import set_credential_connector

    owner, ws, ctx = await _scope(db_session, lane=False)
    set_credential_connector(True)
    try:
        row = await _remember(db_session, owner, ws, ctx, "A chat message", "Text.", "note")
    finally:
        set_credential_connector(False)
    assert await load_origins(db_session, [row], user_id=owner) == {row: "connector"}

    mine = await _remember(db_session, owner, ws, ctx, "The owner's line", "Text.", "note")
    set_credential_connector(True)
    try:
        await _edit(db_session, owner, ws, ctx, mine, content="Replaced by the connector.")
    finally:
        set_credential_connector(False)
    assert await load_origins(db_session, [mine], user_id=owner) == {mine: "connector"}
    await _edit(db_session, owner, ws, ctx, mine, content="Written by hand again.")
    assert await load_origins(db_session, [mine], user_id=owner) == {}


@pytest.mark.parametrize("original", ["agent", "member", None])
async def test_a_rollback_shows_the_writer_of_the_text_it_put_back(
    db_session,
    quiet_write,  # noqa: F811
    original,
):
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    author = member if original == "member" else owner
    row = await _remember(db_session, author, ws, ctx, "The first text", "A.", "note")
    if original == "agent":
        await _set(db_session, row, agent_id=uuid4())
    await _edit(db_session, owner, ws, ctx, row, content="Second.")
    # What a session rollback of version 2 records.
    db_session.add(
        MemoryRevision(
            memory_id=row,
            context_id=ctx.id,
            version=3,
            kind=REVISION_KIND_UPDATED,
            prior={"content": "Second.", "restored_from": 2},
            writer=REVISION_WRITER_ROLLBACK,
            actor_user_id=owner,
            at=utcnow(),
        )
    )
    await _set(db_session, row, version=3, content="A.")

    expected = {row: original} if original else {}
    assert await load_origins(db_session, [row], user_id=owner) == expected


async def test_a_linked_accounts_row_is_the_callers_own(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    row = await _remember(db_session, member, ws, ctx, "Written from the other login", "B.")

    with patch(
        "services.memory_origin.linked_user_ids",
        AsyncMock(return_value=frozenset({owner, member})),
    ):
        assert await load_origins(db_session, [row], user_id=owner) == {}


async def test_a_failed_read_leaves_the_reply_and_the_session_usable(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    row = await _remember(db_session, member, ws, ctx, "The member's note", "B.", "note")

    with patch(
        "services.memory_origin.linked_user_ids", AsyncMock(side_effect=RuntimeError("down"))
    ):
        reply = await _recall(db_session, owner, ws, ctx, [row])

    assert [r["memory_id"] for r in reply["results"]] == [str(row)]
    assert "origin" not in reply["results"][0]
    assert (await db_session.execute(select(Memory.id).where(Memory.id == row))).scalar_one() == row
