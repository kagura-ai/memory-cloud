"""#3245: the experimental Sleep phase ``topic_bundle`` and its undo.

Run against a real ``db_session`` (Postgres); the vector search and the
embedding are faked, so no model, provider or vector store is called. A
fake neighbour table decides which rows are each other's neighbours.

Covers: a new bundle around a seed (ids, a mode and the added ids in the
action, embedding spend on the result); a row that joins the bundle a hit
seeds; no topic; the size bounds (under 3 members nothing, at most 12, a
full bundle); repair of a stale bundle and the drop of one whose seed is no
longer eligible; the sweep position and the budget cut; ineligible rows
(another author, a connector row, a pending embedding); the undo per mode,
a later run's bundle left alone, an undo after a member's hard delete; no
``memories`` row written.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, update

from config.constants import MAX_EMBEDDING_RETRIES
from models.auth import Context, Workspace
from models.memory import Memory
from models.sleep import SleepAction, SleepReport, SleepTopicBundle, SleepTopicBundleMember
from services.sleep.coverage import LaneEntry, advance_bundle
from services.sleep.reporter import SleepBudget, SleepReporter
from services.sleep.topic_bundle import (
    TOPIC_MAX_MEMBERS,
    TOPIC_NEIGHBOR_LIMIT,
    TopicBundlePhase,
    stale_bundle_ids,
    undo_bundle_write,
)
from services.topic_bundles import current_bundle_ids
from utils.datetime import utcnow
from utils.exceptions import EmbeddingSpendCapExceeded, OpenAIError

pytestmark = pytest.mark.asyncio


class _World:
    """One partition: a workspace, a context, a user, a report and its rows."""

    def __init__(self, db) -> None:
        self.db = db
        self.user = f"tb-{uuid4().hex[:10]}"
        self.ws = uuid4()
        self.ctx = uuid4()
        # memory id -> {neighbour id: score}
        self.neighbours: dict[UUID, dict[UUID, float]] = {}
        self._clock = utcnow().replace(microsecond=0)
        self._n = 0
        # The row the last search was for: the stored-vector read scores
        # against it (the phase reads the vectors after the search).
        self._searched: UUID | None = None
        # Row number -> the error its embedding (or search) raises.
        self.embed_errors: dict[int, Exception] = {}
        self.search_errors: dict[int, Exception] = {}

    async def setup(self) -> None:
        self.db.add(Workspace(id=self.ws, name="tb", owner_user_id=self.user))
        await self.db.flush()
        self.db.add(Context(id=self.ctx, workspace_id=self.ws, name="tb", created_by=self.user))
        await self.db.flush()

    async def report(self) -> SleepReport:
        return await SleepReporter(self.db).create_report(self.user, str(self.ws), str(self.ctx))

    async def row(self, *, user: str | None = None, **overrides: Any) -> UUID:
        from datetime import timedelta

        self._n += 1
        memory_id = uuid4()
        values: dict[str, Any] = {
            "id": memory_id,
            "user_id": user or self.user,
            "workspace_id": self.ws,
            "context_id": self.ctx,
            "summary": f"row {self._n}",
            "content": f"row {self._n} body",
            "type": "note",
            "importance": 0.5,
            "scope": "working",
            "client": "pytest",
            "created_at": self._clock + timedelta(seconds=self._n),
            "embedding_status": "success",
            "embedded_text_digest": f"d{self._n:031d}",
        }
        values.update(overrides)
        self.db.add(Memory(**values))
        await self.db.flush()
        return memory_id

    def link(self, a: UUID, *others: UUID, score: float = 0.8) -> None:
        """Make ``a`` and each of ``others`` neighbours of each other."""
        for other in others:
            self.neighbours.setdefault(a, {})[other] = score
            self.neighbours.setdefault(other, {})[a] = score

    def phase(
        self, coverage: LaneEntry | None = None, stale_at_start: set[UUID] | None = None
    ) -> TopicBundlePhase:
        phase = TopicBundlePhase(
            self.db, None, "c", coverage=coverage, stale_at_start=stale_at_start
        )
        summaries: dict[str, UUID] = {}

        async def embed(summary: str, **kwargs: Any):
            error = self.embed_errors.get(int(summaries_lookup(summary)))
            if error is not None:
                raise error
            return [summaries_lookup(summary), 0.0], 7

        def summaries_lookup(summary: str) -> float:
            # The "vector" carries the row's number; the search maps it back.
            return float(summary.split()[-1])

        phase.embedding_service = MagicMock(
            embed_with_usage=AsyncMock(side_effect=embed), provider="p", model="m"
        )
        self._summaries = summaries
        return phase

    async def search(self, **kwargs: Any) -> list[dict[str, Any]]:
        number = int(kwargs["query_vector"][0])
        if number in self.search_errors:
            raise self.search_errors[number]
        rows = (
            (
                await self.db.execute(
                    select(Memory.id).where(
                        Memory.summary == f"row {number}", Memory.context_id == self.ctx
                    )
                )
            )
            .scalars()
            .all()
        )
        hits: list[dict[str, Any]] = []
        for memory_id in rows:
            self._searched = memory_id
            for other, score in self.neighbours.get(memory_id, {}).items():
                hits.append({"id": str(other), "score": score})
            hits.append({"id": str(memory_id), "score": 1.0})
        # The store's top ``limit`` by score, as the real search answers.
        hits.sort(key=lambda hit: -hit["score"])
        return hits[: kwargs["limit"]]

    async def retrieve(self, collection_name: str, point_ids: list[str]) -> dict[str, list[float]]:
        """Stored vectors whose cosine with the searched row's query is the
        neighbour table's score (0 for a row that is not its neighbour)."""
        table = self.neighbours.get(self._searched, {}) if self._searched else {}
        out: dict[str, list[float]] = {}
        for point_id in point_ids:
            score = table.get(UUID(point_id), 0.0)
            out[point_id] = [score, (1.0 - score * score) ** 0.5]
        return out

    async def run(
        self, report: SleepReport, *, budget: int = 200, coverage=None, stale_at_start=None
    ):
        phase = self.phase(coverage, stale_at_start)
        with (
            patch("services.sleep.topic_bundle.search_memories_qdrant", self.search),
            patch("services.sleep.topic_bundle.retrieve_dense_vectors", self.retrieve),
        ):
            result = await phase.execute(
                SimpleNamespace(sleep_topic_bundle_similarity=0.6),
                self.user,
                str(self.ws),
                str(self.ctx),
                SleepBudget(max_llm_calls=0, max_memories=budget),
                report_id=report.id,
            )
        await self.db.flush()
        return result, phase

    async def bundles(self) -> dict[UUID, set[UUID]]:
        rows = (
            await self.db.execute(
                select(SleepTopicBundle.seed_memory_id, SleepTopicBundleMember.memory_id)
                .join(
                    SleepTopicBundleMember, SleepTopicBundleMember.bundle_id == SleepTopicBundle.id
                )
                .where(SleepTopicBundle.context_id == self.ctx)
            )
        ).all()
        grouped: dict[UUID, set[UUID]] = {}
        for seed, member in rows:
            grouped.setdefault(seed, set()).add(member)
        return grouped

    async def actions(self, report: SleepReport) -> list[SleepAction]:
        return list(
            (
                await self.db.execute(
                    select(SleepAction)
                    .where(SleepAction.report_id == report.id)
                    .order_by(SleepAction.id)
                )
            )
            .scalars()
            .all()
        )


@pytest.fixture
async def world(db_session):
    w = _World(db_session)
    await w.setup()
    return w


def _ctx(world: _World) -> SimpleNamespace:
    return SimpleNamespace(user_id=world.user)


async def test_a_new_bundle_around_a_seed_holds_ids_only(world):
    a, b, c, d = [await world.row() for _ in range(4)]
    world.link(a, b, c)
    report = await world.report()
    memories_before = (await world.db.execute(select(func.count(Memory.id)))).scalar_one()

    result, phase = await world.run(report)

    assert await world.bundles() == {a: {a, b, c}}
    (action,) = await world.actions(report)
    assert (action.phase, action.action_type, action.memory_id) == (
        "topic_bundle",
        "bundle_write",
        a,
    )
    assert set(action.details) == {"bundle_id", "mode", "added_member_ids"}
    assert action.details["mode"] == "new"
    assert set(action.details["added_member_ids"]) == {str(a), str(b), str(c)}
    # d has no neighbour; b and c were assigned with a.
    assert result.details["no_action_reasons"] == {"no_topic": 1}
    assert result.details["bundles_written"] == 1
    assert result.details["members_added"] == 3
    assert result.embedding_calls_used == 2
    assert result.embedding_tokens == 14
    assert result.llm_calls_used == 0 and result.llm_breakdown == []
    assert result.changed_memory_ids == set()
    memories_after = (await world.db.execute(select(func.count(Memory.id)))).scalar_one()
    assert memories_after == memories_before
    # The members store the state the bundle saw, and the bundle is current.
    bundle_id = UUID(action.details["bundle_id"])
    assert await current_bundle_ids(world.db, [bundle_id]) == {bundle_id}
    assert phase.coverage_outcome is not None and phase.coverage_outcome.exhausted


async def test_a_row_joins_the_bundle_a_hit_seeds(world):
    a, b, c = [await world.row() for _ in range(3)]
    world.link(a, b, c)
    first = await world.report()
    await world.run(first)
    late = await world.row()
    # late is near the seed a and near b; membership is decided against a.
    world.link(late, a, score=0.7)
    world.link(late, b, score=0.9)
    second = await world.report()

    await world.run(second)

    assert await world.bundles() == {a: {a, b, c, late}}
    (action,) = await world.actions(second)
    assert action.details["mode"] == "join"
    assert action.details["added_member_ids"] == [str(late)]
    bundle = (await world.db.execute(select(SleepTopicBundle))).scalars().all()
    assert [x.member_count for x in bundle if x.context_id == world.ctx] == [4]


async def test_no_bundle_under_three_members(world):
    a, b = await world.row(), await world.row()
    world.link(a, b)
    report = await world.report()

    result, _ = await world.run(report)

    assert await world.bundles() == {}
    assert result.details["no_action_reasons"] == {"no_topic": 2}


async def test_at_most_twelve_members_and_a_full_bundle(world):
    seed = await world.row()
    others = [await world.row() for _ in range(14)]
    for index, other in enumerate(others):
        world.link(seed, other, score=0.95 - index * 0.01)
    report = await world.report()

    result, _ = await world.run(report)

    groups = await world.bundles()
    assert len(groups[seed]) == TOPIC_MAX_MEMBERS
    # The three lowest-scored rows were left; each finds only the full seed.
    assert result.details["no_action_reasons"] == {"bundle_full": 3}


async def test_rows_another_author_wrote_or_not_embedded_are_not_members(world):
    a = await world.row()
    foreign = await world.row(user=f"other-{uuid4().hex[:6]}")
    pending = await world.row(embedding_status="pending")
    connector = await world.row(source_type="connector")
    b, c = await world.row(), await world.row()
    world.link(a, foreign, pending, connector, b, c)
    report = await world.report()

    await world.run(report)

    assert await world.bundles() == {a: {a, b, c}}


async def test_a_stale_bundle_is_repaired_and_one_without_its_seed_dropped(world):
    a, b, c, d = [await world.row() for _ in range(4)]
    world.link(a, b, c, d)
    first = await world.report()
    await world.run(first)
    assert await world.bundles() == {a: {a, b, c, d}}
    # d's text changes: the bundle is no longer current.
    await world.db.execute(
        update(Memory).where(Memory.id == d).values(embedded_text_digest="x" * 32)
    )
    (bundle_id,) = (
        (
            await world.db.execute(
                select(SleepTopicBundle.id).where(SleepTopicBundle.context_id == world.ctx)
            )
        )
        .scalars()
        .all()
    )
    assert await current_bundle_ids(world.db, [bundle_id]) == set()
    second = await world.report()

    result, _ = await world.run(second)

    assert await current_bundle_ids(world.db, [bundle_id]) == {bundle_id}
    (action,) = await world.actions(second)
    assert action.details["mode"] == "repair"
    assert action.details["added_member_ids"] == []
    assert result.details["bundles_written"] == 1

    # The seed is forgotten: the next pass drops the bundle.
    await world.db.execute(update(Memory).where(Memory.id == a).values(deleted_at=utcnow()))
    third = await world.report()
    result, _ = await world.run(third)
    assert await world.bundles() == {}
    (drop,) = [x for x in await world.actions(third) if x.action_type == "bundle_drop"]
    assert drop.details == {"bundle_id": str(bundle_id), "cause": "seed_gone"}
    assert result.details["bundles_dropped"] == 1


async def _only_bundle(world: _World) -> SleepTopicBundle:
    bundle = (
        await world.db.execute(
            select(SleepTopicBundle).where(SleepTopicBundle.context_id == world.ctx)
        )
    ).scalar_one()
    await world.db.refresh(bundle)
    return bundle


@pytest.mark.parametrize("status", ["pending", "processing", "failed"])
@pytest.mark.parametrize("which", ["all", "seed", "one_member"])
async def test_a_bundle_waiting_for_an_embedding_is_left_and_current_again_after(
    world, which, status
):
    """J1: a re-embed of the context (every row ``pending``) neither drops a
    bundle nor removes a member; once the embedding ends with the same text
    the bundle is current again, with no rewrite."""
    a, b, c, d = [await world.row() for _ in range(4)]
    world.link(a, b, c, d)
    first = await world.report()
    await world.run(first)
    before = await _only_bundle(world)
    bundle_id, built_at = before.id, before.built_at
    waiting = {"all": [a, b, c, d], "seed": [a], "one_member": [d]}[which]
    await world.db.execute(
        update(Memory).where(Memory.id.in_(waiting)).values(embedding_status=status)
    )
    assert await current_bundle_ids(world.db, [bundle_id]) == set()
    second = await world.report()

    result, _ = await world.run(second, stale_at_start={bundle_id})

    assert await world.actions(second) == []
    assert await world.bundles() == {a: {a, b, c, d}}
    assert result.details["no_action_reasons"] == {"embedding_pending": 1}
    assert result.details["bundles_dropped"] == 0
    assert result.details["bundles_written"] == 0
    # The embedding ends with the same text: current again, not rewritten.
    await world.db.execute(
        update(Memory).where(Memory.id.in_(waiting)).values(embedding_status="success")
    )
    assert await current_bundle_ids(world.db, [bundle_id]) == {bundle_id}
    after = await _only_bundle(world)
    assert (after.report_id, after.built_at) == (first.id, built_at)


@pytest.mark.parametrize("retries", [MAX_EMBEDDING_RETRIES - 1, MAX_EMBEDDING_RETRIES])
async def test_a_member_failed_for_good_falls_out_and_one_with_retries_left_waits(world, retries):
    """N2: a member whose embedding failed with retries left keeps the bundle
    waiting (``embedding_pending``); one whose retries are used up is not
    waited for: the repair leaves it out and the bundle is current again."""
    a, b, c, d = [await world.row() for _ in range(4)]
    world.link(a, b, c, d)
    await world.run(await world.report())
    bundle_id = (await _only_bundle(world)).id
    await world.db.execute(
        update(Memory)
        .where(Memory.id == d)
        .values(embedding_status="failed", embedding_retry_count=retries)
    )
    snapshot = await stale_bundle_ids(world.db, world.user, str(world.ctx))
    report = await world.report()

    result, _ = await world.run(report, stale_at_start=snapshot)

    if retries < MAX_EMBEDDING_RETRIES:
        assert snapshot == set()
        assert await world.actions(report) == []
        assert await world.bundles() == {a: {a, b, c, d}}
        assert result.details["no_action_reasons"] == {"embedding_pending": 1}
        assert await current_bundle_ids(world.db, [bundle_id]) == set()
    else:
        assert snapshot == {bundle_id}
        (action,) = await world.actions(report)
        assert (action.action_type, action.details["mode"]) == ("bundle_write", "repair")
        assert await world.bundles() == {a: {a, b, c}}
        assert "embedding_pending" not in result.details["no_action_reasons"]
        assert await current_bundle_ids(world.db, [bundle_id]) == {bundle_id}


async def test_a_seed_failed_for_good_drops_the_bundle_while_members_wait(world):
    """N2: a seed whose embedding failed for good is gone for good: the
    bundle is dropped even while another member waits."""
    a, b, c, d = [await world.row() for _ in range(4)]
    world.link(a, b, c, d)
    await world.run(await world.report())
    await world.db.execute(update(Memory).where(Memory.id == d).values(embedding_status="pending"))
    await world.db.execute(
        update(Memory)
        .where(Memory.id == a)
        .values(embedding_status="failed", embedding_retry_count=MAX_EMBEDDING_RETRIES)
    )
    report = await world.report()

    await world.run(report)

    assert await world.bundles() == {}
    (drop,) = await world.actions(report)
    assert (drop.action_type, drop.details["cause"]) == ("bundle_drop", "seed_gone")


async def test_a_seed_gone_for_good_drops_the_bundle_while_members_wait(world):
    a, b, c, d = [await world.row() for _ in range(4)]
    world.link(a, b, c, d)
    await world.run(await world.report())
    await world.db.execute(
        update(Memory).where(Memory.id.in_([b, c, d])).values(embedding_status="pending")
    )
    await world.db.execute(update(Memory).where(Memory.id == a).values(deleted_at=utcnow()))
    second = await world.report()

    result, _ = await world.run(second)

    assert await world.bundles() == {}
    (drop,) = await world.actions(second)
    assert (drop.action_type, drop.details["cause"]) == ("bundle_drop", "seed_gone")


async def test_a_bundle_made_stale_during_the_run_is_left_for_the_next_pass(world):
    """J3: what an earlier phase of the same run changed (here a member
    forgotten after the run began, as a dedup merge does) is not repaired or
    dropped in this run, so a rollback of the run finds the bundle as it was;
    if the change stands the next pass repairs it."""
    a, b, c, d = [await world.row() for _ in range(4)]
    world.link(a, b, c, d)
    first = await world.report()
    await world.run(first)
    bundle_id = (await _only_bundle(world)).id
    # The run begins: nothing is stale.
    snapshot = await stale_bundle_ids(world.db, world.user, str(world.ctx))
    assert snapshot == set()
    # An earlier phase of the run removes a member.
    await world.db.execute(update(Memory).where(Memory.id == d).values(deleted_at=utcnow()))
    second = await world.report()

    result, _ = await world.run(second, stale_at_start=snapshot)

    assert await world.actions(second) == []
    assert await world.bundles() == {a: {a, b, c, d}}
    assert result.details["no_action_reasons"] == {"changed_during_run": 1}
    # The run's change is rolled back: the bundle is served again as it was.
    await world.db.execute(update(Memory).where(Memory.id == d).values(deleted_at=None))
    assert await current_bundle_ids(world.db, [bundle_id]) == {bundle_id}
    # Had the change stood, the next pass (which sees it stale at its start)
    # repairs it.
    await world.db.execute(update(Memory).where(Memory.id == d).values(deleted_at=utcnow()))
    third = await world.report()
    snapshot = await stale_bundle_ids(world.db, world.user, str(world.ctx))
    assert snapshot == {bundle_id}
    await world.run(third, stale_at_start=snapshot)
    assert await world.bundles() == {a: {a, b, c}}
    assert await current_bundle_ids(world.db, [bundle_id]) == {bundle_id}


async def test_a_bundle_only_waiting_at_the_start_is_left_when_the_run_changes_it(world):
    """A bundle that was stale at the start only because a member waited for
    its embedding is not in the snapshot: when the embedding ends during the
    run and the run's own write (here a member forgotten, as a merge does)
    makes it stale, it is left as ``changed_during_run``, not repaired."""
    a, b, c, d = [await world.row() for _ in range(4)]
    world.link(a, b, c, d)
    await world.run(await world.report())
    bundle_id = (await _only_bundle(world)).id
    await world.db.execute(update(Memory).where(Memory.id == d).values(embedding_status="pending"))
    assert await current_bundle_ids(world.db, [bundle_id]) == set()
    snapshot = await stale_bundle_ids(world.db, world.user, str(world.ctx))
    assert snapshot == set()
    # The embedding of d ends with the same text; the run merges c away.
    await world.db.execute(update(Memory).where(Memory.id == d).values(embedding_status="success"))
    await world.db.execute(update(Memory).where(Memory.id == c).values(deleted_at=utcnow()))
    second = await world.report()

    result, _ = await world.run(second, stale_at_start=snapshot)

    assert await world.actions(second) == []
    assert await world.bundles() == {a: {a, b, c, d}}
    assert result.details["no_action_reasons"] == {"changed_during_run": 1}


async def test_a_member_queued_for_embedding_during_the_search_is_not_removed(world):
    """The embedding check runs after the eligibility read, right before the
    rewrite: a member queued for a re-embed while the seed's neighbours are
    searched leaves the bundle as it is (``embedding_pending``)."""
    a, b, c, d = [await world.row() for _ in range(4)]
    world.link(a, b, c, d)
    await world.run(await world.report())
    bundle_id = (await _only_bundle(world)).id
    # b's text changes: the bundle is stale and in the snapshot.
    await world.db.execute(
        update(Memory).where(Memory.id == b).values(embedded_text_digest="y" * 32)
    )
    snapshot = await stale_bundle_ids(world.db, world.user, str(world.ctx))
    assert snapshot == {bundle_id}
    search = world.search

    async def search_then_queue(**kwargs: Any) -> list[dict[str, Any]]:
        hits = await search(**kwargs)
        # A re-embed batch queues c while the search is in flight.
        await world.db.execute(
            update(Memory).where(Memory.id == c).values(embedding_status="pending")
        )
        return hits

    world.search = search_then_queue  # type: ignore[method-assign]
    second = await world.report()

    result, _ = await world.run(second, stale_at_start=snapshot)

    assert await world.actions(second) == []
    assert await world.bundles() == {a: {a, b, c, d}}
    assert result.details["no_action_reasons"] == {"embedding_pending": 1}


@pytest.mark.parametrize("noise", [TOPIC_NEIGHBOR_LIMIT - 2, TOPIC_NEIGHBOR_LIMIT])
async def test_a_repair_keeps_members_above_the_threshold_outside_the_seeds_top_hits(world, noise):
    """K1: the seed's search returns its top neighbours before the
    eligibility filter, and a member may have joined from its own search, so
    a member still above the threshold need not be among them. The repair
    scores the bundle's members against the seed directly: none is evicted
    (``noise`` 18) and the bundle is not dropped as too few (``noise`` 20)."""
    a, b, c, d = [await world.row() for _ in range(4)]
    world.link(a, b, score=0.75)
    world.link(a, c, score=0.72)
    world.link(a, d, score=0.7)
    await world.run(await world.report())
    assert await world.bundles() == {a: {a, b, c, d}}
    bundle_id = (await _only_bundle(world)).id
    # Rows that never pass the rule crowd the seed's top neighbours.
    for _ in range(noise):
        world.link(a, await world.row(source_type="connector"), score=0.9)
    # A member that fell below the threshold is evicted all the same.
    e = await world.row()
    world.link(a, e, score=0.7)
    world.link(e, b, score=0.8)
    await world.run(await world.report())
    assert await world.bundles() == {a: {a, b, c, d, e}}
    world.neighbours[a][e] = world.neighbours[e][a] = 0.5
    await world.db.execute(
        update(Memory).where(Memory.id == d).values(embedded_text_digest="z" * 32)
    )
    report = await world.report()

    result, _ = await world.run(report)

    assert await world.bundles() == {a: {a, b, c, d}}
    assert await current_bundle_ids(world.db, [bundle_id]) == {bundle_id}
    (action,) = await world.actions(report)
    assert (action.action_type, action.details["mode"]) == ("bundle_write", "repair")
    assert result.details["bundles_dropped"] == 0


@pytest.mark.parametrize("cause", ["embedding_pending", "failed", "changed_during_run"])
async def test_a_row_does_not_join_a_bundle_that_is_not_current(world, cause):
    """K2: a row joins only a bundle current now. A stale bundle left this
    pass (or stuck on a failed embedding) takes no row, which would never
    reach a served bundle; the row goes on to the new-bundle path."""
    a, b, c = [await world.row() for _ in range(3)]
    world.link(a, b, c)
    await world.run(await world.report())
    bundle_id = (await _only_bundle(world)).id
    stale_at_start: set[UUID] | None = None
    if cause == "changed_during_run":
        stale_at_start = await stale_bundle_ids(world.db, world.user, str(world.ctx))
        await world.db.execute(
            update(Memory).where(Memory.id == c).values(embedded_text_digest="w" * 32)
        )
    else:
        status = "pending" if cause == "embedding_pending" else "failed"
        await world.db.execute(update(Memory).where(Memory.id == b).values(embedding_status=status))
    f1, f2, late = await world.row(), await world.row(), await world.row()
    world.link(late, a, score=0.9)
    world.link(late, f1, f2, score=0.8)
    report = await world.report()

    result, _ = await world.run(report, stale_at_start=stale_at_start)

    assert await world.bundles() == {a: {a, b, c}, late: {late, f1, f2}}
    (action,) = await world.actions(report)
    assert action.details["mode"] == "new"
    reason = "embedding_pending" if cause == "failed" else cause
    assert result.details["no_action_reasons"][reason] == 1
    assert await current_bundle_ids(world.db, [bundle_id]) == set()


async def test_the_sweep_starts_after_the_stored_position_and_stops_at_the_budget(world):
    rows = [await world.row() for _ in range(5)]
    created = (
        await world.db.execute(select(Memory.created_at).where(Memory.id == rows[1]))
    ).scalar_one()
    report = await world.report()

    result, phase = await world.run(report, budget=2, coverage=LaneEntry(at=created, id=rows[1]))

    outcome = phase.coverage_outcome
    assert [key[1] for key in outcome.keys] == rows[2:4]
    assert outcome.exhausted is False
    assert result.details["budget_cut"] is True


@pytest.mark.parametrize(
    ("step", "make_error"),
    [
        ("embed", lambda: OpenAIError("provider down")),
        (
            "refused",
            lambda: EmbeddingSpendCapExceeded(period="daily", cap_usd=1.0, current_usd=1.0),
        ),
        ("search", lambda: ConnectionError("vector store down")),
    ],
)
async def test_an_outage_part_way_through_stops_the_sweep_at_the_last_row_examined(
    world, step, make_error
):
    """N1: an embedding or vector read that fails from row 2 on stops the
    assign loop at once (no call per remaining row while the run's
    transaction is open), the position stays at the last row examined, and
    the next run resumes at the failed row."""
    rows = [await world.row() for _ in range(5)]
    errors = world.search_errors if step == "search" else world.embed_errors
    for number in range(2, 6):
        errors[number] = make_error()
    report = await world.report()

    result, phase = await world.run(report)

    # Row 1 searched, row 2 failed, nothing after it called.
    assert phase.embedding_service.embed_with_usage.await_count == 2
    assert result.details["stopped"] == step
    assert result.details["no_action_reasons"]["search_failed"] == 1
    assert result.operation_failures == 1
    entry, _ = advance_bundle(LaneEntry(), phase.coverage_outcome, returned=True)
    assert entry.id == rows[0]
    # The provider is back: the next run starts at row 2.
    errors.clear()
    resumed, again = await world.run(await world.report(), coverage=entry)
    assert [key[1] for key in again.coverage_outcome.keys] == rows[1:]
    assert "stopped" not in resumed.details


async def test_an_outage_in_the_repair_searches_nothing_more(world):
    """N1: a failure while repairing stops the repair and the assign step;
    the sweep position does not move."""
    a, b, c, d = [await world.row() for _ in range(4)]
    world.link(a, b, c, d)
    await world.run(await world.report())
    await world.db.execute(
        update(Memory).where(Memory.id == d).values(embedded_text_digest="v" * 32)
    )
    await world.row()
    world.embed_errors[1] = OpenAIError("provider down")
    report = await world.report()

    result, phase = await world.run(report)

    assert phase.embedding_service.embed_with_usage.await_count == 1
    assert phase.coverage_outcome is None
    assert result.details["stopped"] == "embed"
    assert result.operation_failures == 1
    assert await world.actions(report) == []


async def test_rows_embedded_without_a_digest_are_left_out_and_counted(world):
    """N3: a row embedded with no text digest (a context merge or recover
    writes them) cannot be checked when a bundle is read: it is not bundled,
    and the report counts it under ``no_text_digest``."""
    a, b, c = [await world.row(embedded_text_digest=None) for _ in range(3)]
    await world.row(embedded_text_digest=None, embedding_status="pending")
    await world.row(embedded_text_digest=None, source_type="connector")
    world.link(a, b, c)
    report = await world.report()

    result, _ = await world.run(report)

    assert await world.bundles() == {}
    assert result.details["no_action_reasons"] == {"no_text_digest": 3}


async def test_undo_per_mode_and_a_later_run_left_alone(world):
    a, b, c = [await world.row() for _ in range(3)]
    world.link(a, b, c)
    first = await world.report()
    await world.run(first)
    late = await world.row()
    world.link(late, a)
    second = await world.report()
    await world.run(second)
    summary: dict[str, Any] = {}

    # The first run's bundle now carries the second run's report: kept.
    (new_action,) = await world.actions(first)
    await undo_bundle_write(world.db, new_action, _ctx(world), summary)
    assert summary == {"bundles_kept": 1}
    assert await world.bundles() == {a: {a, b, c, late}}

    # The join is undone: the member it added goes, the bundle stays.
    (join_action,) = await world.actions(second)
    await undo_bundle_write(world.db, join_action, _ctx(world), summary)
    assert await world.bundles() == {a: {a, b, c}}
    assert summary == {"bundles_kept": 1, "bundles_reverted": 1}
    bundle = (
        await world.db.execute(
            select(SleepTopicBundle).where(SleepTopicBundle.context_id == world.ctx)
        )
    ).scalar_one()
    await world.db.refresh(bundle)
    assert bundle.member_count == 3


async def _bundle_row(world: _World) -> SleepTopicBundle:
    bundle = (
        await world.db.execute(
            select(SleepTopicBundle).where(SleepTopicBundle.context_id == world.ctx)
        )
    ).scalar_one()
    await world.db.refresh(bundle)
    return bundle


async def _roll_back(world: _World, report: SleepReport, summary: dict[str, Any]) -> None:
    """What rollback_sleep_run does with the run's bundle actions: newest
    first, then the report is marked rolled back."""
    for action in reversed(await world.actions(report)):
        await undo_bundle_write(world.db, action, _ctx(world), summary)
    report.status = "rolled_back"
    await world.db.flush()


async def test_rolling_back_newest_first_removes_the_bundle(world):
    """A join's undo gives the bundle back to the run that wrote it, so that
    run's rollback still deletes it."""
    a, b, c = [await world.row() for _ in range(3)]
    world.link(a, b, c)
    first = await world.report()
    await world.run(first)
    late = await world.row()
    world.link(late, a)
    second = await world.report()
    await world.run(second)
    (join_action,) = await world.actions(second)
    assert join_action.details["previous_report_id"] == str(first.id)
    summary: dict[str, Any] = {}

    await _roll_back(world, second, summary)

    assert await world.bundles() == {a: {a, b, c}}
    assert (await _bundle_row(world)).report_id == first.id

    await _roll_back(world, first, summary)

    assert await world.bundles() == {}
    assert summary == {"bundles_reverted": 2}


async def test_a_run_that_wrote_and_joined_a_bundle_rolls_back_whole(world):
    a, b, c = [await world.row() for _ in range(3)]
    world.link(a, b, c)
    late = await world.row()
    # One way: late finds the seed a, a does not find late, so a's new bundle
    # is written first and late then joins it in the same run.
    world.neighbours.setdefault(late, {})[a] = 0.8
    report = await world.report()
    await world.run(report)
    actions = await world.actions(report)
    assert [x.details["mode"] for x in actions] == ["new", "join"]
    assert actions[1].details["previous_report_id"] == str(report.id)
    summary: dict[str, Any] = {}

    await _roll_back(world, report, summary)

    assert await world.bundles() == {}
    assert summary == {"bundles_reverted": 2}


async def test_a_join_undo_clears_the_report_of_a_run_already_rolled_back(world):
    a, b, c = [await world.row() for _ in range(3)]
    world.link(a, b, c)
    first = await world.report()
    await world.run(first)
    late = await world.row()
    world.link(late, a)
    second = await world.report()
    await world.run(second)
    summary: dict[str, Any] = {}
    # Oldest first: the bundle carries the second run's report, so it stays.
    await _roll_back(world, first, summary)
    assert summary == {"bundles_kept": 1}

    await _roll_back(world, second, summary)

    assert await world.bundles() == {a: {a, b, c}}
    assert (await _bundle_row(world)).report_id is None


async def test_undo_of_a_new_bundle_after_a_members_hard_delete(world):
    a, b, c = [await world.row() for _ in range(3)]
    world.link(a, b, c)
    report = await world.report()
    await world.run(report)
    await world.db.execute(delete(Memory).where(Memory.id == c))
    (action,) = await world.actions(report)
    summary: dict[str, Any] = {}

    await undo_bundle_write(world.db, action, _ctx(world), summary)

    assert summary == {"bundles_reverted": 1}
    assert await world.bundles() == {}


async def test_a_join_undo_below_three_members_deletes_the_bundle(world):
    a, b, c = [await world.row() for _ in range(3)]
    world.link(a, b, c)
    report = await world.report()
    await world.run(report)
    late = await world.row()
    world.link(late, a)
    second = await world.report()
    await world.run(second)
    # Two of the original members are hard-deleted since.
    await world.db.execute(delete(Memory).where(Memory.id.in_([b, c])))
    (join_action,) = await world.actions(second)
    summary: dict[str, Any] = {}

    await undo_bundle_write(world.db, join_action, _ctx(world), summary)

    assert summary == {"bundles_reverted": 1}
    assert await world.bundles() == {}


async def test_undo_refuses_another_users_bundle(world):
    a, b, c = [await world.row() for _ in range(3)]
    world.link(a, b, c)
    report = await world.report()
    await world.run(report)
    (action,) = await world.actions(report)
    summary: dict[str, Any] = {}

    await undo_bundle_write(world.db, action, SimpleNamespace(user_id="someone-else"), summary)

    assert summary == {"bundles_kept": 1}
    assert await world.bundles() == {a: {a, b, c}}


# ------------------------------------------------- orchestrator and reporter


def _orchestrator_config() -> MagicMock:
    config = MagicMock()
    config.sleep_max_llm_calls_per_run = 50
    config.sleep_max_memories_per_run = 200
    config.sleep_llm_provider = "openai"
    config.sleep_supersede_apply_enabled = True
    return config


def _note(events: list[Any] | None, event: Any) -> None:
    if events is not None:
        events.append(event)


async def _orchestrate(
    jobs,
    *,
    consolidation=None,
    only_phases=None,
    events=None,
    snapshot_error=None,
    lane_preflight_error=None,
):
    """A run with every phase stubbed; returns the results the report got.

    With the lane picker on in ``jobs``, the deployment switch reads on and
    the lane-select phase and its preflight are stubbed too (#3245 PR 3)."""
    from services.sleep.orchestrator import SleepOrchestrator
    from services.sleep.reporter import PhaseResult

    db = AsyncMock()
    db.begin_nested = MagicMock(return_value=AsyncMock())
    classes = [
        "EdgeDiscoveryPhase",
        "DedupMergePhase",
        "MergeRetentionPhase",
        "ForgetRetentionPhase",
        "MeasurementRetentionPhase",
        "ImportanceReevalPhase",
        "ConsolidationPhase",
        "TopicBundlePhase",
        "SupersedeApplyPhase",
        "LaneSelectPhase",
    ]
    started = []
    with (
        patch("services.sleep.orchestrator.jobs_enabled", return_value=True),
        patch(
            "services.sleep.orchestrator.lane_select_preflight",
            AsyncMock(side_effect=lane_preflight_error, return_value=MagicMock(needs_model=False)),
        ),
        patch("services.sleep.orchestrator.current_state", AsyncMock(return_value=None)),
        patch(
            "services.sleep.orchestrator.stale_bundle_ids",
            AsyncMock(
                side_effect=snapshot_error or (lambda *a: _note(events, "snapshot") or {"s"})
            ),
        ),
        patch("services.sleep.orchestrator.LLMService"),
        patch("services.sleep.orchestrator.SleepReporter") as reporter_cls,
        patch("services.sleep.orchestrator.ReindexPhase") as reindex_cls,
    ):
        reporter = AsyncMock()
        report = MagicMock(id=uuid4(), coverage_state=None)
        reporter.create_report = AsyncMock(return_value=report)
        reporter_cls.return_value = reporter
        for cls in classes:
            name = cls
            inst = MagicMock(pending_point_deletes=[], coverage_outcome=None)

            async def _execute(cfg, uid, ws, ctx, budget, n=name, **kwargs):
                if events is not None:
                    events.append(n)
                if n == "ConsolidationPhase" and consolidation is not None:
                    return consolidation
                return PhaseResult(phase_name=n)

            inst.execute = _execute
            p = patch(f"services.sleep.orchestrator.{cls}", return_value=inst)
            factory = p.start()
            started.append(p)
            if events is not None and cls == "TopicBundlePhase":
                # The phase's constructor sees the snapshot.
                factory.side_effect = lambda *a, i=inst, **k: (
                    events.append(("stale_at_start", k.get("stale_at_start"))) or i
                )
        reindex_cls.return_value.execute = AsyncMock(return_value=PhaseResult(phase_name="reindex"))
        try:
            orchestrator = SleepOrchestrator(db)
            orchestrator._get_sleep_mode = AsyncMock(return_value="full")
            orchestrator._get_context_embedding_info = AsyncMock(return_value=(None, "c"))
            orchestrator.sleep_jobs = jobs
            kwargs = {} if only_phases is None else {"only_phases": only_phases}
            await orchestrator.run("u", "ws", str(uuid4()), config=_orchestrator_config(), **kwargs)
        finally:
            for p in started:
                p.stop()
    return reporter.complete_report.call_args.args[1]


async def test_the_phase_is_listed_only_with_its_switch_on():
    from services.sleep_jobs_policy import ALL_OFF, SleepJobs

    off = await _orchestrate(ALL_OFF)
    assert "topic_bundle" not in [r.phase_name for r in off]
    assert "TopicBundlePhase" not in [r.phase_name for r in off]
    on = await _orchestrate(SleepJobs(topic_bundles="timeline"))
    names = [r.phase_name for r in on]
    # Listed last, after supersede apply (so a bundle records tonight's links).
    assert names.index("ConsolidationPhase") < names.index("SupersedeApplyPhase")
    assert names.index("SupersedeApplyPhase") < names.index("TopicBundlePhase")
    assert names[-2:] == ["TopicBundlePhase", "reindex"]


async def test_the_run_reads_the_stale_bundles_before_its_first_phase():
    """J3: the phase repairs only what was stale before any phase wrote."""
    from services.sleep_jobs_policy import SleepJobs

    events: list[Any] = []
    await _orchestrate(SleepJobs(topic_bundles="timeline"), events=events)
    assert events[0] == "snapshot"
    assert ("stale_at_start", {"s"}) in events
    assert events.index("DedupMergePhase") < events.index("TopicBundlePhase")


async def test_a_one_phase_run_runs_the_phase_alone():
    from services.sleep_jobs_policy import SleepJobs

    results = await _orchestrate(
        SleepJobs(topic_bundles="timeline"), only_phases=frozenset({"topic_bundle"})
    )
    ran = [r.phase_name for r in results if not r.skipped]
    assert ran == ["TopicBundlePhase", "reindex"]


async def test_a_run_already_graded_failed_skips_the_phase():
    from services.sleep.reporter import PhaseResult
    from services.sleep.supersede_apply import SKIP_RUN_FAILED
    from services.sleep_jobs_policy import SleepJobs

    failed = PhaseResult(phase_name="consolidation", llm_call_failures=2)
    results = await _orchestrate(SleepJobs(topic_bundles="timeline"), consolidation=failed)
    by_name = {r.phase_name: r for r in results}
    assert by_name["topic_bundle"].skipped is True
    assert by_name["topic_bundle"].skip_reason == SKIP_RUN_FAILED


async def test_a_failed_snapshot_skips_the_phase_and_the_run_goes_on():
    """The read of the stale bundles before the first phase is in a savepoint
    of its own: a failure skips only the topic bundle phase."""
    from services.sleep.orchestrator import SKIP_PREFLIGHT_FAILED
    from services.sleep_jobs_policy import SleepJobs

    events: list[Any] = []
    results = await _orchestrate(
        SleepJobs(topic_bundles="timeline"),
        events=events,
        snapshot_error=RuntimeError("relation sleep_topic_bundles does not exist"),
    )
    by_name = {r.phase_name: r for r in results}
    assert by_name["topic_bundle"].skipped is True
    assert by_name["topic_bundle"].skip_reason == SKIP_PREFLIGHT_FAILED
    assert "TopicBundlePhase" not in events
    assert "DedupMergePhase" in events and "ConsolidationPhase" in events
    assert by_name["reindex"].skipped is False


async def test_with_the_lane_picker_on_too_the_order_is_lane_apply_bundle():
    """#3245: Lane Select before Supersede Apply, Topic Bundle after it."""
    from services.sleep_jobs_policy import SleepJobs

    results = await _orchestrate(SleepJobs(lane_picker=True, topic_bundles="timeline"))
    names = [r.phase_name for r in results]
    assert names.index("ConsolidationPhase") < names.index("LaneSelectPhase")
    assert names.index("LaneSelectPhase") < names.index("SupersedeApplyPhase")
    assert names[-2:] == ["TopicBundlePhase", "reindex"]


async def test_a_failed_run_skips_apply_and_bundles_and_still_runs_the_lane():
    """#3245: a run graded ``failed`` skips Supersede Apply and Topic Bundle
    (``run_failed``); Lane Select runs (in its no-pick mode, decided inside
    the phase)."""
    from services.sleep.reporter import PhaseResult
    from services.sleep.supersede_apply import SKIP_RUN_FAILED
    from services.sleep_jobs_policy import SleepJobs

    events: list[Any] = []
    failed = PhaseResult(phase_name="consolidation", llm_call_failures=2)
    results = await _orchestrate(
        SleepJobs(lane_picker=True, topic_bundles="timeline"),
        consolidation=failed,
        events=events,
    )
    by_name = {r.phase_name: r for r in results}
    assert by_name["topic_bundle"].skip_reason == SKIP_RUN_FAILED
    assert by_name["supersede_apply"].skip_reason == SKIP_RUN_FAILED
    assert "LaneSelectPhase" in events
    assert "TopicBundlePhase" not in events and "SupersedeApplyPhase" not in events


@pytest.mark.parametrize("failing", ["lane", "bundle"])
async def test_each_preflight_failure_skips_only_its_own_phase(failing):
    """#3245: the two preflights are isolated from each other."""
    from services.sleep.orchestrator import SKIP_PREFLIGHT_FAILED
    from services.sleep_jobs_policy import SleepJobs

    events: list[Any] = []
    error = RuntimeError("read failed")
    results = await _orchestrate(
        SleepJobs(lane_picker=True, topic_bundles="timeline"),
        events=events,
        lane_preflight_error=error if failing == "lane" else None,
        snapshot_error=error if failing == "bundle" else None,
    )
    by_name = {r.phase_name: r for r in results}
    skipped, ran = (
        ("lane_select", "TopicBundlePhase")
        if failing == "lane"
        else ("topic_bundle", "LaneSelectPhase")
    )
    assert by_name[skipped].skip_reason == SKIP_PREFLIGHT_FAILED
    assert ran in events
    assert by_name["reindex"].skipped is False


def test_the_phase_name_is_requestable_and_calls_no_model():
    from services.sleep.orchestrator import (
        COVERAGE_PHASES,
        FULL_PHASES,
        SLEEP_PHASE_NAMES,
        phase_calls_model,
    )

    assert "topic_bundle" in SLEEP_PHASE_NAMES
    assert "topic_bundle" in FULL_PHASES and "topic_bundle" in COVERAGE_PHASES
    assert phase_calls_model("topic_bundle", _orchestrator_config()) is False


async def test_the_report_nests_the_blob_under_consolidation_result():
    from services.sleep.reporter import PhaseResult

    db = MagicMock()
    db.add = MagicMock()
    report = SleepReport(id=uuid4(), user_id="u", source="sleep", status="running")
    report.context_id = None
    await SleepReporter(db).complete_report(
        report,
        [
            PhaseResult(phase_name="consolidation", details={"rule_promoted": 0}),
            PhaseResult(phase_name="topic_bundle", details={"bundles_written": 2}),
        ],
    )
    assert report.consolidation_result["details"] == {"rule_promoted": 0}
    assert report.consolidation_result["topic_bundle"]["details"] == {"bundles_written": 2}
    assert report.status == "completed"


# ------------------------------------------- no unbounded id list (G3)


async def _direct_bundles(world: _World, count: int) -> list[UUID]:
    """``count`` current bundles of three rows each, written as the phase does."""
    ids: list[UUID] = []
    for _ in range(count):
        rows = [await world.row() for _ in range(3)]
        bundle = SleepTopicBundle(
            workspace_id=world.ws,
            context_id=world.ctx,
            seed_memory_id=rows[0],
            member_count=3,
            similarity_threshold=0.6,
            built_at=utcnow(),
        )
        world.db.add(bundle)
        await world.db.flush()
        digests = dict(
            (
                await world.db.execute(
                    select(Memory.id, Memory.embedded_text_digest).where(Memory.id.in_(rows))
                )
            ).all()
        )
        for memory_id in rows:
            world.db.add(
                SleepTopicBundleMember(
                    bundle_id=bundle.id,
                    memory_id=memory_id,
                    text_digest=digests[memory_id],
                    was_superseded=False,
                    similarity=1.0 if memory_id == rows[0] else 0.7,
                )
            )
        await world.db.flush()
        ids.append(bundle.id)
    return ids


async def _make_stale(world: _World, bundle_ids: list[UUID]) -> None:
    """Forget one non-seed member of each bundle."""
    members = (
        (
            await world.db.execute(
                select(SleepTopicBundleMember.memory_id)
                .join(SleepTopicBundle, SleepTopicBundle.id == SleepTopicBundleMember.bundle_id)
                .where(
                    SleepTopicBundleMember.bundle_id.in_(bundle_ids),
                    SleepTopicBundleMember.memory_id != SleepTopicBundle.seed_memory_id,
                )
                .distinct(SleepTopicBundleMember.bundle_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(members) == len(bundle_ids)
    await world.db.execute(update(Memory).where(Memory.id.in_(members)).values(deleted_at=utcnow()))
    await world.db.flush()


class _BindCounter:
    """The most bound parameters one statement carried while it was active."""

    def __init__(self, db) -> None:
        self.db = db
        self.most = 0

    def _seen(self, conn, cursor, statement, parameters, context, executemany) -> None:
        if executemany and parameters:
            parameters = parameters[0]
        self.most = max(self.most, len(parameters or ()))

    async def __aenter__(self) -> _BindCounter:
        from sqlalchemy import event

        self._engine = (await self.db.connection()).sync_connection.engine
        event.listen(self._engine, "before_cursor_execute", self._seen)
        return self

    async def __aexit__(self, *exc: object) -> None:
        from sqlalchemy import event

        event.remove(self._engine, "before_cursor_execute", self._seen)


_MANY = 24


async def test_current_bundle_ids_checks_a_long_list_in_chunks(world):
    """More ids than one chunk: every chunk is checked, none passes the chunk
    size in bound ids (asyncpg's 32,767-argument limit, patched down)."""
    ids = await _direct_bundles(world, _MANY)
    await _make_stale(world, ids[::2])

    with patch("services.topic_bundles._BUNDLE_ID_CHUNK", 5):
        async with _BindCounter(world.db) as counter:
            current = await current_bundle_ids(world.db, ids)

    assert current == set(ids[1::2])
    assert counter.most < _MANY // 2


async def test_bundle_stats_counts_by_predicate_without_an_id_list(world):
    from services.topic_bundles import bundle_stats

    ids = await _direct_bundles(world, _MANY)
    await _make_stale(world, ids[:5])

    async with _BindCounter(world.db) as counter:
        stats = await bundle_stats(world.db, authors=[world.user], context_id=world.ctx)

    assert stats == {"topic_bundles": _MANY, "topic_bundles_stale": 5}
    # The author and the context, not one parameter per bundle.
    assert counter.most < _MANY


async def test_repair_reads_the_stale_bundles_by_predicate_without_an_id_list(world):
    """The partition's bundles are never passed as one IN list: the stale
    ones are read by predicate and repaired (here dropped: no neighbours)."""
    ids = await _direct_bundles(world, _MANY)
    stale = ids[:3]
    await _make_stale(world, stale)
    report = await world.report()

    async with _BindCounter(world.db) as counter:
        result, _ = await world.run(report, budget=_MANY * 4)

    assert result.details["bundles_dropped"] == 3
    left = set(
        (
            await world.db.execute(
                select(SleepTopicBundle.id).where(SleepTopicBundle.context_id == world.ctx)
            )
        )
        .scalars()
        .all()
    )
    assert left == set(ids[3:])
    drops = [x for x in await world.actions(report) if x.action_type == "bundle_drop"]
    assert {x.details["bundle_id"] for x in drops} == {str(b) for b in stale}
    assert counter.most < _MANY


def test_budget_limited_phases_reads_the_nested_blob():
    from models.sleep import budget_limited_phases

    report = SimpleNamespace(
        consolidation_result={"topic_bundle": {"details": {"budget_cut": True}}}
    )
    assert budget_limited_phases(report) == {"topic_bundle": "cut"}


def test_only_the_mcp_tool_and_the_rest_route_opt_into_bundles():
    """The two callers of the lane, and no other ``.recall(...)``, pass
    ``topic_bundles`` (bootstrap, share-key reads and forget(query=) never get
    a bundle), and each opts in only for the person's own credential: the
    REST route with ``own_credential()``, the MCP tool with
    ``get_mcp_notice_eligible()`` (never a constant ``True``)."""
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parents[3] / "src"
    found: dict[str, str] = {}
    for path in src.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "recall"
            ):
                for kw in node.keywords:
                    if kw.arg == "topic_bundles":
                        found[str(path.relative_to(src))] = ast.unparse(kw.value)
    assert found == {
        "mcp_server/tools/memory.py": "get_mcp_notice_eligible()",
        "api/routes/memory.py": "own_credential()",
    }
