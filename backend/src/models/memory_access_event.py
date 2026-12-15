"""memory_access_events — append-only memory-access audit (RFC-0002 P0-5, #1278).

The append-only audit row for the fifteen memory operations: recall /
reference / remember / update / forget / load_pinned / bootstrap / feedback /
explore / load_guardrails / list / changes_since / recall_upcoming /
recall_nearby / export (design F3, ``docs/design/memory-access-events.md``).
Rows are written for requests under **verified agent identity**; #3165 adds
the columns for people (session, OAuth and plain-key principals:
``credential_id``, ``client_id``, ``auth_session_ref``, ``context_private``),
written only once a setting turns the people level on. Rows store identifiers, outcome,
latency, policy decision, and keyed (HMAC) hashes — NEVER raw prompts,
retrieved content, secrets, or PII.

Audit-grade posture (distinct from the telemetry-grade
``context_read_attributions``): NO foreign keys — the trail must survive the
deletion of the agent/context/key it references (an access row for a deleted
context is exactly what an investigation needs). Append-only is enforced at
the DB level by a ``BEFORE UPDATE OR DELETE`` + ``BEFORE TRUNCATE`` trigger
(migration ``e66``, the ``e50_1128`` secret-store precedent), with a narrow
erasure carve-out limited to ``(user_id, session_id, run_id, event_metadata,
auth_session_ref)`` (the fifth column since ``f82_3165``).

Retention (v1): unlimited, no partitioning, NO sampling. Escalation trigger —
**100M rows or 12 months, whichever first** — then monthly range partitioning
on ``occurred_at`` (the additive, pre-designated response). Ops plan: F7,
``docs/ops/memory-access-events-retention.md``. Volume scales with agent-bound
adoption (≥1 row per recall + per load_pinned per agent turn), not total
traffic; the P1 unbound-traffic extension MUST re-open this sizing before it
can flip on.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base
from models.json_types import NullableJSONB

# CHECK constraints are derived from these module-level tuples byte-identically
# to the alembic migration literal (the house drift-pin convention; pinned by
# tests/test_memory_access_event_constants.py). New values are APPENDED, never
# reordered.
MAE_OPERATIONS: tuple[str, ...] = (
    "recall",
    "reference",
    "remember",
    "update",
    "forget",
    "load_pinned",
    "bootstrap",
    "feedback",
    # #1401: explore is a read surface; appended (never reordered) so its
    # context-resolution deny rows are auditable. CHECK altered in e74_1401.
    "explore",
    # Tool guardrails: the deterministic load_guardrails read is a behaviour-
    # establishing surface, so its allows and denies must be auditable.
    # CHECK altered in e84_1619_tool_guardrails.
    "load_guardrails",
    # #2007: the list / changes_since read lanes (#1852) thread their own
    # operation into the read pre-gate; appended (never reordered) so an agent
    # binding deny lands as an audit row instead of a writer ValueError.
    # CHECK altered in e98_2007.
    "list",
    "changes_since",
    # #2007: the time and location recall lanes resolved their context with no
    # operation, so an agent binding deny left no audit row. Appended (never
    # reordered); CHECK altered in e98_2007.
    "recall_upcoming",
    "recall_nearby",
    # #3165: a completed (or refused) context export delivers a whole context
    # in one call. Appended (never reordered); CHECK altered in f82_3165.
    "export",
)
MAE_OUTCOMES: tuple[str, ...] = ("success", "denied", "error", "partial")
MAE_SURFACES: tuple[str, ...] = ("mcp", "rest")
MAE_PRINCIPAL_TYPES: tuple[str, ...] = ("api_key", "oauth", "session")
# 'would_deny' = shadow mode; 'unbound' = agent identity from a verified
# baggage claim on a credential not itself bound to that agent (attribution
# without containment). NULL = binding evaluation not applicable.
MAE_POLICY_DECISIONS: tuple[str, ...] = (
    "allowed",
    "binding_denied",
    "rbac_denied",
    "would_deny",
    "unbound",
)

# 4 KB canonical PII-sensitive JSONB cap (llm_call_log precedent).
MAE_METADATA_MAX_BYTES = 4096

# The erasure carve-out: the ONLY columns the append-only trigger permits an
# UPDATE to touch (GDPR/APPI pseudonymize + scrub). Kept here so the migration
# trigger and any reader share one source of truth. #3165 appended
# ``auth_session_ref`` (set to NULL on erasure; f82_3165 widened the trigger).
MAE_MUTABLE_COLUMNS: tuple[str, ...] = (
    "user_id",
    "session_id",
    "run_id",
    "event_metadata",
    "auth_session_ref",
)


# The ``event_metadata`` keys the writers store, with the kind of each value,
# as the audit export (``services.audit_envelope``, #3166) carries them;
# any other key is left out of the export. Writers: the binding row filter and
# denies (``agent_binding_service``), RBAC denies (``permission_service``),
# recall / bulk forget (``memory_service``), session rollback, the erasure
# marker, the request deny rows and their cap marker
# (``memory_access_event_writer``, #3165) and the read-lane rows
# (``emit_read_success`` callers, #3165).
MAE_METADATA_KEYS: dict[str, str] = {
    "memory_ids": "id_list",
    "content_memory_ids": "id_list",
    "content_count": "int",
    "filter_kind": "enum",
    "binding_row_filtered_count": "int",
    "would_deny_count": "int",
    "requested_context_id": "id",
    "requested_memory_id": "id",
    "access": "enum",
    "rollback_id": "id",
    "redacted": "enum",
    # #3165: the one row a minute that marks where the deny cap dropped rows.
    "deny_rows_capped": "bool",
    # #3165 (PR 2): the read lanes. ``lane`` names the handler that wrote a
    # list-shaped row (memory_list, memory_list_all, graph, session_bootstrap);
    # ``has_q`` that the REST list had a summary filter (its text is never
    # stored); the session bootstrap's component counts; and the number of
    # contexts a cross-context recall searched (one row per context).
    "lane": "enum",
    "has_q": "bool",
    "pinned_count": "int",
    "upcoming_count": "int",
    "changes_count": "int",
    "cross_context_count": "int",
}


def _in_list(values: tuple[str, ...]) -> str:
    return ", ".join(repr(v) for v in values)


class MemoryAccessEvent(Base):
    """One append-only audit row per audited memory operation (#1278)."""

    __tablename__ = "memory_access_events"

    # BIGSERIAL — the house pattern for append-only logs; doubles as a keyset
    # cursor.
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    # Identifiers only; NO foreign keys (rows outlive agents/contexts/keys).
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    context_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # OAuth sub, non-FK convention; pseudonymized on erasure (carve-out).
    user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    principal_type: Mapped[str] = mapped_column(String(16), nullable=False)
    api_key_prefix: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Verified only; non-NULL on every P0 row (NULL reserved for the P1
    # unbound-traffic extension).
    agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # run_id is carried on the wire as the vendor attribute ``kagura.agent.run.id``
    # (OTel GenAI semconv has no standard run/execution-id yet). The column is
    # name-agnostic; upstream-tracking + additive migration obligation: #1285.
    run_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    span_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    surface: Mapped[str] = mapped_column(String(10), nullable=False)
    operation: Mapped[str] = mapped_column(String(20), nullable=False)
    outcome: Mapped[str] = mapped_column(String(10), nullable=False)
    policy_decision: Mapped[str | None] = mapped_column(String(20), nullable=True)
    policy_revision_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    memory_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    result_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # HMAC-SHA256 of the query text (dedicated audit key); raw query NEVER stored.
    query_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    event_metadata: Mapped[dict | None] = mapped_column(NullableJSONB, nullable=True)
    # #3165 (f82_3165): the person columns. All nullable, no default; rows
    # written before the revision keep NULL.
    # ``api_keys.public_id`` of the verified key (agent and person key rows);
    # a random public id, not personal data, kept on erasure.
    credential_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The registered OAuth client, as ``history_client_id`` stores it (<= 48).
    client_id: Mapped[str | None] = mapped_column(String(48), nullable=True)
    # A keyed, non-reversible id of the browser session (``auth.session_ref``),
    # never the cookie. Set to NULL on erasure (carve-out column).
    auth_session_ref: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # ``contexts.is_private`` when the row was written, so the private-context
    # rule still applies after the context is purged.
    context_private: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    __table_args__ = (
        CheckConstraint(f"operation IN ({_in_list(MAE_OPERATIONS)})", name="valid_mae_operation"),
        CheckConstraint(f"outcome IN ({_in_list(MAE_OUTCOMES)})", name="valid_mae_outcome"),
        CheckConstraint(f"surface IN ({_in_list(MAE_SURFACES)})", name="valid_mae_surface"),
        CheckConstraint(
            f"principal_type IN ({_in_list(MAE_PRINCIPAL_TYPES)})",
            name="valid_mae_principal",
        ),
        CheckConstraint(
            f"policy_decision IS NULL OR policy_decision IN ({_in_list(MAE_POLICY_DECISIONS)})",
            name="valid_mae_policy",
        ),
        CheckConstraint(
            f"octet_length(event_metadata::text) <= {MAE_METADATA_MAX_BYTES}",
            name="mae_metadata_size",
        ),
        Index("idx_mae_occurred", "occurred_at"),
        Index("idx_mae_workspace_occurred", "workspace_id", "occurred_at"),
        # Partial: agent_id is non-NULL on every P0 row; the partial form
        # anticipates the P1 unbound-traffic extension (agent-less rows).
        Index(
            "idx_mae_agent_occurred",
            "agent_id",
            "occurred_at",
            postgresql_where=text("agent_id IS NOT NULL"),
        ),
        # #3165 (f85_3165): the readers' "who read context C" filter. Rows
        # written without a context (refused requests) are left out.
        Index(
            "idx_mae_context_occurred",
            "context_id",
            "occurred_at",
            postgresql_where=text("context_id IS NOT NULL"),
        ),
        # #3165 (f86_3165): the account's rows, for the erasure UPDATE
        # ``WHERE user_id = :u`` and the readers' account filter once people
        # are recorded at ``all``.
        Index("idx_mae_user_occurred", "user_id", "occurred_at"),
    )
