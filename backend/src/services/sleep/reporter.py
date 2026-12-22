"""Sleep Maintenance Phase 6: Report.

Issue #101: Tracks sleep maintenance execution in sleep_reports table.
Issue #471: Per-(provider, model) cost-grade breakdown via the
``LLMCallBreakdown`` dataclass and ``embedding_*`` fields, persisted to
``sleep_report_llm_usage`` / ``sleep_reports`` by ``complete_report()``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from models.sleep import (
    SLEEP_REPORT_PAID_BY_VALUES,
    SLEEP_REPORT_SOURCES,
    SleepAction,
    SleepReport,
    SleepReportLLMUsage,
)
from utils.datetime import utcnow
from utils.logger import get_logger

if TYPE_CHECKING:
    from services.embedding_service import EmbeddingService

logger = get_logger(__name__)


@dataclass
class LLMCallBreakdown:
    """Per-(provider, model) token usage from one or more LLM calls (#471).

    Phases append one entry per (provider, model) actually used during the
    phase. With today's single-model architecture (every phase reads
    ``config.sleep_llm_model``), each phase produces exactly one entry,
    and a typical sleep run produces 4 entries (one per LLM-using phase).
    The schema and reporter are designed to scale to per-call multi-model
    use without changing the call-site contract.

    ``tokenizer_version`` is audit-only — never used as a price-lookup
    key. See ``models/llm_pricing.py`` and #471 design references.
    """

    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    calls: int = 0
    tokenizer_version: str | None = None
    # #2060: Anthropic cache-creation tokens, billed at their own (premium)
    # rate. Written to ``sleep_report_llm_usage.cache_write_tokens``, which
    # the cost aggregation prices; other providers leave it at 0.
    cache_write_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        """Reconstruct ``prompt_tokens + completion_tokens`` for the back-compat roll-up.

        ``input_tokens`` here is the *standard-rate* portion
        (``prompt_tokens - cached_input_tokens``) — see ``LLMResponse``
        docstring. Adding the three back together rebuilds
        ``prompt_tokens + completion_tokens``, which is what the
        pre-#471 ``sleep_reports.llm_tokens_used`` column carried. This
        is intentionally NOT a sum of "independent token classes" —
        ``cached_input_tokens`` is a sub-component of ``prompt_tokens``,
        not an additional axis. Use the per-class fields directly when
        computing cost.

        ``cache_write_tokens`` (#2060) is added too: ``LLMResponse.total_tokens``
        already counts Anthropic's cache-creation tokens, so leaving them out
        here would make the breakdown disagree with ``tokens_used``.
        """
        return (
            self.input_tokens
            + self.output_tokens
            + self.cached_input_tokens
            + self.cache_write_tokens
        )

    def add_call(
        self,
        *,
        input_tokens: int,
        output_tokens: int,
        cached_input_tokens: int,
        cache_write_tokens: int = 0,
        count_call: bool = True,
    ) -> None:
        """Accumulate one LLM call's tokens into this breakdown.

        Used by phases that make multiple LLM calls against the same
        (provider, model) within a single phase (e.g. edge_discovery
        running N batches of pair judgments).

        ``count_call=False`` (#2038) adds the tokens of a call that failed
        after spending them without counting the call: ``calls`` stays the
        number of successful calls, which run-status grading relies on.
        """
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.cached_input_tokens += cached_input_tokens
        self.cache_write_tokens += cache_write_tokens
        if count_call:
            self.calls += 1


def accumulate_llm_response(
    breakdown: LLMCallBreakdown | None,
    resp,  # services.llm_service.LLMResponse — late-bound to avoid import cycle
    *,
    count_call: bool = True,
) -> LLMCallBreakdown:
    """Lazy-init + add_call combined for the four sleep phases (#471).

    Phases all share the same single-(provider, model) accumulation
    pattern — null-check, construct on first call, add tokens. Wrapping
    that in a helper means a future field rename on ``LLMResponse``
    only needs to be applied here, not in four phase files.

    ``count_call=False`` (#2038) is for the usage a failed call carries on
    ``LLMServiceError.usage``: its tokens count, the call does not.
    """
    if breakdown is None:
        breakdown = LLMCallBreakdown(
            provider=resp.provider,
            model=resp.model,
            tokenizer_version=resp.tokenizer_version,
        )
    breakdown.add_call(
        input_tokens=resp.input_tokens,
        output_tokens=resp.output_tokens,
        cached_input_tokens=resp.cached_input_tokens,
        cache_write_tokens=resp.cache_write_tokens,
        count_call=count_call,
    )
    return breakdown


def judge_tally(phase_results: Iterable[PhaseResult]) -> tuple[int, int]:
    """The run's judge calls so far: ``(failures, successes)`` (#3245).

    Failures are the calls that raised (``llm_call_failures``); successes the
    calls counted in the breakdowns. ``judge_total_failure`` is built on it,
    and the lane-select phase adds its own calls to it before it writes.
    """
    results = list(phase_results)
    failures = sum(r.llm_call_failures for r in results)
    successes = sum(b.calls for r in results for b in r.llm_breakdown)
    return failures, successes


def judge_total_failure(phase_results: Iterable[PhaseResult]) -> bool:
    """Judge calls were attempted in the run and every one of them raised (#1183).

    The condition that grades a run ``failed`` (``complete_report``), which
    ``rollback_sleep_run`` does not take. The tallies are run-wide. The
    orchestrator reads it before the supersede-apply phase (#3020) and the
    topic bundle phase (#3245): both make no LLM call and run after every
    phase that does, so the grade is already decided.
    """
    failures, successes = judge_tally(phase_results)
    return failures > 0 and successes == 0


def phase_outcome(
    considered: int,
    reasons: Mapping[str, int] | None = None,
    *,
    budget_cut: bool = False,
) -> dict[str, Any]:
    """The three keys every Sleep phase's ``details`` carries when it ran (#3019).

    Args:
        considered: What the phase looked at (memories, edges, tombstones or
            observations, depending on the phase).
        reasons: Count per reason for doing nothing. Zero counts are dropped,
            so ``{}`` means nothing was left undone. The counts are not a
            partition of ``considered``: their units differ per reason.
        budget_cut: The phase stopped early because its budget ran out, with
            work left.

    Returns:
        ``candidates_considered``, ``no_action_reasons`` and ``budget_cut``.
    """
    return {
        "candidates_considered": int(considered),
        "no_action_reasons": {key: int(count) for key, count in (reasons or {}).items() if count},
        "budget_cut": bool(budget_cut),
    }


@dataclass
class PhaseResult:
    """Result from a single sleep phase execution.

    Used by all phases to report back to the orchestrator.

    Issue #471 added the per-(provider, model) ``llm_breakdown`` list and
    the ``embedding_*`` cost-grade fields. The legacy scalar counters
    (``llm_calls_used`` / ``tokens_used`` / ``embedding_calls_used``)
    remain the source of the back-compat roll-up columns on
    ``sleep_reports``; reporter writes both. New code should consume
    ``llm_breakdown`` directly for cost computation.
    """

    phase_name: str
    success: bool = True
    skipped: bool = False
    skip_reason: str | None = None
    error: str | None = None
    llm_calls_used: int = 0
    tokens_used: int = 0
    embedding_calls_used: int = 0
    memories_processed: int = 0
    changed_memory_ids: set[UUID] = field(default_factory=set)
    # #2015 D5: which of ``changed_memory_ids`` had their CONTENT changed (the
    # Sleep reindex re-embeds only their content chunks; the others get their
    # chunk payload synced). None = the phase did not classify: all of its
    # changed ids count as content-changed, so a phase that forgets to report
    # costs an extra embed, never a stale chunk. A phase that sets it must put
    # every content change in it — an id left out keeps its old chunk text.
    content_changed_memory_ids: set[UUID] | None = None
    details: dict | None = None
    # #1183: judge-LLM calls that raised (complete_json failed). First-class so
    # the reporter can grade the RUN (completed/degraded/failed) without
    # spelunking per-phase details dicts. Counts failures only — successful
    # calls are ``sum(b.calls for b in llm_breakdown)`` (breakdown accumulates
    # inside the try block, after the response parsed; a failed call's spent
    # tokens are added with ``count_call=False``, #2038).
    llm_call_failures: int = 0
    # #3036: items of a phase that failed while the phase itself succeeded
    # (the reindex's failed memories when some were reindexed), out of
    # ``memories_processed``. Grades the run 'degraded' and leaves ``error``
    # None (a phase with an error reads as failed); a phase whose every item
    # failed reports success=False.
    operation_failures: int = 0
    # #471: cost-grade fields.
    llm_breakdown: list[LLMCallBreakdown] = field(default_factory=list)
    embedding_provider: str | None = None
    embedding_model: str | None = None
    embedding_tokens: int = 0


class LLMSpendTracker:
    """The LLM spend a Sleep phase accumulates while it runs (#2060).

    The four LLM phases add every judge call's tokens here as they go. The
    class-level defaults make the accumulators readable before ``execute()``
    resets them, so ``record_spend`` works on a phase that raised early.

    ``SleepOrchestrator._run_phase`` calls ``record_spend`` on a phase that
    raised: the savepoint discards the phase's DB work, but the provider has
    already billed the tokens, so they still go into the run's totals and
    ``sleep_report_llm_usage`` rows.
    """

    _tokens_used: int = 0
    _llm_failures: int = 0
    _llm_breakdown: LLMCallBreakdown | None = None

    def record_spend(self, result: PhaseResult) -> None:
        """Copy the accumulated LLM spend onto ``result``.

        ``llm_calls_used`` is left to the caller: it is the phase's share of
        the shared ``SleepBudget``, which only the caller can measure.
        """
        result.tokens_used = self._tokens_used
        result.llm_call_failures = self._llm_failures  # #1183
        # #471: attach the per-(provider, model) breakdown for the child-row write.
        if self._llm_breakdown is not None:
            result.llm_breakdown = [self._llm_breakdown]


class EmbeddingSpendTracker(LLMSpendTracker):
    """``LLMSpendTracker`` for a phase that also embeds (#475, #2060).

    edge_discovery and dedup_merge embed memories for their candidate search;
    ``record_spend`` reports that usage alongside the LLM spend.
    """

    _embedding_calls_used: int = 0
    _embedding_tokens_used: int = 0
    embedding_service: EmbeddingService

    def record_spend(self, result: PhaseResult) -> None:
        """Copy the LLM spend and the embedding usage onto ``result``."""
        super().record_spend(result)
        # #475: surface embedding usage; skip identity when no calls
        # happened so no-memory early-returns don't fabricate it.
        result.embedding_calls_used = self._embedding_calls_used
        result.embedding_tokens = self._embedding_tokens_used
        if self._embedding_calls_used > 0:
            result.embedding_provider = self.embedding_service.provider
            result.embedding_model = self.embedding_service.model


@dataclass
class SleepBudget:
    """Tracks the LLM call and memory processing budget of one phase.

    #3019: each phase of a run gets its own (``SleepBudgetPlan.for_phase``),
    so one phase cannot use up another's. Phases check can_afford() before
    each LLM batch call.
    """

    max_llm_calls: int = 50
    max_memories: int = 200
    llm_calls_used: int = 0
    memories_used: int = 0

    def can_afford(self, llm_calls: int = 0, memories: int = 0) -> bool:
        """Check if budget allows the requested operation."""
        return (
            self.llm_calls_used + llm_calls <= self.max_llm_calls
            and self.memories_used + memories <= self.max_memories
        )

    def consume(self, llm_calls: int = 0, memories: int = 0) -> None:
        """Record resource consumption."""
        self.llm_calls_used += llm_calls
        self.memories_used += memories

    @property
    def exhausted(self) -> bool:
        """Check if budget is fully exhausted."""
        return self.llm_calls_used >= self.max_llm_calls or self.memories_used >= self.max_memories


class SleepBudgetPlan:
    """The per-phase budgets of one Sleep run (#3019).

    Every phase gets the full memory allowance (``max_memories``). The run's
    LLM calls (``max_llm_calls``) are shared among ``llm_phases`` — the
    enabled phases of this run that call a model, in run order — in equal
    shares (the remainder of the division goes to the earliest phases, one
    call each), and the calls a phase leaves unused roll forward to the next
    of them. The run never spends more than ``max_llm_calls``. A phase that
    calls no model gets no LLM calls and is never gated on them.
    """

    def __init__(self, max_llm_calls: int, max_memories: int, llm_phases: list[str]) -> None:
        self.max_llm_calls = max_llm_calls
        self.max_memories = max_memories
        self.llm_phases = tuple(llm_phases)
        base, extra = divmod(max_llm_calls, len(self.llm_phases)) if self.llm_phases else (0, 0)
        self._shares = {
            name: base + (1 if index < extra else 0) for index, name in enumerate(self.llm_phases)
        }
        self._carry = 0

    def calls_model(self, phase_name: str) -> bool:
        """Whether ``phase_name`` is one of this run's LLM phases."""
        return phase_name in self._shares

    def for_phase(self, phase_name: str) -> SleepBudget:
        """A fresh budget for ``phase_name``: its LLM share plus the carry."""
        calls = 0
        if phase_name in self._shares:
            calls, self._carry = self._shares[phase_name] + self._carry, 0
        return SleepBudget(max_llm_calls=calls, max_memories=self.max_memories)

    def settle(self, phase_name: str, budget: SleepBudget) -> None:
        """Roll the calls ``phase_name`` left unused forward to the next LLM phase."""
        if phase_name in self._shares:
            self._carry += max(0, budget.max_llm_calls - budget.llm_calls_used)


class SleepReporter:
    """Manages sleep_reports and sleep_actions lifecycle."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create_report(
        self,
        user_id: str,
        workspace_id: str | None = None,
        context_id: str | None = None,
        *,
        source: str = "sleep",
        paid_by: str = "platform",
    ) -> SleepReport:
        """Create a new sleep report with status='running'.

        The ``source`` and ``paid_by`` keyword arguments default to the
        scheduler-driven sleep run shape so existing callers receive the
        same behavior. Issue #495 Memory Analysis overrides them at its
        own call site with ``source='analysis'`` / ``paid_by='byok'``.

        Raises:
            ValueError: ``source`` not in ``SLEEP_REPORT_SOURCES`` or
                ``paid_by`` not in ``SLEEP_REPORT_PAID_BY_VALUES``.
                Service-layer validation surfaces a clear error rather
                than letting the call reach the DB and fail with
                ``IntegrityError`` from the CHECK constraint added by
                #523 (see ``models/sleep.py:35-36`` for the canonical
                tuples).
        """
        if source not in SLEEP_REPORT_SOURCES:
            raise ValueError(f"invalid source {source!r}; must be one of {SLEEP_REPORT_SOURCES}")
        if paid_by not in SLEEP_REPORT_PAID_BY_VALUES:
            raise ValueError(
                f"invalid paid_by {paid_by!r}; must be one of {SLEEP_REPORT_PAID_BY_VALUES}"
            )
        report = SleepReport(
            user_id=user_id,
            workspace_id=UUID(workspace_id) if workspace_id else None,
            context_id=UUID(context_id) if context_id else None,
            status="running",
            source=source,
            paid_by=paid_by,
        )
        self.db.add(report)
        await self.db.flush()
        logger.info(
            "sleep_report_created",
            report_id=str(report.id),
            user_id=user_id,
            context_id=context_id,
        )
        return report

    async def add_action(
        self,
        report_id: UUID,
        phase: str,
        action_type: str,
        memory_id: UUID | None = None,
        target_id: UUID | None = None,
        details: dict | None = None,
    ) -> SleepAction:
        """Record an individual action in the audit log."""
        action = SleepAction(
            report_id=report_id,
            phase=phase,
            action_type=action_type,
            memory_id=memory_id,
            target_id=target_id,
            details=details,
            # #3288: the action's own time. The column's ``now()`` is the start
            # of the transaction, which spans the judge calls: an edit made
            # meanwhile would look later than the merge.
            created_at=utcnow(),
        )
        self.db.add(action)
        return action

    async def complete_report(
        self,
        report: SleepReport,
        phase_results: list[PhaseResult],
    ) -> None:
        """Finalize a report with aggregated phase results.

        Writes three layers of cost telemetry (#471):

        1. ``sleep_report_llm_usage`` child rows — one per
           (phase, provider, model) actually used. Drives #472's
           ``GROUP BY`` cost-aggregation queries.
        2. Embedding scalar columns on ``sleep_reports`` — captures
           the (instance-global) embedding provider/model + token total,
           sourced from any phase that populated them
           (currently only reindex; #475 closes the phase 1/2 gap).
        3. Legacy roll-up columns (``llm_calls_made``, ``llm_tokens_used``,
           ``embedding_calls_made``) — populated as the sum of child rows
           for back-compat with existing dashboards / log analyzers.
        """
        # #1183: grade the run by judge-LLM health instead of blanket
        # "completed". A fully non-functional judge (every call raised — e.g.
        # a stale neural_config row pointing at a dead endpoint, see #1182)
        # used to be indistinguishable from a healthy run at the status level;
        # week1-derisk Day-5 shipped llm_call_failures=5/5 under ok=true.
        #   failed    — judge calls were attempted and ALL of them raised.
        #   degraded  — some judge calls raised, some succeeded.
        #   completed — no judge failures (including runs with no LLM work).
        # The tallies are RUN-WIDE, which is sound because all phases share
        # one (sleep_llm_provider, sleep_llm_model) today — a dead judge
        # config fails every phase uniformly (the Day-5 shape). If per-phase
        # LLM configs ever land, a single-phase total outage would grade only
        # 'degraded' here; per-phase counts stay visible in each phase blob's
        # details.llm_call_failures.
        judge_failures = sum(r.llm_call_failures for r in phase_results)
        # #1229: a phase that raised (success=False) must never hide behind
        # a green run — the dedup phase once died on its first merge with 0
        # judge failures and the run still graded 'completed', letting the
        # unmerged near-dup pairs leak into consolidation. A hard phase
        # failure is at least 'degraded'; it never upgrades a 'failed' run.
        failed_phases = [r.phase_name for r in phase_results if not r.success]
        # #3036: a phase that succeeded with some failed items (the reindex's
        # memories) is 'degraded' too, its count in the message.
        partial_phases = [r for r in phase_results if r.success and r.operation_failures > 0]
        if judge_total_failure(phase_results):
            report.status = "failed"
            report.error_message = (
                f"llm_judge_total_failure: {judge_failures} judge call(s) attempted, 0 succeeded"
            )
        elif judge_failures > 0 or failed_phases or partial_phases:
            report.status = "degraded"
            causes = []
            if failed_phases:
                causes.append(f"phase_failure: {', '.join(failed_phases)}")
            causes.extend(
                f"{r.phase_name}_partial_failure: {r.operation_failures} of "
                f"{r.memories_processed} {r.phase_name} operations failed"
                for r in partial_phases
            )
            if causes and not report.error_message:
                report.error_message = "; ".join(causes)
        else:
            report.status = "completed"
        report.llm_call_failures = judge_failures
        report.completed_at = utcnow()

        # Single pass over phase_results: write child rows + per-phase
        # JSON blob + accumulate roll-ups + embedding scalars + the
        # divergence sanity check, all colocated. Phases that didn't
        # call the LLM (today: only reindex) contribute no child rows.
        # Embedding is instance-global per
        # ``backend/src/config/settings.py:86-93`` — one provider/model
        # per process, so we take the first non-empty pair and sum
        # tokens (today only reindex contributes; phase 1/2 gap is #475).
        # Legacy roll-up columns aggregate from ``result.llm_calls_used``
        # / ``result.tokens_used`` (post-#471 phases populate both the
        # legacy fields AND ``llm_breakdown`` — the divergence check
        # below catches the case where they disagree).
        total_llm_calls = 0
        total_tokens = 0
        total_embedding_calls = 0
        total_memories = 0
        embedding_tokens_total = 0
        # #3019: forget_retention and measurement_retention have no column;
        # their blobs are stored inside merge_retention_result, assigned after
        # the loop so the result does not depend on the order of the phases.
        merge_retention_data: dict[str, Any] | None = None
        nested_retention: dict[str, dict[str, Any]] = {}
        # #3020: the supersede-apply phase has no column either; its blob is
        # stored inside dedup_result, assigned after the loop for the same reason.
        supersede_apply_data: dict[str, Any] | None = None
        # #3245: the lane-select phase has no column either; its blob is
        # stored inside importance_result, assigned after the loop.
        lane_select_data: dict[str, Any] | None = None
        # #3245: the topic bundle phase has no column; its blob is stored
        # inside consolidation_result, assigned after the loop likewise.
        topic_bundle_data: dict[str, Any] | None = None

        for result in phase_results:
            for breakdown in result.llm_breakdown:
                self.db.add(
                    SleepReportLLMUsage(
                        report_id=report.id,
                        phase=result.phase_name,
                        provider=breakdown.provider,
                        model=breakdown.model,
                        input_tokens=breakdown.input_tokens,
                        output_tokens=breakdown.output_tokens,
                        cached_input_tokens=breakdown.cached_input_tokens,
                        cache_write_tokens=breakdown.cache_write_tokens,  # #2060
                        calls=breakdown.calls,
                        tokenizer_version=breakdown.tokenizer_version,
                    )
                )

            embedding_tokens_total += result.embedding_tokens
            if report.embedding_provider is None and result.embedding_provider is not None:
                report.embedding_provider = result.embedding_provider
                report.embedding_model = result.embedding_model

            total_llm_calls += result.llm_calls_used
            total_tokens += result.tokens_used
            total_embedding_calls += result.embedding_calls_used
            total_memories += result.memories_processed

            # Sanity invariant: ``breakdown`` counts only successful
            # LLM calls (the accumulate_llm_response() call is inside
            # the ``try`` block, after the response is parsed; a failed
            # call's spent tokens go into both ``breakdown`` and
            # ``tokens_used`` without counting the call, #2038).
            # ``llm_calls_used`` / ``tokens_used`` are populated from the
            # ``budget`` tracker, which in edge_discovery's pre-consume
            # pattern (``edge_discovery.py`` line 768) counts FAILED
            # calls too. So ``breakdown <= legacy`` is invariant; only
            # ``breakdown > legacy`` is a real bug (would mean the
            # phase is incorrectly accumulating breakdown for a call
            # the budget didn't track — a future-arch regression).
            breakdown_calls = sum(b.calls for b in result.llm_breakdown)
            breakdown_tokens = sum(b.total_tokens for b in result.llm_breakdown)
            if breakdown_calls > result.llm_calls_used or breakdown_tokens > result.tokens_used:
                logger.warning(
                    "phase_breakdown_exceeds_legacy",
                    phase=result.phase_name,
                    legacy_llm_calls=result.llm_calls_used,
                    breakdown_calls=breakdown_calls,
                    legacy_tokens=result.tokens_used,
                    breakdown_tokens=breakdown_tokens,
                )

            phase_data = {
                "success": result.success,
                "skipped": result.skipped,
                "skip_reason": result.skip_reason,
                "error": result.error,
                "llm_calls": result.llm_calls_used,
                "llm_call_failures": result.llm_call_failures,  # #1183
                "memories_processed": result.memories_processed,
                "details": result.details,
                "llm_breakdown": [
                    {
                        "provider": b.provider,
                        "model": b.model,
                        "input_tokens": b.input_tokens,
                        "output_tokens": b.output_tokens,
                        "cached_input_tokens": b.cached_input_tokens,
                        "cache_write_tokens": b.cache_write_tokens,  # #2060
                        "calls": b.calls,
                    }
                    for b in result.llm_breakdown
                ],
                # #475: per-phase embedding usage (audit trail in JSONB
                # blob, no sleep_report_llm_usage schema change).
                "embedding_calls": result.embedding_calls_used,
                "embedding_tokens": result.embedding_tokens,
            }

            if result.phase_name == "edge_discovery":
                report.edge_discovery_result = phase_data
            elif result.phase_name == "dedup_merge":
                report.dedup_result = phase_data
            elif result.phase_name == "merge_retention":
                merge_retention_data = phase_data
            elif result.phase_name in ("forget_retention", "measurement_retention"):
                nested_retention[result.phase_name] = phase_data
            elif result.phase_name == "importance_reeval":
                report.importance_result = phase_data
            elif result.phase_name == "consolidation":
                report.consolidation_result = phase_data
            elif result.phase_name == "reindex":
                report.reindex_result = phase_data
            elif result.phase_name == "related_index":
                report.edge_discovery_result = {
                    **(report.edge_discovery_result or {}),
                    "related_index": phase_data,
                }
            elif result.phase_name == "supersede_apply":
                supersede_apply_data = phase_data
            elif result.phase_name == "lane_select":
                lane_select_data = phase_data
            elif result.phase_name == "topic_bundle":
                topic_bundle_data = phase_data

        if merge_retention_data is not None or nested_retention:
            report.merge_retention_result = {**(merge_retention_data or {}), **nested_retention}
        if supersede_apply_data is not None:
            report.dedup_result = {
                **(report.dedup_result or {}),
                "supersede_apply": supersede_apply_data,
            }
        if lane_select_data is not None:
            report.importance_result = {
                **(report.importance_result or {}),
                "lane_select": lane_select_data,
            }
        if topic_bundle_data is not None:
            report.consolidation_result = {
                **(report.consolidation_result or {}),
                "topic_bundle": topic_bundle_data,
            }

        report.embedding_tokens = embedding_tokens_total
        report.llm_calls_made = total_llm_calls
        report.llm_tokens_used = total_tokens
        report.embedding_calls_made = total_embedding_calls
        report.memories_processed = total_memories

        # Extract per-phase counters from details
        for result in phase_results:
            if not result.details:
                continue
            if result.phase_name == "edge_discovery":
                report.edges_created = result.details.get("edges_created", 0)
            elif result.phase_name == "dedup_merge":
                report.memories_merged = result.details.get("merged", 0)
            elif result.phase_name == "consolidation":
                report.memories_promoted = result.details.get(
                    "rule_promoted", 0
                ) + result.details.get("llm_promoted", 0)
                report.memories_flagged = result.details.get("borderline", 0)

        logger.info(
            "sleep_report_completed",
            report_id=str(report.id),
            status=report.status,
            llm_calls=total_llm_calls,
            llm_call_failures=judge_failures,
            tokens=total_tokens,
            embedding_tokens=embedding_tokens_total,
            memories=total_memories,
        )

        if report.source == "sleep" and report.context_id is not None:
            from services.operation_history_writer import record_operation

            record_operation(
                self.db,
                operation="sleep.completed" if report.status != "failed" else "sleep.failed",
                actor_user_id=None,
                workspace_id=report.workspace_id,
                context_id=report.context_id,
                target_id=report.id,
                surface="system",
                outcome="failure" if report.status == "failed" else "success",
                count=max(1, report.memories_processed),
                at=report.completed_at,
                event_key=f"sleep:{report.id}:{report.status}",
            )

    async def fail_report(self, report: SleepReport, error: str) -> None:
        """Mark a report as failed."""
        report.status = "failed"
        report.completed_at = utcnow()
        report.error_message = error
        logger.error(
            "sleep_report_failed",
            report_id=str(report.id),
            error=error,
        )

        if report.source == "sleep" and report.context_id is not None:
            from services.operation_history_writer import record_operation

            record_operation(
                self.db,
                operation="sleep.failed",
                actor_user_id=None,
                workspace_id=report.workspace_id,
                context_id=report.context_id,
                target_id=report.id,
                surface="system",
                outcome="failure",
                at=report.completed_at,
                event_key=f"sleep:{report.id}:failed",
            )
