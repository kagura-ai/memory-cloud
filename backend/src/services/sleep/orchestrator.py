"""Sleep Maintenance Orchestrator.

Issue #101/#103: Coordinates all sleep maintenance phases in order:
  Phase 1: Edge Discovery
  Phase 2: Dedup/Merge
  Phase 3: Importance Re-eval
  Phase 4: Consolidation
  Phase 4.2: Lane select (#3245, experimental, only when switched on)
  Phase 4.5: Supersede Apply (#3020, only when the deployment switches it on)
  Phase 4.6: Topic Bundle (#3245, experimental, only when the context's
             ``sleep_topic_bundles`` and the deployment switch are on)
  Phase 5: Reindex
  Phase 6: Report

#3245: a run may be limited to named phases (``only_phases``, the admin
triggers' ``phases``): the others are listed as skipped with
``not_requested``, the requested model phases share the whole call allowance,
and the reindex and the report always run.

Each phase is independently recoverable — if phase N fails,
phases N+1..6 still execute. #3019: each phase has its own budget
(``SleepBudgetPlan``): the full memory allowance, and a share of the run's
LLM calls among the phases that call a model, so one phase cannot starve
another; a phase that calls no model is never skipped for budget.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, get_args
from uuid import UUID

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.graph_learning_lock import lock_graph_learning
from models.auth import Context, Workspace
from models.sleep import SleepReport
from neural.config import NeuralMemoryConfig
from services.deferred_point_deletes import PointDelete
from services.lane_picks import TypeSync
from services.llm_service import LLMService
from services.plan_suspension import sleep_suspended
from services.sleep.consolidation import ConsolidationPhase
from services.sleep.coverage import (
    ApplyCoverage,
    BundleCoverage,
    CoverageState,
    DedupCoverage,
    JudgeCoverage,
    advance_apply,
    advance_bundle,
    advance_dedup,
    advance_judge,
    current_state,
    dump_state,
)
from services.sleep.dedup_merge import DedupMergePhase
from services.sleep.edge_discovery import EdgeDiscoveryPhase
from services.sleep.forget_retention import ForgetRetentionPhase
from services.sleep.importance_reeval import ImportanceReevalPhase
from services.sleep.lane_select import LaneSelectPhase
from services.sleep.lane_select import preflight as lane_select_preflight
from services.sleep.measurement_retention import MeasurementRetentionPhase
from services.sleep.merge_retention import MergeRetentionPhase
from services.sleep.reindex import ReindexPhase
from services.sleep.related_index import RelatedIndexPhase, index_enabled
from services.sleep.reporter import (
    LLMSpendTracker,
    PhaseResult,
    SleepBudget,
    SleepBudgetPlan,
    SleepReporter,
    judge_tally,
    judge_total_failure,
)
from services.sleep.supersede_apply import SKIP_RUN_FAILED, SupersedeApplyPhase
from services.sleep.topic_bundle import TopicBundlePhase, stale_bundle_ids
from services.sleep_jobs_policy import (
    ALL_OFF,
    TOPIC_BUNDLE_FORMS,
    SleepJobs,
    jobs_enabled,
    stored_jobs,
)
from services.workspace_slot_gate import slot_suspended
from utils.datetime import utcnow
from utils.logger import get_logger

logger = get_logger(__name__)

# Phase sets for each sleep mode
# #1209: merge_retention runs right after dedup_merge in full mode — it is
# the declared (default-disabled) purge window for merge losers.
FULL_PHASES = {
    "edge_discovery",
    "dedup_merge",
    "merge_retention",
    "forget_retention",
    "measurement_retention",
    "importance_reeval",
    "consolidation",
    "related_index",
    # #3020: listed in a run only when the deployment switch is on.
    "supersede_apply",
    # #3245: listed only while the experimental jobs run and the context's
    # lane picker is on (or its ledger still holds a pick).
    "lane_select",
    # #3245: listed only when the experimental jobs and the context's
    # sleep_topic_bundles switch are on.
    "topic_bundle",
}
EDGES_ONLY_PHASES = {"edge_discovery"}
# #1939: the non-LLM housekeeping (retention / privacy purges) of full mode.
# A workspace whose plan suspends Sleep still runs these — only the paid LLM
# passes pause.
RETENTION_PHASES = {"merge_retention", "forget_retention", "measurement_retention"}


def phase_calls_model(phase_name: str, config: NeuralMemoryConfig) -> bool:
    """Whether ``phase_name`` calls a model in a run with ``config`` (#3019).

    Edge discovery and dedup call one only with a Sleep LLM configured (they
    have a rule path without it); importance re-evaluation always does;
    consolidation only for its judge (its rule pass needs none). The
    retention phases and the related index never do.
    """
    has_llm = config.sleep_llm_provider != ""
    if phase_name == "edge_discovery":
        return bool(config.sleep_edge_discovery_enabled) and has_llm
    if phase_name == "dedup_merge":
        return bool(config.sleep_dedup_enabled) and has_llm
    if phase_name == "importance_reeval":
        return bool(config.sleep_importance_reeval_enabled)
    if phase_name == "consolidation":
        return bool(config.sleep_consolidation_judge_enabled) and has_llm
    return False


# #3019: consolidation shares the run's LLM calls for its judge but is never
# skipped at entry: its rule pass needs no model.
_NEVER_GATED_LLM_PHASES = {"consolidation", "lane_select"}

# #3020 / #3245: the phases that are skipped with ``run_failed`` when every
# judge call of the run so far raised: the run grades ``failed`` and
# ``rollback_sleep_run`` would not take what they wrote. Each makes no model
# call, so the grade is decided. Not the lane-select phase (#3245): it runs
# in such a run with no judge call and no pick, and writes only its no-model
# reconcile (``lane_select`` module docstring, step D).
_SKIPPED_WHEN_RUN_FAILED = {"supersede_apply", "topic_bundle"}

# #3245: the reads of the lane-select phase (before the run's budget plan) or
# of the topic bundle phase (before the first phase: the bundles not current
# when the run began) raised; that phase is skipped and the rest of the run
# goes on.
SKIP_PREFLIGHT_FAILED = "preflight_failed"

# #3019: the phases that work through the partition from a stored position.
COVERAGE_PHASES = {"dedup_merge", "consolidation", "supersede_apply", "topic_bundle"}

# #3245: the phases a run can be limited to, in run order. The reindex and the
# report always run and are not named. A phase a run does not list (the
# related index or supersede apply with their switch off) runs nowhere.
SleepPhaseName = Literal[
    "edge_discovery",
    "related_index",
    "dedup_merge",
    "merge_retention",
    "forget_retention",
    "measurement_retention",
    "importance_reeval",
    "consolidation",
    "lane_select",
    "supersede_apply",
    "topic_bundle",
]
SLEEP_PHASE_NAMES: tuple[str, ...] = get_args(SleepPhaseName)
# The skip reason of a phase left out of a run limited to named phases.
SKIP_NOT_REQUESTED = "not_requested"


class SleepOrchestrator:
    """Coordinates all sleep maintenance phases for a single user/context."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.llm_service = LLMService(db)
        self.reporter = SleepReporter(db)
        # #2565: the points the completed phases queued in this run's
        # transaction, for ``delete_committed_points`` after the caller's commit.
        self.pending_point_deletes: list[PointDelete] = []
        # #3245: the rows the completed phases retyped (the lane picker), for
        # ``sync_committed_payloads`` after the caller's commit.
        self.pending_type_syncs: list[TypeSync] = []
        # #3245: the experimental Sleep jobs of the run's context, read with
        # its search config (all off while the deployment switch is off).
        self.sleep_jobs: SleepJobs = ALL_OFF
        # #3245: the ledger holds a pick, an open question or a relayed yes
        # of the run's context (read only while the deployment switch is on).
        self.has_lane_rows = False
        # #3245: the context's search config row, for the lane-select phase.
        self.search_config: object = None

    async def run(
        self,
        user_id: str,
        workspace_id: str | None = None,
        context_id: str | None = None,
        *,
        config: NeuralMemoryConfig | None = None,
        report: SleepReport | None = None,
        only_phases: frozenset[str] | None = None,
    ) -> None:
        """Execute full sleep maintenance cycle for one user/context.

        Args:
            user_id: Target user
            workspace_id: Target workspace (for 3-level isolation)
            context_id: Target context (for 3-level isolation)
            config: Optional pre-loaded config (loaded from DB if None)
            report: Optional pre-created SleepReport. When provided (e.g. by
                the manual-trigger endpoint in issue #247), the orchestrator
                runs phases against the existing report instead of creating
                a new one, so the caller can return the report_id to the
                client before phase execution completes.
            only_phases: #3245: run only these phases (names from
                :data:`SLEEP_PHASE_NAMES`). Every other phase is listed as
                skipped with ``not_requested``; the call allowance is shared
                among the requested phases that call a model; the reindex and
                the report always run. ``None`` (default): every phase of the
                context's mode, as before.
        """
        # Load config if not provided
        if config is None:
            NeuralMemoryConfig.invalidate_cache()
            config = await NeuralMemoryConfig.from_db(self.db)

        # Determine sleep mode for this context
        sleep_mode = await self._get_sleep_mode(context_id)
        if sleep_mode == "skip":
            logger.info(
                "sleep_orchestrator_skipped",
                user_id=user_id,
                context_id=context_id,
                reason="context_sleep_mode_skip",
            )
            # If a report was passed in, mark it completed so it does not
            # stay in 'running' state forever.
            if report is not None:
                report.status = "completed"
                report.completed_at = utcnow()
            return

        # Determine which phases to run based on sleep_mode
        from services.sync_managed_guard import assert_context_mutable

        await assert_context_mutable(self.db, context_id)
        if sleep_mode == "edges_only":
            allowed_phases = EDGES_ONLY_PHASES
        elif sleep_mode == "suspended":
            allowed_phases = RETENTION_PHASES
        else:
            allowed_phases = FULL_PHASES
        # #3245: the phases of this run that may execute.
        runnable = allowed_phases if only_phases is None else allowed_phases & only_phases

        # #1985: no learning while asleep. The phases share this transaction
        # (the caller commits after run()), so the graph learning lock taken
        # here holds until then: a live recall learning pass for this user is
        # skipped, and this waits only for a pass already running.
        await lock_graph_learning(self.db, user_id)

        # #3019: the positions the last run of this partition left, read under
        # the lock (it serialises the runs of one user, so that run's commit
        # is visible), and one clock for the whole run.
        now = utcnow()
        coverage = CoverageState()
        if runnable & COVERAGE_PHASES:
            coverage = await current_state(self.db, user_id, context_id) or CoverageState()

        # Get context's embedding model and Qdrant collection name
        embedding_model, collection_name = await self._get_context_embedding_info(context_id)

        # Create report if caller did not supply one
        if report is None:
            report = await self.reporter.create_report(user_id, workspace_id, context_id)

        phase_results: list[PhaseResult] = []
        changed_memory_ids: set[UUID] = set()
        # #2015 D5: the subset whose content changed (a phase that does not
        # classify contributes all of its changed ids).
        content_changed_memory_ids: set[UUID] = set()

        # Phase definitions: (name, factory)
        em = embedding_model
        cn = collection_name
        phases = [
            ("edge_discovery", lambda: EdgeDiscoveryPhase(self.db, self.llm_service, em, cn)),
            (
                "dedup_merge",
                lambda: DedupMergePhase(self.db, self.llm_service, em, cn, coverage=coverage.dedup),
            ),
            ("merge_retention", lambda: MergeRetentionPhase(self.db)),
            ("forget_retention", lambda: ForgetRetentionPhase(self.db)),
            ("measurement_retention", lambda: MeasurementRetentionPhase(self.db)),
            ("importance_reeval", lambda: ImportanceReevalPhase(self.db, self.llm_service, cn)),
            (
                "consolidation",
                lambda: ConsolidationPhase(self.db, self.llm_service, cn, coverage=coverage.judge),
            ),
        ]
        if index_enabled():
            # Capture discovery's evidence before the dedup merge stamps a
            # winner's updated_at (importance re-evaluation no longer stamps
            # it, #3019). Later source edits still fail the fingerprint.
            phases.insert(1, ("related_index", lambda: RelatedIndexPhase(self.db)))
        # #3245: after consolidation, before supersede apply.
        lane_listed = jobs_enabled() and (
            self.sleep_jobs.lane_picker is True
            or self.sleep_jobs.lane_questions is True
            or self.has_lane_rows is True
        )
        lane_preflight = None
        lane_preflight_failed = False
        if lane_listed:
            if "lane_select" in runnable and context_id:
                # Reads only, in a savepoint of its own: a failure skips the
                # lane phase (``preflight_failed``) with the budget split of
                # a run without it, and every other phase and the report run.
                try:
                    async with self.db.begin_nested():
                        lane_preflight = await lane_select_preflight(
                            self.db,
                            config=config,
                            user_id=user_id,
                            context_id=UUID(context_id),
                            jobs=self.sleep_jobs,
                            search_config=self.search_config,
                            requested=only_phases is not None and "lane_select" in only_phases,
                        )
                except Exception as exc:  # noqa: BLE001 — the phase is skipped, logged
                    lane_preflight, lane_preflight_failed = None, True
                    logger.warning(
                        "sleep_lane_preflight_failed",
                        user_id=user_id,
                        context_id=context_id,
                        error_class=type(exc).__name__,
                        exc_info=exc,
                    )
            jobs, search_config = self.sleep_jobs, self.search_config
            phases.append(
                (
                    "lane_select",
                    lambda: LaneSelectPhase(
                        self.db,
                        self.llm_service,
                        cn,
                        jobs=jobs,
                        search_config=search_config,
                        preflight_result=lane_preflight,
                        prior_tally=judge_tally(phase_results),
                        requested=only_phases is not None and "lane_select" in only_phases,
                    ),
                )
            )
        if config.sleep_supersede_apply_enabled is True:
            # #3020: after dedup settled tonight's pairs: the phase holds its
            # pairs' row locks until the run commits, so they are held through
            # the topic bundle phase and the reindex only, not through the LLM
            # calls before it. Neither calls an LLM, but the bundle phase makes
            # up to one embedding call and one vector search per row of its
            # memory allowance, so with both on the locks are held that long.
            # ``is True``: a config built from MagicMock (the unit tests) is off.
            phases.append(
                (
                    "supersede_apply",
                    lambda: SupersedeApplyPhase(self.db, coverage=coverage.apply),
                )
            )
        bundle_preflight_failed = False
        if self.sleep_jobs.topic_bundles in TOPIC_BUNDLE_FORMS:
            # #3245: last, after supersede apply, so a bundle written tonight
            # records the links this run wrote. No LLM call (embeddings and
            # vector searches only), writes in the bundle tables only. It
            # repairs only the bundles that were not current when the run
            # began (read here, before any phase writes): one that a write of
            # this run made stale is left for the next pass, so a rollback of
            # this run before the next pass finds it as it was.
            stale_at_start: set[UUID] = set()
            if "topic_bundle" in runnable and context_id:
                # Reads only, in a savepoint of its own: a failure skips the
                # phase (``preflight_failed``) and every other phase and the
                # report run.
                try:
                    async with self.db.begin_nested():
                        stale_at_start = await stale_bundle_ids(self.db, user_id, context_id)
                except Exception as exc:  # noqa: BLE001 — the phase is skipped, logged
                    bundle_preflight_failed = True
                    logger.warning(
                        "sleep_topic_bundle_preflight_failed",
                        user_id=user_id,
                        context_id=context_id,
                        error_class=type(exc).__name__,
                        exc_info=exc,
                    )
            phases.append(
                (
                    "topic_bundle",
                    lambda: TopicBundlePhase(
                        self.db, em, cn, coverage=coverage.bundle, stale_at_start=stale_at_start
                    ),
                )
            )

        # #3019: one budget per phase, the LLM calls shared among the phases
        # of this run that call a model.
        plan = SleepBudgetPlan(
            max_llm_calls=config.sleep_max_llm_calls_per_run,
            max_memories=config.sleep_max_memories_per_run,
            llm_phases=[
                name
                for name, _ in phases
                if name in runnable
                and (
                    phase_calls_model(name, config)
                    # #3245: a share only when a call can be made.
                    or (
                        name == "lane_select"
                        and lane_preflight is not None
                        and lane_preflight.needs_model
                    )
                )
            ],
        )

        # #3019: the phase instances, for their coverage outcome.
        instances: dict[str, object] = {}
        try:
            # Run phases 1-4 based on sleep_mode
            for phase_name, phase_factory in phases:
                if phase_name not in allowed_phases:
                    phase_results.append(
                        PhaseResult(
                            phase_name=phase_name,
                            skipped=True,
                            skip_reason=f"sleep_mode_{sleep_mode}",
                        )
                    )
                    continue
                if phase_name not in runnable:
                    phase_results.append(
                        PhaseResult(
                            phase_name=phase_name,
                            skipped=True,
                            skip_reason=SKIP_NOT_REQUESTED,
                        )
                    )
                    continue
                if (phase_name == "lane_select" and lane_preflight_failed) or (
                    phase_name == "topic_bundle" and bundle_preflight_failed
                ):
                    phase_results.append(
                        PhaseResult(
                            phase_name=phase_name,
                            skipped=True,
                            skip_reason=SKIP_PREFLIGHT_FAILED,
                        )
                    )
                    continue
                if phase_name in _SKIPPED_WHEN_RUN_FAILED and judge_total_failure(phase_results):
                    # #3020: every judge call of the run raised, so the run
                    # grades ``failed`` and ``rollback_sleep_run`` would not
                    # take it: no link is written under such a report. These
                    # phases run after every phase that calls an LLM and make
                    # no LLM call, so the grade is already decided. Never
                    # constructed: its entry is carried.
                    phase_results.append(
                        PhaseResult(
                            phase_name=phase_name, skipped=True, skip_reason=SKIP_RUN_FAILED
                        )
                    )
                    continue

                budget = plan.for_phase(phase_name)
                phase = instances[phase_name] = phase_factory()
                result = await self._run_phase(
                    phase_name,
                    phase,
                    config,
                    user_id,
                    workspace_id,
                    context_id,
                    budget,
                    report_id=report.id,
                    gate_on_budget=(
                        plan.calls_model(phase_name) and phase_name not in _NEVER_GATED_LLM_PHASES
                    ),
                )
                plan.settle(phase_name, budget)
                phase_results.append(result)
                changed_memory_ids.update(result.changed_memory_ids)
                content_changed_memory_ids.update(
                    result.changed_memory_ids
                    if result.content_changed_memory_ids is None
                    else result.content_changed_memory_ids
                )

            # Phase 5: Reindex always runs if there are changes
            reindex = ReindexPhase(self.db, em, cn)
            reindex_result = await self._run_reindex(
                reindex,
                changed_memory_ids,
                user_id,
                workspace_id,
                context_id,
                content_changed_memory_ids=content_changed_memory_ids,
            )
            phase_results.append(reindex_result)

            # #3019: the positions this run leaves for the next one, assigned
            # inside the run (a run that fails is rolled back with them).
            self._write_coverage(report, coverage, instances, phase_results, now=now)

            # Phase 6: Complete report
            await self.reporter.complete_report(report, phase_results)

        except Exception as e:
            logger.error(
                "sleep_orchestrator_fatal",
                user_id=user_id,
                context_id=context_id,
                error=str(e),
                exc_info=True,
            )
            await self.reporter.fail_report(report, str(e))
            raise

    @staticmethod
    def _write_coverage(
        report: SleepReport,
        coverage: CoverageState,
        instances: dict[str, object],
        phase_results: list[PhaseResult],
        *,
        now: datetime,
    ) -> None:
        """Set ``report.coverage_state`` from the phases' outcomes (#3019).

        Only a phase that read its window has an outcome (also when it raised
        after the read: every row is then a failure). A phase that was skipped
        or raised before its read carries its entry unchanged. A run in which
        no phase (dedup, the consolidation judge, #3020 supersede apply)
        produced an outcome leaves the column NULL, and the next run reads the
        state of the run before. The whole state is written: the
        entries this run advanced and the others as they were. Each phase
        with an outcome gets ``details["coverage"]``, saying what moved and how
        many rows the stall rule passed; a phase that raised has no details of
        its own, so its details become that one key.
        """
        results = {r.phase_name: r for r in phase_results}

        def returned(name: str) -> bool:
            result = results.get(name)
            return result is not None and result.success

        def report_on(name: str, report_details: dict | None) -> None:
            result = results.get(name)
            if report_details is None or result is None:
                return
            if not isinstance(result.details, dict):
                result.details = {}
            result.details["coverage"] = report_details

        dedup_window = getattr(instances.get("dedup_merge"), "coverage_outcome", None)
        if not isinstance(dedup_window, DedupCoverage):
            dedup_window = None
        judge_window = getattr(instances.get("consolidation"), "coverage_outcome", None)
        if not isinstance(judge_window, JudgeCoverage):
            judge_window = None
        apply_window = getattr(instances.get("supersede_apply"), "coverage_outcome", None)
        if not isinstance(apply_window, ApplyCoverage) or isinstance(apply_window, BundleCoverage):
            apply_window = None
        bundle_window = getattr(instances.get("topic_bundle"), "coverage_outcome", None)
        if not isinstance(bundle_window, BundleCoverage):
            bundle_window = None
        if (
            dedup_window is None
            and judge_window is None
            and apply_window is None
            and bundle_window is None
        ):
            return
        lanes, dedup_report = advance_dedup(
            coverage.dedup, dedup_window, returned=returned("dedup_merge"), now=now
        )
        judge, judge_report = advance_judge(
            coverage.judge, judge_window, returned=returned("consolidation")
        )
        apply_entry, apply_report = advance_apply(
            coverage.apply, apply_window, returned=returned("supersede_apply")
        )
        bundle_entry, bundle_report = advance_bundle(
            coverage.bundle, bundle_window, returned=returned("topic_bundle")
        )
        report.coverage_state = dump_state(
            CoverageState(dedup=lanes, judge=judge, apply=apply_entry, bundle=bundle_entry)
        )
        report_on("dedup_merge", dedup_report)
        report_on("consolidation", judge_report)
        report_on("supersede_apply", apply_report)
        report_on("topic_bundle", bundle_report)

    async def delete_committed_points(self) -> None:
        """Delete the points this run queued; call only after the caller's commit.

        #2565: the merge step queues each point in
        ``deferred_point_deletes`` beside the tombstone, inside the phase's
        savepoint (``pending_point_deletes``), instead of deleting it before
        the commit — a run that rolled back left live rows without their
        vectors. This is ``forget``'s post-commit step
        (``MemoryService.delete_forgotten_points``): under the point-writer
        lock, only for points no live row names, bounded, and it never raises;
        what it leaves stays queued for the drain job. A caller that rolled
        back does not call it, and its queue rows are gone with the run.
        """
        entries, self.pending_point_deletes = self.pending_point_deletes, []
        if not entries:
            return
        from services.memory_service import MemoryService

        await MemoryService(self.db).delete_forgotten_points(entries)

    async def sync_committed_payloads(self) -> None:
        """Patch the vector payload ``type`` of the rows this run retyped;
        call only after the caller's commit (#3245).

        The lane picker queues each pick and eviction instead of patching the
        payload in the run: a phase or a run that rolled back left the
        payload saying a type Postgres no longer held. A caller that rolled
        back does not call it. The fast path only: each retype also put its
        row back in the embedding queue in the run's transaction
        (``lane_picks.pick`` / ``put_back``), so when the process stops
        before this runs, the embedding sweep rewrites the payload from the
        row. Never raises; a failed patch re-queues the row for embedding
        (``lane_picks.sync_types_after_commit``).
        """
        entries, self.pending_type_syncs = self.pending_type_syncs, []
        if not entries:
            return
        from services.lane_picks import sync_types_after_commit

        await sync_types_after_commit(
            self.db, entries, event_prefix="lane_select_payload", reason="lane_select"
        )

    async def _run_phase(
        self,
        name: str,
        phase,
        config: NeuralMemoryConfig,
        user_id: str,
        workspace_id: str | None,
        context_id: str | None,
        budget: SleepBudget,
        report_id: UUID,
        *,
        gate_on_budget: bool = False,
    ) -> PhaseResult:
        """Run a single phase with error isolation.

        ``budget`` is the phase's own (#3019). ``gate_on_budget`` skips the
        phase with ``skip_reason="budget_exhausted"`` when that budget is
        already used up at entry; the orchestrator sets it only for a phase
        that calls a model and cannot run without one, so the retention
        phases, the related index and consolidation's rule pass always run.
        """
        if gate_on_budget and budget.exhausted:
            return PhaseResult(
                phase_name=name,
                skipped=True,
                skip_reason="budget_exhausted",
            )

        # #2060: the phase's spend, for a phase that raises.
        llm_calls_before = budget.llm_calls_used
        try:
            # #1229: every phase runs inside its own SAVEPOINT. A phase that
            # dies mid-flush used to invalidate the WHOLE shared transaction
            # — every later phase and the report write then failed with
            # PendingRollbackError, so one crashed phase silently killed the
            # rest of the run. Rolling back to the savepoint (which the
            # context manager does on exception) discards ONLY the failed
            # phase's pending work: the SleepReport row, earlier phases'
            # work, and the outer transaction all stay intact — including
            # for direct statement errors that abort the DB transaction
            # without tripping a flush (savepoints restore those too).
            async with self.db.begin_nested():
                result = await phase.execute(
                    config,
                    user_id,
                    workspace_id,
                    context_id,
                    budget,
                    reporter=self.reporter,
                    report_id=report_id,
                )
            # #2565: only a phase whose savepoint held; a failed one's queue
            # rows went with it.
            self.pending_point_deletes.extend(getattr(phase, "pending_point_deletes", ()))
            # #3245: the same for the rows a phase retyped.
            self.pending_type_syncs.extend(getattr(phase, "pending_type_syncs", ()))
            logger.info(
                "sleep_phase_completed",
                phase=name,
                success=result.success,
                skipped=result.skipped,
                memories=result.memories_processed,
                llm_calls=result.llm_calls_used,
            )
            return result

        except Exception as e:
            logger.error(
                "sleep_phase_failed",
                phase=name,
                error=str(e),
                exc_info=True,
            )
            result = PhaseResult(
                phase_name=name,
                success=False,
                error=str(e),
            )
            # #2060: the savepoint rolled back the phase's DB work, but the
            # LLM calls it made before raising were billed. Carry that spend
            # so it reaches sleep_reports and sleep_report_llm_usage.
            if isinstance(phase, LLMSpendTracker):
                phase.record_spend(result)
                result.llm_calls_used = budget.llm_calls_used - llm_calls_before
            return result

    async def _get_sleep_mode(self, context_id: str | None) -> str:
        """Get the effective sleep_mode for a context.

        Defaults to 'skip' if the context is not found. When the context's
        workspace has Sleep suspended — it fell back to a plan with no Sleep
        allowance (#1939) — a stored 'full' becomes 'suspended' (only the
        non-LLM retention phases run, so purges stay on schedule) and a
        stored 'edges_only' becomes 'skip' (it never ran retention). The
        stored ``Context.sleep_mode`` is left as it is, so re-subscribing
        resumes Sleep with no further action. Every run (nightly sweep, admin
        trigger) reads its mode here. #2918: a slot-suspended workspace is
        'skip' (nothing runs until it is resumed; the stored mode is kept).
        """
        if not context_id:
            return "skip"
        try:
            stmt = select(Context).where(Context.id == UUID(context_id))
            result = await self.db.execute(stmt)
            context = result.scalar_one_or_none()
            if context and context.sleep_mode:
                if context.sleep_mode != "skip" and await slot_suspended(
                    self.db, context.workspace_id
                ):
                    logger.info(
                        "sleep_skipped_workspace_slot_suspended",
                        context_id=context_id,
                        workspace_id=str(context.workspace_id),
                    )
                    return "skip"
                if context.sleep_mode != "skip":
                    workspace = await self.db.get(Workspace, context.workspace_id)
                    if workspace is not None and sleep_suspended(workspace):
                        logger.info(
                            "sleep_suspended_by_plan",
                            context_id=context_id,
                            workspace_id=str(context.workspace_id),
                        )
                        return "suspended" if context.sleep_mode == "full" else "skip"
                return context.sleep_mode
        except Exception as e:
            logger.warning(
                "sleep_mode_lookup_failed",
                context_id=context_id,
                error=str(e),
            )
        return "skip"

    async def _get_context_embedding_info(self, context_id: str | None) -> tuple[str | None, str]:
        """Get embedding model and Qdrant collection name for a context.

        #3245: also keeps the context's experimental Sleep jobs on
        ``self.sleep_jobs`` (``sleep_jobs_policy.stored_jobs``), read from the
        same row with no statement of its own: all off while the deployment
        switch is off.

        Returns:
            Tuple of (embedding_model, collection_name)
        """
        from db.qdrant import KAGURA_MEMORIES_COLLECTION, get_collection_name

        if not context_id:
            return None, KAGURA_MEMORIES_COLLECTION
        try:
            from models.config import ContextSearchConfig

            ctx_uuid = UUID(context_id)
            stmt = select(ContextSearchConfig).where(ContextSearchConfig.context_id == ctx_uuid)
            search_config = None
            if jobs_enabled():
                # #3245: the same statement carries one EXISTS over the lane
                # picker's ledger; unchanged while the deployment switch is off.
                from models.sleep import SleepLaneDecision
                from services.lane_picks import STATE_ASKED, sleep_managed

                lane_rows = exists().where(
                    SleepLaneDecision.context_id == ctx_uuid,
                    or_(sleep_managed(), SleepLaneDecision.state == STATE_ASKED),
                )
                row = (await self.db.execute(stmt.add_columns(lane_rows))).one_or_none()
                if row is not None:
                    search_config, self.has_lane_rows = row[0], row[1] is True
            else:
                result = await self.db.execute(stmt)
                search_config = result.scalar_one_or_none()
            self.search_config = search_config
            # #3245: no I/O; all off while the deployment switch is off.
            self.sleep_jobs = stored_jobs(search_config)
            if search_config and search_config.embedding_model:
                collection = get_collection_name(
                    search_config.embedding_model,
                    search_config.embedding_dimensions,
                )
                return search_config.embedding_model, collection
        except Exception as e:
            logger.warning(
                "embedding_info_lookup_failed",
                context_id=context_id,
                error=str(e),
            )
        return None, KAGURA_MEMORIES_COLLECTION

    async def _run_reindex(
        self,
        reindex: ReindexPhase,
        changed_memory_ids: set[UUID],
        user_id: str,
        workspace_id: str | None,
        context_id: str | None,
        *,
        content_changed_memory_ids: set[UUID] | None = None,
    ) -> PhaseResult:
        """Run reindex phase with error isolation."""
        try:
            return await reindex.execute(
                changed_memory_ids,
                user_id,
                workspace_id,
                context_id,
                content_changed_memory_ids=content_changed_memory_ids,
            )
        except Exception as e:
            logger.error(
                "sleep_phase_failed",
                phase="reindex",
                error=str(e),
                exc_info=True,
            )
            return PhaseResult(
                phase_name="reindex",
                success=False,
                error=str(e),
            )
