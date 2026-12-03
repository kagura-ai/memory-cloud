"""Sleep Maintenance Phase 4: Consolidation.

Issue #103: Replace rule-based consolidation with LLM-augmented version.

Migrates logic from neural_tasks.py:consolidation_task:
- Rule pass: promotion by rule for clear-cut cases (no LLM needed); it always
  runs in full mode
- Borderline: the LLM judge decides promote/keep, only when
  ``sleep_consolidation_judge_enabled`` is on and a Sleep LLM is configured
  (#3021: off by default)
- Nothing is archived or deleted (#3021): a memory is kept until its owner or
  writer deletes it. The report keys ``rule_deleted``, ``llm_archived`` and
  ``llm_archive_guarded`` stay and read 0, so older reports and their readers
  keep parsing; ``rollback_sleep_run`` still restores the archives earlier
  versions made.

Backward compatibility:
- When sleep_enabled=false, the legacy consolidation_task runs instead
- When sleep_enabled=true, this phase replaces it entirely
"""

from __future__ import annotations

import os
import random
import string
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from neural.config import NeuralMemoryConfig
    from services.sleep.reporter import SleepReporter

from sqlalchemy.ext.asyncio import AsyncSession

from models.memory import (
    Memory,
    not_pinned_predicate,
    not_resource_owned_predicate,
    not_tool_triggered_predicate,
    not_turn_row_predicate,
)
from repositories.memory import MemoryRepository
from services.graph_service import GraphService
from services.llm_service import LLMService, billed_usage
from services.sleep.coverage import (
    BUDGET,
    FAILURE,
    PASSED,
    SETTLED,
    JudgeCoverage,
    LaneEntry,
    rotate,
    sweep_key,
)
from services.sleep.judge_lane import judge_platform_only
from services.sleep.prompts import (
    CONSOLIDATION_JUDGE_SYSTEM,
    CONSOLIDATION_JUDGE_USER,
    wrap_untrusted_content,
)
from services.sleep.reporter import (
    LLMCallBreakdown,
    LLMSpendTracker,
    PhaseResult,
    SleepBudget,
    accumulate_llm_response,
    phase_outcome,
)
from utils.datetime import utcnow
from utils.logger import get_logger

logger = get_logger(__name__)

# Batch size for LLM consolidation judgment
BATCH_SIZE = 5

# === Issue #1049: adoption-based consolidation thresholds (single source of truth) ===
# The promotion gate reads ``reference_count`` — the #1046 *adoption* signal,
# bumped only by a deliberate ``reference()`` — instead of the surfacing-inflated
# ``access_count`` (every recall top-k return + explore spread bumped that).
# Adoption is far sparser, so the old surfacing thresholds (access_count >= 3 /
# >= 5 / >= 1) are re-tuned DOWN to the adoption scale.
# Tests import these names directly (contract, not a copied literal).
ADOPTION_PROMOTE_MIN = 2  # adoption alone, importance-agnostic (was access_count >= 5)
ADOPTION_PROMOTE_WITH_IMPORTANCE = 1  # adoption + importance floor (was access_count >= 3)
PROMOTE_IMPORTANCE_FLOOR = 0.5
PROMOTE_HIGH_IMPORTANCE = 0.8
PROMOTE_HIGH_IMPORTANCE_MIN_AGE_DAYS = 3
AGED_PROMOTE_MIN_AGE_DAYS = 30
AGED_PROMOTE_ADOPTION_MIN = 1  # aged + any adoption (was access_count >= 1)


@dataclass(frozen=True)
class _NeuralThresholds:
    """Graph-metric promotion thresholds, read once per run from the env."""

    centrality: float
    hub: int
    weight: float


@dataclass
class _ConsolidationTally:
    """Per-run outcome counters, split by which pass decided (#1456).

    Rule-path and LLM-path totals are reported separately in ``result.details``
    — collapsing them would hide whether the judge is doing anything the rules
    were not already doing.
    """

    promoted: int = 0
    llm_promoted: int = 0
    # #3019: borderline memories the judge never saw because the phase's LLM
    # calls ran out (0 when the pass finished or did not run).
    llm_unjudged: int = 0
    # #3019: borderline memories in a batch the judge answered without
    # promoting them, and in a batch whose call failed.
    llm_kept: int = 0
    llm_failed: int = 0


class ConsolidationPhase(LLMSpendTracker):
    """Consolidate working memories with optional LLM judgment."""

    def __init__(
        self,
        db: AsyncSession,
        llm_service: LLMService,
        collection_name: str | None = None,
        *,
        coverage: LaneEntry | None = None,
    ):
        self.db = db
        self.llm_service = llm_service
        self.memory_repo = MemoryRepository(db)
        self.collection_name = collection_name or "kagura_memories"
        # #3019: where the judge stopped last run (None: a first run), and the
        # rows it saw this run with their outcomes, which the orchestrator turns
        # into the next position. None when the judge did not run.
        self._judge_entry = coverage or LaneEntry()
        self.coverage_outcome: JudgeCoverage | None = None
        self._judge_marks: dict[UUID, str] = {}
        # #1183: judge-failure counter (init here so the LLM judge helper can
        # be unit-tested without execute()).
        self._llm_failures: int = 0
        # #1233: token/breakdown accumulators too — same rationale (the
        # dedup phase established the pattern in #475).
        self._tokens_used: int = 0
        self._llm_breakdown: LLMCallBreakdown | None = None
        # #3019: promotions the statement skipped (a row promoted, forgotten
        # or pinned since the fetch; see _promote_and_record).
        self._promotion_skipped: int = 0

    @staticmethod
    def _should_promote(
        memory: Memory,
        age_days: int,
        neural_metrics: dict | None,
        thresholds: _NeuralThresholds,
    ) -> bool:
        """Rule-based promotion verdict, gated on ADOPTION (#1049).

        ``reference_count`` (adoption) replaces the surfacing-inflated
        ``access_count``; the thresholds are the module constants, re-tuned for
        the sparser adoption scale. Neural-metric criteria are unchanged.
        Importance-only promotion (high importance + aged) is access-agnostic
        and stays as-is.
        """
        adoption = memory.reference_count or 0
        return bool(
            (
                adoption >= ADOPTION_PROMOTE_WITH_IMPORTANCE
                and memory.importance >= PROMOTE_IMPORTANCE_FLOOR
            )
            or (adoption >= ADOPTION_PROMOTE_MIN)
            or (
                memory.importance >= PROMOTE_HIGH_IMPORTANCE
                and age_days >= PROMOTE_HIGH_IMPORTANCE_MIN_AGE_DAYS
            )
            or (age_days >= AGED_PROMOTE_MIN_AGE_DAYS and adoption >= AGED_PROMOTE_ADOPTION_MIN)
            or (neural_metrics and neural_metrics["centrality"] >= thresholds.centrality)
            or (neural_metrics and neural_metrics["edge_count"] >= thresholds.hub)
            or (neural_metrics and neural_metrics["avg_edge_weight"] >= thresholds.weight)
        )

    async def _rule_pass(
        self,
        working: list[Memory],
        *,
        graph_service: GraphService,
        has_graph: bool,
        thresholds: _NeuralThresholds,
        result: PhaseResult,
        tally: _ConsolidationTally,
        reporter: SleepReporter | None,
        report_id: UUID | None,
    ) -> list[Memory]:
        """Deterministic triage of every working memory (#1456 extract).

        Promote by rule, or defer. Nothing is archived (#3021): a memory the
        rules do not promote stays working and is borderline.

        Returns:
            The memories that matched no rule — the LLM pass adjudicates
            these, and only these, when the judge is on.
        """
        borderline: list[Memory] = []
        # #1985: promotions are collected and written in one id-ordered
        # statement after the loop, so this transaction cannot lock rows in an
        # order opposite to a concurrent recall's access-stat write.
        to_promote: dict[UUID, tuple[Memory, int]] = {}
        for memory in working:
            age_days = (utcnow() - memory.created_at).days

            neural_metrics = None
            if has_graph:
                neural_metrics = await graph_service.get_node_metrics(str(memory.id))

            if self._should_promote(memory, age_days, neural_metrics, thresholds):
                to_promote[memory.id] = (memory, age_days)
            else:
                borderline.append(memory)
        tally.promoted += await self._promote_and_record(
            to_promote, "rule", result=result, reporter=reporter, report_id=report_id
        )
        return borderline

    async def _promote_and_record(
        self,
        to_promote: dict[UUID, tuple[Memory, int]],
        reason: str,
        *,
        result: PhaseResult,
        reporter: SleepReporter | None,
        report_id: UUID | None,
    ) -> int:
        """Promote the collected memories in one id-ordered statement (#1985).

        Records a ``promote`` action for each id the statement actually
        promoted. A row promoted or forgotten since the candidate
        fetch is skipped by the statement and recorded as nothing.

        Args:
            to_promote: Memory id → (memory as read, age in days).
            reason: ``rule`` or ``llm``.
            result: Phase result whose ``changed_memory_ids`` gains the ids.
            reporter: Sleep reporter, or None.
            report_id: Sleep report id, or None.

        Returns:
            How many memories were promoted.
        """
        if not to_promote:
            return 0
        promoted = await self.memory_repo.bulk_promote_to_persistent(list(to_promote))
        self._promotion_skipped += len(to_promote) - len(promoted)  # #3019
        for memory_id in promoted:
            memory, age_days = to_promote[memory_id]
            result.changed_memory_ids.add(memory_id)
            await self._record_action(
                reporter,
                report_id,
                "promote",
                memory_id,
                reason,
                memory.importance,
                memory.access_count,
                age_days,
                memory.reference_count or 0,
            )
        return len(promoted)

    async def _llm_pass(
        self,
        borderline: list[Memory],
        *,
        config: NeuralMemoryConfig,
        user_id: str,
        workspace_id: str | None,
        context_id: str | None,
        budget: SleepBudget,
        result: PhaseResult,
        tally: _ConsolidationTally,
        reporter: SleepReporter | None,
        report_id: UUID | None,
    ) -> None:
        """Adjudicate the deferred memories in LLM batches (#1456 extract).

        The judge answers promote or keep; a kept memory stays working. When
        the phase's LLM calls run out, the rest is left unjudged and counted
        in ``tally.llm_unjudged`` (#3019). ``_judge_marks`` records, per row,
        whether its batch was answered, failed or not reached.
        """
        self._judge_marks = {}
        for batch_start in range(0, len(borderline), BATCH_SIZE):
            if not budget.can_afford(llm_calls=1):
                self._judge_marks.update(
                    dict.fromkeys((m.id for m in borderline[batch_start:]), BUDGET)
                )
                tally.llm_unjudged = len(borderline) - batch_start
                logger.info(
                    "consolidation_llm_pass_cut_for_budget",
                    unjudged=tally.llm_unjudged,
                    borderline=len(borderline),
                )
                break

            batch = borderline[batch_start : batch_start + BATCH_SIZE]
            failures_before = self._llm_failures
            decisions = await self._llm_judge_batch(
                batch, user_id, context_id, workspace_id, budget, config
            )
            if self._llm_failures > failures_before:
                tally.llm_failed += len(batch)
                self._judge_marks.update(dict.fromkeys((m.id for m in batch), FAILURE))
            else:
                tally.llm_kept += sum(1 for m in batch if decisions.get(m.id) != "promote")
                self._judge_marks.update(dict.fromkeys((m.id for m in batch), SETTLED))

            batch_map = {m.id: m for m in batch}
            to_promote: dict[UUID, tuple[Memory, int]] = {}
            for memory_id, action in decisions.items():
                mem = batch_map.get(memory_id)
                if not mem:
                    logger.warning(
                        "consolidation_llm_unknown_memory",
                        memory_id=str(memory_id),
                    )
                    continue
                if action == "promote":
                    to_promote[memory_id] = (mem, (utcnow() - mem.created_at).days)
            # #1985: one id-ordered promotion per batch (see _rule_pass).
            tally.llm_promoted += await self._promote_and_record(
                to_promote, "llm", result=result, reporter=reporter, report_id=report_id
            )

    async def execute(
        self,
        config: NeuralMemoryConfig,
        user_id: str,
        workspace_id: str | None,
        context_id: str | None,
        budget: SleepBudget,
        *,
        reporter: SleepReporter | None = None,
        report_id: UUID | None = None,
    ) -> PhaseResult:
        """Run consolidation phase."""
        # #2015 D5: promotions change the scope only, never the content.
        result = PhaseResult(phase_name="consolidation", content_changed_memory_ids=set())
        llm_calls_before = budget.llm_calls_used
        self._tokens_used = 0
        # #1183: judge calls that raised (feeds run-status grading).
        self._llm_failures = 0
        # #471: per-(provider, model) accumulator (lazy-init).
        self._llm_breakdown: LLMCallBreakdown | None = None
        self._promotion_skipped = 0
        self.coverage_outcome = None

        # Fetch working memories
        working = await self._fetch_working_memories(user_id, workspace_id, context_id)
        if not working:
            result.details = {"message": "no_working_memories", **phase_outcome(0)}
            return result

        # Get neural metrics
        graph_service = GraphService(user_id, self.db, workspace_id, context_id)
        graph_stats = await graph_service.stats()
        has_graph = graph_stats["total_edges"] > 0

        # Thresholds from env (same as legacy consolidation_task)
        centrality_threshold = float(os.getenv("NEURAL_CENTRALITY_THRESHOLD", "0.7"))
        hub_threshold = int(os.getenv("NEURAL_HUB_NODE_THRESHOLD", "5"))
        weight_threshold = float(os.getenv("NEURAL_EDGE_WEIGHT_THRESHOLD", "0.8"))

        tally = _ConsolidationTally()
        thresholds = _NeuralThresholds(
            centrality=centrality_threshold, hub=hub_threshold, weight=weight_threshold
        )

        borderline = await self._rule_pass(
            working,
            graph_service=graph_service,
            has_graph=has_graph,
            thresholds=thresholds,
            result=result,
            tally=tally,
            reporter=reporter,
            report_id=report_id,
        )

        # #3021: the judge runs only when switched on and a Sleep LLM is set.
        llm_enabled = bool(config.sleep_consolidation_judge_enabled) and (
            config.sleep_llm_provider != ""
        )
        if borderline and llm_enabled:
            # #3019: the judge continues where it stopped: the borderline rows
            # in (created_at, id) order, from after its position, wrapping.
            # Promotion rules are unchanged; only the order the judge sees
            # them in is.
            borderline = rotate(borderline, self._judge_entry.position)
            self.coverage_outcome = JudgeCoverage(
                keys=[sweep_key(m) for m in borderline],
                outcomes=dict.fromkeys((m.id for m in borderline), FAILURE),
            )
            await self._llm_pass(
                borderline,
                config=config,
                user_id=user_id,
                workspace_id=workspace_id,
                context_id=context_id,
                budget=budget,
                result=result,
                tally=tally,
                reporter=reporter,
                report_id=report_id,
            )
            # A failed batch's rows pass when another batch answered in this
            # run (the failure was theirs); with none answered they hold the
            # position (an outage).
            answered = SETTLED in self._judge_marks.values()
            self.coverage_outcome.outcomes = {
                mid: (PASSED if answered else FAILURE) if mark == FAILURE else mark
                for mid, mark in self._judge_marks.items()
            }

        result.memories_processed = len(working)
        result.llm_calls_used = budget.llm_calls_used - llm_calls_before
        self.record_spend(result)  # tokens, #1183 failures, #471 breakdown
        result.details = {
            "working_count": len(working),
            "rule_promoted": tally.promoted,
            # #3021: nothing is archived any more; the keys stay at 0 so older
            # reports and their readers keep one shape.
            "rule_deleted": 0,
            "borderline": len(borderline),
            "llm_promoted": tally.llm_promoted,
            # #3019: the judge's pass stopped because the phase's LLM calls ran
            # out; the rule pass ran in full either way.
            "llm_pass_cut_for_budget": tally.llm_unjudged > 0,
            "llm_unjudged": tally.llm_unjudged,
            "llm_archived": 0,
            "llm_archive_guarded": 0,
            "llm_call_failures": self._llm_failures,  # #1183
            **phase_outcome(
                len(working),
                {
                    "judge_off": 0 if llm_enabled else len(borderline),
                    "kept_by_judge": tally.llm_kept,
                    "judge_failed": tally.llm_failed,
                    "not_judged_budget": tally.llm_unjudged,
                    "changed_since_fetch": self._promotion_skipped,
                },
                budget_cut=tally.llm_unjudged > 0,
            ),
        }

        logger.info(
            "consolidation_completed",
            working=len(working),
            promoted=tally.promoted + tally.llm_promoted,
        )

        return result

    @staticmethod
    async def _record_action(
        reporter: SleepReporter | None,
        report_id: UUID | None,
        action_type: str,
        memory_id: UUID,
        reason: str,
        importance: float,
        access_count: int,
        age_days: int,
        reference_count: int = 0,
        mode: str | None = None,
    ) -> None:
        """Record a consolidation action if reporter is available.

        #1520: ``mode="tombstone"`` marked the archive actions earlier versions
        recorded, so ``rollback_sleep_run`` can tell a restorable tombstone from
        a legacy hard delete (no mode key). This phase records promotions only.

        Issue #1049: records ``reference_count`` (the adoption signal the gate now
        keys on) alongside ``access_count`` (surfacing, kept for comparison) so
        operators can tune thresholds against the actual signal.
        """
        if reporter and report_id:
            await reporter.add_action(
                report_id=report_id,
                phase="consolidation",
                action_type=action_type,
                memory_id=memory_id,
                details={
                    "reason": reason,
                    "importance": importance,
                    "access_count": access_count,
                    "reference_count": reference_count,
                    "age_days": age_days,
                    **({"mode": mode} if mode else {}),
                },
            )

    async def _fetch_working_memories(
        self,
        user_id: str,
        workspace_id: str | None,
        context_id: str | None,
    ) -> list[Memory]:
        """Fetch working-scope memories with workspace/context isolation."""
        from sqlalchemy import select

        stmt = select(Memory).where(
            Memory.user_id == user_id,
            Memory.scope == "working",
            Memory.deleted_at.is_(None),
            # #1523: a pinned row can be working-scope (a rollback that demoted
            # it before this rule, or a pin set on a working row). Automated
            # passes leave it alone — same exemption dedup applies.
            not_pinned_predicate(),
            # Tool guardrails: same exemption, the guardrail lane.
            not_tool_triggered_predicate(),
            # #2996: the source owns a resource-indexed row's lifecycle. The
            # indexer writes its rows persistent; this also covers one still
            # working (written before f62, or a rollback undid an earlier
            # promotion of it).
            not_resource_owned_predicate(),
            # #3091: a stored conversation turn keeps its scope; its own
            # retention decides its lifecycle.
            not_turn_row_predicate(),
        )
        if workspace_id:
            stmt = stmt.where(Memory.workspace_id == UUID(workspace_id))
        if context_id:
            stmt = stmt.where(Memory.context_id == UUID(context_id))

        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def _llm_judge_batch(
        self,
        batch: list[Memory],
        user_id: str,
        context_id: str | None,
        workspace_id: str | None,
        budget: SleepBudget,
        config: NeuralMemoryConfig,
    ) -> dict[UUID, str]:
        """Use LLM to judge borderline working memories.

        Returns {memory_id: "promote"|"keep"} — "archive" is not offered
        (#1233; nothing is archived since #3021).
        """
        labels = list(string.ascii_uppercase[: len(batch)])
        label_to_id = dict(zip(labels, [m.id for m in batch], strict=True))

        items = list(zip(labels, batch, strict=True))
        random.shuffle(items)

        # The summary is untrusted (issue #919) — wrap it so an embedded
        # instruction cannot steer the consolidation (promote/keep) judgment.
        memory_lines = []
        for label, mem in items:
            age_days = (utcnow() - mem.created_at).days
            memory_lines.append(
                f"[{label}] type={mem.type}, importance={mem.importance:.2f}, "
                f"access_count={mem.access_count}, age_days={age_days}, scope={mem.scope}\n"
                f"    summary:\n{wrap_untrusted_content(mem.summary)}"
            )

        prompt = CONSOLIDATION_JUDGE_USER.format(memories="\n".join(memory_lines))

        try:
            llm_resp = await self.llm_service.complete_json(
                user_id=user_id,
                prompt=prompt,
                system_prompt=CONSOLIDATION_JUDGE_SYSTEM,
                context_id=context_id,
                workspace_id=workspace_id,
                model=config.sleep_llm_model,
                provider=config.sleep_llm_provider,
                platform_only=judge_platform_only(config),  # #1569
            )
            budget.consume(llm_calls=1)
            self._tokens_used += llm_resp.total_tokens
            self._llm_breakdown = accumulate_llm_response(self._llm_breakdown, llm_resp)
        except Exception as e:
            self._llm_failures += 1  # #1183
            logger.warning("consolidation_llm_failed", error=str(e))
            if (usage := billed_usage(e)) is not None:
                # #2038: the failed call still spent these tokens — count them in the
                # run's totals and budget, but not as a successful call.
                budget.consume(llm_calls=1)
                self._tokens_used += usage.total_tokens
                self._llm_breakdown = accumulate_llm_response(
                    self._llm_breakdown, usage, count_call=False
                )
            return {}

        # Parse with label validation. #1233: "archive" is no longer offered,
        # so it is rejected here like any other invalid action (#3021: this
        # phase archives nothing).
        decisions: dict[UUID, str] = {}
        for item in llm_resp.parsed.get("decisions", []):
            label = item.get("label")
            action = item.get("action")
            if label not in label_to_id:
                continue
            if action not in ("promote", "keep"):
                # #1233 review: "archive" is retired, but a judge that still
                # emits it signals schema drift (model change, stale
                # provider-side prompt cache) — surface it, or llm_promoted
                # quietly collapses with nothing tying it to the cause.
                if action == "archive":
                    logger.info(
                        "consolidation_judge_returned_retired_action",
                        action=action,
                        label=str(label),
                    )
                continue
            decisions[label_to_id[label]] = action

        return decisions
