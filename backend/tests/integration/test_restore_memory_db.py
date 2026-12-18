"""restore_memory against a real Postgres (#3216).

``MemoryService.restore_forgotten`` brings back the tombstone a caller's
``forget`` left, and refuses every other tombstone with a reason:

1. Round trip: the row is live, logged ``restored`` / ``api``, ``pending``
   with an embedding task spawned; a second call changes nothing.
2. Every refusal reason, including the tombstones a capacity purge, a member
   removal, an account erasure, a retired connector row and a legacy forget
   leave.
3. A memory the caller may not see answers the same not-found as a missing
   id (other user's private memory, another context, another key workspace,
   a binding that refuses its type, a workspace viewer).
4. A guardrail needs a context editor; the plan cap and the turn pool are
   enforced under the workspace lock (two parallel restores, one slot).
5. Races with the cleanup purge, a concurrent forget and rollback_session;
   the point-writer lock; graph edges; the audit rows.

The vector store and the embedding task are stubbed. Run on a private
database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.correlation import CorrelationContext, set_correlation
from auth.agent_scope import AgentScope, set_agent_scope
from auth.workspace_roles import WorkspaceRole
from mcp_server.tools._capacity_gate import invalidate_capacity_candidate_cache
from models.agent import Agent
from models.auth import AuditLog, Context, User, Workspace, WorkspaceMember
from models.memory import Memory, MemoryRevision, NeuralMemoryEdge
from models.schemas import ForgetRequest
from services import memory_restore
from services import session_rollback as sr
from services.memory_service import MemoryService
from services.write_provenance import SessionPrincipal
from utils.datetime import utcnow
from utils.exceptions import (
    AuthorizationError,
    ConflictError,
    NotFoundException,
    QuotaExceededError,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


@dataclass
class World:
    factory: async_sessionmaker
    owner: str
    member: str
    viewer: str
    ws: UUID
    ws2: UUID
    ctx_a: UUID
    ctx_b: UUID
    ctx_p: UUID
    agent: UUID


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[World]:
    """W: owner O, member M (reaches A and B, no context role: plain rows
    yes, guardrails no), workspace viewer V. Shared contexts A and B, O's private P. W2: a
    second workspace of O. An agent of O's bound to A for type 'fact' only."""
    from services.agent_binding_service import AgentBindingService

    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    invalidate_capacity_candidate_cache()
    tag = uuid4().hex[:8]
    owner, member, viewer = f"rst-owner-{tag}", f"rst-member-{tag}", f"rst-viewer-{tag}"
    users = [owner, member, viewer]
    async with factory() as s:
        for uid in users:
            s.add(User(email=f"{uid}@example.test", user_id=uid, name=uid, role="user"))
        await s.flush()
        ws = Workspace(
            id=uuid4(),
            name=f"rst-{tag}",
            plan_name="pro",
            owner_user_id=owner,
            daily_api_limit=50000,
            weekly_api_limit=250000,
        )
        ws2 = Workspace(
            id=uuid4(),
            name=f"rst2-{tag}",
            plan_name="pro",
            owner_user_id=owner,
            daily_api_limit=50000,
            weekly_api_limit=250000,
        )
        s.add_all([ws, ws2])
        await s.flush()
        a = Context(
            id=uuid4(), workspace_id=ws.id, name=f"a-{tag}", created_by=owner, is_private=False
        )
        b = Context(
            id=uuid4(), workspace_id=ws.id, name=f"b-{tag}", created_by=owner, is_private=False
        )
        p = Context(
            id=uuid4(), workspace_id=ws.id, name=f"p-{tag}", created_by=owner, is_private=True
        )
        s.add_all([a, b, p])
        await s.flush()
        s.add_all(
            [
                WorkspaceMember(workspace_id=ws.id, user_id=owner, role=WorkspaceRole.OWNER),
                WorkspaceMember(
                    workspace_id=ws.id,
                    user_id=member,
                    role=WorkspaceRole.MEMBER,
                    allowed_context_ids=[a.id, b.id],
                ),
                WorkspaceMember(
                    workspace_id=ws.id,
                    user_id=viewer,
                    role=WorkspaceRole.VIEWER,
                    allowed_context_ids=[a.id],
                ),
                WorkspaceMember(workspace_id=ws2.id, user_id=owner, role=WorkspaceRole.OWNER),
            ]
        )
        agent = Agent(workspace_id=ws.id, name=f"rst-agent-{tag}", owner_user_id=owner)
        s.add(agent)
        await s.flush()
        await AgentBindingService(s).create_binding(
            agent=agent,
            context_id=a.id,
            created_by=owner,
            can_read=True,
            write_policy="direct",
            is_default=True,
            allowed_memory_types=["fact"],
        )
        for uid in users:
            await s.execute(
                text("UPDATE users SET current_workspace_id = :ws WHERE user_id = :u"),
                {"ws": ws.id, "u": uid},
            )
        await s.commit()
    w = World(
        factory=factory,
        owner=owner,
        member=member,
        viewer=viewer,
        ws=ws.id,
        ws2=ws2.id,
        ctx_a=a.id,
        ctx_b=b.id,
        ctx_p=p.id,
        agent=agent.id,
    )
    try:
        yield w
    finally:
        set_agent_scope(None)
        async with factory() as s:
            await s.execute(text("ALTER TABLE memory_access_events DISABLE TRIGGER USER"))
            await s.execute(
                text("DELETE FROM memory_access_events WHERE workspace_id = ANY(:ids)").bindparams(
                    ids=[ws.id, ws2.id]
                )
            )
            await s.execute(text("ALTER TABLE memory_access_events ENABLE TRIGGER USER"))
            await s.commit()
            for stmt in (
                delete(AuditLog).where(AuditLog.user_id.in_(users)),
                delete(Memory).where(Memory.workspace_id.in_([ws.id, ws2.id])),
                text("DELETE FROM usage_stats WHERE user_id = ANY(:ids)").bindparams(ids=users),
                text(
                    "UPDATE users SET current_workspace_id = NULL WHERE user_id = ANY(:ids)"
                ).bindparams(ids=users),
                delete(Workspace).where(Workspace.id.in_([ws.id, ws2.id])),
                delete(User).where(User.user_id.in_(users)),
            ):
                await s.execute(stmt)
                await s.commit()
        invalidate_capacity_candidate_cache()


@pytest.fixture(autouse=True)
def _stubs() -> Iterator[dict[str, Any]]:
    """No vector store, no embedding task; a clean request scope."""
    set_agent_scope(None)
    set_correlation(None)
    with (
        patch("services.memory_service.spawn_embedding_task", MagicMock()) as spawn,
        patch("db.qdrant.delete_points_from_qdrant", AsyncMock()),
        patch("db.qdrant.delete_chunk_points", AsyncMock()),
        patch("services.sleep.undo.re_embed_memory_to_qdrant", AsyncMock(return_value=None)),
        patch("services.embedding_service.EmbeddingService", MagicMock()),
        patch("db.qdrant.update_memory_payload_in_qdrant", AsyncMock()),
    ):
        yield {"spawn": spawn}
    set_agent_scope(None)
    set_correlation(None)


@asynccontextmanager
async def _session(w: World) -> AsyncIterator[AsyncSession]:
    async with w.factory() as s:
        yield s


async def _memory(w: World, author: str, ctx: UUID | None = None, **extra: Any) -> UUID:
    ws = w.ws
    fields: dict[str, Any] = {
        "id": uuid4(),
        "workspace_id": ws,
        "context_id": ctx or w.ctx_a,
        "user_id": author,
        "summary": "a restorable note",
        "content": "body",
        "type": "note",
        "scope": "persistent",
        "client": "test",
        "importance": 0.5,
        "embedding_status": "success",
        "tags": [],
        "source_type": "manual",
    }
    fields.update(extra)
    async with _session(w) as s:
        s.add(Memory(**fields))
        await s.commit()
    return fields["id"]


async def _forget(w: World, user: str, mid: UUID) -> None:
    async with _session(w) as s:
        result = await MemoryService(s).forget(ForgetRequest(memory_id=mid), user)
    assert result.deleted_count == 1


async def _restore(w: World, user: str, mid: UUID, **kwargs: Any) -> Any:
    async with _session(w) as s:
        try:
            return await MemoryService(s).restore_forgotten(mid, user, **kwargs)
        except BaseException:
            await s.rollback()
            raise


async def _row(w: World, mid: UUID) -> Memory | None:
    async with _session(w) as s:
        return await s.get(Memory, mid)


async def _revisions(w: World, mid: UUID) -> list[tuple[str, str]]:
    async with _session(w) as s:
        rows = await s.execute(
            select(MemoryRevision.kind, MemoryRevision.writer)
            .where(MemoryRevision.memory_id == mid)
            .order_by(MemoryRevision.id)
        )
        return [(r.kind, r.writer) for r in rows]


async def _refused(w: World, user: str, mid: UUID) -> str:
    with pytest.raises(ConflictError) as caught:
        await _restore(w, user, mid)
    reason = caught.value.details["reason"]
    assert caught.value.message == memory_restore.refusal_message(reason)
    row = await _row(w, mid)
    assert row is not None and row.deleted_at is not None
    return reason


# ---------------------------------------------------------------- round trip


async def test_round_trip_and_a_second_call(world: World, _stubs: dict[str, Any]) -> None:
    mid = await _memory(world, world.owner)
    await _forget(world, world.member, mid)

    reply = await _restore(world, world.member, mid, context_id=world.ctx_a)

    assert reply.restored is True and reply.edges_restored is False
    assert reply.memory_id == mid and reply.context_id == world.ctx_a
    assert reply.embedding_status == "pending" and reply.note == memory_restore.RESTORED_NOTE
    row = await _row(world, mid)
    assert row is not None
    assert row.deleted_at is None and row.deleted_by is None
    assert (row.embedding_status, row.embedding_retry_count, row.embedding_error) == (
        "pending",
        0,
        None,
    )
    assert await _revisions(world, mid) == [("forgotten", "api"), ("restored", "api")]
    _stubs["spawn"].assert_called_once_with(mid)

    again = await _restore(world, world.member, mid)
    assert again.restored is False and again.note == memory_restore.LIVE_NOTE
    assert await _revisions(world, mid) == [("forgotten", "api"), ("restored", "api")]
    assert _stubs["spawn"].call_count == 1


async def test_a_live_memory_is_not_restored(world: World) -> None:
    mid = await _memory(world, world.owner)
    reply = await _restore(world, world.owner, mid)
    assert reply.restored is False
    assert await _revisions(world, mid) == []


async def test_forget_then_restore_then_forget_again(world: World) -> None:
    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    assert (await _restore(world, world.owner, mid)).restored
    await _forget(world, world.owner, mid)
    assert (await _restore(world, world.owner, mid)).restored
    assert [k for k, _ in await _revisions(world, mid)] == [
        "forgotten",
        "restored",
        "forgotten",
        "restored",
    ]


# ---------------------------------------------------------------- refusals


async def test_sleep_merge_is_refused(world: World) -> None:
    mid = await _memory(world, world.owner, deleted_at=utcnow(), deleted_by="sleep_maintenance")
    assert await _refused(world, world.owner, mid) == memory_restore.REASON_MERGED_BY_SLEEP


async def test_resource_row_is_refused(world: World) -> None:
    mid = await _memory(
        world,
        world.owner,
        details={"resource_id": "doc-1", "doc_id": "d1", "version": 3},
        summary_embedding_id=uuid4(),
    )
    async with _session(world) as s:
        owned = await s.scalar(
            select(func.count()).where(Memory.id == mid, Memory.resource_doc_id.is_not(None))
        )
    assert owned == 1, "the row must carry the full resource key"
    await _forget(world, world.owner, mid)
    assert await _refused(world, world.owner, mid) == memory_restore.REASON_RESOURCE_ROW


async def test_erased_author_is_refused(world: World) -> None:
    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    async with _session(world) as s:
        await s.execute(
            update(Memory).where(Memory.id == mid).values(embedding_suppressed_at=utcnow())
        )
        await s.commit()
    assert await _refused(world, world.owner, mid) == memory_restore.REASON_AUTHOR_ERASED


async def test_erasure_tombstone_is_refused(world: World) -> None:
    """Erasure and member cleanup clear deleted_by."""
    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    async with _session(world) as s:
        await s.execute(update(Memory).where(Memory.id == mid).values(deleted_by=None))
        await s.commit()
    assert await _refused(world, world.owner, mid) == memory_restore.REASON_NOT_FORGOTTEN


async def test_rolled_back_row_is_refused(world: World) -> None:
    mid = await _memory(world, world.owner)
    async with _session(world) as s:
        deleted, _points = await MemoryService(s)._soft_delete_chunk(
            world.owner, [mid], str(world.ws), str(world.ctx_a), writer="rollback"
        )
        await s.commit()
    assert deleted == [mid]
    assert await _refused(world, world.owner, mid) == memory_restore.REASON_ROLLED_BACK


async def test_replaced_external_id_row_is_refused(world: World) -> None:
    old = await _memory(world, world.owner, details={"resource_id": "ext-7"})
    await _forget(world, world.owner, old)
    await _memory(world, world.owner, details={"resource_id": "ext-7"})
    assert await _refused(world, world.owner, old) == memory_restore.REASON_REPLACED


async def test_external_id_row_without_successor_comes_back(world: World) -> None:
    mid = await _memory(world, world.owner, details={"resource_id": "ext-8"})
    await _forget(world, world.owner, mid)
    assert (await _restore(world, world.owner, mid)).restored


async def test_turn_in_a_shared_context_is_refused(world: World) -> None:
    mid = await _memory(world, world.owner, type="conversation", source="conversation_turn")
    await _forget(world, world.owner, mid)
    assert await _refused(world, world.owner, mid) == memory_restore.REASON_TURN_NOT_PRIVATE


@pytest.mark.parametrize(
    "deleted_by_owner", [True, False], ids=["capacity-purge", "member-removal"]
)
async def test_tombstones_without_a_forget_event_are_refused(
    world: World, deleted_by_owner: bool
) -> None:
    """A capacity purge stamps the owner, member removal the removed member;
    neither writes a forgotten event (a legacy forget did not either)."""
    mid = await _memory(
        world,
        world.member,
        deleted_at=utcnow(),
        deleted_by=world.owner if deleted_by_owner else world.member,
    )
    assert await _refused(world, world.owner, mid) == memory_restore.REASON_NOT_FORGOTTEN


async def test_an_older_forget_event_does_not_prove_a_newer_tombstone(world: World) -> None:
    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    async with _session(world) as s:
        await s.execute(update(Memory).where(Memory.id == mid).values(deleted_at=utcnow()))
        await s.commit()
    assert await _refused(world, world.owner, mid) == memory_restore.REASON_NOT_FORGOTTEN


async def test_retired_connector_row_is_refused(world: World) -> None:
    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    async with _session(world) as s:
        # The proof's installation is not this test's subject.
        await s.execute(text("SET LOCAL session_replication_role = replica"))
        await s.execute(
            text(
                "INSERT INTO sync_manual_retirements (installation_id, memory_id, generation, "
                "memory_version, content_hash, deleted_at) VALUES (:i, :m, 1, 1, :h, now())"
            ),
            {"i": uuid4(), "m": mid, "h": "0" * 64},
        )
        await s.commit()
    try:
        assert await _refused(world, world.owner, mid) == memory_restore.REASON_NOT_FORGOTTEN
    finally:
        async with _session(world) as s:
            await s.execute(
                text("DELETE FROM sync_manual_retirements WHERE memory_id = :m"), {"m": mid}
            )
            await s.commit()


# ---------------------------------------------------------------- not found


async def _not_found(w: World, user: str, mid: UUID, **kwargs: Any) -> None:
    with pytest.raises(NotFoundException) as caught:
        await _restore(w, user, mid, **kwargs)
    assert str(caught.value) == str(NotFoundException("Memory", str(mid)))


async def test_every_unseen_memory_is_not_found_alike(world: World) -> None:
    deny = AsyncMock()
    private = await _memory(world, world.owner, world.ctx_p)
    await _forget(world, world.owner, private)
    shared = await _memory(world, world.owner)
    await _forget(world, world.owner, shared)
    with patch("services.memory_service.emit_request_deny", deny):
        await _not_found(world, world.member, uuid4())
        await _not_found(world, world.member, private)
        await _not_found(world, world.member, shared, context_id=world.ctx_b)
        await _not_found(world, world.owner, shared, key_workspace_id=world.ws2)
        await _not_found(world, world.viewer, shared)
    assert deny.await_count == 5
    assert {c.args[0] for c in deny.await_args_list} == {"update"}


async def test_a_binding_that_refuses_the_type_is_not_found(world: World) -> None:
    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    set_agent_scope(
        AgentScope(agent_id=world.agent, enforcement_mode="enforce", workspace_id=world.ws)
    )
    try:
        await _not_found(world, world.owner, mid)
    finally:
        set_agent_scope(None)
    row = await _row(world, mid)
    assert row is not None and row.deleted_at is not None


async def test_a_deleted_context_is_not_found(world: World) -> None:
    async with _session(world) as s:
        ctx = Context(
            id=uuid4(),
            workspace_id=world.ws,
            name=f"gone-{uuid4().hex[:6]}",
            created_by=world.owner,
        )
        s.add(ctx)
        await s.commit()
    mid = await _memory(world, world.owner, ctx.id)
    await _forget(world, world.owner, mid)
    async with _session(world) as s:
        await s.execute(update(Context).where(Context.id == ctx.id).values(deleted_at=utcnow()))
        await s.commit()
    await _not_found(world, world.owner, mid)


# ---------------------------------------------------------------- guardrails, plan


async def test_a_guardrail_needs_a_context_editor(world: World) -> None:
    mid = await _memory(
        world, world.owner, details={"tool_trigger": {"tool": "Bash", "pattern": "rm -rf"}}
    )
    await _forget(world, world.owner, mid)
    with pytest.raises(AuthorizationError):
        await _restore(world, world.member, mid)
    assert (await _restore(world, world.owner, mid)).restored


def _limit(memory_limit: int | None = None, turn_limit: int | None = None) -> Any:
    from services.effective_quota_service import EffectiveQuotaService

    original = EffectiveQuotaService.get_effective_quotas

    async def quotas(self: Any, workspace_id: UUID) -> dict[str, Any]:
        out = dict(await original(self, workspace_id))
        if memory_limit is not None:
            out["memory_limit"] = memory_limit
        if turn_limit is not None:
            out["turn_memory_limit"] = turn_limit
        return out

    return patch.object(EffectiveQuotaService, "get_effective_quotas", quotas)


async def _live(w: World) -> int:
    async with _session(w) as s:
        return int(
            await s.scalar(
                select(func.count()).where(Memory.workspace_id == w.ws, Memory.deleted_at.is_(None))
            )
            or 0
        )


async def test_a_full_plan_refuses_and_keeps_the_tombstone(world: World) -> None:
    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    with _limit(memory_limit=await _live(world)), pytest.raises(QuotaExceededError):
        await _restore(world, world.owner, mid)
    row = await _row(world, mid)
    assert row is not None and row.deleted_at is not None


async def test_two_parallel_restores_share_one_slot(world: World) -> None:
    first = await _memory(world, world.owner)
    second = await _memory(world, world.owner)
    await _forget(world, world.owner, first)
    await _forget(world, world.owner, second)
    with _limit(memory_limit=await _live(world) + 1):
        results = await asyncio.gather(
            _restore(world, world.owner, first),
            _restore(world, world.owner, second),
            return_exceptions=True,
        )
    assert sorted(type(r).__name__ for r in results) == [
        "QuotaExceededError",
        "RestoreMemoryResponse",
    ]


async def test_the_turn_pool_is_enforced(world: World) -> None:
    mid = await _memory(
        world, world.owner, world.ctx_p, type="conversation", source="conversation_turn"
    )
    await _forget(world, world.owner, mid)
    with patch("services.turn_store.turn_restore_allowed", AsyncMock(return_value=True)):
        with _limit(turn_limit=0), pytest.raises(QuotaExceededError):
            await _restore(world, world.owner, mid)
        assert (await _restore(world, world.owner, mid)).restored


# ---------------------------------------------------------------- races


async def test_purge_first_answers_not_found(world: World) -> None:
    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    async with _session(world) as holder:
        await holder.execute(select(Memory.id).where(Memory.id == mid).with_for_update())
        task = asyncio.create_task(_restore(world, world.owner, mid))
        await asyncio.sleep(0.5)
        assert not task.done()
        await holder.execute(delete(Memory).where(Memory.id == mid, Memory.deleted_at.is_not(None)))
        await holder.commit()
    with pytest.raises(NotFoundException):
        await task


async def test_restore_first_survives_the_purge(world: World) -> None:
    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    await _restore(world, world.owner, mid)
    async with _session(world) as s:
        result = await s.execute(
            delete(Memory).where(Memory.id == mid, Memory.deleted_at.is_not(None))
        )
        await s.commit()
    assert result.rowcount == 0
    assert await _row(world, mid) is not None


async def test_a_concurrent_forget_is_serialized(world: World) -> None:
    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    async with _session(world) as holder:
        await holder.execute(select(Memory.id).where(Memory.id == mid).with_for_update())
        restore = asyncio.create_task(_restore(world, world.owner, mid))
        await asyncio.sleep(0.3)
        await holder.commit()
    assert (await restore).restored
    await _forget(world, world.owner, mid)  # the later one wins
    row = await _row(world, mid)
    assert row is not None and row.deleted_at is not None


async def test_restore_waits_for_an_exclusive_point_lock_holder(world: World) -> None:
    from db.point_writer_lock import try_exclude_point_writers

    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    async with _session(world) as holder:
        assert await try_exclude_point_writers(holder)
        task = asyncio.create_task(_restore(world, world.owner, mid))
        await asyncio.sleep(0.5)
        assert not task.done()
        row = await holder.scalar(select(Memory.deleted_at).where(Memory.id == mid))
        assert row is not None  # what a drain under the lock reads: still a tombstone
        await holder.commit()
    assert (await task).restored


async def test_queued_point_delete_after_restore_keeps_the_point(world: World) -> None:
    from services.deferred_point_deletes import points_free_of_writers

    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    await _restore(world, world.owner, mid)
    async with _session(world) as s:
        held = await points_free_of_writers(s, [(mid, mid, "kagura_memories")], wait_seconds=None)
        await s.rollback()
    assert held is not None
    free, _queued = held
    assert free == []


async def test_graph_edges_do_not_come_back(world: World) -> None:
    older = await _memory(world, world.owner)
    newer = await _memory(world, world.owner)
    async with _session(world) as s:
        s.add(
            NeuralMemoryEdge(
                user_id=world.owner,
                workspace_id=world.ws,
                context_id=world.ctx_a,
                src_id=newer,
                dst_id=older,
                edge_type="supersedes",
                weight=1.0,
            )
        )
        await s.commit()
    await _forget(world, world.owner, newer)
    reply = await _restore(world, world.owner, newer)
    assert reply.edges_restored is False and "superseded" in reply.note
    async with _session(world) as s:
        edges = await s.scalar(
            select(func.count()).where(
                (NeuralMemoryEdge.src_id == newer) | (NeuralMemoryEdge.dst_id == newer)
            )
        )
    assert edges == 0


async def test_audit_rows(world: World) -> None:
    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    emit = AsyncMock()
    with patch("services.memory_access_event_writer.emit_memory_access_event", emit):
        await _restore(world, world.owner, mid)
        await _restore(world, world.owner, mid)
    assert [
        (c.kwargs["operation"], c.kwargs["outcome"], c.kwargs["extra_metadata"])
        for c in emit.await_args_list
    ] == [("update", "success", {"restored": True}), ("update", "success", {"restored": False})]
    assert {c.kwargs["memory_id"] for c in emit.await_args_list} == {mid}


# ---------------------------------------------------------------- rollback_session


async def _rollback(w: World, session_id: str) -> sr.RollbackResult:
    async with _session(w) as s:
        result = await sr.rollback_session(
            s,
            scope=sr.SessionScope(
                w.ctx_a, session_id, SessionPrincipal(actor_user_id=w.owner, agent_id=None)
            ),
            workspace_id=w.ws,
            requested_by=w.owner,
            dry_run=False,
            classify=lambda exc: "internal_error",
            new_correlation_id=lambda: "corr-test",
        )
        await s.commit()
    return result


def _in_session(session_id: str) -> None:
    set_correlation(CorrelationContext(trace_id="t" * 32, span_id="s" * 16, session_id=session_id))


async def test_rollback_of_a_session_that_forgot_and_restored(world: World) -> None:
    session_id = f"S-{uuid4().hex[:8]}"
    mid = await _memory(world, world.owner)
    _in_session(session_id)
    await _forget(world, world.owner, mid)
    await _restore(world, world.owner, mid)
    set_correlation(None)

    result = await _rollback(world, session_id)

    row = await _row(world, mid)
    assert row is not None and row.deleted_at is None
    assert [k for k, _ in await _revisions(world, mid)] == ["forgotten", "restored"]
    assert result.summary["restored"] == 0 and result.summary["forgotten"] == 0


async def test_rollback_of_a_session_that_created_forgot_and_restored(world: World) -> None:
    """The memory is the session's: the rollback forgets it once."""
    session_id = f"S-{uuid4().hex[:8]}"
    mid = await _memory(world, world.owner, session_id=session_id)
    async with _session(world) as s:
        row = await s.get(Memory, mid)
        assert row is not None
        s.add(
            MemoryRevision(
                memory_id=mid,
                context_id=world.ctx_a,
                version=row.version,
                kind="created",
                writer="api",
                actor_user_id=world.owner,
                session_id=session_id,
                at=row.created_at,
            )
        )
        await s.commit()
    _in_session(session_id)
    await _forget(world, world.owner, mid)
    await _restore(world, world.owner, mid)
    set_correlation(None)

    first = await _rollback(world, session_id)
    assert first.summary["forgotten"] == 1
    with pytest.raises(sr.AlreadyRolledBackError):
        await _rollback(world, session_id)
    row = await _row(world, mid)
    assert row is not None and row.deleted_at is not None


async def test_restore_from_another_session_is_left_to_it(world: World) -> None:
    """Session A forgot; B restored. Rolling back A skips the memory
    (modified since), it does not forget or restore it a second time."""
    a, b = f"A-{uuid4().hex[:8]}", f"B-{uuid4().hex[:8]}"
    mid = await _memory(world, world.owner)
    _in_session(a)
    await _forget(world, world.owner, mid)
    _in_session(b)
    await _restore(world, world.owner, mid)
    set_correlation(None)

    result = await _rollback(world, a)
    assert result.summary["restored"] == 0 and result.summary["forgotten"] == 0
    row = await _row(world, mid)
    assert row is not None and row.deleted_at is None
    assert [k for k, _ in await _revisions(world, mid)] == ["forgotten", "restored"]


async def test_a_session_rollback_first_then_restore_is_a_no_op(world: World) -> None:
    """A rollback that un-forgot the memory leaves it live: restore is a no-op."""
    session_id = f"S-{uuid4().hex[:8]}"
    mid = await _memory(world, world.owner)
    _in_session(session_id)
    await _forget(world, world.owner, mid)
    set_correlation(None)
    result = await _rollback(world, session_id)
    assert result.summary["restored"] == 1
    assert (await _restore(world, world.owner, mid)).restored is False


async def test_a_session_rollback_and_a_restore_share_the_last_slot(world: World) -> None:
    """#3223: both take the workspace row lock before the memory rows and ask
    the same gate, so exactly one of them gets the last slot, without a deadlock."""
    session_id = f"S-{uuid4().hex[:8]}"
    by_session = await _memory(world, world.owner)
    alone = await _memory(world, world.owner)
    _in_session(session_id)
    await _forget(world, world.owner, by_session)
    set_correlation(None)
    await _forget(world, world.owner, alone)

    with _limit(memory_limit=await _live(world) + 1):
        rolled, restored = await asyncio.wait_for(
            asyncio.gather(
                _rollback(world, session_id),
                _restore(world, world.owner, alone),
                return_exceptions=True,
            ),
            timeout=20,
        )

    assert not isinstance(rolled, BaseException), rolled
    if isinstance(restored, QuotaExceededError):
        assert rolled.summary["restored"] == 1 and rolled.summary["blocked"] == 0
    else:
        assert not isinstance(restored, BaseException), restored
        assert restored.restored and rolled.summary["blocked"] == 1
    live = [await _row(world, mid) for mid in (by_session, alone)]
    assert sum(1 for row in live if row is not None and row.deleted_at is None) == 1


# ------------------------------------------------- MCP: the context (#3216)


async def _mcp(
    world: World,
    tool: str,
    args: dict[str, Any],
    *,
    user: str | None = None,
    session_ws: UUID | None = None,
) -> dict[str, Any]:
    import json

    from mcp_server.tools import execute_tool_call

    async def _db() -> AsyncIterator[AsyncSession]:
        async with world.factory() as s:
            yield s

    with (
        patch("db.base.get_db", new=_db),
        patch("mcp_server.tools._check_rate_limit", AsyncMock(return_value=(True, 0, 1000))),
    ):
        result = await execute_tool_call(tool, args, user or world.member, session_ws or world.ws)
    return json.loads(result[0].text)


async def test_mcp_restore_finds_a_memory_forget_deleted_in_another_context(
    world: World,
) -> None:
    """forget deletes by id wherever the memory is, under a ``?context=``
    default of another context; the restore forget's help names brings it
    back and names the memory's own context. A named context stays a filter."""
    from mcp_server.tools._default_context import DefaultContextSelection
    from mcp_server.tools._helpers import set_mcp_default_context_selection

    mid = await _memory(world, world.owner, world.ctx_b)
    set_mcp_default_context_selection(DefaultContextSelection("url", world.ctx_a))
    try:
        forgot = await _mcp(world, "forget", {"memory_id": str(mid)})
        assert forgot["status"] == "success" and forgot["deleted_count"] == 1, forgot
        assert "restore_memory(memory_id)" in forgot["help"]

        named = await _mcp(
            world, "restore_memory", {"memory_id": str(mid), "context_id": str(world.ctx_a)}
        )
        assert named["error"] == "memory_not_found" and "without context_id" in named["help"]

        restored = await _mcp(world, "restore_memory", {"memory_id": str(mid)})
    finally:
        set_mcp_default_context_selection(None)
    assert restored["status"] == "success" and restored["restored"] is True, restored
    assert restored["context_id"] == str(world.ctx_b)
    async with _session(world) as s:
        name = await s.scalar(select(Context.name).where(Context.id == world.ctx_b))
    assert restored["context_name"] == name
    assert forgot["context_id"] == str(world.ctx_b)
    assert forgot["context_name"] == name
    # #3235: the defaulted context is the call's context too.
    async with _session(world) as s:
        name_a = await s.scalar(select(Context.name).where(Context.id == world.ctx_a))
    assert forgot["context_mismatch"] == {
        "call_context_id": str(world.ctx_a),
        "call_context_name": name_a,
    }
    row = await _row(world, mid)
    assert row is not None and row.deleted_at is None and row.context_id == world.ctx_b


@pytest.mark.parametrize("mixed", [False, True])
async def test_mcp_forget_names_only_the_contexts_of_deleted_ids(world: World, mixed: bool) -> None:
    """A named context isn't a filter on forget. Only a shared answer fits the top level."""
    first = world.ctx_a if mixed else world.ctx_b
    a = await _memory(world, world.owner, first)
    b = await _memory(world, world.owner, world.ctx_b)
    private = await _memory(world, world.owner, world.ctx_p)
    ids = [a, private, b, uuid4()]
    result = await _mcp(
        world, "forget", {"context_id": str(world.ctx_a), "memory_ids": list(map(str, ids))}
    )

    assert result["memory_ids"] == [str(a), str(b)]
    async with _session(world) as s:
        stmt = select(Context.id, Context.name).where(Context.workspace_id == world.ws)
        names = dict((await s.execute(stmt)).all())
    assert result["context_id"] == (None if mixed else str(world.ctx_b))
    assert result["context_name"] == (None if mixed else names[world.ctx_b])
    # #3235: only on the rows, never at the top level of the batch.
    assert "context_mismatch" not in result
    mismatch = {"call_context_id": str(world.ctx_a), "call_context_name": names[world.ctx_a]}
    for row, mid, ctx in zip(result["results"], ids, [first, None, world.ctx_b, None], strict=True):
        assert row["memory_id"] == str(mid)
        if ctx is None:
            assert row == {"memory_id": str(mid), "status": "skipped"}
        else:
            assert row["status"] == "deleted"
            assert row["context_id"] == str(ctx)
            assert row["context_name"] == names[ctx]
            if ctx == world.ctx_a:
                assert "context_mismatch" not in row
            else:
                assert row["context_mismatch"] == mismatch


async def test_mcp_forget_names_the_context_of_a_recovered_commit(world: World) -> None:
    """The audit timed out after commit. The batch recovers the deletion from its tombstone."""
    mid = await _memory(world, world.owner, world.ctx_b)
    with patch(
        "services.memory_access_event_writer.emit_memory_access_event", side_effect=TimeoutError
    ):
        result = await _mcp(
            world, "forget", {"context_id": str(world.ctx_a), "memory_ids": [str(mid)]}
        )
    assert result["memory_ids"] == [str(mid)]
    assert result["context_id"] == str(world.ctx_b)
    assert result["results"][0]["context_id"] == str(world.ctx_b)
    async with _session(world) as s:
        name = await s.scalar(select(Context.name).where(Context.id == world.ctx_b))
    assert result["context_name"] == result["results"][0]["context_name"] == name


async def test_mcp_forget_ignores_a_concurrent_deletion_by_the_same_user(world: World) -> None:
    """A timeout before the write must not report another call's commit for the same user."""
    mid = await _memory(world, world.owner, world.ctx_b)
    forget = MemoryService.forget

    async def concurrent_delete(*args: Any, **kwargs: Any) -> None:
        async with _session(world) as s:
            other = await forget(MemoryService(s), ForgetRequest(memory_id=mid), world.member)
            assert other.deleted_count == 1
        raise TimeoutError

    with patch.object(MemoryService, "forget", side_effect=concurrent_delete):
        result = await _mcp(
            world, "forget", {"context_id": str(world.ctx_a), "memory_ids": [str(mid)]}
        )
    row = await _row(world, mid)
    assert row and row.deleted_by == world.member
    assert result["memory_ids"] == []
    assert result["results"][0]["status"] == "error"
    assert "context_id" not in result["results"][0]


async def test_mcp_forget_ignores_a_same_user_deletion_after_its_own_failed_commit(
    world: World,
) -> None:
    """This call's real forget prepares its delete and its commit fails; another
    session of the same user then deletes the memory. That deletion is not this
    call's: the row is an error, with no context fields (#3224)."""
    mid = await _memory(world, world.owner, world.ctx_b)
    forget = MemoryService.forget
    prepared: dict[UUID, Any] = {}

    async def commit_fails_then_another_session_deletes(
        self: MemoryService, *args: Any, **kwargs: Any
    ) -> Any:
        session = self.db

        async def failing_commit() -> None:
            prepared.update(kwargs["prepared_deletions"])
            # Roll back first: the flushed tombstone holds the row lock.
            await session.rollback()
            async with _session(world) as s:
                other = await forget(MemoryService(s), ForgetRequest(memory_id=mid), world.member)
                assert other.deleted_count == 1
            raise ConnectionError("commit failed")

        with patch.object(session, "commit", new=failing_commit):
            return await forget(self, *args, **kwargs)

    with patch.object(MemoryService, "forget", new=commit_fails_then_another_session_deletes):
        result = await _mcp(
            world, "forget", {"context_id": str(world.ctx_a), "memory_ids": [str(mid)]}
        )
    assert prepared[mid][0] == world.ctx_b  # this call's forget did prepare it
    row = await _row(world, mid)
    assert row is not None and row.deleted_by == world.member
    assert row.deleted_at is not None and row.deleted_at != prepared[mid][1]
    assert result["memory_ids"] == []
    (only,) = result["results"]
    assert only["status"] == "error"
    assert "context_id" not in only and "context_name" not in only
    # Nothing was deleted by this call: the top level is the call's context.
    assert result["context_id"] == str(world.ctx_a)


# --------------- MCP: replies name the memory's own context (#3235, #3237)


async def _context_names(w: World) -> dict[UUID, str]:
    async with _session(w) as s:
        stmt = select(Context.id, Context.name).where(Context.workspace_id == w.ws)
        return dict((await s.execute(stmt)).all())


async def _update(w: World, ctx: UUID, mid: UUID, importance: float) -> dict[str, Any]:
    with patch("services.memory_service.update_memory_payload_in_qdrant", AsyncMock()):
        return await _mcp(
            w,
            "update_memory",
            {"context_id": str(ctx), "memory_id": str(mid), "importance": importance},
        )


async def test_mcp_update_memory_names_the_edited_memorys_context(world: World) -> None:
    """An in-place edit names the memory's context, not the one the call named."""
    mid = await _memory(world, world.owner, world.ctx_b)
    names = await _context_names(world)

    elsewhere = await _update(world, world.ctx_a, mid, 0.7)
    assert elsewhere["status"] == "success", elsewhere
    assert elsewhere["context_id"] == str(world.ctx_b)
    assert elsewhere["context_name"] == names[world.ctx_b]
    assert elsewhere["context_is_private"] is False
    row = await _row(world, mid)
    assert row is not None and row.context_id == world.ctx_b and row.importance == 0.7

    same = await _update(world, world.ctx_b, mid, 0.6)
    assert same["status"] == "success", same
    assert (same["context_id"], same["context_name"]) == (str(world.ctx_b), names[world.ctx_b])


async def test_mcp_update_memory_upsert_names_the_calls_context(world: World) -> None:
    """The external_id form writes into the call's context and says so."""
    names = await _context_names(world)
    upserted = await _mcp(
        world,
        "update_memory",
        {
            "context_id": str(world.ctx_a),
            "external_id": f"ext-{uuid4().hex[:8]}",
            "summary": "an upserted note",
            "content": "body",
            "type": "note",
        },
    )
    assert upserted["status"] == "success", upserted
    assert upserted["context_id"] == str(world.ctx_a)
    assert upserted["context_name"] == names[world.ctx_a]
    row = await _row(world, UUID(upserted["memory_id"]))
    assert row is not None and row.context_id == world.ctx_a


async def test_mcp_forget_flags_a_memory_of_another_context(world: World) -> None:
    """#3235: a by-id forget of a memory outside the call's context says so,
    next to context_id. A same-context delete carries no such field."""
    names = await _context_names(world)
    other = await _memory(world, world.owner, world.ctx_b)
    same = await _memory(world, world.owner, world.ctx_a)

    flagged = await _mcp(world, "forget", {"context_id": str(world.ctx_a), "memory_id": str(other)})
    plain = await _mcp(world, "forget", {"context_id": str(world.ctx_a), "memory_id": str(same)})
    missing = await _mcp(
        world, "forget", {"context_id": str(world.ctx_a), "memory_id": str(uuid4())}
    )

    assert flagged["deleted_count"] == 1 and flagged["context_id"] == str(world.ctx_b), flagged
    assert flagged["context_mismatch"] == {
        "call_context_id": str(world.ctx_a),
        "call_context_name": names[world.ctx_a],
    }
    keys = list(flagged)
    assert keys.index("context_mismatch") == keys.index("context_name") + 1
    assert plain["deleted_count"] == 1 and plain["context_id"] == str(world.ctx_a), plain
    assert "context_mismatch" not in plain
    assert missing["deleted_count"] == 0 and "context_mismatch" not in missing


# ------------------------- MCP: the session workspace is not the target (#3216)


async def _second_context(w: World) -> UUID:
    """A shared context of the owner's in W2."""
    async with _session(w) as s:
        ctx = Context(
            id=uuid4(), workspace_id=w.ws2, name=f"w2-{uuid4().hex[:6]}", created_by=w.owner
        )
        s.add(ctx)
        await s.commit()
    return ctx.id


async def _restore_without_a_context_from(w: World, session_ws: UUID, mid: UUID) -> dict:
    return await _mcp(
        w, "restore_memory", {"memory_id": str(mid)}, user=w.owner, session_ws=session_ws
    )


async def test_mcp_restore_from_a_capacity_locked_session_workspace(world: World) -> None:
    """The dispatcher checks a call without a target on the session workspace;
    restore_memory's memory id is its target, so a locked session workspace
    does not refuse a memory of an active one. A memory of the locked
    workspace is still refused, by the service, after authorization."""
    from models.auth import ENTITLEMENT_SOURCE_EXTERNAL_BILLING
    from services.capacity_lock import capacity_lock_state

    c2 = await _second_context(world)
    async with _session(world) as s:
        await s.execute(
            update(Workspace)
            .where(Workspace.id == world.ws2)
            .values(plan_name="free", entitlement_source=ENTITLEMENT_SOURCE_EXTERNAL_BILLING)
        )
        await s.commit()
    await _memory(world, world.owner, c2, workspace_id=world.ws2)  # 1 live > limit 0
    elsewhere = await _memory(world, world.owner, world.ctx_b)
    in_locked = await _memory(world, world.owner, c2, workspace_id=world.ws2)
    await _forget(world, world.owner, elsewhere)
    await _forget(world, world.owner, in_locked)

    real_limit = Workspace.effective_memory_limit
    locked_ws = world.ws2
    small = property(lambda ws: 0 if ws.id == locked_ws else real_limit.fget(ws))
    invalidate_capacity_candidate_cache()
    with patch.object(Workspace, "effective_memory_limit", small):
        async with _session(world) as s:
            row = await s.get(Workspace, world.ws2)
            assert await capacity_lock_state(s, row) is not None
        restored = await _restore_without_a_context_from(world, world.ws2, elsewhere)
        refused = await _restore_without_a_context_from(world, world.ws2, in_locked)
    assert restored["status"] == "success" and restored["restored"] is True, restored
    assert restored["context_id"] == str(world.ctx_b)
    assert (await _row(world, elsewhere)).deleted_at is None
    assert refused["error"] == "capacity_locked", refused
    assert (await _row(world, in_locked)).deleted_at is not None


async def test_mcp_restore_from_a_slot_suspended_session_workspace(world: World) -> None:
    """The same for a slot-suspended session workspace: a memory of an
    active workspace comes back, one of the suspended workspace does not."""
    from models.workspace_slots import WorkspaceSlotSuspension

    c2 = await _second_context(world)
    elsewhere = await _memory(world, world.owner, world.ctx_b)
    in_suspended = await _memory(world, world.owner, c2, workspace_id=world.ws2)
    await _forget(world, world.owner, elsewhere)
    await _forget(world, world.owner, in_suspended)
    async with _session(world) as s:
        s.add(
            WorkspaceSlotSuspension(
                workspace_id=world.ws2,
                owner_user_id=world.owner,
                cause="billing_snapshot",
                suspended_at=utcnow(),
            )
        )
        await s.commit()
    try:
        with patch("services.workspace_slots.workspace_slot_mode", return_value="enforce"):
            target_less = await _mcp(
                world, "restore_memory", {}, user=world.owner, session_ws=world.ws2
            )
            restored = await _restore_without_a_context_from(world, world.ws2, elsewhere)
            refused = await _restore_without_a_context_from(world, world.ws2, in_suspended)
    finally:
        async with _session(world) as s:
            await s.execute(
                delete(WorkspaceSlotSuspension).where(
                    WorkspaceSlotSuspension.workspace_id == world.ws2
                )
            )
            await s.commit()
    assert target_less["error"] == "workspace_suspended", target_less
    assert restored["status"] == "success" and restored["restored"] is True, restored
    assert (await _row(world, elsewhere)).deleted_at is None
    # The service's slot refusal: the uniform not-found, no hint of the row.
    assert refused["error"] == "memory_not_found", refused
    assert (await _row(world, in_suspended)).deleted_at is not None


# ------------------------------------------------- the change log (#3216)


async def _changes(w: World, since: Any, **kwargs: Any) -> list[tuple[str, UUID, str | None]]:
    from services.memory_listing import changes_since

    kwargs.setdefault("context_id", w.ctx_a)
    kwargs.setdefault("owner_user_id", None)
    async with _session(w) as s:
        page = await changes_since(s, since=since, until=None, **kwargs)
    return [(c.kind, c.memory_id, c.summary) for c in page.changes]


async def test_the_change_log_lists_a_restore(world: World) -> None:
    """A mirror that read ``forgotten`` and polls again reads ``restored``:
    the tombstone's own event is gone with the tombstone, and a restore
    stamps neither created_at nor updated_at."""
    mid = await _memory(world, world.owner)
    await _forget(world, world.owner, mid)
    after_forget = utcnow()
    assert await _changes(world, after_forget) == []

    await _restore(world, world.owner, mid)

    assert await _changes(world, after_forget) == [("restored", mid, "a restorable note")]
    assert await _changes(world, after_forget, kinds=("restored",)) == [
        ("restored", mid, "a restorable note")
    ]
    assert await _changes(world, after_forget, kinds=("created", "forgotten")) == []
    # The private-context owner filter and the context apply as to every kind.
    assert await _changes(world, after_forget, owner_user_id=world.member) == []
    assert await _changes(world, after_forget, context_id=world.ctx_b) == []

    # Forgotten again: the restore stays in the log without its summary.
    await _forget(world, world.owner, mid)
    events = await _changes(world, after_forget)
    assert [(k, s) for k, m, s in events if m == mid] == [("restored", None), ("forgotten", None)]


async def test_the_change_log_lists_a_session_rollback_restore(world: World) -> None:
    session_id = f"S-{uuid4().hex[:8]}"
    mid = await _memory(world, world.owner)
    _in_session(session_id)
    await _forget(world, world.owner, mid)
    set_correlation(None)
    after_forget = utcnow()

    assert (await _rollback(world, session_id)).summary["restored"] == 1

    assert await _changes(world, after_forget) == [("restored", mid, "a restorable note")]
