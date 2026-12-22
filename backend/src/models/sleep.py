"""SQLAlchemy models for Sleep Maintenance.

Issue #101: Sleep Maintenance Foundation — report tracking and audit log.
"""

import uuid
from datetime import datetime
from typing import Any, Literal, get_args

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base
from models.json_types import NullableJSON

# Allowed values for the sleep_reports cost-grade dimensions (#523).
# Mirror the ``LLM_PRICING_UNIT_TYPES`` pattern: the DB CHECK constraint is
# the source of truth, these tuples exist for service-layer validation and
# are imported by future call sites (#495 Memory Analysis pipeline) to
# validate inputs cleanly with ValueError rather than IntegrityError.
# Keep in sync with the ``valid_sleep_report_source`` /
# ``valid_sleep_report_paid_by`` CHECK strings in ``SleepReport.__table_args__``
# and the matching ``ALTER TABLE ... ADD CONSTRAINT ... NOT VALID`` strings in
# the migration (raw ``op.execute(sa.text(...))`` form, see d05_523).
SLEEP_REPORT_SOURCES: tuple[str, ...] = ("sleep", "analysis")
# #2219: the ``source`` list filter of the Sleep Reports API and of the MCP
# ``get_sleep_history`` tool — one of SLEEP_REPORT_SOURCES, or "all".
SLEEP_REPORT_SOURCE_ALL = "all"
# ``SleepAction.action_type`` of a dedup merge: ``memory_id`` is the winner.
SLEEP_ACTION_MERGE = "merge"
SleepReportSourceFilter = Literal["sleep", "analysis", "all"]
SLEEP_REPORT_SOURCE_FILTERS: tuple[str, ...] = (*SLEEP_REPORT_SOURCES, SLEEP_REPORT_SOURCE_ALL)
assert set(get_args(SleepReportSourceFilter)) == set(SLEEP_REPORT_SOURCE_FILTERS)
SLEEP_REPORT_PAID_BY_VALUES: tuple[str, ...] = ("platform", "byok")

# Issue #504: per-context sleep_mode is the source of truth for which Sleep
# Maintenance phases run. Mirrors ``Context.sleep_mode`` column values and the
# branches in ``services.sleep.orchestrator.SleepOrchestrator.run``.
SleepMode = Literal["full", "edges_only", "skip"]

# #3019: how a phase's budget limited it in a run. ``skipped``: the phase did
# not run because its budget was used up at entry. ``cut``: it ran and stopped
# with work left.
BudgetLimit = Literal["skipped", "cut"]

# #3019: every phase result a report stores, in run order: (phase, column,
# key inside that column's blob or None for the blob itself). The related
# index is stored inside edge_discovery_result, the forget and measurement
# retention results inside merge_retention_result, (#3020) the supersede
# apply result inside dedup_result and (#3245) the lane picker's result inside
# importance_result and the topic bundle result inside consolidation_result.
_PHASE_RESULT_BLOBS: tuple[tuple[str, str, str | None], ...] = (
    ("edge_discovery", "edge_discovery_result", None),
    ("related_index", "edge_discovery_result", "related_index"),
    ("dedup_merge", "dedup_result", None),
    ("merge_retention", "merge_retention_result", None),
    ("forget_retention", "merge_retention_result", "forget_retention"),
    ("measurement_retention", "merge_retention_result", "measurement_retention"),
    ("importance_reeval", "importance_result", None),
    ("consolidation", "consolidation_result", None),
    ("lane_select", "importance_result", "lane_select"),
    ("supersede_apply", "dedup_result", "supersede_apply"),
    ("topic_bundle", "consolidation_result", "topic_bundle"),
    ("reindex", "reindex_result", None),
)


def budget_limited_phases(report: Any) -> dict[str, BudgetLimit]:
    """The phases of a run its budget limited, in run order (#3019).

    Derived from the stored phase results, nothing else: ``skipped`` when a
    phase's blob says ``skipped`` with ``skip_reason == "budget_exhausted"``,
    ``cut`` when its details say ``budget_cut`` or, on a report written before
    that key existed, ``llm_pass_cut_for_budget``. A blob that is not a dict
    is treated as absent, so a report without results gives ``{}``.

    Args:
        report: A ``SleepReport`` or any object with its result attributes.

    Returns:
        Phase name to ``"skipped"`` or ``"cut"``; ``{}`` when none was limited.
    """
    limited: dict[str, BudgetLimit] = {}
    for phase, column, key in _PHASE_RESULT_BLOBS:
        blob = getattr(report, column, None)
        if key is not None:
            blob = blob.get(key) if isinstance(blob, dict) else None
        if not isinstance(blob, dict):
            continue
        if blob.get("skipped") is True and blob.get("skip_reason") == "budget_exhausted":
            limited[phase] = "skipped"
            continue
        details = blob.get("details")
        if isinstance(details, dict) and (
            details.get("budget_cut") is True or details.get("llm_pass_cut_for_budget") is True
        ):
            limited[phase] = "cut"
    return limited


class SleepReport(Base):
    """Sleep Maintenance execution report.

    Tracks each sleep maintenance run with per-phase results,
    LLM usage statistics, and overall execution status.

    Attributes:
        id: UUID primary key
        user_id: Target user
        workspace_id: Target workspace
        context_id: Target context
        started_at: Execution start time
        completed_at: Execution end time
        status: running / completed / degraded / failed / cancelled / rolled_back
            (#1183: 'degraded' = finished with partial judge-LLM failures;
            total judge failure is graded 'failed')
        edge_discovery_result: Phase 1 results (JSON)
        dedup_result: Phase 2 results (JSON); #3020: the supersede-apply
            phase's result under the key ``supersede_apply``
        merge_retention_result: Phase 2.5 results (JSON, #1209)
        importance_result: Phase 3 results (JSON)
        consolidation_result: Phase 4 results (JSON)
        reindex_result: Phase 5 results (JSON)
        llm_calls_made: Total LLM API calls
        llm_tokens_used: Total tokens consumed
        embedding_calls_made: Total embedding API calls
        memories_processed: Total memories touched
        edges_created: New edges from Edge Discovery
        memories_merged: Memories merged in Dedup
        memories_promoted: Working -> Persistent promotions
        memories_flagged: Memories flagged for review
        error_message: Error details if failed
        llm_call_failures: Judge-LLM calls that raised, across all phases (#1183)
    """

    __tablename__ = "sleep_reports"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    context_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contexts.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # Execution timing
    started_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="running",
        server_default="running",
    )

    # Per-phase results (JSON)
    edge_discovery_result: Mapped[dict[str, Any] | None] = mapped_column(
        NullableJSON, nullable=True
    )
    dedup_result: Mapped[dict[str, Any] | None] = mapped_column(NullableJSON, nullable=True)
    # #1209: merge_retention phase (purge window) results.
    merge_retention_result: Mapped[dict[str, Any] | None] = mapped_column(
        NullableJSON, nullable=True
    )
    importance_result: Mapped[dict[str, Any] | None] = mapped_column(NullableJSON, nullable=True)
    consolidation_result: Mapped[dict[str, Any] | None] = mapped_column(NullableJSON, nullable=True)
    reindex_result: Mapped[dict[str, Any] | None] = mapped_column(NullableJSON, nullable=True)
    # #3019: the positions of the phases that work through the partition in a
    # stable order (dedup's two lanes, the consolidation judge and, #3020, the
    # supersede-apply sweep), as this run left them
    # (``services.sleep.coverage``). NULL when the run produced no outcome for
    # any of them; the current state of a partition is that of
    # its latest report (by ``started_at``) that has one. Memory ids and
    # timestamps only, no text; not returned by any route or tool.
    coverage_state: Mapped[dict[str, Any] | None] = mapped_column(NullableJSON, nullable=True)

    # Cost tracking — legacy roll-up totals (#101).
    # Issue #471 split per-(phase, provider, model) LLM usage into the
    # ``sleep_report_llm_usage`` child table (see below). These three columns
    # remain populated by the reporter as a sum of child rows for back-compat:
    # any reader that selects them directly (legacy dashboards, log analyzers,
    # MCP tools) continues to work without change.
    llm_calls_made: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    llm_tokens_used: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    embedding_calls_made: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    # Embedding cost-grade columns (#471). Embedding is instance-global per
    # ``backend/src/config/settings.py`` (one EMBEDDING_PROVIDER /
    # EMBEDDING_MODEL per process), so a single (provider, model, tokens)
    # triple per run is sufficient — no child table needed.
    #
    # NOTE for v0.15.0: these columns track ONLY the reindex phase's embedding
    # API calls today, mirroring the existing ``embedding_calls_made``
    # behavior. Sleep phases 1 (edge_discovery) and 2 (dedup_merge) also call
    # the embedding API but don't increment any counter; #475 closes that gap.
    embedding_provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    embedding_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    embedding_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    # Cost-grade dimensions (#523). Both columns carry a Python-side
    # ``default`` (in-memory ORM objects readable after flush without
    # refresh) AND a ``server_default`` (raw INSERT paths that bypass the
    # ORM still satisfy NOT NULL). #472 aggregates by these axes.
    source: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="sleep",
        server_default=text("'sleep'"),
    )
    paid_by: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="platform",
        server_default=text("'platform'"),
    )

    # Activity counters
    memories_processed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    edges_created: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    memories_merged: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    memories_promoted: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    memories_flagged: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    # Error tracking
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # #1183: judge-LLM calls that raised across all phases. Backs the
    # degraded/failed status grading in ``SleepReporter.complete_report`` and
    # lets dashboards aggregate judge health without parsing per-phase JSON.
    llm_call_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    __table_args__ = (
        # 'degraded' (#1183): run finished but SOME judge-LLM calls failed.
        # Total judge failure grades as 'failed' (see reporter.complete_report).
        CheckConstraint(
            "status IN ('running', 'completed', 'degraded', 'failed', 'cancelled', 'rolled_back')",
            name="valid_sleep_report_status",
        ),
        # #523 cost-grade dimensions
        CheckConstraint(
            "source IN ('sleep', 'analysis')",
            name="valid_sleep_report_source",
        ),
        CheckConstraint(
            "paid_by IN ('platform', 'byok')",
            name="valid_sleep_report_paid_by",
        ),
        Index("idx_sleep_reports_user_status", "user_id", "status"),
        Index("idx_sleep_reports_started_at", "started_at"),
        # #523 supports #472 aggregation queries that filter by workspace+source
        # and order newest-first. ``text("started_at DESC")`` mirrors the
        # migration so alembic autogenerate sees identical AST nodes.
        Index(
            "idx_sleep_reports_workspace_source_started",
            "workspace_id",
            "source",
            text("started_at DESC"),
        ),
    )

    @property
    def budget_limited_phases(self) -> dict[str, BudgetLimit]:
        """The phases this run's budget skipped or cut (#3019); see the function."""
        return budget_limited_phases(self)

    def __repr__(self) -> str:
        return (
            f"<SleepReport(id={self.id}, user={self.user_id}, "
            f"status={self.status}, started_at={self.started_at})>"
        )


class SleepRelatedIndex(Base):
    """Disposable source references prepared by Sleep; no copied source text."""

    __tablename__ = "sleep_related_indexes"

    edge_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("neural_memory_edges.id", ondelete="CASCADE"), primary_key=True
    )
    source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("memories.id", ondelete="CASCADE"), nullable=False
    )
    target_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("memories.id", ondelete="CASCADE"), nullable=False
    )
    context_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("contexts.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    report_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sleep_reports.id", ondelete="SET NULL"), nullable=True
    )
    evidence: Mapped[dict[str, Any]] = mapped_column(NullableJSON, nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=func.now())

    __table_args__ = (
        Index("ix_sleep_related_source", "source_id", "context_id"),
        Index("ix_sleep_related_target", "target_id", "context_id"),
        Index("ix_sleep_related_context", "context_id"),
        Index("ix_sleep_related_workspace", "workspace_id"),
        Index("ix_sleep_related_report", "report_id"),
    )


class SleepTopicBundle(Base):
    """A topic bundle Sleep built around one seed memory (#3245, job 3).

    Ids, numbers and digests only, never memory text: what a recall shows is
    rendered from the live rows (``services.topic_bundles``). No author
    column: a bundle's author is its seed memory's ``user_id``, so a creator
    transfer or an erasure needs no step here. Deleted with its seed, its
    context or its workspace.

    Attributes:
        id: UUID primary key
        workspace_id: The seed's workspace
        context_id: The seed's context (every member is in it)
        seed_memory_id: The memory the bundle was built around (one bundle per seed)
        member_count: Members, the seed included, when it was written (3-12);
            a bundle whose member rows no longer add up to it is not served
        similarity_threshold: The cosine threshold the members passed against the seed
        report_id: The Sleep run that last wrote it (NULL once rolled back)
        built_at: When that run wrote it
    """

    __tablename__ = "sleep_topic_bundles"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    context_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("contexts.id", ondelete="CASCADE"), nullable=False
    )
    seed_memory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("memories.id", ondelete="CASCADE"), nullable=False
    )
    member_count: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    similarity_threshold: Mapped[float] = mapped_column(Float, nullable=False)
    report_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sleep_reports.id", ondelete="SET NULL"), nullable=True
    )
    built_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=func.now())

    __table_args__ = (
        UniqueConstraint("seed_memory_id", name="sleep_topic_bundles_seed_memory_id_key"),
        Index("ix_sleep_topic_bundles_context", "context_id"),
    )


class SleepTopicBundleMember(Base):
    """One memory of a topic bundle (#3245); the seed is a member too.

    A memory is in at most one bundle (the unique ``memory_id``, also the
    lookup a recall makes from its page). ``text_digest`` and
    ``was_superseded`` are the member's state when the bundle was written: a
    bundle is served only while every member still has them
    (``services.topic_bundles.current``).

    Attributes:
        bundle_id: The bundle
        memory_id: The member memory
        text_digest: Its ``embedded_text_digest`` when the bundle was written
        was_superseded: Whether a live memory superseded it then
        similarity: Its cosine similarity to the seed (1.0 for the seed)
        question: The question its summary answers (question-and-answer form only)
    """

    __tablename__ = "sleep_topic_bundle_members"

    bundle_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sleep_topic_bundles.id", ondelete="CASCADE"),
        primary_key=True,
    )
    memory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("memories.id", ondelete="CASCADE"), primary_key=True
    )
    text_digest: Mapped[str] = mapped_column(String(32), nullable=False)
    was_superseded: Mapped[bool] = mapped_column(Boolean, nullable=False)
    similarity: Mapped[float] = mapped_column(Float, nullable=False)
    question: Mapped[str | None] = mapped_column(String(200), nullable=True)

    __table_args__ = (
        UniqueConstraint("memory_id", name="sleep_topic_bundle_members_memory_id_key"),
    )


class SleepAction(Base):
    """Sleep Maintenance audit log entry.

    Records individual actions taken during sleep maintenance
    for auditability and debugging.

    Attributes:
        id: Auto-increment primary key
        report_id: Parent sleep report
        phase: Phase name (edge_discovery, dedup_merge, supersede_apply, etc.)
        action_type: Action taken (merge, create_edge, promote, flag,
            apply_supersede, etc.)
        memory_id: Primary memory affected
        target_id: Secondary memory (e.g., merge target)
        details: Additional action details (JSON)
        created_at: Action timestamp
    """

    __tablename__ = "sleep_actions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    report_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sleep_reports.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    phase: Mapped[str] = mapped_column(String(30), nullable=False)
    action_type: Mapped[str] = mapped_column(String(30), nullable=False)
    memory_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    target_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(NullableJSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("idx_sleep_actions_report_phase", "report_id", "phase"),
        # #3288: whether Sleep merged a duplicate into a memory (f93).
        Index(
            "idx_sleep_actions_merge_winner",
            "memory_id",
            postgresql_where=text("action_type = 'merge'"),
        ),
    )

    def __repr__(self) -> str:
        return f"<SleepAction(id={self.id}, phase={self.phase}, action={self.action_type})>"


class SleepReportLLMUsage(Base):
    """Per-(phase, provider, model) LLM call breakdown for a sleep run.

    Issue #471: cost-grade telemetry. Captures the dimensions needed to
    compute actual `$` cost from token counts:

    - ``provider`` + ``model`` → joined against ``llm_pricing`` to resolve
      the per-token rate active at the parent run's ``started_at``.
    - ``input_tokens`` / ``output_tokens`` / ``cached_input_tokens`` →
      separate counters because output is typically ~5× input rate and
      Anthropic's prompt cache discounts cached input by ~90%.
    - ``tokenizer_version`` is **audit only**; it is not a price-lookup key
      and the system never re-prices on a tokenizer change. It exists so
      analysts can spot the case where a provider ships a new tokenizer
      under an unchanged-rate model (Anthropic Opus 4.7 issued ~35% more
      tokens than 4.6 for the same text).

    A run typically emits one row per phase × model. Today all phases use
    a single ``config.sleep_llm_model``, so a typical run produces 4-5 rows
    (one per LLM-using phase). The schema is per-(phase, provider, model)
    to remain correct if a future change lets phases pick different models.

    Phases that don't call the LLM (currently only ``reindex``) emit no
    row. The aggregation API in #472 uses these rows directly via
    ``GROUP BY provider, model`` joins; the legacy roll-up columns on
    ``sleep_reports`` are computed as the sum of these rows for back-compat.
    """

    __tablename__ = "sleep_report_llm_usage"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # report_id has an explicit ``Index`` in __table_args__ below to match
    # the migration's ``idx_sleep_report_llm_usage_report_id`` name.
    # ``index=True`` here would create an auto-named index
    # (``ix_sleep_report_llm_usage_report_id``) and cause schema-drift
    # noise on alembic autogenerate or duplicate indexes when
    # Base.metadata.create_all is used in tests.
    report_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sleep_reports.id", ondelete="CASCADE"),
        nullable=False,
    )

    phase: Mapped[str] = mapped_column(String(30), nullable=False)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)

    input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    cached_input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    cache_write_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    tokenizer_version: Mapped[str | None] = mapped_column(String(50), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    __table_args__ = (
        # Single-column index on report_id (FK join key). PostgreSQL does
        # NOT auto-index FK columns, and the explicit name here matches
        # the migration so model + migration agree on a single index.
        Index(
            "idx_sleep_report_llm_usage_report_id",
            "report_id",
        ),
        # Composite index supports the #472 aggregation queries that
        # ``GROUP BY provider, model`` after filtering by report period.
        Index(
            "idx_sleep_report_llm_usage_provider_model",
            "provider",
            "model",
            "report_id",
        ),
        # CHECK on phase keeps the audit trail readable even if a future
        # phase name slips in via reporter changes — same defensive pattern
        # as ``valid_sleep_report_status`` on ``sleep_reports``.
        # ``cluster_labeling`` was added by the d07_495 migration for the
        # Memory Analysis pipeline (#495); the model CHECK must list the
        # SAME values as the migration, otherwise tests using
        # ``Base.metadata.create_all`` (rather than alembic) build a table
        # with the stricter old CHECK and analysis inserts fail.
        # ``lane_select`` and ``topic_bundle`` were added by the f88_3245
        # migration for the experimental Sleep jobs (#3245).
        CheckConstraint(
            "phase IN ('edge_discovery', 'dedup_merge', 'importance_reeval', "
            "'consolidation', 'reindex', 'cluster_labeling', 'lane_select', "
            "'topic_bundle')",
            name="valid_sleep_report_llm_usage_phase",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<SleepReportLLMUsage(report={self.report_id}, "
            f"phase={self.phase}, model={self.model}, "
            f"in={self.input_tokens}, out={self.output_tokens})>"
        )


# #3245: ``sleep_lane_decisions``. The CHECK literals are derived from these
# tuples byte-identically to the f89 migration; new values are APPENDED.
LANE_DECISION_REASONS: tuple[str, ...] = (
    "constraint",
    "risk",
    "preference",
    "circumstance",
    "event_or_task",
    "temporary",
    "not_about_user",
    "unclear",
)
LANE_DECISION_STATES: tuple[str, ...] = (
    "judged",
    "picked",
    "asked",
    "confirmed",
    "declined",
    "expired",
    "withdrawn",
)
LANE_DECISION_ANSWERS: tuple[str, ...] = ("yes", "no")
LANE_DECISION_CHANNELS: tuple[str, ...] = ("mcp", "rest", "web", "edit")


def _in_check(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class SleepLaneDecision(Base):
    """One judged memory of Sleep's lane picker (#3245).

    One row per memory the ``lane_select`` phase judged: the model's
    probability that the row is a standing fact the user stated about
    themself (``p``), a closed reason code and what was done with it
    (``state``). No memory text, no question text and no author column:
    every read joins ``memories`` and takes the author and the context from
    the memory row, so a creator transfer needs no step here. ``text_digest``
    is the row's ``embedded_text_digest`` at judgement: a changed text is
    judged again. Deleted with its memory or its context (FK cascade);
    ``workspace_id`` has no foreign key (see the column).

    ``prior_type`` is the type a pick (state ``picked``) or a relayed yes
    replaced; ``services.lane_picks`` puts it back. The ``asked_*`` /
    ``answer*`` columns are the question job's (PR 5 of #3245).
    """

    __tablename__ = "sleep_lane_decisions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    memory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("memories.id", ondelete="CASCADE"), nullable=False
    )
    # No foreign key on purpose: inserting a ledger row would take ``FOR KEY
    # SHARE`` on the workspace row until the Sleep run commits, and every
    # memory create takes that row ``FOR UPDATE`` (``check_memory_quota``).
    # The row goes with its memory or its context (both cascade), and a
    # workspace's deletion removes those.
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    context_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("contexts.id", ondelete="CASCADE"), nullable=False
    )
    text_digest: Mapped[str] = mapped_column(String(32), nullable=False)
    p: Mapped[float] = mapped_column(Float, nullable=False)
    reason: Mapped[str] = mapped_column(String(20), nullable=False)
    judged_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    judged_report_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sleep_reports.id", ondelete="SET NULL"), nullable=True
    )
    judge_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    prompt_version: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    state: Mapped[str] = mapped_column(String(12), nullable=False)
    prior_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    applied_report_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    asked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    asked_count: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default="0", default=0
    )
    last_asked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    answer: Mapped[str | None] = mapped_column(String(3), nullable=True)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    answered_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    answered_via: Mapped[str | None] = mapped_column(String(10), nullable=True)
    answered_client: Mapped[str | None] = mapped_column(String(100), nullable=True)
    answered_agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    answered_session_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("uq_sleep_lane_decisions_memory", "memory_id", unique=True),
        Index("ix_sleep_lane_decisions_context_state", "context_id", "state"),
        Index("ix_sleep_lane_decisions_judged_report", "judged_report_id"),
        Index(
            "ix_sleep_lane_decisions_last_asked",
            "last_asked_at",
            postgresql_where=text("last_asked_at IS NOT NULL"),
        ),
        CheckConstraint(
            _in_check("reason", LANE_DECISION_REASONS), name="valid_lane_decision_reason"
        ),
        CheckConstraint(_in_check("state", LANE_DECISION_STATES), name="valid_lane_decision_state"),
        CheckConstraint(
            "answer IS NULL OR " + _in_check("answer", LANE_DECISION_ANSWERS),
            name="valid_lane_decision_answer",
        ),
        CheckConstraint(
            "answered_via IS NULL OR " + _in_check("answered_via", LANE_DECISION_CHANNELS),
            name="valid_lane_decision_channel",
        ),
    )

    def __repr__(self) -> str:
        return f"<SleepLaneDecision(memory={self.memory_id}, state={self.state}, p={self.p})>"
