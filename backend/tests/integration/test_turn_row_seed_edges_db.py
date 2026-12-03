"""#3091: the seed-edge writers give a curated row no edge to a stored turn.

The k-NN neighbours come from the vector search, whose payload does not carry
``source``: the turns among the neighbours above the threshold are dropped
with one query before the ``knn_seed_k`` cap, so a turn ranked first does not
take the curated neighbour's slot. The tag co-occurrence candidates come from
SQL, which leaves turns out. The vector store is stubbed; the writers commit,
so the fixture deletes what it made.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

import models.hub_tag  # noqa: F401  (hub_tag_cache: the tag seeding no-ops without it)
from models.auth import Context, User, Workspace
from models.memory import TURN_SOURCE, Memory, NeuralMemoryEdge
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")

_TAGS = ["turn-seed-alpha", "turn-seed-beta"]


@pytest_asyncio.fixture(loop_scope="session")
async def scope(db_session: AsyncSession) -> AsyncIterator[dict[str, Any]]:
    owner = f"turnseed_{uuid4().hex[:8]}"
    db_session.add(User(email=f"{owner}@test.example", user_id=owner, name=owner, role="user"))
    await db_session.flush()
    ws = Workspace(
        id=uuid4(),
        name=f"turnseed-ws-{uuid4().hex[:8]}",
        plan_name="pro",
        owner_user_id=owner,
        daily_api_limit=5000,
        weekly_api_limit=25000,
    )
    db_session.add(ws)
    await db_session.flush()
    ctx = Context(
        id=uuid4(),
        workspace_id=ws.id,
        name=f"turnseed-ctx-{uuid4().hex[:8]}",
        created_by=owner,
        is_private=True,
    )
    db_session.add(ctx)
    await db_session.flush()

    def _memory(summary: str, *, turn: bool = False) -> Memory:
        fields: dict[str, Any] = {}
        if turn:
            fields = {"type": "conversation", "source": TURN_SOURCE}
        return Memory(
            id=uuid4(),
            workspace_id=ws.id,
            context_id=ctx.id,
            user_id=owner,
            summary=summary,
            content=summary,
            type=fields.pop("type", "note"),
            scope="working",
            client="test",
            tags=list(_TAGS),
            created_at=utcnow(),
            embedding_status="success",
            **fields,
        )

    rows = {
        "new": _memory("a curated row just embedded"),
        "turn": _memory("a stored turn", turn=True),
        "curated": _memory("a curated neighbour"),
    }
    db_session.add_all(rows.values())
    await db_session.commit()
    # Read before the rows expire (a writer under test commits).
    ws_id, ctx_id = ws.id, ctx.id
    yield rows
    await db_session.rollback()
    await db_session.execute(delete(NeuralMemoryEdge).where(NeuralMemoryEdge.user_id == owner))
    await db_session.execute(delete(Memory).where(Memory.user_id == owner))
    await db_session.execute(delete(Context).where(Context.id == ctx_id))
    await db_session.execute(delete(Workspace).where(Workspace.id == ws_id))
    await db_session.execute(delete(User).where(User.user_id == owner))
    await db_session.commit()


async def _edge_targets(db: AsyncSession, src: Memory) -> set:
    rows = await db.execute(
        select(NeuralMemoryEdge.dst_id).where(NeuralMemoryEdge.src_id == src.id)
    )
    return set(rows.scalars().all())


async def test_knn_seed_edges_skip_a_turn_ranked_first(
    db_session: AsyncSession, scope: dict[str, Memory]
) -> None:
    from services.memory_service import _create_knn_seed_edges

    new, turn, curated = scope["new"], scope["turn"], scope["curated"]
    config = MagicMock(
        knn_seed_enabled=True,
        supersede_suggest_enabled=False,
        knn_seed_k=1,
        knn_seed_min_similarity=0.6,
        knn_seed_weight=0.3,
    )
    hits = [
        {"id": str(new.id), "score": 1.0, "payload": {}},
        {"id": str(turn.id), "score": 0.95, "payload": {}},
        {"id": str(curated.id), "score": 0.9, "payload": {}},
    ]
    with (
        patch("neural.config.NeuralMemoryConfig.from_db", new=AsyncMock(return_value=config)),
        patch("neural.calibration.resolve_knn_threshold", new=AsyncMock(return_value=0.6)),
        patch("db.qdrant.search_memories_qdrant", new=AsyncMock(return_value=hits)),
    ):
        assert await _create_knn_seed_edges(
            db=db_session,
            memory=new,
            vector=[0.1] * 8,
            collection_name="c",
            model_name="m",
        )

    assert await _edge_targets(db_session, new) == {curated.id}


async def test_tag_cooccurrence_seed_edges_skip_a_turn(
    db_session: AsyncSession, scope: dict[str, Memory]
) -> None:
    from services.memory_service import _create_tag_cooccurrence_seed_edges

    new, curated = scope["new"], scope["curated"]
    config = MagicMock(
        tag_cooccurrence_enabled=True,
        tag_cooccurrence_min_shared=2,
        tag_cooccurrence_max_per_remember=10,
        tag_cooccurrence_max_degree_per_node=10,
    )
    with patch("neural.config.NeuralMemoryConfig.from_db", new=AsyncMock(return_value=config)):
        await _create_tag_cooccurrence_seed_edges(db=db_session, memory=new)

    assert await _edge_targets(db_session, new) == {curated.id}


async def _suggest(db: AsyncSession, new: Memory, hits: list[dict[str, Any]]) -> Any:
    """The post-embed supersede detection alone (seed edges off), as stored."""
    from services.memory_service import _create_knn_seed_edges

    config = MagicMock(
        knn_seed_enabled=False,
        supersede_suggest_enabled=True,
        supersede_verify_mode="off",
        knn_seed_k=5,
    )
    with (
        patch("neural.config.NeuralMemoryConfig.from_db", new=AsyncMock(return_value=config)),
        patch("db.qdrant.search_memories_qdrant", new=AsyncMock(return_value=hits)),
    ):
        assert await _create_knn_seed_edges(
            db=db, memory=new, vector=[0.1] * 8, collection_name="c", model_name="m"
        )
    await db.rollback()
    return await db.scalar(select(Memory.supersede_candidate).where(Memory.id == new.id))


async def test_a_turn_as_top_neighbour_stores_no_suggestion(
    db_session: AsyncSession, scope: dict[str, Memory]
) -> None:
    new, turn, curated = scope["new"], scope["turn"], scope["curated"]
    hits = [
        {"id": str(new.id), "score": 1.0, "payload": {}},
        {"id": str(turn.id), "score": 0.97, "payload": {}},
        {"id": str(curated.id), "score": 0.95, "payload": {}},
    ]
    assert await _suggest(db_session, new, hits) is None


async def test_a_curated_top_neighbour_is_still_suggested(
    db_session: AsyncSession, scope: dict[str, Memory]
) -> None:
    new, turn, curated = scope["new"], scope["turn"], scope["curated"]
    hits = [
        {"id": str(new.id), "score": 1.0, "payload": {}},
        {"id": str(curated.id), "score": 0.97, "payload": {}},
        {"id": str(turn.id), "score": 0.95, "payload": {}},
    ]
    stored = await _suggest(db_session, new, hits)
    assert stored is not None and stored["memory_id"] == str(curated.id)
