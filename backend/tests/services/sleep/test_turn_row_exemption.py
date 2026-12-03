"""#3091: stored conversation turns are out of reach of the automated Sleep passes.

A turn row (``source = 'conversation_turn'``, ``turn_row_predicate``) has its
own lifecycle (its pool and its retention): Sleep dedup merge, importance
re-evaluation, consolidation, supersede apply and edge discovery leave it
alone. The twin of ``test_resource_row_exemption.py``. Rows are real
(``db_session``, flushed and rolled back); the vector store is not touched.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.memory import TURN_SOURCE, Memory, not_turn_row_predicate, turn_row_predicate
from utils.datetime import utcnow


def _user() -> str:
    return f"turn-row-exemption-{uuid4()}"


def _row(user_id: str, **overrides) -> Memory:
    old = utcnow() - timedelta(days=31)
    fields = {
        "id": uuid4(),
        "workspace_id": uuid4(),
        "user_id": user_id,
        "summary": "a memory summary",
        "content": "c",
        "type": "note",
        "importance": 0.5,
        "scope": "working",
        "client": "pytest",
        "access_count": 0,
        "reference_count": 0,
        "embedding_status": "success",
        "created_at": old,
        "updated_at": old,
    }
    fields.update(overrides)
    return Memory(**fields)


def _turn(user_id: str, **overrides) -> Memory:
    return _row(user_id, type="conversation", source=TURN_SOURCE, **overrides)


class TestTurnRowPredicate:
    async def test_both_sides_on_real_rows(self, db_session: AsyncSession):
        user = _user()
        rows = {
            "turn": _turn(user),
            "conversation type, default source": _row(user, type="conversation"),
            "plain": _row(user),
            "resource": _row(user, source="resource_ingest"),
        }
        db_session.add_all(rows.values())
        await db_session.flush()

        ids = [r.id for r in rows.values()]
        inclusion = dict(
            (
                await db_session.execute(
                    select(Memory.id, turn_row_predicate()).where(Memory.id.in_(ids))
                )
            )
            .tuples()
            .all()
        )
        exclusion = dict(
            (
                await db_session.execute(
                    select(Memory.id, not_turn_row_predicate()).where(Memory.id.in_(ids))
                )
            )
            .tuples()
            .all()
        )
        decided = {name: inclusion[row.id] for name, row in rows.items()}
        # The source alone decides; the type does not.
        assert decided == {
            "turn": True,
            "conversation type, default source": False,
            "plain": False,
            "resource": False,
        }
        assert {name: exclusion[row.id] for name, row in rows.items()} == {
            name: not value for name, value in decided.items()
        }


def _dedup_phase(db_session: AsyncSession):
    from services.sleep.dedup_merge import DedupMergePhase

    with (
        patch("services.sleep.dedup_merge.NeuralEdgeRepository"),
        patch("services.sleep.dedup_merge.EmbeddingService"),
    ):
        phase = DedupMergePhase(db_session, AsyncMock())
    phase.edge_repo = AsyncMock()
    phase.edge_repo.transfer_edges = AsyncMock(return_value=0)
    return phase


class TestDedupLeavesTurnRowsAlone:
    async def test_two_identical_turns_are_not_in_the_window(self, db_session: AsyncSession):
        user = _user()
        plain = _row(user, scope="persistent")
        turns = [_turn(user, summary="the same turn"), _turn(user, summary="the same turn")]
        db_session.add_all([plain, *turns])
        await db_session.flush()

        fetched = await _dedup_phase(db_session)._fetch_active_memories(user, None, None)

        assert [m.id for m in fetched] == [plain.id]

    async def test_a_turn_is_no_neighbour_of_a_curated_row(self, db_session: AsyncSession):
        user = _user()
        plain, turn = _row(user), _turn(user)
        db_session.add_all([plain, turn])
        await db_session.flush()

        eligible = await _dedup_phase(db_session)._eligible_outside_ids(
            [plain.id, turn.id], user, None, None
        )

        assert eligible == {plain.id}


class TestImportanceLeavesTurnRowsAlone:
    async def test_a_turn_is_no_candidate(self, db_session: AsyncSession):
        from services.sleep.importance_reeval import ImportanceReevalPhase

        user = _user()
        plain, turn = _row(user), _turn(user)
        db_session.add_all([plain, turn])
        await db_session.flush()

        fetched = await ImportanceReevalPhase(db_session, MagicMock())._fetch_candidates(
            user, None, None
        )

        assert [m.id for m in fetched] == [plain.id]

    async def test_the_guarded_update_does_not_touch_a_turn(self, db_session: AsyncSession):
        """A turn row that reached the batch anyway keeps its importance."""
        from services.sleep.importance_reeval import ImportanceReevalPhase
        from services.sleep.reporter import SleepBudget

        user = _user()
        turn = _turn(user)
        db_session.add(turn)
        await db_session.flush()

        phase = ImportanceReevalPhase(db_session, MagicMock())
        phase._chunk_cascade = AsyncMock(return_value=False)
        phase._fetch_candidates = AsyncMock(return_value=[turn])
        phase._evaluate_batch = AsyncMock(return_value={turn.id: 0.95})
        config = MagicMock(sleep_importance_reeval_enabled=True, importance_ema_alpha=0.3)
        payload = AsyncMock()
        with patch("services.sleep.importance_reeval.update_memory_payload_in_qdrant", payload):
            result = await phase.execute(config, user, None, None, SleepBudget())

        await db_session.refresh(turn)
        assert turn.importance == 0.5
        payload.assert_not_called()
        assert result.details["no_action_reasons"] == {"changed_since_fetch": 1}


class TestConsolidationLeavesTurnRowsAlone:
    async def test_the_fetch_skips_a_working_turn(self, db_session: AsyncSession):
        from services.sleep.consolidation import ConsolidationPhase

        user = _user()
        plain, turn = _row(user), _turn(user)
        db_session.add_all([plain, turn])
        await db_session.flush()

        with patch("services.sleep.consolidation.GraphService"):
            phase = ConsolidationPhase(db_session, AsyncMock())
        fetched = await phase._fetch_working_memories(user, None, None)

        assert [m.id for m in fetched] == [plain.id]


class TestSupersedeApplyLeavesTurnRowsAlone:
    async def test_a_turn_is_neither_carrier_nor_target(self, db_session: AsyncSession):
        from services.sleep.dedup_merge import dedup_eligible
        from services.sleep.supersede_apply import SupersedeApplyPhase

        user = _user()
        older_plain, older_turn = _row(user), _turn(user)

        def _verdict(target: Memory) -> dict:
            return {
                "memory_id": str(target.id),
                "similarity": 0.95,
                "verification": {"verdict": "supersedes"},
            }

        recent = utcnow() - timedelta(days=1)
        carrier_plain = _row(user, created_at=recent, supersede_candidate=_verdict(older_plain))
        carrier_turn = _turn(user, created_at=recent, supersede_candidate=_verdict(older_plain))
        db_session.add_all([older_plain, older_turn, carrier_plain, carrier_turn])
        await db_session.flush()

        phase = SupersedeApplyPhase(db_session)
        eligible = dedup_eligible(user, None, None)
        carriers = await phase._read_carriers(eligible, 10)
        targets = await phase._read_targets({older_plain.id, older_turn.id}, eligible, frozenset())

        assert [row.id for row in carriers] == [carrier_plain.id]
        assert set(targets) == {older_plain.id}


class TestEdgeDiscoveryLeavesTurnRowsAlone:
    async def test_a_turn_is_not_sampled(self, db_session: AsyncSession):
        from services.sleep.edge_discovery import EdgeDiscoveryPhase

        user = _user()
        plain = _row(user)
        turns = [_turn(user) for _ in range(5)]
        db_session.add_all([plain, *turns])
        await db_session.flush()

        sampled = await EdgeDiscoveryPhase(db_session, MagicMock())._sample_memories(
            user, None, None, 10
        )

        assert [m.id for m in sampled] == [plain.id]
