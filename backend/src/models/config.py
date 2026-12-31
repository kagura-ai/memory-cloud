"""Configuration Models.

Issue #130: Context-scoped Search & Reranker Settings UI
Issue #160: Renamed from Project to Context
Issue #363: Config value storage in database
"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    DECIMAL,
    TIMESTAMP,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from db.base import Base

# Router calibration vocabulary (#1220). Buckets are the classifier's lane
# decisions; arms are the retrieval strategies measured against each bucket.
ROUTER_CALIBRATION_BUCKETS = ("keyword", "semantic", "hybrid")
ROUTER_CALIBRATION_ARMS = ("keyword", "semantic", "hybrid", "routed")
ROUTER_CALIBRATION_SOURCE_FROZEN = "frozen_corpus"
ROUTER_CALIBRATION_SOURCE_LIVE = "live_traffic"

# Issue #2980: the hybrid weights a context starts with. ``fusion='auto'``
# compares a context's weights (rounded to two places) against these.
DEFAULT_SEMANTIC_WEIGHT = 0.6
DEFAULT_BM25_WEIGHT = 0.4

# Issue #2980: the stored values of ``ContextSearchConfig.fusion``.
CONTEXT_FUSION_VALUES = ("auto", "rrf", "weighted")

# Issue #3095: the stored values of ContextSearchConfig.user_fact_mark.
CONTEXT_USER_FACT_MARK_VALUES = ("auto", "off")

# Issue #3245: the stored values of ContextSearchConfig.sleep_topic_bundles.
# 'off' (default) builds no bundle; 'timeline' and 'qa' are the bundle forms.
SLEEP_TOPIC_BUNDLE_VALUES = ("off", "timeline", "qa")


class ConfigOverride(Base):
    """Runtime configuration override.

    Issue #363: Stores admin-set config values that override environment variables.
    Values persist across container restarts (stored in PostgreSQL).
    """

    __tablename__ = "config_overrides"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    value: Mapped[str] = mapped_column(String(2000), nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class ContextSearchConfig(Base):
    """Context-specific hybrid search and reranker configuration.

    Each context can configure:
    - Hybrid search weights (semantic vs BM25)
    - Fetch factor (candidate retrieval multiplier)
    - Reranker provider and model
    - Reranker enable/disable

    Issue #130: Context-scoped Search & Reranker Settings UI
    Issue #160: Renamed from ProjectSearchConfig to ContextSearchConfig

    Attributes:
        id: Primary key
        context_id: Foreign key to contexts table (UNIQUE, CASCADE DELETE)
        semantic_weight: Weight for semantic (embedding) search (0.0-1.0)
        bm25_weight: Weight for keyword (BM25) search (0.0-1.0)
        fetch_factor: Candidate retrieval multiplier (1-10)
        use_rerank: Enable/disable reranking
        reranker_provider: Reranker provider ('voyage', 'cohere', or 'self_hosted')
        reranker_model: Provider-specific model name
        fusion: How a hybrid search fuses its two legs: 'auto' (default),
            'rrf' or 'weighted' (Issue #2980)
        user_facts_lane: Whether recall adds the user facts lane (Issue #3014)
        user_fact_mark: The context's user-fact mark setting, 'auto' (default)
            or 'off' (Issue #3095)
        user_facts_lane_rows: Rows the user facts lane returns, 1-20; NULL is
            the released 2 (Issue #3245)
        user_facts_lane_chars: Characters of memory text (summary plus
            shipped content) the lane returns, 500-20000; NULL is no lane cap
            (Issue #3245)
        sleep_lane_picker: Experimental Sleep job 1, selecting rows for the
            user facts lane; off by default (Issue #3245)
        sleep_lane_questions: Experimental Sleep job 2, asking the user when
            unsure; off by default (Issue #3245)
        sleep_topic_bundles: Experimental Sleep job 3, topic bundles: 'off'
            (default), 'timeline' or 'qa' (Issue #3245)
        created_at: Creation timestamp
        updated_at: Last update timestamp
    """

    __tablename__ = "context_search_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    context_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contexts.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
        index=True,
    )

    # Hybrid Search weights
    semantic_weight: Mapped[Decimal] = mapped_column(DECIMAL(3, 2), nullable=False, default=0.60)
    bm25_weight: Mapped[Decimal] = mapped_column(DECIMAL(3, 2), nullable=False, default=0.40)

    # Fetch factor
    fetch_factor: Mapped[int] = mapped_column(Integer, nullable=False, default=3)

    # Reranker settings
    use_rerank: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reranker_provider: Mapped[str | None] = mapped_column(String(20), default="voyage")
    reranker_model: Mapped[str | None] = mapped_column(String(50), default="rerank-3-lite")

    # Embedding configuration (Issue #146: Immutable after context creation)
    embedding_model: Mapped[str] = mapped_column(
        String(100), nullable=False, default="text-embedding-3-small"
    )
    embedding_dimensions: Mapped[int] = mapped_column(Integer, nullable=False, default=512)

    # Issue #1048: bounded reinforce re-ranking (adoption + retrieval feedback).
    # Issue #1207: default ON for newly created rows — the pre-registered
    # kagura-memory-eval program attributed the update-correctness headline
    # (+0.36 conditional lift over vanilla RAG, BCa 95% [0.24, 0.50]) entirely
    # to this bounded, LLM-free, fail-safe re-rank, so fresh contexts get it
    # without discovering a flag. Existing rows are NOT rewritten — and since
    # rows are auto-stamped at context creation (and by any past recall's
    # create_or_get) under the old default, pre-#1207 contexts hold a stored
    # ``false`` and stay off until enabled via update_search_config. Only the
    # rare row-less legacy context adopts the new default lazily when the
    # search path materializes its row.
    # ``reinforce_max_boost`` bounds the per-result multiplicative adjustment
    # to [1-boost, 1+boost] so semantic relevance always dominates (the
    # re-rank only reorders the relevance-filtered candidate pool).
    reinforce_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true", default=True
    )
    reinforce_max_boost: Mapped[Decimal] = mapped_column(
        DECIMAL(3, 2), nullable=False, server_default="0.15", default=Decimal("0.15")
    )
    # Issue #1065: forge-resistant mode. When true, the reinforce re-rank counts
    # ONLY host-arbitrated feedback (provenance='host') — an untrusted agent's
    # self-emitted feedback(helpful=True) can no longer move ranking. Default OFF
    # preserves #1048 behaviour (all feedback counts). Enable on contexts exposed
    # to untrusted autonomous agents (e.g. trust_tier='external').
    # Threat-model note: this flag is itself editable via update_search_config,
    # so it is only meaningful when set out-of-band by an operator/cockpit and the
    # untrusted agent lacks EDITOR/OWNER on the context (else it could flip it off).
    reinforce_require_host_arbitration: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    # Issue #1212: query-intent retrieval router (experiment-gated).
    # 'off' (default): router never runs. 'log_only': classifier decision is
    # stamped into recall telemetry with ZERO ranking change. 'active': the
    # routed lane is used ONLY when the caller did not pass search_mode
    # explicitly (an explicit search_mode always wins). The default stays
    # 'off' until the stage-3 calibration gate (frozen 300-doc corpus) shows
    # the router beating semantic-only — the same bar hybrid failed (#1212).
    routing_mode: Mapped[str] = mapped_column(
        String(10), nullable=False, server_default="off", default="off"
    )

    # Issue #2980: how a hybrid search fuses its semantic and keyword legs.
    # 'auto' (default): 'weighted' when the weights differ from 0.6 / 0.4,
    # otherwise the deployment's HYBRID_FUSION; 'rrf' / 'weighted' win over
    # both (services.search_service.resolve_fusion). String(20) leaves room
    # for another value without widening the column.
    fusion: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="auto", default="auto"
    )

    # Issue #2015: give dense retrieval a view of content. When true, a long
    # memory's content is also embedded as chunk points (utils.content_chunks)
    # and recall collapses them to the memory before fusion and rerank. Off by
    # default until kagura-memory-eval shows it helps; only writes and
    # re-embeds after the flag is turned on produce chunks.
    content_chunks_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    # Issue #2103: when content_chunks_enabled was last turned on (NULL while
    # it is off). A plan's cap on contexts with chunks keeps the earliest-
    # enabled ones active (services.content_chunk_policy), so the choice over
    # the cap is deterministic.
    content_chunks_enabled_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    # Issue #2107: a content chunk gap, stamped where one is made — a write
    # that kept no chunks because the context's chunks were inactive (plan,
    # cap), a merge into such a context, an embedding switch — and cleared by
    # the reconciler (services.content_chunk_gaps) once the context is active
    # and its rows without current chunks are re-queued. NULL: nothing to do.
    content_chunks_gap_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    # Issue #2107: the reconciler's keyset cursor (memory id) through the
    # context's rows for the gap stamped at content_chunks_gap_at; a new stamp
    # resets it, so the scan starts over.
    content_chunks_gap_cursor: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )

    # Issue #3014: the user facts lane. When true, a recall of this context
    # also runs one fixed search over its 'fact' memories and returns up to
    # two of them under ``user_facts`` (services.user_facts_lane). Off by
    # default.
    user_facts_lane: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    # Issue #3095: the user-fact mark for this context. 'auto' (default): the
    # mark runs while user_facts_lane is on, where the deployment and the plan
    # run it. 'off': no memory of this context is sent to the judge model for
    # the mark and the lane reads 'fact' rows only; stored marks are kept and
    # not read (services.user_fact_mark_policy).
    user_fact_mark: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="auto", default="auto"
    )

    # Issue #3245: the caps on what the user facts lane returns per recall.
    # NULL keeps the lane as released (2 rows, no character cap). Changing
    # either takes the context owner (permission_service.gate_lane_settings_change);
    # a search-config reset keeps them.
    user_facts_lane_rows: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    user_facts_lane_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Issue #3245: the experimental Sleep jobs of this context, each off by
    # default and run only while the deployment switch
    # SLEEP_EXPERIMENTAL_JOBS_ENABLED is on (services.sleep_jobs_policy).
    # Changing any of them takes the context owner
    # (permission_service.gate_lane_settings_change); a search-config reset
    # keeps them and an export does not carry them.
    sleep_lane_picker: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    sleep_lane_questions: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    sleep_topic_bundles: Mapped[str] = mapped_column(
        String(10), nullable=False, server_default="off", default="off"
    )

    # Issue #2098: when the embedding route last changed through the migration
    # (services.embedding_migration_service.switch_context_embedding: --switch,
    # --run, --rollback-to). --rollback-to re-queues from it; updated_at moves on
    # every search-setting edit and is only the fallback for rows switched before
    # this column existed (NULL).
    embedding_switched_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "semantic_weight >= 0.0 AND semantic_weight <= 1.0",
            name="semantic_weight_range",
        ),
        CheckConstraint(
            "bm25_weight >= 0.0 AND bm25_weight <= 1.0",
            name="bm25_weight_range",
        ),
        CheckConstraint(
            "fetch_factor >= 1 AND fetch_factor <= 10",
            name="fetch_factor_range",
        ),
        CheckConstraint(
            "ABS(semantic_weight + bm25_weight - 1.0) < 0.01",
            name="weights_sum_check",
        ),
        CheckConstraint(
            "reranker_provider IN ('voyage', 'cohere', 'self_hosted')",
            name="reranker_provider_check",
        ),
        CheckConstraint(
            "routing_mode IN ('off', 'log_only', 'active')",
            name="routing_mode_check",
        ),
        CheckConstraint(
            "fusion IN ('auto', 'rrf', 'weighted')",
            name="fusion_check",
        ),
        CheckConstraint(
            "user_fact_mark IN ('auto', 'off')",
            name="user_fact_mark_check",
        ),
        CheckConstraint(
            "user_facts_lane_rows IS NULL OR "
            "(user_facts_lane_rows >= 1 AND user_facts_lane_rows <= 20)",
            name="user_facts_lane_rows_range",
        ),
        CheckConstraint(
            "user_facts_lane_chars IS NULL OR "
            "(user_facts_lane_chars >= 500 AND user_facts_lane_chars <= 20000)",
            name="user_facts_lane_chars_range",
        ),
        CheckConstraint(
            "sleep_topic_bundles IN ('off', 'timeline', 'qa')",
            name="sleep_topic_bundles_check",
        ),
        # Issue #2107: the reconciler reads only the contexts with a gap.
        Index(
            "ix_context_search_configs_chunk_gap",
            "content_chunks_gap_at",
            postgresql_where=text("content_chunks_gap_at IS NOT NULL"),
        ),
    )

    def __repr__(self) -> str:
        """String representation."""
        return (
            f"<ContextSearchConfig("
            f"context_id={self.context_id}, "
            f"semantic={self.semantic_weight}, "
            f"bm25={self.bm25_weight}, "
            f"fetch_factor={self.fetch_factor}, "
            f"use_rerank={self.use_rerank}, "
            f"provider={self.reranker_provider}, "
            f"model={self.reranker_model}"
            f")>"
        )


class RouterCalibration(Base):
    """Per-bucket router arm performance (#1220 stage 4).

    One row = one (bucket, arm) measurement: how one retrieval strategy
    performed on the queries the classifier routes to one lane. Rows with
    ``context_id IS NULL`` are the fleet defaults measured on the frozen
    eval corpus (written by ``tests.eval.router_gate_runner``); rows with a
    ``context_id`` let managed-cloud tuning diverge per context from
    live-traffic measurements without touching the self-host defaults —
    the same NULL-vs-non-NULL keying as ``embedding_calibrations``.

    Attributes:
        id: Primary key.
        context_id: Context scope; NULL = fleet default (frozen corpus).
        bucket: Classifier lane the measured queries were routed to.
        arm: Retrieval strategy measured on that bucket.
        p_at_5: Mean P@5 of the arm on the bucket.
        mrr_at_10: MRR@10 of the arm on the bucket.
        n_queries: Number of queries behind the measurement.
        source: Where the measurement came from (frozen_corpus | live_traffic).
        sampled_at: When the measurement was taken.
    """

    __tablename__ = "router_calibrations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    context_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contexts.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    bucket: Mapped[str] = mapped_column(String(16), nullable=False)
    arm: Mapped[str] = mapped_column(String(16), nullable=False)
    p_at_5: Mapped[float] = mapped_column(Float, nullable=False)
    mrr_at_10: Mapped[float] = mapped_column(Float, nullable=False)
    n_queries: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=ROUTER_CALIBRATION_SOURCE_FROZEN
    )
    sampled_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "bucket IN ('keyword', 'semantic', 'hybrid')",
            name="router_calibrations_bucket_check",
        ),
        CheckConstraint(
            "arm IN ('keyword', 'semantic', 'hybrid', 'routed')",
            name="router_calibrations_arm_check",
        ),
        CheckConstraint(
            "source IN ('frozen_corpus', 'live_traffic')",
            name="router_calibrations_source_check",
        ),
        CheckConstraint(
            "p_at_5 >= 0.0 AND p_at_5 <= 1.0",
            name="router_calibrations_p_at_5_range",
        ),
        CheckConstraint(
            "mrr_at_10 >= 0.0 AND mrr_at_10 <= 1.0",
            name="router_calibrations_mrr_range",
        ),
        CheckConstraint(
            "n_queries >= 0",
            name="router_calibrations_nonneg_n",
        ),
        # One measurement per (scope, bucket, arm, source): partial-unique
        # split on NULL context (the embedding_calibrations pattern —
        # Postgres unique treats NULLs as distinct, so the global scope
        # needs its own predicate index).
        Index(
            "uq_router_calibration_global",
            "bucket",
            "arm",
            "source",
            unique=True,
            postgresql_where=text("context_id IS NULL"),
        ),
        Index(
            "uq_router_calibration_context",
            "context_id",
            "bucket",
            "arm",
            "source",
            unique=True,
            postgresql_where=text("context_id IS NOT NULL"),
        ),
    )

    def __repr__(self) -> str:
        """String representation."""
        return (
            f"<RouterCalibration("
            f"context_id={self.context_id}, "
            f"bucket={self.bucket}, "
            f"arm={self.arm}, "
            f"p@5={self.p_at_5}, "
            f"n={self.n_queries}, "
            f"source={self.source}"
            f")>"
        )
