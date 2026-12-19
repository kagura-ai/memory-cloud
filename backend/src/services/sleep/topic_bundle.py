"""Sleep phase ``topic_bundle``: experimental job 3, timeline form (#3245).

Groups the run user's memories of one context into topic bundles around a
seed memory, by vector neighbours, with no model call. A bundle is stored as
ids and digests only (``sleep_topic_bundles``, ``sleep_topic_bundle_members``)
and never as a ``memories`` row; a recall renders it from the live rows
(:mod:`services.topic_bundles`). The phase is listed only when the deployment
runs the experimental jobs and the context's ``sleep_topic_bundles`` is
``timeline`` (or ``qa``, which builds the same bundles until its own form
exists).

Eligible rows: the run user's rows dedup may compare (``dedup_eligible``:
live, not pinned, not a tool guardrail, not a time row, not owned by the
resource indexer, not a stored turn), not suppressed by an erasure, not
written by a connector, embedded (``embedding_status = 'success'`` with a
digest). ``fact`` rows and superseded rows are eligible. A row embedded with
no digest (``merge_contexts`` and ``POST /admin/contexts/recover`` write them,
and the f11 backfill is skipped on a FIPS server) cannot be checked when a
bundle is read, so it stays out until it is re-embedded; each pass counts
such rows under ``no_text_digest``.

Two steps, every write in the bundle tables, each bundle in a savepoint:

1. Repair. The partition's bundles (seed written by the run user) that are no
   longer current are rebuilt from their seed: the bundle's members that
   still pass the rule are scored against the seed from their stored vectors
   and kept while at or above the threshold, then free places go to the
   seed's passing neighbour hits that are in no other bundle. The bundle is
   deleted when its seed no longer passes the rule (deleted, moved to
   another context, written by someone else, pinned, suppressed by an
   erasure, its embedding failed for good, ...), or when, no member waiting
   for an embedding, fewer than :data:`TOPIC_MIN_MEMBERS` members are left. Actions ``bundle_write`` (mode
   ``repair``) or ``bundle_drop``. Two kinds of stale bundle are left as they
   are this pass, stored and not served, and counted under a reason:

   * ``embedding_pending``: the seed or a live member is not embedded yet
     (``pending``, ``processing`` or ``failed`` with retries left), as during
     a re-embed of the context. The bundle is current again once the
     embedding ends with the same text, with no rewrite; otherwise a later
     pass repairs it. A row whose embedding failed for good (``failed`` with
     its retries used, :func:`embedding_failed_for_good`) is not waited for:
     a member falls out of the bundle at the repair, a seed drops it.
   * ``changed_during_run``: the bundle was current when the run began
     (:func:`stale_bundle_ids`, read by the orchestrator before the first
     phase), so what made it stale is a write of this run's earlier phases (a
     dedup merge, a supersede link) or one made meanwhile. A rollback of the
     run before the context's next pass then finds the bundle as it was; if
     the change stands, the next pass repairs it. A rollback after that pass
     does not bring back what the pass repaired or dropped: a ``bundle_drop``
     is never undone, and the undo of the later pass's repair deletes the
     bundle. The rows the run restores are bundled again when the sweep
     reaches them.
2. Assign. Eligible rows in no bundle are read in ``(created_at, id)`` order
   from the stored sweep position (``services.sleep.coverage``), at most the
   phase's memory allowance. Per row, its summary is embedded (spend
   recorded) and its neighbours above the threshold are searched in the same
   user's and context's points; the hits are filtered through the eligibility
   rule in one statement. A hit that seeds a current bundle with fewer than
   :data:`TOPIC_MAX_MEMBERS` members takes the row (highest score first; mode
   ``join``): membership is always decided against a seed, so topics do not
   chain. Otherwise, with at least two hits in no bundle, a new bundle is
   written with this row as seed (mode ``new``). Otherwise nothing.

An embedding or a vector read that fails stops the phase where it is: no
further bundle is repaired and no further row is searched this run, so an
outage (the spend cap, a provider or the vector store down, a timeout) costs
one failed call, not one per remaining row, while the run's transaction is
open. The failed row and the rows after it keep outcome ``failure``, so the
sweep position stays at the last row examined and the next run resumes there
(the stall rule passes a row that fails on its own after ``STALL_LIMIT``
runs; a provider error does not say whether the text or the provider was at
fault). ``details.stopped`` names the step as dedup does (``refused`` for a
refusal never one row's own, else ``embed`` or ``search``) and the stop counts
as one operation failure.

Each member stores the memory's ``embedded_text_digest``, its similarity to
the seed and whether a live memory superseded it, which is what
``services.topic_bundles.bundle_is_current`` checks when a bundle is read.
Action details hold ids, a mode and a cause, never text or a digest.
``rollback_sleep_run`` reverses a ``bundle_write`` (``undo_bundle_write``); a
``bundle_drop`` is not undone. Both touch only bundles that were not being
served when the run began, so a rollback takes nothing away that readers had
before the run. That holds for the run's own changes only while no later pass
has run (see ``changed_during_run`` above).
"""

from __future__ import annotations

import math
from typing import Any
from uuid import UUID

from sqlalchemy import Select, and_, delete, exists, func, not_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from config.constants import MAX_EMBEDDING_RETRIES
from db.qdrant import retrieve_dense_vectors, search_memories_qdrant
from models.memory import SOURCE_TYPE_CONNECTOR, Memory
from models.sleep import SleepReport, SleepTopicBundle, SleepTopicBundleMember
from services.embedding_service import EmbeddingService
from services.sleep.coverage import (
    FAILURE,
    PASSED,
    SETTLED,
    BundleCoverage,
    LaneEntry,
    after_sweep_position,
)
from services.sleep.dedup_merge import _REFUSALS_NOT_ROW_SPECIFIC, dedup_eligible
from services.sleep.reporter import (
    EmbeddingSpendTracker,
    PhaseResult,
    SleepBudget,
    SleepReporter,
    phase_outcome,
)
from services.topic_bundles import (
    TOPIC_BUNDLE_PHASE,
    built_at_now,
    bundle_author_clause,
    bundle_is_current,
    superseded_clause,
)
from utils.logger import get_logger

logger = get_logger(__name__)

PHASE_NAME = TOPIC_BUNDLE_PHASE
# The action types the phase records. Literals in this module, passed to
# ``add_action`` as they are, so the undo-coverage test resolves them.
BUNDLE_WRITE = "bundle_write"
BUNDLE_DROP = "bundle_drop"
# Members of a bundle, the seed included.
TOPIC_MIN_MEMBERS = 3
TOPIC_MAX_MEMBERS = 12
# Neighbours fetched per searched row.
TOPIC_NEIGHBOR_LIMIT = 20
# The threshold when the config carries none (a test double).
DEFAULT_SIMILARITY = 0.60

MODE_NEW = "new"
MODE_JOIN = "join"
MODE_REPAIR = "repair"
# Why a bundle was dropped (``bundle_drop`` details).
CAUSE_SEED_GONE = "seed_gone"
CAUSE_TOO_FEW = "too_few_members"

REASON_NO_TOPIC = "no_topic"
REASON_BUNDLE_FULL = "bundle_full"
REASON_SEARCH_FAILED = "search_failed"
REASON_WRITE_FAILED = "write_failed"
# A stale bundle left as it is this pass (see the module docstring).
REASON_EMBEDDING_PENDING = "embedding_pending"
REASON_CHANGED_DURING_RUN = "changed_during_run"
# Rows embedded with no text digest, left out until they are re-embedded.
REASON_NO_TEXT_DIGEST = "no_text_digest"


def bundle_member_rule(user_id: str, workspace_id: str, context_id: str) -> ColumnElement[bool]:
    """Dedup's rule minus erasure-suppressed and connector rows, embedded or not.

    A seed that fails it is gone for good (the bundle is dropped); a seed
    that passes it but is not embedded yet waits (:func:`waiting_for_embedding`).
    """
    return and_(
        dedup_eligible(user_id, workspace_id, context_id),
        Memory.embedding_suppressed_at.is_(None),
        Memory.source_type != SOURCE_TYPE_CONNECTOR,
    )


def bundle_eligible(user_id: str, workspace_id: str, context_id: str) -> ColumnElement[bool]:
    """The rows a bundle may hold: :func:`bundle_member_rule` plus an embedding of their text."""
    return and_(
        bundle_member_rule(user_id, workspace_id, context_id),
        Memory.embedding_status == "success",
        Memory.embedded_text_digest.is_not(None),
    )


def embedding_failed_for_good(row: Any = Memory) -> ColumnElement[bool]:
    """``row``'s embedding failed and nothing retries it on its own.

    ``failed`` with its retry budget used (``MAX_EMBEDDING_RETRIES``), the
    embedding sweep's own rule (``embedding_index_state`` calls it
    ``failed``; an erasure-suppressed row is excluded by the callers).
    """
    return and_(
        row.embedding_status == "failed",
        row.embedding_retry_count >= MAX_EMBEDDING_RETRIES,
    )


def waiting_for_embedding() -> ColumnElement[bool]:
    """The enclosing query's ``SleepTopicBundle`` has a seed or member not embedded yet.

    Its seed is live in the bundle's context, not suppressed and not failed
    for good (such a seed drops the bundle at once), and a live, unsuppressed
    row of the bundle in that context is not embedded but still may be
    (``pending``, ``processing``, or ``failed`` with retries left). Such a
    bundle is not repaired or dropped: a re-embed of the whole context
    (content chunks turned on, a model migration) would otherwise take every
    bundle apart. It waits until the embedding ends. A member whose embedding
    failed for good is not waited for: the repair leaves it out, as it does
    any member that no longer passes the rule.
    """
    seed = aliased(Memory)
    seed_live = (
        exists()
        .where(
            seed.id == SleepTopicBundle.seed_memory_id,
            seed.deleted_at.is_(None),
            seed.context_id == SleepTopicBundle.context_id,
            seed.embedding_suppressed_at.is_(None),
            not_(embedding_failed_for_good(seed)),
        )
        .correlate(SleepTopicBundle)
    )
    # The seed is one of the bundle's member rows (every write puts it
    # there), so the member rows alone are read, each joined to its memory
    # by primary key.
    member_waiting = (
        select(SleepTopicBundleMember.memory_id)
        .join(Memory, Memory.id == SleepTopicBundleMember.memory_id)
        .where(
            SleepTopicBundleMember.bundle_id == SleepTopicBundle.id,
            Memory.deleted_at.is_(None),
            Memory.context_id == SleepTopicBundle.context_id,
            Memory.embedding_suppressed_at.is_(None),
            Memory.embedding_status != "success",
            not_(embedding_failed_for_good()),
        )
        .correlate(SleepTopicBundle)
        .exists()
    )
    return and_(seed_live, member_waiting)


def _stale_bundles(user_id: str, context_id: str) -> Select[Any]:
    """The partition's bundles that are not current, by predicate (no id list)."""
    return select(SleepTopicBundle.id).where(
        SleepTopicBundle.context_id == UUID(context_id),
        bundle_author_clause([user_id]),
        not_(bundle_is_current()),
    )


async def stale_bundle_ids(db: AsyncSession, user_id: str, context_id: str) -> set[UUID]:
    """The partition's bundles not current now: read before a run's first phase.

    The phase repairs or drops only these, so a bundle that a write of the
    same run made stale (or one made while it ran) is left for the next pass,
    and a rollback of the run finds it as it was. A bundle only waiting for an
    embedding is left out: had it stopped waiting by the time the phase reads
    it, what made it stale may be this run's own write.
    """
    stmt = _stale_bundles(user_id, context_id).where(not_(waiting_for_embedding()))
    return set((await db.execute(stmt)).scalars().all())


def similarity_threshold(config: Any) -> float:
    """``config.sleep_topic_bundle_similarity``, or the default for a test double."""
    value = getattr(config, "sleep_topic_bundle_similarity", None)
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return DEFAULT_SIMILARITY


class TopicBundlePhase(EmbeddingSpendTracker):
    """Write and repair the topic bundles of one partition (no model call)."""

    def __init__(
        self,
        db: AsyncSession,
        embedding_model: str | None = None,
        collection_name: str | None = None,
        *,
        coverage: LaneEntry | None = None,
        stale_at_start: set[UUID] | None = None,
    ) -> None:
        self.db = db
        self.embedding_service = EmbeddingService(db, model=embedding_model)
        self.collection_name = collection_name
        # The partition's sweep position as the last run left it; this run's
        # rows with their outcomes, which the orchestrator turns into the next.
        self._entry = coverage or LaneEntry()
        # The bundles that were not current when the run began
        # (:func:`stale_bundle_ids`); None: every stale bundle (a direct call).
        self._stale_at_start = stale_at_start
        self.coverage_outcome: BundleCoverage | None = None
        self._embedding_calls_used = 0
        self._embedding_tokens_used = 0

    async def execute(
        self,
        config: Any,
        user_id: str,
        workspace_id: str | None,
        context_id: str | None,
        budget: SleepBudget,
        *,
        reporter: SleepReporter | None = None,
        report_id: UUID | None = None,
    ) -> PhaseResult:
        """Repair, then assign, within the phase's memory allowance."""
        result = PhaseResult(phase_name=PHASE_NAME)
        if not workspace_id or not context_id:
            result.skipped, result.skip_reason = True, "no_context"
            return result
        if report_id is None:
            raise ValueError("topic_bundle needs the run's report_id")
        self._reporter = reporter or SleepReporter(self.db)
        self._report_id = report_id
        self._user_id, self._workspace_id, self._context_id = user_id, workspace_id, context_id
        self._threshold = similarity_threshold(config)
        self._eligible = bundle_eligible(user_id, workspace_id, context_id)
        self._member_rule = bundle_member_rule(user_id, workspace_id, context_id)
        self._reasons: dict[str, int] = {}
        self._written = self._dropped = self._added = 0
        self._failed_writes = 0
        # The step an embedding or vector read failed at; once set, nothing
        # more is searched this run.
        self._stopped: str | None = None
        try:
            considered, budget_cut = await self._repair(budget)
            assigned, more = await self._assign(budget)
        finally:
            self.record_spend(result)
        self._count_many(REASON_NO_TEXT_DIGEST, await self._rows_without_digest())
        result.memories_processed = considered + assigned
        result.operation_failures = self._failed_writes + (1 if self._stopped else 0)
        result.details = {
            **phase_outcome(considered + assigned, self._reasons, budget_cut=budget_cut or more),
            "similarity_threshold": self._threshold,
            "bundles_written": self._written,
            "bundles_dropped": self._dropped,
            "members_added": self._added,
        }
        if self._stopped:
            result.details["stopped"] = self._stopped
        return result

    # ------------------------------------------------------------- repair

    async def _repair(self, budget: SleepBudget) -> tuple[int, bool]:
        """Rebuild or drop the partition's bundles that are no longer current.

        The stale bundles are read in one statement by predicate (no id list),
        however many bundles the partition holds. A bundle waiting for an
        embedding, or one that was current when the run began, is counted
        and left as it is, at no cost to the memory allowance.
        """
        rows = (
            await self.db.execute(
                _stale_bundles(self._user_id, self._context_id)
                .add_columns(waiting_for_embedding())
                .order_by(SleepTopicBundle.id)
            )
        ).all()
        stale: list[UUID] = []
        for bundle_id, waiting in rows:
            if waiting:
                self._count(REASON_EMBEDDING_PENDING)
            elif self._stale_at_start is not None and bundle_id not in self._stale_at_start:
                self._count(REASON_CHANGED_DURING_RUN)
            else:
                stale.append(bundle_id)
        considered = 0
        for index, bundle_id in enumerate(stale):
            if self._stopped:
                return considered, False
            if not budget.can_afford(memories=1):
                return considered, index < len(stale)
            budget.consume(memories=1)
            considered += 1
            await self._repair_one(bundle_id)
        return considered, False

    async def _repair_one(self, bundle_id: UUID) -> None:
        bundle = await self.db.get(SleepTopicBundle, bundle_id)
        if bundle is None:
            return
        seed = (
            await self.db.execute(
                select(Memory.id, Memory.summary).where(
                    Memory.id == bundle.seed_memory_id,
                    self._member_rule,
                    not_(embedding_failed_for_good()),
                )
            )
        ).one_or_none()
        if seed is None:
            await self._drop(bundle, CAUSE_SEED_GONE)
            return
        searched = await self._neighbours(seed.id, seed.summary)
        if searched is None:
            self._count(REASON_SEARCH_FAILED)
            return
        vector, hits = searched
        before = set(
            (
                await self.db.execute(
                    select(SleepTopicBundleMember.memory_id).where(
                        SleepTopicBundleMember.bundle_id == bundle_id
                    )
                )
            )
            .scalars()
            .all()
        )
        # The members already in the bundle are scored against the seed
        # directly (their stored vectors), not only through the search: the
        # search returns the seed's top neighbours before the eligibility and
        # other-bundle filters, and a member may have joined from its own
        # search, so a member still above the threshold need not be among them.
        direct = await self._member_scores(vector, [m for m in before if m != seed.id])
        if direct is None:
            self._count(REASON_SEARCH_FAILED)
            return
        # The members still above the threshold first, then new hits; a member
        # whose stored vector was found is decided by that score alone, one
        # with none (no point to read) only through the search.
        candidates = [
            *sorted(
                ((m, score) for m, score in direct.items() if score >= self._threshold),
                key=lambda item: -item[1],
            ),
            *((m, score) for m, score in hits if m not in direct),
        ]
        passing = await self._passing(candidates)
        # Read again after the eligibility read, right before the drop or the
        # rewrite: an embedding may have been queued since the bundles were
        # read, and a member not embedded fails the rule above, which would
        # leave the bundle as if the member were gone.
        if await self.db.scalar(
            select(waiting_for_embedding()).where(SleepTopicBundle.id == bundle_id)
        ):
            self._count(REASON_EMBEDDING_PENDING)
            return
        kept = [
            (memory_id, score)
            for memory_id, score in candidates
            if memory_id in passing and passing[memory_id] in (None, bundle_id)
        ][: TOPIC_MAX_MEMBERS - 1]
        if len(kept) + 1 < TOPIC_MIN_MEMBERS:
            await self._drop(bundle, CAUSE_TOO_FEW)
            return
        members = [(seed.id, 1.0), *kept]
        try:
            async with self.db.begin_nested():
                await self.db.execute(
                    delete(SleepTopicBundleMember).where(
                        SleepTopicBundleMember.bundle_id == bundle_id
                    )
                )
                await self._insert_members(bundle_id, members)
                await self.db.execute(
                    update(SleepTopicBundle)
                    .where(SleepTopicBundle.id == bundle_id)
                    .values(
                        member_count=len(members),
                        similarity_threshold=self._threshold,
                        report_id=self._report_id,
                        built_at=built_at_now(),
                    )
                )
                added = [memory_id for memory_id, _ in members if memory_id not in before]
                await self._reporter.add_action(
                    report_id=self._report_id,
                    phase=PHASE_NAME,
                    action_type=BUNDLE_WRITE,
                    memory_id=seed.id,
                    details={
                        "bundle_id": str(bundle_id),
                        "mode": MODE_REPAIR,
                        "added_member_ids": [str(m) for m in added],
                    },
                )
                await self.db.flush()
        except Exception as exc:  # noqa: BLE001 — one bundle never stops the phase
            self._write_failed("repair", bundle_id, exc)
            return
        self._written += 1
        self._added += len(added)

    async def _drop(self, bundle: SleepTopicBundle, cause: str) -> None:
        try:
            async with self.db.begin_nested():
                await self.db.execute(
                    delete(SleepTopicBundle).where(SleepTopicBundle.id == bundle.id)
                )
                await self._reporter.add_action(
                    report_id=self._report_id,
                    phase=PHASE_NAME,
                    action_type=BUNDLE_DROP,
                    memory_id=bundle.seed_memory_id,
                    details={"bundle_id": str(bundle.id), "cause": cause},
                )
                await self.db.flush()
        except Exception as exc:  # noqa: BLE001 — one bundle never stops the phase
            self._write_failed("drop", bundle.id, exc)
            return
        self._dropped += 1

    # ------------------------------------------------------------- assign

    async def _assign(self, budget: SleepBudget) -> tuple[int, bool]:
        """Bundle the unassigned rows from the stored sweep position."""
        allowance = budget.max_memories - budget.memories_used
        if self._stopped:
            # The repair hit an outage: the position stays where it is.
            self.coverage_outcome = None
            return 0, False
        if allowance <= 0:
            self.coverage_outcome = None
            return 0, True
        stmt = select(Memory.id, Memory.created_at, Memory.summary).where(
            self._eligible,
            ~select(SleepTopicBundleMember.memory_id)
            .where(SleepTopicBundleMember.memory_id == Memory.id)
            .exists(),
        )
        position = self._entry.position
        if position is not None:
            stmt = stmt.where(after_sweep_position(position))
        stmt = stmt.order_by(Memory.created_at.asc(), Memory.id.asc()).limit(allowance + 1)
        rows = list((await self.db.execute(stmt)).all())
        more = len(rows) > allowance
        rows = rows[:allowance]
        budget.consume(memories=len(rows))
        outcomes: dict[UUID, str] = dict.fromkeys((row.id for row in rows), FAILURE)
        self.coverage_outcome = BundleCoverage(
            keys=[(row.created_at, row.id) for row in rows], exhausted=not more, outcomes=outcomes
        )
        # What this run assigned so far: a row it put in a bundle is skipped.
        assigned: set[UUID] = set()
        failed: list[UUID] = []
        decided = 0
        for row in rows:
            if row.id in assigned:
                outcomes[row.id] = SETTLED
                continue
            searched = await self._neighbours(row.id, row.summary)
            if searched is None:
                # This row and the ones after it stay ``failure``: the
                # position holds before it and nothing more is searched.
                self._count(REASON_SEARCH_FAILED)
                break
            ok = await self._place(row.id, searched[1], assigned)
            if ok:
                decided += 1
                outcomes[row.id] = SETTLED
            else:
                failed.append(row.id)
        # A write that failed while another was decided moves on.
        for row_id in failed:
            outcomes[row_id] = PASSED if decided else FAILURE
        return len(rows), more

    async def _place(
        self, row_id: UUID, hits: list[tuple[UUID, float]], assigned: set[UUID]
    ) -> bool:
        """Join a bundle a hit seeds, start a new one, or do nothing. False: a write failed."""
        passing = await self._passing(hits)
        hits = [(memory_id, score) for memory_id, score in hits if memory_id in passing]
        seeds = await self._seeded_bundles([memory_id for memory_id, _ in hits])
        full = False
        for memory_id, score in hits:
            bundle = seeds.get(memory_id)
            if bundle is None:
                continue
            bundle_id, count = bundle
            if count >= TOPIC_MAX_MEMBERS:
                full = True
                continue
            if not await self._join(bundle_id, memory_id, row_id, score):
                return False
            assigned.add(row_id)
            return True
        free = [
            (memory_id, score)
            for memory_id, score in hits
            if passing[memory_id] is None and memory_id not in assigned
        ][: TOPIC_MAX_MEMBERS - 1]
        if len(free) + 1 >= TOPIC_MIN_MEMBERS:
            if not await self._new(row_id, free):
                return False
            assigned.add(row_id)
            assigned.update(memory_id for memory_id, _ in free)
            return True
        self._count(REASON_BUNDLE_FULL if full else REASON_NO_TOPIC)
        return True

    async def _join(self, bundle_id: UUID, seed_id: UUID, row_id: UUID, score: float) -> bool:
        try:
            async with self.db.begin_nested():
                # The report that wrote the bundle before this run: an undo of
                # this join gives it back, so that run can still be rolled back.
                previous = await self.db.scalar(
                    select(SleepTopicBundle.report_id).where(SleepTopicBundle.id == bundle_id)
                )
                await self._insert_members(bundle_id, [(row_id, score)])
                await self.db.execute(
                    update(SleepTopicBundle)
                    .where(SleepTopicBundle.id == bundle_id)
                    .values(
                        member_count=SleepTopicBundle.member_count + 1,
                        report_id=self._report_id,
                        built_at=built_at_now(),
                    )
                )
                await self._reporter.add_action(
                    report_id=self._report_id,
                    phase=PHASE_NAME,
                    action_type=BUNDLE_WRITE,
                    memory_id=seed_id,
                    details={
                        "bundle_id": str(bundle_id),
                        "mode": MODE_JOIN,
                        "added_member_ids": [str(row_id)],
                        "previous_report_id": str(previous) if previous else None,
                    },
                )
                await self.db.flush()
        except Exception as exc:  # noqa: BLE001 — one bundle never stops the phase
            self._write_failed("join", bundle_id, exc)
            return False
        self._written += 1
        self._added += 1
        return True

    async def _new(self, seed_id: UUID, hits: list[tuple[UUID, float]]) -> bool:
        members = [(seed_id, 1.0), *hits]
        bundle = SleepTopicBundle(
            workspace_id=UUID(self._workspace_id),
            context_id=UUID(self._context_id),
            seed_memory_id=seed_id,
            member_count=len(members),
            similarity_threshold=self._threshold,
            report_id=self._report_id,
            built_at=built_at_now(),
        )
        try:
            async with self.db.begin_nested():
                self.db.add(bundle)
                await self.db.flush()
                await self._insert_members(bundle.id, members)
                await self._reporter.add_action(
                    report_id=self._report_id,
                    phase=PHASE_NAME,
                    action_type=BUNDLE_WRITE,
                    memory_id=seed_id,
                    details={
                        "bundle_id": str(bundle.id),
                        "mode": MODE_NEW,
                        "added_member_ids": [str(m) for m, _ in members],
                    },
                )
                await self.db.flush()
        except Exception as exc:  # noqa: BLE001 — one bundle never stops the phase
            self._write_failed("new", None, exc)
            return False
        self._written += 1
        self._added += len(members)
        return True

    # ------------------------------------------------------------ helpers

    async def _neighbours(
        self, memory_id: UUID, summary: str
    ) -> tuple[list[float], list[tuple[UUID, float]]] | None:
        """The row's query vector and its neighbours above the threshold, best first.

        None: the embedding or the search failed; the phase stops
        (:meth:`_stop`).
        """
        step = "embed"
        try:
            vector, tokens = await self.embedding_service.embed_with_usage(
                summary,
                user_id=self._user_id,
                context_id=self._context_id,
                workspace_id=self._workspace_id,
            )
            self._embedding_calls_used += 1
            self._embedding_tokens_used += tokens
            step = "search"
            results = await search_memories_qdrant(
                user_id=self._user_id,
                query_vector=vector,
                workspace_id=self._workspace_id,
                context_id=self._context_id,
                limit=TOPIC_NEIGHBOR_LIMIT,
                filters={"score_threshold": self._threshold},
                collection_name=self.collection_name or "kagura_memories",
            )
        except Exception as exc:  # noqa: BLE001 — the row is retried next run
            logger.warning(
                "sleep_topic_bundle_search_failed",
                memory_id=str(memory_id),
                error_type=type(exc).__name__,
            )
            self._stop(step, exc)
            return None
        hits: list[tuple[UUID, float]] = []
        seen: set[UUID] = {memory_id}
        for hit in sorted(results, key=lambda h: -float(h["score"])):
            hit_id = UUID(str(hit["id"]))
            if hit_id in seen or float(hit["score"]) < self._threshold:
                continue
            seen.add(hit_id)
            hits.append((hit_id, float(hit["score"])))
        return vector, hits

    async def _member_scores(
        self, vector: list[float], memory_ids: list[UUID]
    ) -> dict[UUID, float] | None:
        """Each memory's similarity to ``vector``, from its stored dense vector.

        One read of the stored vectors (``retrieve_dense_vectors``, both
        backends) for the memories' summary points, scored by cosine, the
        search's own measure. A memory with no stored vector is absent.
        None: the read failed.
        """
        if not memory_ids:
            return {}
        points = {
            memory_id: str(point_id or memory_id)
            for memory_id, point_id in (
                await self.db.execute(
                    select(Memory.id, Memory.summary_embedding_id).where(Memory.id.in_(memory_ids))
                )
            ).all()
        }
        try:
            stored = await retrieve_dense_vectors(
                self.collection_name or "kagura_memories", list(points.values())
            )
        except Exception as exc:  # noqa: BLE001 — the bundle is retried next run
            logger.warning(
                "sleep_topic_bundle_vectors_unavailable",
                count=len(points),
                error_type=type(exc).__name__,
            )
            self._stop("search", exc)
            return None
        scores: dict[UUID, float] = {}
        for memory_id, point_id in points.items():
            other = stored.get(point_id)
            score = _cosine(vector, other) if other is not None else None
            if score is not None:
                scores[memory_id] = score
        return scores

    async def _passing(self, hits: list[tuple[UUID, float]]) -> dict[UUID, UUID | None]:
        """The hits that pass the eligibility rule, each with its bundle (or None)."""
        if not hits:
            return {}
        rows = (
            await self.db.execute(
                select(Memory.id, SleepTopicBundleMember.bundle_id)
                .outerjoin(SleepTopicBundleMember, SleepTopicBundleMember.memory_id == Memory.id)
                .where(Memory.id.in_([memory_id for memory_id, _ in hits]), self._eligible)
            )
        ).all()
        return dict(rows)

    async def _seeded_bundles(self, memory_ids: list[UUID]) -> dict[UUID, tuple[UUID, int]]:
        """Seed memory -> (its bundle, member count), for the seeds among ``memory_ids``.

        Only bundles current now (:func:`bundle_is_current`): a stale one,
        left this pass (``embedding_pending``, ``changed_during_run``) or
        waiting for the next repair, takes no row, since a memory sits in one
        bundle only and would never reach a served one.
        """
        if not memory_ids:
            return {}
        rows = (
            await self.db.execute(
                select(
                    SleepTopicBundle.seed_memory_id,
                    SleepTopicBundle.id,
                    SleepTopicBundle.member_count,
                ).where(
                    SleepTopicBundle.seed_memory_id.in_(memory_ids),
                    SleepTopicBundle.context_id == UUID(self._context_id),
                    bundle_is_current(),
                )
            )
        ).all()
        return {seed: (bundle_id, count) for seed, bundle_id, count in rows}

    async def _insert_members(self, bundle_id: UUID, members: list[tuple[UUID, float]]) -> None:
        """The member rows, with each memory's digest and superseded state now."""
        ids = [memory_id for memory_id, _ in members]
        state = {
            memory_id: (digest, bool(superseded))
            for memory_id, digest, superseded in (
                await self.db.execute(
                    select(
                        Memory.id,
                        Memory.embedded_text_digest,
                        superseded_clause(Memory.id),
                    ).where(Memory.id.in_(ids))
                )
            ).all()
        }
        for memory_id, score in members:
            digest, superseded = state[memory_id]
            self.db.add(
                SleepTopicBundleMember(
                    bundle_id=bundle_id,
                    memory_id=memory_id,
                    text_digest=digest,
                    was_superseded=superseded,
                    similarity=min(1.0, float(score)),
                )
            )
        await self.db.flush()

    def _stop(self, step: str, exc: Exception) -> None:
        """Stop searching for this run, naming the step as dedup does.

        ``refused``: a refusal never one row's own (the spend cap, a missing
        key or plan, ``_REFUSALS_NOT_ROW_SPECIFIC``). Otherwise the step that
        raised, ``embed`` or ``search``: a provider error does not say whether
        the row's text or the provider was at fault, so it stops too.
        """
        if self._stopped is None:
            self._stopped = "refused" if isinstance(exc, _REFUSALS_NOT_ROW_SPECIFIC) else step

    def _count(self, reason: str) -> None:
        self._count_many(reason, 1)

    def _count_many(self, reason: str, count: int) -> None:
        if count:
            self._reasons[reason] = self._reasons.get(reason, 0) + count

    async def _rows_without_digest(self) -> int:
        """The partition's rows that pass the rule, embedded with no text digest."""
        return int(
            await self.db.scalar(
                select(func.count())
                .select_from(Memory)
                .where(
                    self._member_rule,
                    Memory.embedding_status == "success",
                    Memory.embedded_text_digest.is_(None),
                )
            )
            or 0
        )

    def _write_failed(self, step: str, bundle_id: UUID | None, exc: Exception) -> None:
        self._failed_writes += 1
        self._count(REASON_WRITE_FAILED)
        logger.warning(
            "sleep_topic_bundle_write_failed",
            step=step,
            bundle_id=str(bundle_id) if bundle_id else None,
            error_type=type(exc).__name__,
        )


def _cosine(a: list[float], b: list[float]) -> float | None:
    """Cosine similarity of two dense vectors; None when it is undefined."""
    if len(a) != len(b) or not a:
        return None
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    if norm == 0.0:
        return None
    return sum(x * y for x, y in zip(a, b, strict=True)) / norm


async def undo_bundle_write(
    db: AsyncSession, action: Any, ctx: Any, summary: dict[str, Any]
) -> None:
    """Reverse one ``bundle_write`` action in ``rollback_sleep_run`` (#3245).

    Only while the bundle's ``report_id`` is this action's report (a later
    run's write stands) and its seed is the caller's. Mode ``new`` or
    ``repair``: the bundle is deleted (the phase repairs only a bundle that
    was not current when the run began, so a repaired bundle was not being
    served before the run). Mode ``join``: the members the action added are removed
    and ``member_count`` goes down by as many rows as were removed; with
    fewer than :data:`TOPIC_MIN_MEMBERS` member rows left the bundle is
    deleted. A bundle a join undo leaves standing gets back the
    ``report_id`` it had before the join (``previous_report_id``), so the
    run that wrote it before can still be rolled back after this one; it is
    cleared (NULL) when that report is gone or already rolled back. The
    run's own earlier actions on the bundle are undone after this one (the
    actions go newest first) and match on the restored id, since the join
    recorded this run's id when it followed one of them. No stored member
    list is restored, so no undo fails on a member hard-deleted since.
    Counters (``bundles_reverted``, ``bundles_kept``) are added only when
    used.
    """
    details = action.details or {}
    try:
        bundle_id = UUID(str(details.get("bundle_id")))
    except ValueError:
        summary["bundles_kept"] = summary.get("bundles_kept", 0) + 1
        return
    bundle = (
        await db.execute(
            select(SleepTopicBundle)
            .where(
                SleepTopicBundle.id == bundle_id,
                SleepTopicBundle.report_id == action.report_id,
                bundle_author_clause([ctx.user_id]),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if bundle is None:
        summary["bundles_kept"] = summary.get("bundles_kept", 0) + 1
        return
    if details.get("mode") == MODE_JOIN:
        added: list[UUID] = []
        for raw in details.get("added_member_ids") or []:
            try:
                added.append(UUID(str(raw)))
            except ValueError:
                continue
        added = [memory_id for memory_id in added if memory_id != bundle.seed_memory_id]
        removed = 0
        if added:
            deleted = await db.execute(
                delete(SleepTopicBundleMember).where(
                    SleepTopicBundleMember.bundle_id == bundle_id,
                    SleepTopicBundleMember.memory_id.in_(added),
                )
            )
            removed = int(getattr(deleted, "rowcount", 0) or 0)
        left = (
            await db.execute(
                select(func.count())
                .select_from(SleepTopicBundleMember)
                .where(SleepTopicBundleMember.bundle_id == bundle_id)
            )
        ).scalar_one()
        if left >= TOPIC_MIN_MEMBERS:
            values: dict[str, Any] = {"member_count": max(0, bundle.member_count - removed)}
            if "previous_report_id" in details:
                values["report_id"] = await _restorable_report(
                    db, details.get("previous_report_id")
                )
            await db.execute(
                update(SleepTopicBundle).where(SleepTopicBundle.id == bundle_id).values(**values)
            )
            summary["bundles_reverted"] = summary.get("bundles_reverted", 0) + 1
            return
    await db.execute(delete(SleepTopicBundle).where(SleepTopicBundle.id == bundle_id))
    summary["bundles_reverted"] = summary.get("bundles_reverted", 0) + 1


async def _restorable_report(db: AsyncSession, raw: Any) -> UUID | None:
    """``raw`` as a report id when that report exists and is not rolled back."""
    try:
        report_id = UUID(str(raw)) if raw else None
    except ValueError:
        return None
    if report_id is None:
        return None
    return await db.scalar(
        select(SleepReport.id).where(
            SleepReport.id == report_id, SleepReport.status != "rolled_back"
        )
    )
