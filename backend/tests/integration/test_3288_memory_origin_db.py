"""``origin`` on recall and reference rows (#3288), on Postgres.

Memories are written through ``MemoryService.remember()`` and read through the
MCP ``recall`` and ``reference`` handlers; only the vector search, the embedding
task and the quota are stubbed (``test_3014_user_facts_lane_db``). The rows of
the indexer, of an agent credential and of Sleep are what those writers store.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.auth import Context, User, WorkspaceMember, WorkspaceRole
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
from services.memory_origin import (
    clear_member_marks,
    keep_writer_on_transfer,
    load_origins,
    marked_as,
)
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


async def _older_than_the_log(db, memory_id: UUID) -> None:
    await db.execute(delete(MemoryRevision).where(MemoryRevision.memory_id == memory_id))
    await _set(db, memory_id, created_at=datetime(2020, 1, 1))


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


async def test_an_edit_during_the_run_does_not_hide_the_merge(db_session, quiet_write):  # noqa: F811
    """The action carries its own time, not the start of Sleep's transaction."""
    from services.sleep.reporter import SleepReporter

    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "A merged line", "Text.", "note")
    await _merged(db_session, owner, ws, ctx, row, mode="shadow")
    began = await db_session.scalar(select(func.now()))
    await _revision(db_session, ctx, row, writer=REVISION_WRITER_API, version=2)
    action = await SleepReporter(db_session).add_action(
        _reports[-1], "dedup_merge", SLEEP_ACTION_MERGE, row, uuid4(), {"mode": "remove"}
    )
    await db_session.commit()
    assert action.created_at > began.replace(tzinfo=None)
    assert await load_origins(db_session, [row], user_id=owner) == {row: "sleep"}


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
    # The summary is still the owner's: for both, a part is somebody else's.
    assert await load_origins(db_session, [row], user_id=member) == {row: "member"}
    await _edit(db_session, member, ws, ctx, row, summary="The member's own summary")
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
    assert await load_origins(db_session, [row], user_id=owner) == {row: "agent"}
    await _edit(db_session, owner, ws, ctx, row, summary="Rewritten by hand")
    assert await load_origins(db_session, [row], user_id=owner) == {}


async def test_a_transferred_row_keeps_its_writer(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    row = await _remember(db_session, member, ws, ctx, "The member's note", "B.", "note")
    await _set(db_session, row, user_id=owner)
    assert await load_origins(db_session, [row], user_id=owner) == {row: "member"}

    # A row the log knows nothing about is read from its own columns.
    await _older_than_the_log(db_session, row)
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
    # A corrected summary does not make the content the owner's.
    await _edit(db_session, owner, ws, ctx, mine, summary="The owner's corrected line")
    assert await load_origins(db_session, [mine], user_id=owner) == {mine: "connector"}
    # Nor on revisions older than ``text_fields``, which answer from ``prior``.
    await db_session.execute(
        update(MemoryRevision).where(MemoryRevision.memory_id == mine).values(text_fields=None)
    )
    await db_session.commit()
    assert await load_origins(db_session, [mine], user_id=owner) == {mine: "connector"}
    await _edit(db_session, owner, ws, ctx, mine, content="Written by hand again.")
    assert await load_origins(db_session, [mine], user_id=owner) == {}


async def _rolled_back(db, owner, ctx, row, *, version, restored_from, content) -> None:
    """What a session rollback of the versions from ``restored_from`` leaves."""
    marker = {} if restored_from is None else {"restored_from": restored_from}
    db.add(
        MemoryRevision(
            memory_id=row,
            context_id=ctx.id,
            version=version,
            kind=REVISION_KIND_UPDATED,
            prior={"content": "Reverted.", **marker},
            writer=REVISION_WRITER_ROLLBACK,
            actor_user_id=owner,
            at=utcnow(),
        )
    )
    await _set(db, row, version=version, content=content)


async def _as_agent(db, row, version: int) -> None:
    await db.execute(
        update(MemoryRevision)
        .where(MemoryRevision.memory_id == row, MemoryRevision.version == version)
        .values(agent_id=uuid4())
    )
    await db.commit()


@pytest.mark.parametrize("restored_from", [2, None])
@pytest.mark.parametrize("original", ["agent", "member", None])
async def test_a_rollback_shows_the_writer_of_the_text_it_put_back(
    db_session,
    quiet_write,  # noqa: F811
    original,
    restored_from,
):
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    author = member if original == "member" else owner
    row = await _remember(db_session, author, ws, ctx, "The first text", "A.", "note")
    if original == "agent":
        await _set(db_session, row, agent_id=uuid4())
    await _edit(db_session, owner, ws, ctx, row, content="Second.")
    await _rolled_back(
        db_session, owner, ctx, row, version=3, restored_from=restored_from, content="A."
    )

    expected = {row: original} if original else {}
    assert await load_origins(db_session, [row], user_id=owner) == expected


async def test_a_second_rollback_does_not_revive_an_undone_edit(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "The first text", "A.", "note")
    await _edit(db_session, owner, ws, ctx, row, content="An agent's text.")
    await _as_agent(db_session, row, 2)
    assert await load_origins(db_session, [row], user_id=owner) == {row: "agent"}

    await _rolled_back(db_session, owner, ctx, row, version=3, restored_from=2, content="A.")
    await _edit(db_session, owner, ws, ctx, row, content="Another text.")
    await _rolled_back(db_session, owner, ctx, row, version=5, restored_from=4, content="A.")
    assert await load_origins(db_session, [row], user_id=owner) == {}
    assert await load_origins(db_session, [row], user_id=owner, version=2) == {row: "agent"}


async def test_a_rollback_that_restored_only_tags(db_session, quiet_write):  # noqa: F811
    """The session put the text back itself, so its rollback names no text."""
    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "The first text", "A.", "note")
    for version, changes in ((2, {"content": "B."}), (3, {"content": "A.", "tags": ["x"]})):
        await _edit(db_session, owner, ws, ctx, row, **changes)
        await _as_agent(db_session, row, version)
    assert await load_origins(db_session, [row], user_id=owner) == {row: "agent"}
    db_session.add(
        MemoryRevision(
            memory_id=row,
            context_id=ctx.id,
            version=4,
            kind=REVISION_KIND_UPDATED,
            prior={"tags": ["x"], "restored_from": 2},
            writer=REVISION_WRITER_ROLLBACK,
            actor_user_id=owner,
            at=utcnow(),
        )
    )
    await _set(db_session, row, version=4)
    assert await load_origins(db_session, [row], user_id=owner) == {}


async def test_an_agents_retag_of_a_text_older_than_the_log(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "Written long ago", "A.", "note")
    await _older_than_the_log(db_session, row)
    await _edit(db_session, owner, ws, ctx, row, tags=["retagged"])
    await _set(db_session, row, agent_id=uuid4())
    assert await load_origins(db_session, [row], user_id=owner) == {}

    await _edit(db_session, owner, ws, ctx, row, content="An agent's text.")
    await _as_agent(db_session, row, 3)
    assert await load_origins(db_session, [row], user_id=owner) == {row: "agent"}
    assert await load_origins(db_session, [row], user_id=owner, version=1) == {}


async def test_a_context_merge_carries_the_writer(db_session, quiet_write):  # noqa: F811
    from auth.credential_delegation import set_credential_connector
    from services.context_service import ContextService

    owner, ws, source = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, source)
    targets = [
        Context(
            workspace_id=ws.id,
            created_by=owner,
            name=f"target_{uuid4().hex[:8]}",
        )
        for _ in range(2)
    ]
    db_session.add_all(targets)
    await db_session.commit()

    async def write(summary: str) -> UUID:
        return await _remember(
            db_session, owner, ws, source, f"Last written: {summary}", "A.", "note"
        )

    by_agent = await write("agent")
    await _set(db_session, by_agent, agent_id=uuid4())
    await _edit(db_session, owner, ws, source, by_agent, tags=["checked"])
    by_connector = await write("connector")
    set_credential_connector(True)
    try:
        await _edit(db_session, owner, ws, source, by_connector, content="From the connector.")
    finally:
        set_credential_connector(False)
    by_member = await write("the owner")
    await _edit(
        db_session,
        member,
        ws,
        source,
        by_member,
        summary="Last written: member",
        content="From the member.",
    )
    by_both = await write("both")
    await _edit(db_session, member, ws, source, by_both, content="From the member.")
    by_hand = await write("by hand")
    await _edit(db_session, owner, ws, source, by_hand, tags=["x"])
    await _as_agent(db_session, by_hand, 2)  # an agent only retagged it
    await _set_row_agent(db_session, by_hand)

    # A copy of a copy passes on what it carries.
    for origin_ctx, target in ((source, targets[0]), (targets[0], targets[1])):
        with (
            patch("services.permission_service.PermissionService.check_context_owner", AsyncMock()),
            patch("db.qdrant.copy_context_points", AsyncMock(return_value=set())),
        ):
            await ContextService(db_session).merge_contexts(owner, origin_ctx.id, target.id)
        copies = {
            summary.removeprefix("Last written: "): memory_id
            for memory_id, summary in await db_session.execute(
                select(Memory.id, Memory.summary).where(Memory.context_id == target.id)
            )
        }
        assert len(copies) == 5
        assert await load_origins(db_session, copies.values(), user_id=owner) == {
            copies["both"]: "member",
            **{copies[kind]: kind for kind in ("agent", "connector", "member")},
        }

        # The member recognises the text as their own; the rest is not theirs.
        assert await load_origins(db_session, copies.values(), user_id=member) == {
            copies["agent"]: "agent",
            copies["connector"]: "connector",
            copies["by hand"]: "member",
            copies["both"]: "member",
        }
        assert not any(
            member in json.dumps(mark)
            for mark in await db_session.scalars(
                select(Memory.carried_text_origin).where(Memory.context_id == target.id)
            )
        )

    # Account erasure leaves nothing that can be matched to the member.
    marked = select(Memory.id).where(marked_as(Memory, member))
    assert set(await db_session.scalars(marked)) >= {copies["member"]}
    await clear_member_marks(db_session, member)
    await db_session.commit()
    assert (await db_session.scalars(marked)).all() == []
    for caller in (owner, member):
        found = await load_origins(db_session, [copies["member"]], user_id=caller)
        assert found == {copies["member"]: "member"}

    # A retag of the copy changes nothing; a new text does.
    copy = copies["agent"]
    await _edit(db_session, owner, ws, targets[1], copy, tags=["again"])
    assert await load_origins(db_session, [copy], user_id=owner) == {copy: "agent"}
    await _edit(
        db_session, owner, ws, targets[1], copy, summary="Now written by hand", content="B."
    )
    assert await load_origins(db_session, [copy], user_id=owner) == {}
    # Only the content came from the connector and the member: replacing it is enough.
    for copy in (copies["connector"], copies["both"]):
        await _edit(db_session, owner, ws, targets[1], copy, content="By hand.")
        assert await load_origins(db_session, [copy], user_id=owner) == {}


async def test_a_transfer_keeps_the_writer_of_a_text_without_a_log(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    logged = await _remember(db_session, owner, ws, ctx, "A text with a log", "A.", "note")
    bare = await _remember(db_session, owner, ws, ctx, "A text with no log", "B.", "note")
    by_agent = await _remember(db_session, owner, ws, ctx, "Carries an agent", "C.", "note")
    for row in (bare, by_agent):
        await _older_than_the_log(db_session, row)
    await _set(db_session, by_agent, carried_text_origin={"content": "agent"})

    await keep_writer_on_transfer(db_session, owner, Memory.context_id == ctx.id)
    await _set(db_session, bare, user_id=member)
    await _set(db_session, by_agent, user_id=member)
    await _set(db_session, logged, user_id=member)

    rows = [logged, bare, by_agent]
    assert await load_origins(db_session, rows, user_id=member) == {
        logged: "member",
        bare: "member",
        by_agent: "agent",
    }
    assert await load_origins(db_session, rows, user_id=owner) == {by_agent: "agent"}


async def _set_row_agent(db, memory_id: UUID) -> None:
    await db.execute(update(Memory).where(Memory.id == memory_id).values(agent_id=uuid4()))
    await db.commit()


async def test_a_removed_members_text_does_not_become_the_owners(db_session, quiet_write):  # noqa: F811
    from services.member_credentials_service import MemberCredentialsService

    owner, ws, ctx = await _scope(db_session, lane=False)
    await db_session.execute(update(Context).where(Context.id == ctx.id).values(is_private=False))
    member = await _member(db_session, ws, ctx)
    row = await _remember(db_session, member, ws, ctx, "The member's note", "B.", "note")
    await _older_than_the_log(db_session, row)

    await MemberCredentialsService(db_session).cleanup_member_memories(ws.id, member, owner)
    await db_session.commit()
    moved_to = await db_session.scalar(select(Memory.user_id).where(Memory.id == row))
    assert moved_to == owner
    assert await load_origins(db_session, [row], user_id=owner) == {row: "member"}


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
    assert reply["results"][0]["origin"] == "unknown"
    assert (await db_session.execute(select(Memory.id).where(Memory.id == row))).scalar_one() == row


async def test_a_blocked_lookup_ends_and_restores_the_timeout(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "The owner's note", "A.", "note")
    await db_session.commit()
    setting = text("SELECT current_setting('statement_timeout')")
    await db_session.execute(text("SET LOCAL statement_timeout = '45s'"))

    assert await load_origins(db_session, [row], user_id=owner) == {}
    assert await db_session.scalar(setting) == "45s"

    # Another connection holds the Sleep log, as VACUUM FULL does. The commit
    # ends the read lock the first lookup took on it.
    await db_session.commit()
    await db_session.execute(text("SET LOCAL statement_timeout = '45s'"))
    async with AsyncSession(db_session.bind) as other:
        await other.execute(text("SET LOCAL lock_timeout = '5s'"))
        await other.execute(text("LOCK TABLE sleep_actions IN ACCESS EXCLUSIVE MODE"))
        with patch("services.memory_origin.LOOKUP_STATEMENT_TIMEOUT_MS", 200):
            async with asyncio.timeout(20):
                found = await load_origins(db_session, [row], user_id=owner)
        await other.rollback()

    assert found == {row: "unknown"}
    assert await db_session.scalar(setting) == "45s"


@pytest.mark.parametrize(
    ("row_values", "expected"),
    [
        ({"source": "admin_recovery"}, "unknown"),
        ({"source": "admin_recovery", "created_at": datetime(2020, 1, 1)}, "unknown"),
        # A merge's copy from before the writer travelled with it.
        ({}, "unknown"),
        (
            {"created_at": datetime(2020, 1, 1), "carried_text_edited_at": datetime(2025, 1, 1)},
            "unknown",
        ),
        ({"created_at": datetime(2020, 1, 1)}, None),  # older than the log
        ({"carried_text_origin": {}}, None),  # a merge found it all the author's
    ],
)
async def test_a_text_nobody_can_be_named_for(db_session, quiet_write, row_values, expected):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    await _remember(db_session, owner, ws, ctx, "The log's first line", "A.", "note")
    row = await _remember(db_session, owner, ws, ctx, "A line without a log", "B.", "note")
    await db_session.execute(delete(MemoryRevision).where(MemoryRevision.memory_id == row))
    if row_values:
        await _set(db_session, row, **row_values)
    want = {row: expected} if expected else {}
    assert await load_origins(db_session, [row], user_id=owner) == want

    # A transfer does not make an unsure author sure.
    await keep_writer_on_transfer(db_session, owner, Memory.id == row)
    await _set(db_session, row, user_id=member)
    assert await load_origins(db_session, [row], user_id=owner) == want
    assert await load_origins(db_session, [row], user_id=member) == {row: expected or "member"}

    await _edit(db_session, member, ws, ctx, row, summary="Rewritten by the member", content="C.")
    assert await load_origins(db_session, [row], user_id=member) == {}


async def test_an_old_rollback_after_two_edits_is_unsure(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    row = await _remember(db_session, owner, ws, ctx, "The owner's line", "A.", "note")
    await _edit(db_session, member, ws, ctx, row, content="B.")
    await _edit(db_session, owner, ws, ctx, row, content="C.")
    await _rolled_back(db_session, owner, ctx, row, version=4, restored_from=None, content="B.")
    assert await load_origins(db_session, [row], user_id=owner) == {row: "unknown"}
