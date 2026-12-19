"""#3245: topic bundles (experimental Sleep job 3), on Postgres.

Memories are written through ``MemoryService.remember()`` and read back by
``MemoryService.recall()`` with the #3014 harness: the embedding task, the
Redis quota and ``SearchService.hybrid_search`` are stubbed; hydration, the
bundle tables and the bundle's own session run on the database. The Sleep
phase runs through ``SleepOrchestrator.run(only_phases={"topic_bundle"})``
with the vector search and the embedding faked (no model, no network).

Covers: the all-off invariant (no statement, no key, the phase not listed);
a one-phase pass writing bundles of 3-12 with ids-only actions and the
embedding spend on the report; delivery in date order with ids and current
summaries; delivery with the lane off; one pooled connection at a time;
each cause that stops delivery (edit, forget, hard delete, supersession,
a member's change of author, erasure suppression), a Sleep retype that
pauses it until the re-embed, and a real creator transfer (served to the new creator); the author
rule, the person's own credential on the REST route, the MCP tool and the
service (agent-bound, delegated and connector keys get none), the caller's
own bundle behind another member's higher-ranked one, a binding denial and every skipped request shape; the failure
contract; the 2,000-character cut; the MCP fit and minimal verbosity; no
count, access counter or delivery stamp moves; rollback per mode through
``rollback_sleep_run``'s handler table; the list route's own-credential
rule, its live members only and no character cap; erasure;
``sleep_jobs_state`` on the search-config response.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack, contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, update

from config.settings import get_settings
from models.auth import User, WorkspaceMember, WorkspaceRole
from models.config import ContextSearchConfig
from models.memory import EDGE_ORIGIN_DECLARED, EDGE_TYPE_SUPERSEDES, Memory, NeuralMemoryEdge
from models.schemas import RecallRequest
from models.sleep import SleepAction, SleepReport, SleepTopicBundle, SleepTopicBundleMember
from services.memory_service import MemoryService
from services.topic_bundles import TOPIC_BUNDLE_MAX_CHARS, current_bundle_ids
from tests.integration.test_3014_user_facts_lane_db import (
    _context,
    _created,
    _delete_committed_rows,  # noqa: F401 — autouse fixture
    _patched,
    _remember,
    _scope,
    _Search,
    quiet_write,  # noqa: F401 — fixture
)
from utils.response_budget import json_chars

pytestmark = pytest.mark.usefixtures("quiet_write")


@pytest.fixture
def jobs_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", True)


@pytest.fixture(autouse=True)
async def _delete_reports(db_session):
    """The Sleep reports the test wrote (their actions cascade)."""
    yield
    owners = [owner for owner, _ in _created]
    await db_session.rollback()
    await db_session.execute(delete(SleepReport).where(SleepReport.user_id.in_(owners)))
    await db_session.commit()


async def _bundles_on(db, context_id: UUID, form: str = "timeline") -> None:
    await db.execute(
        update(ContextSearchConfig)
        .where(ContextSearchConfig.context_id == context_id)
        .values(sleep_topic_bundles=form)
    )
    await db.commit()


async def _embedded(db, ids: list[UUID]) -> None:
    """The rows as a successful embed leaves them (status and text digest)."""
    await db.execute(
        update(Memory)
        .where(Memory.id.in_(ids))
        .values(
            embedding_status="success",
            embedded_text_digest=func.md5(Memory.summary + "\x1f" + Memory.content),
        )
    )
    await db.commit()


async def _bundle(db, ws, ctx, seed: UUID, members: list[UUID]) -> UUID:
    """A bundle as the phase writes it: seed first, digests of now."""
    await _embedded(db, [seed, *members])
    bundle = SleepTopicBundle(
        workspace_id=ws.id,
        context_id=ctx.id,
        seed_memory_id=seed,
        member_count=1 + len(members),
        similarity_threshold=0.6,
    )
    db.add(bundle)
    await db.flush()
    digests = dict(
        (
            await db.execute(
                select(Memory.id, Memory.embedded_text_digest).where(
                    Memory.id.in_([seed, *members])
                )
            )
        ).all()
    )
    for memory_id in [seed, *members]:
        db.add(
            SleepTopicBundleMember(
                bundle_id=bundle.id,
                memory_id=memory_id,
                text_digest=digests[memory_id],
                was_superseded=False,
                similarity=1.0 if memory_id == seed else 0.7,
            )
        )
    await db.commit()
    return bundle.id


async def _three(db, owner, ws, ctx) -> list[UUID]:
    return [
        await _remember(db, owner, ws, ctx, f"Trip planning step {i}", f"Details {i}", "note")
        for i in range(3)
    ]


async def _recall(
    db,
    owner,
    ws,
    ctx,
    search: _Search,
    *,
    opt_in: bool = True,
    context_ids=None,
    **request_kw,
):
    with _patched(search):
        return await MemoryService(db).recall(
            RecallRequest(query="what is the trip plan", **request_kw),
            user_id=owner,
            current_context_id=ctx.id,
            current_workspace_id=ws.id,
            context_ids=context_ids,
            user_facts_lane=True,
            topic_bundles=opt_in,
        )


@contextmanager
def _credential(kind: str, scope: Any = None):
    """The request's credential flags as the REST and MCP auth seams set them.

    ``own``: a session, an OAuth token or the person's own key (MCP notice
    eligible); ``agent``: an agent-bound key; ``delegated``: a key someone
    else issued for the holder; ``connector``: a connector's shared key.
    """
    from auth.agent_scope import set_agent_scope
    from auth.credential_delegation import set_credential_connector, set_credential_delegated
    from mcp_server.auth import get_mcp_notice_eligible, set_mcp_notice_eligible

    eligible = get_mcp_notice_eligible()
    set_agent_scope(scope if kind == "agent" else None)
    set_credential_delegated(kind == "delegated")
    set_credential_connector(kind == "connector")
    set_mcp_notice_eligible(kind == "own")
    try:
        yield
    finally:
        set_agent_scope(None)
        set_mcp_notice_eligible(eligible)


async def _bound_agent(db, owner: str, ws, ctx) -> Any:
    """An agent of the owner's, bound to read ``ctx``, as its key's scope."""
    from auth.agent_scope import AgentScope
    from models.agent import Agent, AgentContextBinding

    agent = Agent(
        id=uuid4(),
        workspace_id=ws.id,
        name=f"agent-{uuid4().hex[:6]}",
        owner_user_id=owner,
        status="active",
        enforcement_mode="enforce",
    )
    db.add(agent)
    await db.flush()
    db.add(
        AgentContextBinding(
            id=uuid4(),
            agent_id=agent.id,
            context_id=ctx.id,
            created_by=owner,
            can_read=True,
            write_policy="deny",
        )
    )
    await db.commit()
    return AgentScope(agent_id=agent.id, enforcement_mode="enforce", workspace_id=ws.id)


def _get_db(db):
    async def get_db():
        yield db

    return get_db


# ------------------------------------------------------------- all off


@pytest.mark.asyncio
@pytest.mark.parametrize("env_on", [False, True])
async def test_off_issues_no_statement_and_carries_no_key(db_session, monkeypatch, env_on):
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", env_on)
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    if not env_on:
        await _bundles_on(db_session, ctx.id)
    # env on with the switch off, or the switch on with the env off.
    with patch("services.topic_bundles._find", AsyncMock()) as find:
        response = await _recall(db_session, owner, ws, ctx, _Search(main=rows, lane=[]))
    find.assert_not_awaited()
    assert response.topic_bundles is None
    assert "topic_bundles" not in response.model_dump(mode="json")


@pytest.mark.asyncio
async def test_a_caller_that_does_not_opt_in_gets_no_bundle(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    response = await _recall(db_session, owner, ws, ctx, _Search(main=rows, lane=[]), opt_in=False)

    assert response.topic_bundles is None


# ------------------------------------------------------------- delivery


@pytest.mark.asyncio
async def test_a_member_on_the_page_brings_its_bundle_with_the_lane_off(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    bundle_id = await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)
    # The newest row is on the page; the bundle lists all three, oldest first.
    search = _Search(main=[rows[2]], lane=[])

    response = await _recall(db_session, owner, ws, ctx, search)

    assert response.user_facts is None  # the lane is off
    (bundle,) = response.topic_bundles
    assert bundle.bundle_id == str(bundle_id)
    assert (bundle.type, bundle.derived, bundle.form) == ("topic_bundle", True, "timeline")
    assert [item.memory_id for item in bundle.items] == [str(m) for m in rows]
    assert [item.summary for item in bundle.items] == [f"Trip planning step {i}" for i in range(3)]
    assert [item.on_page for item in bundle.items] == [None, None, True]
    assert bundle.total_items == 3 and bundle.truncated is None
    assert len(search.calls) == 1  # no lane search
    dumped = response.model_dump(mode="json", exclude_none=True)
    assert json_chars(dumped["topic_bundles"][0]) <= TOPIC_BUNDLE_MAX_CHARS


@pytest.mark.asyncio
async def test_the_bundle_holds_one_pooled_connection_at_a_time(db_session, jobs_on):
    """The recall's session is committed before the bundle's own opens."""
    import services.topic_bundles as topic_bundles
    from db.base import isolated_session as real

    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)
    seen: list[bool] = []

    def spy(db):
        seen.append(db.in_transaction())
        return real(db)

    with patch("db.base.isolated_session", spy):
        response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))

    assert response.topic_bundles is not None
    # Every isolated session (the bundle's among them) opened with the
    # recall's own transaction already committed.
    assert seen and not any(seen)
    assert topic_bundles  # imported for the patch target's module


@pytest.mark.asyncio
async def test_with_the_lane_on_both_steps_run(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=True)
    rows = await _three(db_session, owner, ws, ctx)
    knee = await _remember(db_session, owner, ws, ctx, "The user injured a knee", "Stairs.")
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[1]], lane=[knee]))

    assert [r.memory_id for r in response.user_facts] == [knee]
    assert response.topic_bundles is not None


@pytest.mark.asyncio
async def test_the_highest_ranked_member_decides_and_one_bundle_is_served(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    first = await _three(db_session, owner, ws, ctx)
    second = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, first[0], first[1:])
    other = await _bundle(db_session, ws, ctx, second[0], second[1:])
    await _bundles_on(db_session, ctx.id)

    response = await _recall(
        db_session, owner, ws, ctx, _Search(main=[second[2], first[0]], lane=[])
    )

    (bundle,) = response.topic_bundles
    assert bundle.bundle_id == str(other)


@pytest.mark.asyncio
async def test_over_two_thousand_characters_the_oldest_items_go_first(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = [
        await _remember(db_session, owner, ws, ctx, f"{i:02d} " + "x" * 300, "body", "note")
        for i in range(12)
    ]
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[11]], lane=[]))

    (bundle,) = response.topic_bundles
    dumped = bundle.model_dump(mode="json")
    assert json_chars(dumped) <= TOPIC_BUNDLE_MAX_CHARS
    assert bundle.truncated is True and bundle.total_items == 12
    kept = [item.memory_id for item in bundle.items]
    # The newest items stay; each summary is cut to 200 characters.
    assert kept == [str(m) for m in rows[12 - len(kept) :]]
    assert all(len(item.summary) == 200 for item in bundle.items)


# -------------------------------------------------- what stops delivery


async def _stop_by(cause: str, db, owner, ws, ctx, rows: list[UUID]) -> None:
    member = rows[1]
    if cause == "edit":
        from models.schemas import UpdateMemoryRequest

        await MemoryService(db).update_memory(
            UpdateMemoryRequest(memory_id=member, summary="Trip planning step 1, changed"),
            owner,
            current_context_id=ctx.id,
            current_workspace_id=ws.id,
        )
        await db.commit()
    elif cause == "forget":
        await db.execute(update(Memory).where(Memory.id == member).values(deleted_at=func.now()))
    elif cause == "hard_delete":
        await db.execute(delete(Memory).where(Memory.id == member))
    elif cause == "supersession":
        newer = await _remember(db, owner, ws, ctx, "Trip plan replaced", "New plan", "note")
        db.add(
            NeuralMemoryEdge(
                user_id=owner,
                workspace_id=ws.id,
                context_id=ctx.id,
                src_id=newer,
                dst_id=member,
                edge_type=EDGE_TYPE_SUPERSEDES,
                origin=EDGE_ORIGIN_DECLARED,
                weight=1.0,
            )
        )
    elif cause == "member_author_change":
        # One member's author changes (not a creator transfer, which moves
        # every row of the old creator: see the transfer test below).
        await db.execute(update(Memory).where(Memory.id == member).values(user_id="someone-else"))
    elif cause == "erasure_suppression":
        await db.execute(
            update(Memory).where(Memory.id == member).values(embedding_suppressed_at=func.now())
        )
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cause",
    [
        "edit",
        "forget",
        "hard_delete",
        "supersession",
        "member_author_change",
        "erasure_suppression",
    ],
)
async def test_each_change_of_a_member_stops_delivery_at_once(db_session, jobs_on, cause):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    bundle_id = await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)
    assert await current_bundle_ids(db_session, [bundle_id]) == {bundle_id}

    await _stop_by(cause, db_session, owner, ws, ctx, rows)

    assert await current_bundle_ids(db_session, [bundle_id]) == set()
    response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))
    assert response.topic_bundles is None


@pytest.mark.asyncio
async def test_a_sleep_retype_of_a_member_pauses_delivery_until_the_re_embed(db_session, jobs_on):
    """A lane pick (``lane_picks.pick``) changes the type and the version, not
    the text, and queues the row for re-embedding: the bundle is not served
    until the embedding sweep has re-embedded it (the documented gap), then
    is current again with no repair (same digest)."""
    from services import lane_picks

    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    bundle_id = await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)
    member = await db_session.get(Memory, rows[1])
    assert member is not None
    version, old_type, digest = member.version, member.type, member.embedded_text_digest
    assert digest is not None
    picked = await lane_picks.pick(
        db_session,
        memory_id=rows[1],
        user_id=owner,
        version=version,
        old_type=old_type,
        digest=digest,
        report_id=None,
    )
    await db_session.commit()
    assert picked == version + 1

    assert await current_bundle_ids(db_session, [bundle_id]) == set()
    response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))
    assert response.topic_bundles is None

    # The sweep re-embeds the unchanged text: same digest, ``success``.
    await _embedded(db_session, [rows[1]])
    assert await current_bundle_ids(db_session, [bundle_id]) == {bundle_id}
    response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))
    assert response.topic_bundles is not None
    assert [i.type for i in response.topic_bundles[0].items][1] == "fact"


@pytest.mark.asyncio
async def test_a_creator_transfer_moves_the_bundle_to_the_new_creator(db_session, jobs_on):
    """cli/transfer_context_creator.py moves every row of the old creator,
    the seed included: the bundle stays current and goes to the new one."""
    from cli.transfer_context_creator import transfer_context_creator

    owner, ws, ctx = await _scope(db_session, lane=False)
    successor = f"succ_{uuid4().hex[:8]}"
    db_session.add(
        User(email=f"{successor}@test.example", user_id=successor, name=successor, role="user")
    )
    await db_session.flush()
    db_session.add(WorkspaceMember(workspace_id=ws.id, user_id=successor, role=WorkspaceRole.ADMIN))
    await db_session.commit()
    _created.append((successor, ws.id))
    rows = await _three(db_session, owner, ws, ctx)
    bundle_id = await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    with (
        patch(
            "cli.transfer_context_creator.resolve_collection_name",
            AsyncMock(return_value="test_collection"),
        ),
        patch("cli.transfer_context_creator.update_memory_payload_in_qdrant", AsyncMock()),
    ):
        await transfer_context_creator(
            db_session, from_user_id=owner, to_user_id=successor, workspace_id=ws.id, dry_run=False
        )

    authors = (
        (await db_session.execute(select(Memory.user_id).where(Memory.id.in_(rows))))
        .scalars()
        .all()
    )
    assert set(authors) == {successor}
    assert await current_bundle_ids(db_session, [bundle_id]) == {bundle_id}
    served = await _recall(db_session, successor, ws, ctx, _Search(main=[rows[0]], lane=[]))
    assert served.topic_bundles is not None
    assert served.topic_bundles[0].bundle_id == str(bundle_id)
    former = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))
    assert former.topic_bundles is None


# ------------------------------------------------------ who, and when


@pytest.mark.asyncio
async def test_another_member_of_a_shared_context_gets_no_bundle(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    other = f"other_{uuid4().hex[:8]}"
    db_session.add(User(email=f"{other}@test.example", user_id=other, name=other, role="user"))
    await db_session.flush()
    db_session.add(WorkspaceMember(workspace_id=ws.id, user_id=other, role=WorkspaceRole.MEMBER))
    await db_session.commit()
    _created.append((other, ws.id))
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    response = await _recall(db_session, other, ws, ctx, _Search(main=[rows[0]], lane=[]))

    assert response.results and response.topic_bundles is None


@pytest.mark.asyncio
async def test_another_members_higher_ranked_bundle_does_not_hide_the_callers(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    other = f"other_{uuid4().hex[:8]}"
    db_session.add(User(email=f"{other}@test.example", user_id=other, name=other, role="user"))
    await db_session.flush()
    db_session.add(WorkspaceMember(workspace_id=ws.id, user_id=other, role=WorkspaceRole.MEMBER))
    await db_session.commit()
    _created.append((other, ws.id))
    # The other member's memories (written here, then attributed to them).
    theirs = await _three(db_session, owner, ws, ctx)
    await db_session.execute(update(Memory).where(Memory.id.in_(theirs)).values(user_id=other))
    await db_session.commit()
    await _bundle(db_session, ws, ctx, theirs[0], theirs[1:])
    mine = await _three(db_session, owner, ws, ctx)
    own_bundle = await _bundle(db_session, ws, ctx, mine[0], mine[1:])
    await _bundles_on(db_session, ctx.id)

    # The other member's row ranks first; the caller's own row second.
    response = await _recall(
        db_session, owner, ws, ctx, _Search(main=[theirs[0], mine[1]], lane=[])
    )

    (bundle,) = response.topic_bundles
    assert bundle.bundle_id == str(own_bundle)
    assert {item.memory_id for item in bundle.items} == {str(m) for m in mine}


_CREDENTIALS = ["own", "agent", "delegated", "connector"]


async def _bundled_scope(db) -> tuple[str, Any, Any, list[UUID]]:
    owner, ws, ctx = await _scope(db, lane=False)
    rows = await _three(db, owner, ws, ctx)
    await _bundle(db, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db, ctx.id)
    return owner, ws, ctx, rows


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _CREDENTIALS)
async def test_the_rest_recall_serves_a_bundle_to_the_persons_own_credential_only(
    db_session, jobs_on, kind
):
    """The REST route opts in with ``own_credential()``: an agent-bound,
    delegated or connector key gets the page without ``topic_bundles``, as
    ``GET /contexts/{id}/topic-bundles`` refuses it."""
    from api.routes.memory import recall as recall_route

    owner, ws, ctx, rows = await _bundled_scope(db_session)
    scope = await _bound_agent(db_session, owner, ws, ctx) if kind == "agent" else None

    with _credential(kind, scope), _patched(_Search(main=[rows[0]], lane=[])):
        response = await recall_route(
            request=RecallRequest(
                query="what is the trip plan", filters={"context_id": str(ctx.id)}
            ),
            user={"user_id": owner, "current_workspace_id": ws.id},
            memory_service=MemoryService(db_session),
            db=db_session,
        )

    assert [r.memory_id for r in response.results] == [rows[0]]
    if kind == "own":
        assert response.topic_bundles is not None
    else:
        assert response.topic_bundles is None
        assert "topic_bundles" not in response.model_dump(mode="json")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", _CREDENTIALS)
async def test_the_mcp_recall_serves_a_bundle_to_the_persons_own_credential_only(
    db_session, jobs_on, kind
):
    """The MCP tool opts in with ``get_mcp_notice_eligible()``: the reply to
    an agent-bound, delegated or connector key carries no ``topic_bundles``."""
    from mcp_server.tools.memory import handle_recall

    owner, ws, ctx, rows = await _bundled_scope(db_session)
    scope = await _bound_agent(db_session, owner, ws, ctx) if kind == "agent" else None

    with (
        _credential(kind, scope),
        _patched(_Search(main=[rows[0]], lane=[])),
        patch("db.base.get_db", _get_db(db_session)),
        patch("mcp_server.tools.memory._log_tool_usage", AsyncMock()),
    ):
        (block,) = await handle_recall(
            {"query": "what is the trip plan", "context_id": str(ctx.id), "k": 5}, owner, ws.id
        )
    reply = json.loads(block.text)

    assert [r["memory_id"] for r in reply["results"]] == [str(rows[0])]
    assert ("topic_bundles" in reply) is (kind == "own")


async def _real_key(db, owner: str, ws, kind: str) -> str:
    """A key minted the way the product mints it: the owner's own, or one a
    workspace admin issued for the owner (``issued_by_user_id``)."""
    from auth.api_keys import APIKeyManager

    issuer = None
    if kind == "delegated":
        issuer = f"issuer_{uuid4().hex[:8]}"
        db.add(User(email=f"{issuer}@test.example", user_id=issuer, name=issuer, role="user"))
        await db.flush()
        db.add(WorkspaceMember(workspace_id=ws.id, user_id=issuer, role=WorkspaceRole.ADMIN))
        _created.append((issuer, ws.id))
    plaintext, _ = await APIKeyManager(db).create_key(
        name=f"{kind}-{uuid4().hex[:6]}",
        user_id=owner,
        workspace_id=ws.id,
        issued_by_user_id=issuer,
    )
    await db.commit()
    return plaintext


@contextmanager
def _clean_credential():
    from auth.agent_scope import set_agent_scope
    from mcp_server.auth import get_mcp_notice_eligible, set_mcp_notice_eligible

    eligible = get_mcp_notice_eligible()
    try:
        yield
    finally:
        set_agent_scope(None)
        set_mcp_notice_eligible(eligible)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["own", "delegated"])
async def test_the_rest_auth_seam_decides_the_bundle_for_a_real_key(db_session, jobs_on, kind):
    """``get_user_from_api_key_or_session`` runs for real on a minted key, so
    the flags the recall route reads come from the key row, not the test."""
    from starlette.requests import Request

    from api.routes.memory import recall as recall_route
    from auth.dependencies import get_user_from_api_key_or_session

    owner, ws, ctx, rows = await _bundled_scope(db_session)
    plaintext = await _real_key(db_session, owner, ws, kind)
    request = Request(
        {"type": "http", "method": "POST", "path": "/api/v1/memory/recall", "headers": []}
    )

    with _clean_credential():
        user = await get_user_from_api_key_or_session(request, api_key=plaintext, db=db_session)
        assert user["user_id"] == owner
        with _patched(_Search(main=[rows[0]], lane=[])):
            response = await recall_route(
                request=RecallRequest(
                    query="what is the trip plan", filters={"context_id": str(ctx.id)}
                ),
                user=user,
                memory_service=MemoryService(db_session),
                db=db_session,
            )

    assert [r.memory_id for r in response.results] == [rows[0]]
    assert (response.topic_bundles is not None) is (kind == "own")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["own", "delegated"])
async def test_the_mcp_auth_seam_decides_the_bundle_for_a_real_key(db_session, jobs_on, kind):
    """``authenticate_mcp_request`` runs for real on a minted key before the
    tool, so notice eligibility and the delegation flag come from the key row."""
    from mcp_server.auth import authenticate_mcp_request
    from mcp_server.tools.memory import handle_recall

    owner, ws, ctx, rows = await _bundled_scope(db_session)
    plaintext = await _real_key(db_session, owner, ws, kind)

    with _clean_credential():
        with patch("db.base.get_db", _get_db(db_session)):
            user_id, _, _ = await authenticate_mcp_request(f"Bearer {plaintext}")
        assert user_id == owner
        with (
            _patched(_Search(main=[rows[0]], lane=[])),
            patch("db.base.get_db", _get_db(db_session)),
            patch("mcp_server.tools.memory._log_tool_usage", AsyncMock()),
        ):
            (block,) = await handle_recall(
                {"query": "what is the trip plan", "context_id": str(ctx.id), "k": 5},
                owner,
                ws.id,
            )
    reply = json.loads(block.text)

    assert [r["memory_id"] for r in reply["results"]] == [str(rows[0])]
    assert ("topic_bundles" in reply) is (kind == "own")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent", "delegated", "connector"])
async def test_a_caller_that_opts_in_for_another_credential_still_gets_none(
    db_session, jobs_on, kind
):
    """``bundle_applies`` checks the credential itself, so a caller that opts
    in under an agent-bound, delegated or connector key reads no bundle."""
    owner, ws, ctx, rows = await _bundled_scope(db_session)
    scope = await _bound_agent(db_session, owner, ws, ctx) if kind == "agent" else None

    with _credential(kind, scope), patch("services.topic_bundles._find", AsyncMock()) as find:
        response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))

    assert [r.memory_id for r in response.results] == [rows[0]]
    find.assert_not_awaited()
    assert response.topic_bundles is None


@pytest.mark.asyncio
async def test_a_member_a_binding_denies_hides_the_bundle(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    async def deny_one(db, rows_, *, operation, user_id):
        return rows_[1:], 1

    with patch("services.agent_binding_service.filter_memory_rows_by_binding", deny_one):
        response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))

    assert response.topic_bundles is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_kw",
    [
        {"filters": {"tags": ["trip"]}},
        {"filters": {"type": "note"}},
        {"order": "date"},
        {"context_ids": "self"},
    ],
)
async def test_a_request_that_narrows_or_reorders_its_page_gets_no_bundle(
    db_session, jobs_on, request_kw
):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)
    if request_kw.get("context_ids") == "self":
        request_kw = {"context_ids": [ctx.id, ctx.id]}

    with patch("services.topic_bundles._find", AsyncMock()) as find:
        await _recall(db_session, owner, ws, ctx, _Search(main=rows, lane=[]), **request_kw)

    find.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_rest_routes_context_filter_does_not_skip_it(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    response = await _recall(
        db_session,
        owner,
        ws,
        ctx,
        _Search(main=[rows[0]], lane=[]),
        filters={"context_id": str(ctx.id)},
    )

    assert response.topic_bundles is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_an_error_or_a_timeout_returns_the_page_without_the_key(db_session, jobs_on, failure):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    async def broken(*args, **kwargs):
        if failure == "timeout":
            await asyncio.sleep(10)
        raise RuntimeError("bundle read failed")

    with (
        patch("services.topic_bundles._find", broken),
        patch("services.topic_bundles.TOPIC_BUNDLE_TIMEOUT_SECONDS", 0.05),
    ):
        response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))

    assert [r.memory_id for r in response.results] == [rows[0]]
    assert response.topic_bundles is None


# --------------------------------------------------------------- the MCP


@pytest.mark.asyncio
async def test_on_mcp_the_bundle_goes_whole_before_any_row_loses_content(db_session, jobs_on):
    from mcp_server.tools.memory import _recall_reply

    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = [
        await _remember(db_session, owner, ws, ctx, f"Trip step {i} " + "y" * 150, "z" * 400)
        for i in range(10)
    ]
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)
    response = await _recall(
        db_session, owner, ws, ctx, _Search(main=rows[:3], lane=[]), k=3, full=3
    )
    assert response.topic_bundles is not None

    roomy = _recall_reply(response, ctx, "compact", 20_000)
    assert "topic_bundles" in roomy
    assert list(roomy).index("topic_bundles") > list(roomy).index("count")
    # A budget the page with its content fits, and the page with the bundle does not.
    without = json_chars({k: v for k, v in roomy.items() if k != "topic_bundles"})
    assert json_chars(roomy) - without > 200
    tight = _recall_reply(response, ctx, "compact", without + 100)
    assert "topic_bundles" not in tight
    assert all("content" in item for item in tight["results"])
    assert "full_applied" not in tight and "truncated" not in tight
    minimal = _recall_reply(response, ctx, "minimal", 20_000)
    assert "topic_bundles" not in minimal


def test_the_recall_description_is_not_edited():
    from mcp_server.tools._definitions import get_tool_definitions

    recall = next(t for t in get_tool_definitions() if t["name"] == "recall")
    # The sentence the design names, byte for byte.
    assert "decline only at `confidence.level` `none`/`low`." in recall["description"]
    assert "topic_bundle" not in recall["description"]


# ------------------------------------------------------ nothing counted


@pytest.mark.asyncio
async def test_no_memory_row_count_access_counter_or_stamp_moves(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    context_id = ctx.id

    async def state():
        return (
            await db_session.execute(
                select(
                    Memory.id, Memory.access_count, Memory.first_delivered_at, Memory.last_used_at
                )
                .where(Memory.id.in_(rows[1:]))
                .order_by(Memory.id)
            )
        ).all(), (
            await db_session.execute(
                select(func.count(Memory.id)).where(Memory.context_id == context_id)
            )
        ).scalar_one()

    before = await state()
    response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))
    assert response.topic_bundles is not None

    assert await state() == before


# ------------------------------------------------------- the Sleep pass


@pytest.mark.asyncio
async def test_a_one_phase_pass_writes_bundles_with_ids_only(db_session, jobs_on):
    from neural.config import NeuralMemoryConfig
    from services.sleep.orchestrator import SleepOrchestrator

    owner, ws, ctx = await _scope(db_session, lane=False)
    await _bundles_on(db_session, ctx.id)
    ctx.sleep_mode = "full"
    await db_session.commit()
    group = await _three(db_session, owner, ws, ctx)
    group.append(await _remember(db_session, owner, ws, ctx, "Trip planning step 3", "x", "note"))
    lone = await _remember(db_session, owner, ws, ctx, "Unrelated memory", "x", "note")
    await _embedded(db_session, [*group, lone])
    by_summary = {}
    for memory_id in [*group, lone]:
        memory = await db_session.get(Memory, memory_id)
        by_summary[memory.summary] = memory_id

    async def embed(summary, **kwargs):
        return [float(list(by_summary).index(summary))], 3

    async def search(**kwargs):
        me = list(by_summary.values())[int(kwargs["query_vector"][0])]
        if me == lone:
            return []
        return [{"id": str(m), "score": 0.8} for m in group if m != me]

    report_holder: dict[str, Any] = {}
    with ExitStack() as stack:
        stack.enter_context(patch("services.sleep.topic_bundle.search_memories_qdrant", search))
        embedding = MagicMock(
            embed_with_usage=AsyncMock(side_effect=embed), provider="p", model="m"
        )
        stack.enter_context(
            patch("services.sleep.topic_bundle.EmbeddingService", return_value=embedding)
        )
        stack.enter_context(
            patch("services.sleep.orchestrator.sleep_suspended", return_value=False)
        )
        stack.enter_context(patch("db.qdrant.get_qdrant_client", return_value=MagicMock()))
        llm = stack.enter_context(patch("services.sleep.orchestrator.LLMService"))
        orchestrator = SleepOrchestrator(db_session)
        await orchestrator.run(
            owner,
            str(ws.id),
            str(ctx.id),
            config=NeuralMemoryConfig(),
            only_phases=frozenset({"topic_bundle"}),
        )
        await db_session.commit()
        report_holder["llm"] = llm

    report = (
        await db_session.execute(select(SleepReport).where(SleepReport.user_id == owner))
    ).scalar_one()
    assert report.status == "completed", report.error_message
    blob = report.consolidation_result["topic_bundle"]
    assert blob["success"] is True and blob["details"]["bundles_written"] == 1
    assert blob["embedding_calls"] >= 1 and report.embedding_calls_made >= 1
    assert report.llm_calls_made == 0
    assert report.consolidation_result["skip_reason"] == "not_requested"
    (bundle,) = (
        (
            await db_session.execute(
                select(SleepTopicBundle).where(SleepTopicBundle.context_id == ctx.id)
            )
        )
        .scalars()
        .all()
    )
    assert 3 <= bundle.member_count <= 12
    assert bundle.report_id == report.id
    (action,) = (
        (await db_session.execute(select(SleepAction).where(SleepAction.report_id == report.id)))
        .scalars()
        .all()
    )
    assert action.action_type == "bundle_write"
    assert set(action.details) == {"bundle_id", "mode", "added_member_ids"}
    # Ids and a mode only: no memory text anywhere in the action.
    assert "Trip" not in str(action.details)

    # rollback_sleep_run's table reverses it.
    from mcp_server.tools.sleep import _UNDO_HANDLERS, NOT_UNDONE_ACTION_TYPES

    assert "bundle_drop" in NOT_UNDONE_ACTION_TYPES
    summary: dict[str, Any] = {}
    ctx_ns = MagicMock(user_id=owner)
    await _UNDO_HANDLERS["bundle_write"](db_session, action, ctx_ns, summary)
    await db_session.commit()
    assert summary == {"bundles_reverted": 1}
    assert await current_bundle_ids(db_session, [bundle.id]) == set()


# ----------------------------------------------------- the list route


@pytest.mark.asyncio
async def test_the_list_route_needs_the_persons_own_credential(db_session, jobs_on):
    from api.routes.context_topic_bundles import list_topic_bundles
    from auth.agent_scope import set_agent_scope
    from utils.exceptions import AuthorizationError

    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    bundle_id = await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    user = {"user_id": owner}

    page = await list_topic_bundles(ctx.id, user, db=db_session, limit=20, cursor=None)
    (item,) = page.bundles
    assert item.bundle_id == str(bundle_id) and item.current is True
    assert [i.memory_id for i in item.items] == [str(m) for m in rows]

    set_agent_scope(MagicMock())
    try:
        with pytest.raises(AuthorizationError) as refused:
            await list_topic_bundles(ctx.id, user, db=db_session, limit=20, cursor=None)
    finally:
        set_agent_scope(None)
    assert refused.value.reason == "own_credential_required"


@pytest.mark.asyncio
async def test_the_list_route_shows_only_live_members_of_a_stale_bundle(db_session, jobs_on):
    from api.routes.context_topic_bundles import list_topic_bundles

    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = [
        await _remember(db_session, owner, ws, ctx, f"Trip planning step {i}", "x", "note")
        for i in range(4)
    ]
    kept = await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    gone_seed = await _three(db_session, owner, ws, ctx)
    seedless = await _bundle(db_session, ws, ctx, gone_seed[0], gone_seed[1:])
    # A member forgotten, one suppressed by an erasure, one moved out; and the
    # second bundle's seed forgotten.
    other_ctx = await _context(db_session, owner, ws)
    await db_session.execute(
        update(Memory).where(Memory.id == rows[1]).values(deleted_at=func.now())
    )
    await db_session.execute(
        update(Memory).where(Memory.id == rows[2]).values(embedding_suppressed_at=func.now())
    )
    await db_session.execute(
        update(Memory).where(Memory.id == rows[3]).values(context_id=other_ctx.id)
    )
    await db_session.execute(
        update(Memory).where(Memory.id == gone_seed[0]).values(deleted_at=func.now())
    )
    await db_session.commit()

    page = await list_topic_bundles(
        ctx.id, {"user_id": owner}, db=db_session, limit=20, cursor=None
    )

    by_id = {item.bundle_id: item for item in page.bundles}
    assert by_id[str(kept)].current is False
    assert [i.memory_id for i in by_id[str(kept)].items] == [str(rows[0])]
    assert by_id[str(kept)].total_items == 1 and by_id[str(kept)].member_count == 4
    assert by_id[str(seedless)].items == [] and by_id[str(seedless)].total_items == 0
    dumped = str(page.model_dump(mode="json"))
    for hidden in (rows[1], rows[2], rows[3], *gone_seed):
        assert str(hidden) not in dumped


@pytest.mark.asyncio
async def test_the_list_route_names_every_member_of_a_full_bundle(db_session, jobs_on):
    from api.routes.context_topic_bundles import list_topic_bundles

    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = [
        await _remember(db_session, owner, ws, ctx, f"{i:02d} " + "x" * 300, "body", "note")
        for i in range(12)
    ]
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])

    page = await list_topic_bundles(
        ctx.id, {"user_id": owner}, db=db_session, limit=20, cursor=None
    )

    (item,) = page.bundles
    assert [i.memory_id for i in item.items] == [str(m) for m in rows]
    assert item.total_items == 12
    # Past the recall's 2,000 characters, which the listing does not apply.
    assert json_chars(item.model_dump(mode="json")) > TOPIC_BUNDLE_MAX_CHARS


@pytest.mark.asyncio
async def test_get_context_info_reports_the_bundles_and_the_jobs_state(db_session, monkeypatch):
    from auth.agent_scope import set_agent_scope
    from auth.credential_delegation import set_credential_connector
    from mcp_server.auth import get_mcp_notice_eligible, set_mcp_notice_eligible
    from tests.integration.test_3245_lane_caps_db import _context_info

    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    eligible = get_mcp_notice_eligible()
    set_mcp_notice_eligible(True)
    try:
        monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", True)
        off = await _context_info(db_session, owner, ws, ctx)
        assert "topic_bundles" not in off["stats"]
        assert "sleep_jobs" not in off["context"]["search_config"]

        await _bundles_on(db_session, ctx.id)
        on = await _context_info(db_session, owner, ws, ctx)
        assert (on["stats"]["topic_bundles"], on["stats"]["topic_bundles_stale"]) == (1, 0)
        # The scope's context keeps its default Sleep mode.
        assert on["context"]["search_config"]["sleep_jobs"]["sleep_topic_bundles"] in (
            "on",
            "sleep_off",
        )

        monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", False)
        env_off = await _context_info(db_session, owner, ws, ctx)
        assert "topic_bundles" not in env_off["stats"]
        assert env_off["context"]["search_config"]["sleep_jobs"] == {
            "sleep_topic_bundles": "deployment_off"
        }

        monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", True)
        set_mcp_notice_eligible(False)
        agent = await _context_info(db_session, owner, ws, ctx)
        assert "topic_bundles" not in agent["stats"]

        # A key carrying only the reserved ``connector:`` name (no connector
        # link) stays notice-eligible but is connector-scoped
        # (``CONNECTOR_KEY_SCOPE=log`` lets it through): no counts either.
        set_mcp_notice_eligible(True)
        set_credential_connector(True)
        name_only = await _context_info(db_session, owner, ws, ctx)
        assert "topic_bundles" not in name_only["stats"]
    finally:
        set_agent_scope(None)
        set_mcp_notice_eligible(eligible)


# ------------------------------------------------------------- erasure


@pytest.mark.asyncio
async def test_erasure_removes_the_subjects_bundles_and_its_phase_actions(db_session, jobs_on):
    from services.topic_bundles import erase_subject_bundles

    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    bundle_id = await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    report = SleepReport(user_id=owner, workspace_id=ws.id, context_id=ctx.id, status="completed")
    db_session.add(report)
    await db_session.flush()
    db_session.add(
        SleepAction(
            report_id=report.id,
            phase="topic_bundle",
            action_type="bundle_write",
            memory_id=rows[0],
            details={"bundle_id": str(bundle_id)},
        )
    )
    db_session.add(
        SleepAction(
            report_id=report.id, phase="dedup_merge", action_type="merge", memory_id=rows[0]
        )
    )
    await db_session.commit()

    counts = await erase_subject_bundles(db_session, owner)
    await db_session.commit()

    assert counts == {"sleep_topic_bundles": 1, "sleep_topic_bundle_actions": 1}
    left = (
        (
            await db_session.execute(
                select(SleepAction.phase).where(SleepAction.report_id == report.id)
            )
        )
        .scalars()
        .all()
    )
    assert left == ["dedup_merge"]
    assert (
        await db_session.execute(
            select(func.count())
            .select_from(SleepTopicBundleMember)
            .where(SleepTopicBundleMember.bundle_id == bundle_id)
        )
    ).scalar_one() == 0
    # The memories themselves are the erasure's own steps, not this one.
    assert (
        await db_session.execute(select(func.count(Memory.id)).where(Memory.id.in_(rows)))
    ).scalar_one() == 3


def test_erasure_and_user_deletion_call_it_before_the_rows_lose_their_author():
    from pathlib import Path

    src = Path(__file__).resolve().parents[2] / "src" / "services"
    erasure = (src / "account_erasure_service.py").read_text()
    assert erasure.index("erase_subject_bundles(self.db, user_id)") < erasure.index(
        "self._scrub_surviving_memories(user_id)"
    )
    assert erasure.index("erase_subject_bundles(self.db, user_id)") < erasure.index(
        "SleepReport, SleepReport.user_id, user_id"
    )
    deletion = (src / "user_deletion_service.py").read_text()
    assert deletion.index("await erase_subject_bundles(db, user_id)") < deletion.index(
        "delete(Memory).where(Memory.id.in_(locked_ids(Memory, lambda m: (m.user_id == user_id,))))"
    )


def test_both_tables_are_derived():
    from models.data_boundary import DERIVED_MOAT_TABLES

    assert {"sleep_topic_bundles", "sleep_topic_bundle_members"} <= DERIVED_MOAT_TABLES


# ------------------------------------------------ the search-config fields


@pytest.mark.asyncio
async def test_the_search_config_reports_the_switch_and_its_state(db_session, monkeypatch):
    from api.routes.context_search_config import reported_sleep_jobs_state

    owner, ws, ctx = await _scope(db_session, lane=False)
    config = (
        await db_session.execute(
            select(ContextSearchConfig).where(ContextSearchConfig.context_id == ctx.id)
        )
    ).scalar_one()
    off = await reported_sleep_jobs_state(db_session, ctx.id, config)
    assert off["sleep_topic_bundles"] == "off"
    await _bundles_on(db_session, ctx.id)
    await db_session.refresh(config)
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", False)
    assert (await reported_sleep_jobs_state(db_session, ctx.id, config))[
        "sleep_topic_bundles"
    ] == "deployment_off"
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", True)
    with patch("services.plan_suspension.sleep_suspended", return_value=False):
        state = await reported_sleep_jobs_state(db_session, ctx.id, config)
    # The scope's context keeps its default Sleep mode.
    assert state["sleep_topic_bundles"] in ("on", "sleep_off")


@pytest.mark.asyncio
async def test_a_live_share_key_leaves_the_bundles_on_for_their_author_only(db_session, jobs_on):
    """The share-key rule of the lane jobs (``not_private``) is not the bundles':
    the search-config state, the phase's switch and the author's recall all
    read ``on``, while a share-key reader never gets the bundle."""
    from datetime import timedelta

    from api.routes.context_search_config import reported_sleep_jobs_state
    from api.routes.share_keys import share_recall
    from models.auth import Context, ShareKey
    from services.sleep_jobs_policy import stored_jobs
    from utils.datetime import utcnow

    owner, ws, ctx = await _scope(db_session, lane=True)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await db_session.execute(
        update(Context).where(Context.id == ctx.id).values(sleep_mode="full", is_private=True)
    )
    await db_session.execute(
        update(ContextSearchConfig)
        .where(ContextSearchConfig.context_id == ctx.id)
        .values(sleep_topic_bundles="timeline", sleep_lane_picker=True)
    )
    await db_session.commit()
    config = (
        await db_session.execute(
            select(ContextSearchConfig).where(ContextSearchConfig.context_id == ctx.id)
        )
    ).scalar_one()
    with patch("services.plan_suspension.sleep_suspended", return_value=False):
        before = await reported_sleep_jobs_state(db_session, ctx.id, config)
    # A private context: the lane job is not refused for privacy before the key.
    assert before["sleep_lane_picker"] in ("on", "not_writable")
    assert before["sleep_topic_bundles"] == "on"

    db_session.add(
        ShareKey(
            key_hash=uuid4().hex + uuid4().hex,
            key_prefix="sk_test",
            name=f"k-{uuid4().hex[:6]}",
            user_id=owner,
            context_id=ctx.id,
            expires_at=utcnow() + timedelta(days=7),
        )
    )
    await db_session.commit()
    await db_session.refresh(config)

    with patch("services.plan_suspension.sleep_suspended", return_value=False):
        state = await reported_sleep_jobs_state(db_session, ctx.id, config)
    assert state["sleep_lane_picker"] == "not_private"
    assert state["sleep_topic_bundles"] == "on"
    assert stored_jobs(config).topic_bundles == "timeline"  # the run lists the phase

    own = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))
    assert own.topic_bundles is not None

    principal = {
        "user_id": owner,
        "role": "share-key",
        "current_context_id": ctx.id,
        "current_workspace_id": ws.id,
        "share_key_id": 1,
        "share_key_context_id": ctx.id,
        "scope": "memory:read",
    }
    with _patched(_Search(main=[rows[0]], lane=[])):
        shared = await share_recall(
            RecallRequest(query="what is the trip plan"),
            principal,
            MemoryService(db_session),
        )
    assert shared.results and shared.topic_bundles is None


# ------------------------------------ the run's own writes (J2, J3 of round 2)


@contextmanager
def _faked_bundle_search(neighbours: dict[UUID, list[UUID]], summaries: dict[str, UUID]):
    """The bundle phase's embedding and vector search, from a neighbour table."""
    order = list(summaries)

    async def embed(summary, **kwargs):
        return [float(order.index(summary))], 3

    async def search(**kwargs):
        me = summaries[order[int(kwargs["query_vector"][0])]]
        return [{"id": str(m), "score": 0.8} for m in neighbours.get(me, [])]

    embedding = MagicMock(embed_with_usage=AsyncMock(side_effect=embed), provider="p", model="m")
    with ExitStack() as stack:
        stack.enter_context(patch("services.sleep.topic_bundle.search_memories_qdrant", search))
        stack.enter_context(
            patch("services.sleep.topic_bundle.EmbeddingService", return_value=embedding)
        )
        yield


async def _run_sleep(db, owner, ws, ctx, phases: set[str], **patches: Any) -> SleepReport:
    """One orchestrator run limited to ``phases``; the reindex is stubbed."""
    from neural.config import NeuralMemoryConfig
    from services.sleep.orchestrator import SleepOrchestrator
    from services.sleep.reporter import PhaseResult

    config = NeuralMemoryConfig(sleep_supersede_apply_enabled=True, sleep_llm_provider="")
    with ExitStack() as stack:
        stack.enter_context(
            patch("services.sleep.orchestrator.sleep_suspended", return_value=False)
        )
        stack.enter_context(
            patch("services.sleep.orchestrator.slot_suspended", AsyncMock(return_value=False))
        )
        stack.enter_context(patch("db.qdrant.get_qdrant_client", return_value=MagicMock()))
        stack.enter_context(patch("services.sleep.orchestrator.LLMService"))
        reindex = stack.enter_context(patch("services.sleep.orchestrator.ReindexPhase"))
        reindex.return_value.execute = AsyncMock(return_value=PhaseResult(phase_name="reindex"))
        for name, value in patches.items():
            stack.enter_context(patch(f"services.sleep.orchestrator.{name}", value))
        await SleepOrchestrator(db).run(
            owner, str(ws.id), str(ctx.id), config=config, only_phases=frozenset(phases)
        )
        await db.commit()
    return (
        await db.execute(
            select(SleepReport)
            .where(SleepReport.user_id == owner)
            .order_by(SleepReport.started_at.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_a_bundle_written_after_tonights_supersede_link_is_current(db_session, jobs_on):
    """J2: supersede apply runs before the bundle phase, so a bundle written in
    the run records the link the run wrote and is current when it commits."""
    from datetime import timedelta

    from tests.integration._supersede_apply_support import Scope, memory, verified_pair
    from utils.datetime import utcnow

    db = db_session
    owner, ws, ctx = await _scope(db, lane=False)
    await _bundles_on(db, ctx.id)
    ctx.sleep_mode = "full"
    s = Scope(owner=owner, ws=ws, ctx=ctx)
    base = utcnow() - timedelta(days=10)
    newer, older = await verified_pair(db, s, created_at=base)
    x = memory(s, summary="office topic x", created_at=base + timedelta(hours=1))
    y = memory(s, summary="office topic y", created_at=base + timedelta(hours=2))
    db.add_all([x, y])
    await db.flush()
    ids = {m.summary: m.id for m in (older, newer, x, y)}
    older_id = older.id
    await db.commit()
    await _embedded(db, list(ids.values()))

    with _faked_bundle_search({older_id: [ids["office topic x"], ids["office topic y"]]}, ids):
        report = await _run_sleep(db, owner, ws, ctx, {"supersede_apply", "topic_bundle"})

    assert report.status == "completed", report.error_message
    assert report.dedup_result["supersede_apply"]["details"]["applied"] == 1
    (bundle,) = (
        (await db.execute(select(SleepTopicBundle).where(SleepTopicBundle.context_id == ctx.id)))
        .scalars()
        .all()
    )
    assert bundle.seed_memory_id == older_id
    superseded = await db.scalar(
        select(SleepTopicBundleMember.was_superseded).where(
            SleepTopicBundleMember.memory_id == older_id
        )
    )
    assert superseded is True
    assert await current_bundle_ids(db, [bundle.id]) == {bundle.id}


class _MergeOneMember:
    """A dedup phase that merges one bundle member away, as dedup's remove mode does."""

    winner: UUID
    loser: UUID

    def __init__(self, db, *args: Any, **kwargs: Any) -> None:
        self.db = db
        self.pending_point_deletes: list[Any] = []
        self.coverage_outcome = None

    async def execute(self, config, user_id, workspace_id, context_id, budget, **kwargs):
        from services.sleep.dedup_merge import DedupMergePhase
        from services.sleep.reporter import PhaseResult

        with patch("services.sleep.dedup_merge.EmbeddingService"):
            real = DedupMergePhase(self.db, AsyncMock())
        rows = {
            m.id: m
            for m in (
                await self.db.execute(
                    select(Memory)
                    .where(Memory.id.in_([self.winner, self.loser]))
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        }
        with patch("services.sleep.dedup_merge.unshared_point_id", AsyncMock(return_value=None)):
            assert await real._execute_merge(
                rows[self.winner], rows[self.loser], user_id, workspace_id, context_id
            )
        await kwargs["reporter"].add_action(
            report_id=kwargs["report_id"],
            phase="dedup_merge",
            action_type="merge",
            memory_id=self.winner,
            target_id=self.loser,
            details={"mode": "remove", "similarity": 0.95},
        )
        return PhaseResult(phase_name="dedup_merge", changed_memory_ids={self.winner})


@pytest.mark.asyncio
@pytest.mark.parametrize("winner_near_seed", [False, True])
async def test_a_rollback_after_a_merge_of_a_member_serves_the_bundle_again(
    db_session, jobs_on, winner_near_seed
):
    """J3: dedup merges a member away earlier in the same run; the bundle phase
    leaves the bundle as it was (stored, not served), and
    ``rollback_sleep_run`` restores the member, so the bundle that was served
    before the run is served again once the member's vector is rebuilt.
    ``winner_near_seed``: the merge winner, a near duplicate of a member, has
    the seed as its neighbour; it does not join the bundle, which is not
    current (K2 of round 3), so no row goes into a bundle the pass left."""
    from mcp_server.tools.sleep import handle_rollback_sleep_run

    db = db_session
    owner, ws, ctx = await _scope(db, lane=False)
    await _bundles_on(db, ctx.id)
    ctx.sleep_mode = "full"
    await db.commit()
    a, b, c, d = [
        await _remember(db, owner, ws, ctx, f"Garden plan part {i}", f"Beds {i}", "note")
        for i in range(4)
    ]
    winner = await _remember(db, owner, ws, ctx, "Garden plan part 3, again", "Beds 3", "note")
    await _embedded(db, [winner])
    bundle_id = await _bundle(db, ws, ctx, a, [b, c, d])
    assert await current_bundle_ids(db, [bundle_id]) == {bundle_id}
    summaries = {}
    for memory_id in (a, b, c, d, winner):
        summaries[(await db.get(Memory, memory_id)).summary] = memory_id
    _MergeOneMember.winner, _MergeOneMember.loser = winner, d

    neighbours = {a: [b, c, d], **({winner: [a]} if winner_near_seed else {})}
    with _faked_bundle_search(neighbours, summaries):
        report = await _run_sleep(
            db,
            owner,
            ws,
            ctx,
            {"dedup_merge", "topic_bundle"},
            DedupMergePhase=_MergeOneMember,
        )

    assert report.status == "completed", report.error_message
    assert (await db.get(Memory, d, populate_existing=True)).deleted_at is not None
    blob = report.consolidation_result["topic_bundle"]["details"]
    # The bundle was left as it was; the winner found no topic.
    assert blob["no_action_reasons"] == {"changed_during_run": 1, "no_topic": 1}
    assert (blob["bundles_written"], blob["bundles_dropped"]) == (0, 0)
    bundle_actions = (
        (
            await db.execute(
                select(SleepAction).where(
                    SleepAction.report_id == report.id, SleepAction.phase == "topic_bundle"
                )
            )
        )
        .scalars()
        .all()
    )
    assert bundle_actions == []

    async def _get_db():
        yield db

    with (
        patch("db.base.get_db", new=_get_db),
        patch(
            "mcp_server.tools.sleep._authorize_report_rollback",
            new=AsyncMock(return_value=None),
        ),
        patch("mcp_server.tools.sleep._log_tool_usage", new=AsyncMock()),
        patch("services.operation_history_writer.record_operation"),
        patch("db.qdrant.get_qdrant_client", return_value=MagicMock()),
        # The point write fails: the restored row goes back to the embed sweep.
        patch(
            "services.memory_service.write_memory_point",
            AsyncMock(side_effect=RuntimeError("no vector store in this test")),
        ),
    ):
        response = await handle_rollback_sleep_run({"report_id": str(report.id)}, owner, None)
    data = json.loads(response[0].text)
    assert data["status"] == "rolled_back", data
    assert data["rollback_summary"]["merges_reversed"] == 1, data
    assert "bundles_reverted" not in data["rollback_summary"], data

    rows = (
        await db.execute(
            select(SleepTopicBundleMember.memory_id).where(
                SleepTopicBundleMember.bundle_id == bundle_id
            )
        )
    ).scalars()
    assert set(rows) == {a, b, c, d}
    bundle = await db.get(SleepTopicBundle, bundle_id, populate_existing=True)
    assert bundle.member_count == 4 and bundle.report_id is None
    restored = await db.get(Memory, d, populate_existing=True)
    assert restored.deleted_at is None and restored.embedding_status == "pending"
    # Waiting for its vector: kept, not served; the embed sweep ends it with
    # the same text, and the bundle is served again with no rewrite.
    assert await current_bundle_ids(db, [bundle_id]) == set()
    await db.execute(update(Memory).where(Memory.id == d).values(embedding_status="success"))
    await db.commit()
    assert await current_bundle_ids(db, [bundle_id]) == {bundle_id}
