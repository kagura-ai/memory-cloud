"""Public MCP usage events (#2678): one row per completed public ``tools/call``.

``public_mcp_usage_events`` is the durable, privacy-minimised stream behind the
anonymous public MCP endpoint (#2675). A row carries the server-resolved
endpoint identity, the tool (one of the five public names or ``other``), the
outcome, timing and bounded document observations keyed by an opaque HMAC
``doc_key``. It never carries query text, result text, memory ids, the raw
session id, an IP address, a user agent or any name.

``kind='gap'`` rows record telemetry loss in the same stream (events dropped
because the queue was full, a write failed, or the process shut down); they
carry no workspace data and appear in every export scope.

No foreign keys on the events table (audit posture, as
``memory_access_events``): rows outlive endpoints, so an unpublish and
re-publish is visible as a change of ``endpoint_id``.

Export order is ``(epoch, txid, id)`` (#3060): ``txid`` is the inserting
top-level transaction (``pg_current_xact_id()``), which with the snapshot
``xmin`` horizon gives a cursor that cannot skip a late commit
(``services/public_mcp_usage_events.py``). ``epoch`` is the export epoch
stored in ``public_mcp_usage_retention`` when the row was inserted, read by
the column default ``public_mcp_usage_epoch()`` under a shared advisory lock;
a raise takes that lock exclusively (``services/public_mcp_usage_epoch.py``),
so the rows of an older epoch are final and sort before every later row even
after a restore restarted the transaction counter. No code names ``epoch`` in
an INSERT: the default (and its lock) is what makes an older epoch final. The
inserting session must be READ COMMITTED (the default), so the function's
read after the lock wait sees a raise that just committed.

CHECK constraints are rendered from the module tuples below byte-identically
to the migration literals (``f28_2678_public_mcp_usage_events``,
``f67_3035_public_visitors``); new values are APPENDED, never reordered.

``route`` and ``caller`` (#3035) say where a ``tool_call`` row came from: the
public MCP endpoint (``mcp``, always ``anonymous``) or a REST public search of
the endpoint's context made with an API key bound to that context (``rest``,
``bound_key``). Anonymous REST public searches are never recorded. A REST row
has no session, so its ``era`` is ``stateless`` and its tool is the search
tool. NULL in either column is a gap row, or a row written before the columns
existed (all of those were public MCP calls).

``public_mcp_daily_visitors`` (#3035) holds the distinct visitor keys a
server reported with a bound key, one row per endpoint, UTC day and key. A
key is an HMAC of the day, the endpoint and the reported value; no column
refers to an event, a call, a time of day or an API key.

``public_mcp_usage_day_counts`` (#3053) holds the ``tool_call`` events per
endpoint, UTC day, workspace, tool, outcome, route and caller; the days in
``public_mcp_usage_closed_days`` are complete there and the owner statistics
read them from it (``services/public_mcp_usage_rollup.py``).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    DDL,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    event,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import CHAR, UUID
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base
from models.json_types import NullableJSONB

PMU_KINDS: tuple[str, ...] = ("tool_call", "gap")
PMU_TOOLS: tuple[str, ...] = (
    "recall",
    "reference",
    "explore",
    "list_tags",
    "get_context_info",
    "other",
)
PMU_OUTCOMES: tuple[str, ...] = (
    "success",
    "degraded",
    "denied",
    "rate_limited",
    "invalid_request",
    "error",
    "cancelled",
)
PMU_ERAS: tuple[str, ...] = ("session", "stateless")
PMU_GAP_REASONS: tuple[str, ...] = ("queue_full", "write_failed", "shutdown")

# Who made a recorded call (#3035): an anonymous public MCP caller, or a server
# holding an API key bound to the context (REST public search only).
PMU_CALLER_ANONYMOUS = "anonymous"
PMU_CALLER_BOUND_KEY = "bound_key"
PMU_CALLERS: tuple[str, ...] = (PMU_CALLER_ANONYMOUS, PMU_CALLER_BOUND_KEY)
# Which surface answered it (#3035).
PMU_ROUTE_MCP = "mcp"
PMU_ROUTE_REST = "rest"
PMU_ROUTES: tuple[str, ...] = (PMU_ROUTE_MCP, PMU_ROUTE_REST)
# The search tool: a call with this tool is a search (a REST row's tool).
PMU_SEARCH_TOOL = "recall"
# A REST request has no session: its era.
PMU_REST_ERA = "stateless"

# 4 KB JSONB cap (the llm_call_log / memory_access_events precedent).
PMU_DOCUMENTS_MAX_BYTES = 4096

# The inserting top-level transaction id as a bigint (xid8 never wraps).
PMU_TXID_DEFAULT = "pg_current_xact_id()::text::bigint"

# #3060: the export epoch of an inserted row. The function takes the epoch
# lock shared and reads the stored epoch (0 without a retention row). It is
# VOLATILE (it locks, and each statement gets a fresh snapshot under READ
# COMMITTED, so the read after a lock wait sees a raise that just committed)
# and pins the search_path it was created with, so an insert from a session
# with another search_path still finds the retention table. Byte-identical to
# the literal in alembic f72_3060_usage_epoch.
PMU_EPOCH_FUNCTION_DDL = """CREATE OR REPLACE FUNCTION public_mcp_usage_epoch() RETURNS bigint
LANGUAGE plpgsql VOLATILE
SET search_path FROM CURRENT
AS $$
BEGIN
  PERFORM pg_advisory_xact_lock_shared(hashtextextended('public_mcp_usage:epoch', 0));
  RETURN COALESCE((SELECT epoch FROM public_mcp_usage_retention WHERE id = 1), 0);
END $$"""
PMU_EPOCH_DEFAULT = "public_mcp_usage_epoch()"
# The key of the epoch lock (shared by every insert, exclusive for a raise).
PMU_EPOCH_LOCK_KEY_SQL = "hashtextextended('public_mcp_usage:epoch', 0)"

PMU_TOOL_CALL_SHAPE = (
    "kind <> 'tool_call' OR (endpoint_id IS NOT NULL AND workspace_id IS NOT NULL "
    "AND context_id IS NOT NULL AND resource_pk IS NOT NULL AND resource_id IS NOT NULL "
    "AND tool IS NOT NULL AND outcome IS NOT NULL AND era IS NOT NULL "
    "AND duration_ms IS NOT NULL)"
)
PMU_GAP_SHAPE = (
    "kind <> 'gap' OR (dropped_count IS NOT NULL AND gap_started_at IS NOT NULL "
    "AND gap_ended_at IS NOT NULL AND gap_reason IS NOT NULL)"
)


def _in_list(values: tuple[str, ...]) -> str:
    return ", ".join(repr(v) for v in values)


class PublicMcpUsageEvent(Base):
    """One completed public ``tools/call``, or one recorded telemetry gap."""

    __tablename__ = "public_mcp_usage_events"

    # Storage order; the second key of the export cursor. Never exported.
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # The id a consumer stores.
    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, unique=True, server_default=func.gen_random_uuid()
    )
    txid: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text(PMU_TXID_DEFAULT)
    )
    # #3060: the first key of the export order; never named in an INSERT.
    epoch: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text(PMU_EPOCH_DEFAULT)
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    endpoint_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    context_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    resource_pk: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    resource_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tool: Mapped[str | None] = mapped_column(String(32), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    era: Mapped[str | None] = mapped_column(String(10), nullable=True)
    protocol_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    continuation: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    documents: Mapped[list | None] = mapped_column(NullableJSONB, nullable=True)
    documents_truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    session_key: Mapped[str | None] = mapped_column(CHAR(32), nullable=True)
    client_family: Mapped[str | None] = mapped_column(String(32), nullable=True)
    dropped_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gap_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    gap_ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    gap_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # #3035: who made the call and which surface answered it (NULL: a gap row,
    # or a row written before f67).
    caller: Mapped[str | None] = mapped_column(String(16), nullable=True)
    route: Mapped[str | None] = mapped_column(String(8), nullable=True)

    __table_args__ = (
        CheckConstraint(f"kind IN ({_in_list(PMU_KINDS)})", name="valid_pmue_kind"),
        CheckConstraint(f"tool IS NULL OR tool IN ({_in_list(PMU_TOOLS)})", name="valid_pmue_tool"),
        CheckConstraint(
            f"outcome IS NULL OR outcome IN ({_in_list(PMU_OUTCOMES)})",
            name="valid_pmue_outcome",
        ),
        CheckConstraint(f"era IS NULL OR era IN ({_in_list(PMU_ERAS)})", name="valid_pmue_era"),
        CheckConstraint(
            f"gap_reason IS NULL OR gap_reason IN ({_in_list(PMU_GAP_REASONS)})",
            name="valid_pmue_gap_reason",
        ),
        CheckConstraint("duration_ms IS NULL OR duration_ms >= 0", name="pmue_duration_ms"),
        CheckConstraint("dropped_count IS NULL OR dropped_count >= 1", name="pmue_dropped_count"),
        CheckConstraint(
            f"documents IS NULL OR octet_length(documents::text) <= {PMU_DOCUMENTS_MAX_BYTES}",
            name="pmue_documents_size",
        ),
        CheckConstraint(PMU_TOOL_CALL_SHAPE, name="pmue_tool_call_shape"),
        CheckConstraint(PMU_GAP_SHAPE, name="pmue_gap_shape"),
        CheckConstraint(
            f"caller IS NULL OR caller IN ({_in_list(PMU_CALLERS)})", name="valid_pmue_caller"
        ),
        CheckConstraint(
            f"route IS NULL OR route IN ({_in_list(PMU_ROUTES)})", name="valid_pmue_route"
        ),
        # The previous release's order; kept while it may still run (#3060).
        Index("ix_pmue_txid_id", "txid", "id"),
        Index("ix_pmue_epoch_txid_id", "epoch", "txid", "id"),
        Index("ix_pmue_occurred_at", "occurred_at"),
        Index(
            "ix_pmue_endpoint_occurred",
            "endpoint_id",
            "occurred_at",
            postgresql_where=text("endpoint_id IS NOT NULL"),
        ),
        # f67 adds the statistics ``pmue_day_counts_stats`` (day, tool,
        # outcome) for the owner's day counts and a lower
        # ``autovacuum_vacuum_insert_scale_factor`` on the table; neither is
        # declared here (create_all does not build them).
    )


# create_all() builds the epoch function before the events table whose default
# calls it (the migration creates it in f72).
event.listen(
    PublicMcpUsageEvent.__table__,
    "before_create",
    DDL(PMU_EPOCH_FUNCTION_DDL).execute_if(dialect="postgresql"),
)


class PublicMcpDocKey(Base):
    """Maps an opaque ``doc_key`` back to the resource's own document id.

    Lets an owner-side reader resolve a key to the currently public document
    without inverting the HMAC. Rows follow the resource on erasure.
    """

    __tablename__ = "public_mcp_doc_keys"

    resource_pk: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("resources.id", ondelete="CASCADE"),
        primary_key=True,
    )
    doc_key: Mapped[str] = mapped_column(CHAR(32), primary_key=True)
    resource_doc_id: Mapped[str] = mapped_column(String(255), nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


# The shape of a stored visitor key: 32 lowercase hex, never a raw value.
PMDV_VISITOR_KEY_SHAPE = "visitor_key ~ '^[0-9a-f]{32}$'"


class PublicMcpDailyVisitor(Base):
    """One distinct visitor key of one endpoint and UTC day (#3035).

    Written by the usage writer in transactions of their own, never with
    event rows, and only in groups (``services/public_mcp_usage_writer.py``).
    No foreign key (the events' audit posture); aged out with the events.
    """

    __tablename__ = "public_mcp_daily_visitors"

    endpoint_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    visitor_key: Mapped[str] = mapped_column(CHAR(32), primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)

    __table_args__ = (
        CheckConstraint(PMDV_VISITOR_KEY_SHAPE, name="pmdv_visitor_key_shape"),
        Index("ix_pmdv_day", "day"),
    )


class PublicMcpUsageRetention(Base):
    """Singleton purge mark and export epoch.

    Every purged event is at or below ``(purged_through_epoch,
    purged_through_txid, purged_through_id)``: a cursor below the mark may
    have missed purged rows and is answered with ``cursor_expired``. ``epoch``
    is the export epoch new events get (#3060); it only grows. The migration
    inserts row 1; every reader treats a missing row as epoch 0 and mark 0.
    """

    __tablename__ = "public_mcp_usage_retention"

    # A singleton keyed by the literal 1 (the migration inserts it): no sequence,
    # and the defaults are written the way the migration writes them, so
    # create_all() and `alembic upgrade head` build the same table.
    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    purged_through_txid: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    purged_through_id: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    purged_total: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    purged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # #3060: the current export epoch, the mark's epoch, and when it was raised.
    epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    purged_through_epoch: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    epoch_raised_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        CheckConstraint("id = 1", name="pmur_singleton"),
        CheckConstraint("epoch >= 0", name="pmur_epoch_nonnegative"),
    )


class PublicMcpUsageDayCount(Base):
    """The ``tool_call`` events of one endpoint and UTC day, by kind of call (#3053).

    ``route`` and ``caller`` carry the defaults the statistics apply to an
    event that has none (a public MCP call by an anonymous caller). The
    usage writer adds a batch's calls in the batch's transaction; closing a
    day counts the day again from the events. A day's rows equal its events
    once the day is in ``public_mcp_usage_closed_days``. No foreign key (the
    events' audit posture); aged out with the events.
    """

    __tablename__ = "public_mcp_usage_day_counts"

    endpoint_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tool: Mapped[str] = mapped_column(String(32), primary_key=True)
    outcome: Mapped[str] = mapped_column(String(16), primary_key=True)
    route: Mapped[str] = mapped_column(String(8), primary_key=True)
    caller: Mapped[str] = mapped_column(String(16), primary_key=True)
    calls: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        CheckConstraint("calls > 0", name="pmudc_calls_positive"),
        Index("ix_pmudc_day", "day"),
    )


class PublicMcpUsageClosedDay(Base):
    """A UTC day whose rows in ``public_mcp_usage_day_counts`` equal its events (#3053).

    Written by the hourly close (``services/public_mcp_usage_rollup.py``);
    deleted by the retention purge with the day's counts.
    """

    __tablename__ = "public_mcp_usage_closed_days"

    day: Mapped[date] = mapped_column(Date, primary_key=True, autoincrement=False)
    closed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
