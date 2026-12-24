"""Integration: rows without a vector point are found, queued and embedded again (#3317).

Real Postgres and Qdrant; only the embedding provider is a stand-in. Points are
written by the real point writer and deleted behind the row's back; the pass
(``run_missing_points``) then has to find exactly those rows, and the real
embedding sweep has to bring their points back: dense and keyword vector,
payload and content chunks. The last test runs the same pass and the same sweep
against an on-disk LanceDB store.

Skipped when ``QDRANT_URL`` is unreachable (and by ``db_session`` when Postgres
is). Run with::

    make test-integration
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from qdrant_client import AsyncQdrantClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cli import _oneshot
from cli import requeue_missing_points as command_module
from db import qdrant as qdrant_module
from db import vector_store
from db.qdrant import (
    count_context_chunk_points,
    ensure_kagura_memories_collection,
    get_collection_name,
    retrieve_point_contexts,
)
from models.auth import Context, Workspace
from models.config import ContextSearchConfig
from models.erasure import ErasureRequest
from models.memory import (
    EDGE_ORIGIN_DECLARED,
    EDGE_TYPE_SUPERSEDES,
    Memory,
    NeuralMemoryEdge,
)
from models.resource import Resource, ResourceSchema
from models.vector_erasure import VectorErasureJob
from services import memory_service
from services.memory_service import write_memory_point
from services.resource_indexer import resource_point_id
from tasks import missing_points as task
from tasks.embedding_tasks import sweep_pending_embeddings
from tasks.missing_points import VectorStoreAbsent, run_missing_points
from utils.datetime import utcnow
from utils.exceptions import NotFoundException, QdrantError

pytestmark = pytest.mark.asyncio(loop_scope="session")

_DIM = 8
_MODEL = f"it-missing-{uuid4().hex[:10]}"
_LONG = "バックアップを取り、移行を実行し、検証する。" * 400


def _qdrant_url() -> str:
    return os.getenv("QDRANT_URL", "http://localhost:6333")


def _embedder() -> MagicMock:
    async def embed_batch(texts: list[str], *args: Any, **kwargs: Any) -> list[list[float]]:
        return [[0.125] * _DIM for _ in texts]

    service = MagicMock()
    service.model = "it-model"
    service.embed = AsyncMock(return_value=[0.125] * _DIM)
    service.embed_batch = AsyncMock(side_effect=embed_batch)
    return service


@dataclass
class World:
    db: AsyncSession
    engine: Any
    user: str
    workspace_id: UUID
    context_id: UUID
    collection: str
    embedder: MagicMock

    async def memory(self, summary: str = "認証エラーの対処", **values: Any) -> Memory:
        memory = Memory(
            **{
                "id": uuid4(),
                "user_id": self.user,
                "workspace_id": self.workspace_id,
                "context_id": self.context_id,
                "summary": summary,
                "content": "トークンを更新する。",
                "client": "test",
                "type": "note",
                "importance": 0.5,
                "embedding_status": "success",
                # The sweep takes 20 rows, oldest first: these go ahead of any
                # row another test left.
                "created_at": datetime(2001, 1, 1),
                "embedding_attempted_at": utcnow() - timedelta(minutes=4),
                **values,
            }
        )
        self.db.add(memory)
        await self.db.commit()
        return memory

    async def write_point(self, memory: Memory) -> None:
        await write_memory_point(
            self.db,
            memory,
            collection_name=self.collection,
            embedding_service=self.embedder,
            user_id=memory.user_id,
            workspace_id=str(memory.workspace_id),
            context_id=str(memory.context_id),
        )
        await self.db.commit()

    async def run(self, **kwargs: Any) -> task.MissingPoints:
        """The pass in a session of its own, as the command opens one."""
        async with self.other_session() as session:
            return await run_missing_points(session, context_id=self.context_id, **kwargs)

    async def row(self, memory_id: UUID) -> Any:
        """The embedding columns as committed, past this session's identity map."""
        return (
            await self.db.execute(
                select(
                    Memory.embedding_status,
                    Memory.embedding_error,
                    Memory.embedding_retry_count,
                    Memory.updated_at,
                    Memory.embedding_attempted_at,
                ).where(Memory.id == memory_id)
            )
        ).one()

    async def status(self, *memories: Memory) -> list[str]:
        return [(await self.row(memory.id)).embedding_status for memory in memories]

    @asynccontextmanager
    async def other_session(self) -> AsyncIterator[AsyncSession]:
        maker = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with maker() as session:
            yield session

    async def sweep(self) -> None:
        """One tick of the real embedding sweep, over this workspace's rows only."""
        real_process = memory_service.process_pending_embedding

        async def process(memory_id: UUID) -> None:
            async with self.other_session() as session:
                memory = await session.get(Memory, memory_id)
            if memory is not None and memory.workspace_id == self.workspace_id:
                await real_process(memory_id)

        sessions: list[AsyncSession] = []
        maker = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

        def get_db() -> AsyncIterator[AsyncSession]:
            async def one() -> AsyncIterator[AsyncSession]:
                session = maker()
                sessions.append(session)
                yield session

            return one()

        try:
            with (
                patch("db.base.get_db", side_effect=get_db),
                patch("services.embedding_service.EmbeddingService", MagicMock()),
                patch(
                    "services.context_routing.resolve_context_routing",
                    AsyncMock(return_value=(self.collection, self.embedder)),
                ),
                patch("services.memory_service.process_pending_embedding", new=process),
                patch("services.memory_service._create_knn_seed_edges", AsyncMock()),
                patch("services.memory_service._create_tag_cooccurrence_seed_edges", AsyncMock()),
                patch("services.user_fact_mark.spawn_user_fact_mark"),
            ):
                await sweep_pending_embeddings()
        finally:
            for session in sessions:
                await session.close()


@pytest_asyncio.fixture(loop_scope="session")
async def qdrant(monkeypatch) -> AsyncIterator[AsyncQdrantClient]:
    url = _qdrant_url()
    client = AsyncQdrantClient(url=url, timeout=30)
    try:
        await client.get_collections()
    except Exception as exc:  # noqa: BLE001 — intentional broad skip guard
        await client.close()
        pytest.skip(f"Qdrant unreachable at {url}: {exc}")
    monkeypatch.setattr(qdrant_module, "_qdrant_client", client)
    yield client
    await client.close()


@asynccontextmanager
async def _world(db_session, async_engine, *, model: str, chunks: bool) -> AsyncIterator[World]:
    user = f"missing_{uuid4().hex[:8]}"
    workspace = Workspace(id=uuid4(), name="Missing points", owner_user_id=user)
    db_session.add(workspace)
    await db_session.flush()
    context = Context(
        id=uuid4(),
        workspace_id=workspace.id,
        name=f"missing_{uuid4().hex[:8]}",
        display_name="Missing points",
        created_by=user,
        is_private=False,
    )
    db_session.add(context)
    await db_session.flush()
    db_session.add(
        ContextSearchConfig(
            context_id=context.id,
            embedding_model=model,
            embedding_dimensions=_DIM,
            content_chunks_enabled=chunks,
        )
    )
    await db_session.commit()
    ids = (workspace.id, context.id)
    try:
        yield World(
            db=db_session,
            engine=async_engine,
            user=user,
            workspace_id=ids[0],
            context_id=ids[1],
            collection=get_collection_name(model, _DIM),
            embedder=_embedder(),
        )
    finally:
        await db_session.rollback()
        for statement in (
            delete(ErasureRequest).where(ErasureRequest.user_id == user),
            delete(NeuralMemoryEdge).where(NeuralMemoryEdge.workspace_id == ids[0]),
            delete(Memory).where(Memory.workspace_id == ids[0]),
            delete(ResourceSchema).where(
                ResourceSchema.resource_pk.in_(
                    select(Resource.id).where(Resource.workspace_id == ids[0])
                )
            ),
            delete(Resource).where(Resource.workspace_id == ids[0]),
            delete(ContextSearchConfig).where(ContextSearchConfig.context_id == ids[1]),
            delete(Context).where(Context.id == ids[1]),
            delete(Workspace).where(Workspace.id == ids[0]),
        ):
            await db_session.execute(statement)
        await db_session.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def world(db_session, async_engine, qdrant) -> AsyncIterator[World]:
    """A context of its own in the module's collection (its payload indexes
    take seconds to build, so the tests share it)."""
    if not await qdrant.collection_exists(get_collection_name(_MODEL, _DIM)):
        await ensure_kagura_memories_collection(_DIM, get_collection_name(_MODEL, _DIM))
    async with _world(db_session, async_engine, model=_MODEL, chunks=True) as w:
        yield w


@pytest_asyncio.fixture(scope="module", loop_scope="session", autouse=True)
async def _drop_collection() -> AsyncIterator[None]:
    yield
    client = AsyncQdrantClient(url=_qdrant_url(), timeout=30)
    try:
        await client.delete_collection(get_collection_name(_MODEL, _DIM))
    except Exception:  # noqa: BLE001 — unreachable: nothing was created
        pass
    finally:
        await client.close()


async def _drop(qdrant: AsyncQdrantClient, w: World, *point_ids: UUID) -> None:
    await qdrant.delete(
        collection_name=w.collection, points_selector=[str(p) for p in point_ids], wait=True
    )


async def test_a_lost_point_is_found_queued_and_written_again_by_the_sweep(world, qdrant):
    kept = await world.memory("移行の手順")
    lost = await world.memory(
        content=_LONG, embedding_retry_count=2, embedding_error="old", updated_at=utcnow()
    )
    for memory in (kept, lost):
        await world.write_point(memory)
    ((before,),) = [
        await qdrant.retrieve(
            collection_name=world.collection,
            ids=[str(lost.id)],
            with_payload=True,
            with_vectors=True,
        )
    ]
    await _drop(qdrant, world, lost.id)
    stamped = await world.row(lost.id)

    plan = await world.run(with_ids=True)

    assert (plan.contexts, plan.rows, plan.missing, plan.changed) == (1, 2, 1, 0)
    (report,) = plan.reports
    assert (report.context_id, report.missing_ids) == (world.context_id, [lost.id])
    assert await world.status(kept, lost) == ["success", "success"]

    applied = await world.run(dry_run=False)

    assert applied.missing == 1
    row = await world.row(lost.id)
    assert (row.embedding_status, row.embedding_error, row.embedding_retry_count) == (
        "pending",
        None,
        0,
    )
    # Neither an edit's cue nor the claim's stamp moves.
    assert (row.updated_at, row.embedding_attempted_at) == (
        stamped.updated_at,
        stamped.embedding_attempted_at,
    )
    assert await world.status(kept) == ["success"]

    world.embedder.embed.reset_mock()
    await world.sweep()

    assert await world.status(kept, lost) == ["success", "success"]
    world.embedder.embed.assert_awaited_once()
    (after,) = await qdrant.retrieve(
        collection_name=world.collection, ids=[str(lost.id)], with_payload=True, with_vectors=True
    )
    assert after.vector["dense"] == before.vector["dense"]
    assert after.vector["bm25"].indices == before.vector["bm25"].indices
    assert after.payload == before.payload
    chunks = await count_context_chunk_points(
        str(world.workspace_id), str(world.context_id), world.collection
    )
    assert list(chunks) == [str(lost.id)]
    assert chunks[str(lost.id)] >= 2

    again = await world.run(dry_run=False)
    assert (again.rows, again.missing, again.reports) == (2, 0, [])


async def test_only_live_embedded_rows_are_taken(world):
    """No row here has a point; one of them is supposed to."""
    lost = await world.memory()
    superseding = await world.memory("新しい手順", embedding_status="pending")
    superseded = await world.memory("古い手順")
    world.db.add(
        NeuralMemoryEdge(
            user_id=world.user,
            src_id=superseding.id,
            dst_id=superseded.id,
            workspace_id=world.workspace_id,
            context_id=world.context_id,
            edge_type=EDGE_TYPE_SUPERSEDES,
            weight=1.0,
            origin=EDGE_ORIGIN_DECLARED,
        )
    )
    await world.db.commit()
    others = [
        await world.memory(embedding_status="failed", embedding_retry_count=3),
        await world.memory(embedding_status="processing", embedding_attempted_at=utcnow()),
        await world.memory(deleted_at=utcnow()),
        await world.memory(embedding_suppressed_at=utcnow()),
    ]
    before = [await world.row(memory.id) for memory in others]

    applied = await world.run(dry_run=False, with_ids=True, page_size=2)

    assert applied.missing == 2
    # A superseded row is live: it keeps its point, so it gets it back too.
    assert set(applied.reports[0].missing_ids) == {lost.id, superseded.id}
    assert applied.not_embedded == 3
    assert [await world.row(memory.id) for memory in others] == before


def _between(monkeypatch, action, *, call: int = 1) -> None:
    """Run ``action`` right after the ``call``-th point lookup has answered."""
    real = task.retrieve_point_contexts
    calls = 0

    async def lookup(collection: str, point_ids):
        nonlocal calls
        found = await real(collection, point_ids)
        calls += 1
        if calls == call:
            await action()
        return found

    monkeypatch.setattr(task, "retrieve_point_contexts", lookup)


@pytest.mark.parametrize("dry_run", [True, False])
async def test_a_row_embedded_between_the_listing_and_the_check_is_not_flagged(
    world, monkeypatch, dry_run
):
    memory = await world.memory()

    async def embedded_meanwhile() -> None:
        await world.write_point(memory)
        async with world.other_session() as other:
            await other.execute(
                update(Memory)
                .where(Memory.id == memory.id)
                .values(embedding_attempted_at=utcnow(), embedding_status="success")
            )
            await other.commit()

    _between(monkeypatch, embedded_meanwhile)

    result = await world.run(dry_run=dry_run)

    assert (result.missing, result.changed, result.reports) == (0, 1, [])
    assert await world.status(memory) == ["success"]


async def test_a_point_written_without_a_row_change_is_seen_before_the_requeue(world, monkeypatch):
    """A writer that takes no claim (Sleep's reindex) only shows in the store."""
    memory = await world.memory()

    async def reindexed_meanwhile() -> None:
        async with world.other_session() as other:
            row = await other.get(Memory, memory.id)
            await write_memory_point(
                other,
                row,
                collection_name=world.collection,
                embedding_service=world.embedder,
                user_id=row.user_id,
                workspace_id=str(row.workspace_id),
                context_id=str(row.context_id),
            )
            await other.commit()

    _between(monkeypatch, reindexed_meanwhile)

    applied = await world.run(dry_run=False)

    assert (applied.missing, applied.changed) == (0, 1)
    assert await world.status(memory) == ["success"]


async def test_a_row_edited_or_forgotten_meanwhile_is_left(world, monkeypatch):
    edited = await world.memory()
    forgotten = await world.memory("忘れるメモ")

    async def changes() -> None:
        async with world.other_session() as other:
            await other.execute(
                update(Memory)
                .where(Memory.id == edited.id)
                .values(embedding_status="processing", embedding_attempted_at=utcnow())
            )
            await other.execute(
                update(Memory).where(Memory.id == forgotten.id).values(deleted_at=utcnow())
            )
            await other.commit()

    _between(monkeypatch, changes)

    applied = await world.run(dry_run=False)

    assert (applied.missing, applied.changed) == (0, 2)
    assert await world.status(edited, forgotten) == ["processing", "success"]


async def test_a_row_another_transaction_holds_is_left_without_waiting(world):
    held = await world.memory()
    free = await world.memory("空いているメモ")
    async with world.other_session() as other:
        await other.execute(select(Memory.id).where(Memory.id == held.id).with_for_update())
        applied = await world.run(dry_run=False)
        await other.rollback()

    assert (applied.missing, applied.changed) == (1, 1)
    assert await world.status(held, free) == ["success", "pending"]


async def _erasure(world: World, status: str, user: str) -> ErasureRequest:
    request = ErasureRequest(
        id=uuid4(),
        user_id=user,
        user_email_hash="0" * 64,
        initiated_by=user,
        is_self_service=True,
        reason_code="self_service",
        status=status,
    )
    world.db.add(request)
    await world.db.commit()
    return request


@pytest.mark.parametrize(
    ("status", "left"),
    [("in_progress", 1), ("cooling_off", 1), ("pending", 0), ("cancelled", 0), ("complete", 0)],
)
async def test_a_context_under_an_erasure_is_left(world, status, left):
    memory = await world.memory()
    await _erasure(world, status, world.user)

    applied = await world.run(dry_run=False)

    assert (applied.erasure_contexts, applied.missing) == (left, 1 - left)
    assert [r.left for r in applied.reports] == (["erasure"] if left else [None])
    assert await world.status(memory) == ["success" if left else "pending"]


async def test_the_erasure_of_one_author_leaves_the_context(world):
    """The owner has none, but a member whose memory is here does."""
    member = f"member_{uuid4().hex[:8]}"
    await world.memory(user_id=member)
    request = await _erasure(world, "in_progress", member)
    try:
        assert (await world.run()).erasure_contexts == 1
    finally:
        await world.db.delete(request)
        await world.db.commit()


async def test_an_unfinished_vector_cleanup_leaves_the_context(world):
    memory = await world.memory()
    request = await _erasure(world, "complete", world.user)
    job = VectorErasureJob(
        request_id=request.id,
        memory_id=memory.id,
        point_id=memory.id,
        subject_pseudonym="0" * 64,
    )
    world.db.add(job)
    await world.db.commit()

    assert (await world.run()).erasure_contexts == 1

    job.completed_at = utcnow()
    await world.db.commit()
    assert (await world.run()).missing == 1


async def test_an_erasure_that_starts_during_the_scan_stops_the_requeue(world, monkeypatch):
    memory = await world.memory()

    async def erasure_starts() -> None:
        async with world.other_session() as other:
            other.add(
                ErasureRequest(
                    user_id=world.user,
                    user_email_hash="0" * 64,
                    initiated_by=world.user,
                    is_self_service=True,
                    reason_code="self_service",
                    status="in_progress",
                )
            )
            await other.commit()

    _between(monkeypatch, erasure_starts)

    applied = await world.run(dry_run=False)

    assert (applied.erasure_contexts, applied.missing) == (1, 0)
    assert await world.status(memory) == ["success"]


async def test_a_context_with_points_in_a_second_collection_is_left(world, qdrant):
    """The state between ``--reembed`` and ``--switch`` of an embedding migration."""
    memory = await world.memory()
    target = get_collection_name(f"it-target-{uuid4().hex[:10]}", _DIM)
    await ensure_kagura_memories_collection(_DIM, target)
    try:
        assert (await world.run()).missing == 1  # an empty second collection says nothing
        await write_memory_point(
            world.db,
            memory,
            collection_name=target,
            embedding_service=world.embedder,
            user_id=memory.user_id,
            workspace_id=str(memory.workspace_id),
            context_id=str(memory.context_id),
        )
        await world.db.commit()

        left = await world.run(dry_run=False)

        assert (left.migrating_contexts, left.rows, left.missing) == (1, 0, 0)
        assert [r.left for r in left.reports] == ["migrating"]
        assert await world.status(memory) == ["success"]

        taken = await world.run(dry_run=False, include_migrating=True)
        assert (taken.migrating_contexts, taken.missing) == (0, 1)
    finally:
        await qdrant.delete_collection(target)


async def test_a_switch_during_the_scan_stops_the_requeue(world, monkeypatch):
    memory = await world.memory()

    async def switched() -> None:
        async with world.other_session() as other:
            await other.execute(
                update(ContextSearchConfig)
                .where(ContextSearchConfig.context_id == world.context_id)
                .values(embedding_model=f"it-other-{uuid4().hex[:8]}")
            )
            await other.commit()

    _between(monkeypatch, switched)

    applied = await world.run(dry_run=False, include_migrating=True)

    assert (applied.migrating_contexts, applied.missing) == (1, 0)
    assert await world.status(memory) == ["success"]


async def _resource_row(world: World, slug: str, doc_id: str) -> Memory:
    return await world.memory(
        f"[{slug}] {doc_id} v1",
        content='{"title": "Alpha quarterly figures"}',
        details={"resource_id": slug, "doc_id": doc_id, "version": 1},
        type="resource_data",
        source="resource_indexer",
        scope="persistent",
        promoted_at=utcnow(),
        summary_embedding_id=resource_point_id(slug, doc_id, 1),
    )


async def test_resource_rows_follow_the_point_holder_rule(world, qdrant):
    slug, released = f"res-{uuid4().hex[:8]}", f"old-{uuid4().hex[:8]}"
    await world.db.execute(
        update(Context).where(Context.id == world.context_id).values(resource_id=slug)
    )
    resource = Resource(id=uuid4(), workspace_id=world.workspace_id, resource_id=slug)
    world.db.add(resource)
    await world.db.flush()
    world.db.add(
        ResourceSchema(
            resource_pk=resource.id,
            resource_id=slug,
            schema_version=1,
            field_definitions=[
                {"name": "title", "classification": "public", "index_hint": "fulltext"}
            ],
        )
    )
    await world.db.commit()
    lost = await _resource_row(world, slug, "lost")
    present = await _resource_row(world, slug, "present")
    foreign = await _resource_row(world, slug, "foreign")
    not_holder = await _resource_row(world, released, "released")
    for memory in (present, foreign):
        await world.write_point(memory)
    # The point holds the document of another context.
    await qdrant.set_payload(
        collection_name=world.collection,
        payload={"context_id": str(uuid4())},
        points=[str(foreign.point_id)],
        wait=True,
    )

    applied = await world.run(dry_run=False, with_ids=True)

    assert (applied.rows, applied.missing, applied.resource_rows_left) == (4, 1, 2)
    assert applied.reports[0].missing_ids == [lost.id]
    assert await world.status(lost, present, foreign, not_holder) == [
        "pending",
        "success",
        "success",
        "success",
    ]

    await world.sweep()

    assert await world.status(lost) == ["success"]
    points = await retrieve_point_contexts(world.collection, [str(lost.point_id), str(lost.id)])
    # The document's own point, not a point under the row id.
    assert points == {str(lost.point_id): str(world.context_id)}
    assert (await world.run()).missing == 0


async def test_a_collection_that_is_gone_is_created_again_on_apply(world, qdrant):
    memory = await world.memory()
    await qdrant.delete_collection(world.collection)

    plan = await world.run()

    assert plan.missing == 1
    assert plan.reports[0].absent_collection == world.collection
    assert not await qdrant.collection_exists(world.collection)

    # The write pass itself neither creates the collection nor queues a row
    # when it finds no collection (one dropped after the plan was accepted).
    with pytest.raises(VectorStoreAbsent):
        await world.run(dry_run=False)
    assert not await qdrant.collection_exists(world.collection)
    assert await world.status(memory) == ["success"]

    await world.run(dry_run=False, store_was_lost=True)
    await world.sweep()

    assert await world.status(memory) == ["success"]
    assert (await world.run()).missing == 0


async def _command(world: World, monkeypatch, *argv: str) -> int:
    """``--context <the world's> --apply --yes`` through the command's own main."""

    async def one_session() -> AsyncIterator[AsyncSession]:
        async with world.other_session() as session:
            yield session

    monkeypatch.setattr(_oneshot, "get_db", one_session)
    monkeypatch.setattr(_oneshot, "require_settings", lambda: None)
    monkeypatch.setattr(command_module, "configure_logging", lambda level: None)
    target = ["--context", str(world.context_id), "--apply", "--yes"]
    return await command_module._main(command_module._parse([*target, *argv]))


async def test_the_command_refuses_an_absent_collection(world, qdrant, monkeypatch, capsys):
    memory = await world.memory()
    await qdrant.delete_collection(world.collection)

    assert await _command(world, monkeypatch) == 1

    assert world.collection in capsys.readouterr().err
    assert not await qdrant.collection_exists(world.collection)
    assert await world.status(memory) == ["success"]

    assert await _command(world, monkeypatch, "--store-was-lost") == 0
    assert await qdrant.collection_exists(world.collection)
    assert await world.status(memory) == ["pending"]


async def test_the_command_refuses_a_store_without_any_of_the_points(
    world, qdrant, monkeypatch, capsys
):
    memories = [await world.memory(f"メモ {n}") for n in range(21)]
    count = (await qdrant.count(world.collection)).count

    assert await _command(world, monkeypatch) == 1

    assert "--store-was-lost" in capsys.readouterr().err
    assert await world.status(*memories) == ["success"] * 21
    assert (await qdrant.count(world.collection)).count == count

    # One point in place: the store is the right one.
    await world.write_point(memories[0])
    assert await _command(world, monkeypatch) == 0
    assert await world.status(*memories) == ["success"] + ["pending"] * 20


async def test_twenty_rows_without_any_point_are_queued(world, monkeypatch):
    memories = [await world.memory(f"メモ {n}") for n in range(20)]
    assert await _command(world, monkeypatch) == 0
    assert await world.status(*memories) == ["pending"] * 20


async def test_the_command_refuses_an_absent_lancedb_table(
    db_session, async_engine, tmp_path, monkeypatch, capsys
):
    pytest.importorskip("lancedb")
    from db.lance_store import LanceVectorStore

    store = LanceVectorStore(str(tmp_path / "elsewhere"))
    monkeypatch.setattr(vector_store, "_resolved", True)
    monkeypatch.setattr(vector_store, "_store_singleton", store)
    async with _world(db_session, async_engine, model="it-missing", chunks=False) as world:
        memory = await world.memory()

        assert await _command(world, monkeypatch) == 1

        assert "KAGURA_LANCE_DB_PATH" in capsys.readouterr().err
        assert await world.status(memory) == ["success"]

        assert await _command(world, monkeypatch, "--store-was-lost") == 0
        # Queued; the table is the first write's to create.
        assert await world.status(memory) == ["pending"]
        assert await store.list_collections() == []

        await world.sweep()
        assert await world.status(memory) == ["success"]
        assert (await world.run()).missing == 0


async def test_a_store_that_cannot_be_read_flags_nothing(world, monkeypatch):
    memory = await world.memory()
    broken = MagicMock()
    broken.retrieve = AsyncMock(side_effect=RuntimeError("connection refused"))
    monkeypatch.setattr(task, "_under_migration", AsyncMock(return_value=False))
    monkeypatch.setattr(qdrant_module, "get_qdrant_client", lambda: broken)

    with pytest.raises(QdrantError):
        await world.run(dry_run=False)

    assert await world.status(memory) == ["success"]


async def test_a_managed_context_is_left(world, monkeypatch):
    memory = await world.memory()
    monkeypatch.setattr(task, "_managed_state", AsyncMock(return_value="feed"))

    applied = await world.run(dry_run=False)

    assert (applied.managed_contexts, applied.missing) == (1, 0)
    assert await world.status(memory) == ["success"]


async def test_an_unknown_context_is_an_error(world):
    with pytest.raises(NotFoundException):
        await run_missing_points(world.db, context_id=uuid4())


async def test_the_lancedb_store(db_session, async_engine, tmp_path, monkeypatch):
    """Same rows, same sweep; the command reads the store through a handle of its own."""
    pytest.importorskip("lancedb")
    from db.lance_store import LanceVectorStore

    path = str(tmp_path / "lance")
    api, command = LanceVectorStore(path), LanceVectorStore(path)
    monkeypatch.setattr(vector_store, "_resolved", True)
    monkeypatch.setattr(vector_store, "_store_singleton", api)
    async with _world(db_session, async_engine, model="it-missing", chunks=False) as world:
        kept = await world.memory("移行の手順")
        lost = await world.memory()
        resource = await _resource_row(world, "slug", "doc")
        for memory in (kept, lost):
            await world.write_point(memory)
        await api.delete_points([str(lost.id)], world.collection)
        monkeypatch.setattr(vector_store, "_store_singleton", command)

        plan = await world.run(with_ids=True)

        assert (plan.rows, plan.missing, plan.resource_rows_left) == (3, 1, 1)
        assert plan.reports[0].missing_ids == [lost.id]

        # The API writes a point after the command opened the table.
        monkeypatch.setattr(vector_store, "_store_singleton", api)
        later = await world.memory("あとから書いたメモ")
        await world.write_point(later)
        monkeypatch.setattr(vector_store, "_store_singleton", command)

        applied = await world.run(dry_run=False, with_ids=True)
        assert applied.reports[0].missing_ids == [lost.id]

        monkeypatch.setattr(vector_store, "_store_singleton", api)
        await world.sweep()
        monkeypatch.setattr(vector_store, "_store_singleton", command)
        assert await world.status(kept, lost, later, resource) == ["success"] * 4
        assert (await world.run()).missing == 0
