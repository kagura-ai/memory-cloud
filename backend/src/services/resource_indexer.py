"""Resource Indexer Service for incremental indexing.

Issue #238: Incremental indexer for Public Contexts.

Responsibilities:
- Process pending resource events since last_offset
- Project JSONB payload into searchable representation
- Apply upsert/delete operations to Qdrant
- Track indexer state and metrics
"""

from __future__ import annotations

# Standard library imports (PEP8)
import asyncio
import json  # Issue #262: JSON serialization for Memory content
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast
from uuid import NAMESPACE_DNS, UUID, uuid4, uuid5  # Issue #262: uuid5 for deterministic point_id

# Third-party imports (PEP8)
from qdrant_client.http.exceptions import UnexpectedResponse
from qdrant_client.models import PointStruct, SparseVector
from sqlalchemy import ColumnElement, and_, case, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

# Local application imports (PEP8)
from db.base import isolated_session
from db.point_writer_lock import hold_point_writer_lock, try_exclude_point_writers
from db.qdrant import (
    KAGURA_MEMORIES_BM25_VECTOR_NAME,
    KAGURA_MEMORIES_VECTOR_NAME,
    add_memory_to_qdrant,
    delete_chunk_points,
    delete_points_from_qdrant,
    ensure_kagura_memories_collection,
    get_qdrant_client,
    retrieve_vectors_and_contexts,
)
from models.auth import Context, Workspace
from models.memory import (  # Issue #262: Memory model for resource data storage
    SOURCE_TYPE_CONNECTOR,
    Memory,
)
from models.resource import IndexerState, Resource, ResourceEvent, ResourceSchema
from services.context_routing import resolve_collection_name, resolve_context_routing
from services.embedding_service import EmbeddingService
from services.keyword_stats import (
    apply_keyword_lengths,
    memory_field_stats,
    memory_keyword_lengths,
    resource_fulltext_avgdl,
    resource_keyword_lengths,
)
from services.memory_counts import count_live_memories
from services.plan_suspension import ingest_suspended
from services.quota_service import QuotaService
from utils.content_chunks import resource_context_summary
from utils.datetime import to_utc_iso, utcnow
from utils.exceptions import QdrantError
from utils.logger import get_logger
from utils.sparse_vector import build_resource_sparse_vector
from utils.text import normalize_for_search
from utils.tokenizer import tokenize_for_search

logger = get_logger(__name__)

# #896: Memory.source_uri is String(2048); a longer worker-supplied URI is
# dropped (not truncated) so a corrupted slack:// prefix can't break
# find_by_channel and a flush DataError can't poison the event offset.
_SOURCE_URI_MAX_LEN = 2048

# #2254: how many skipped events ``indexer_state.metrics`` keeps. The oldest
# ones, in event order: a rewind to the lowest id re-covers everything after it,
# so a capped list still gives the operator the right target.
MAX_RECORDED_FAILED_EVENTS = 20

#: #2478: the bound on the post-commit drain of retired version points (the
#: lookup and the deletes), the indexer's sibling of forget's
#: ``FORGET_POINT_DELETE_TIMEOUT_SECONDS``. The drain holds the point writers
#: out while it runs and every new writer queues behind it, so a stalled
#: vector store must not hold them past this; what is left goes to the orphan
#: sweep.
RETIRED_POINT_DELETE_TIMEOUT_SECONDS = 2.0


def recorded_failed_events(metrics: Any) -> list[dict[str, Any]]:
    """The skipped events held in an ``indexer_state.metrics`` value (#2254).

    The column is plain JSONB that the runbook edits by hand, so anything else
    reads as no record. So does an entry without an integer ``event_id``: the
    batch commit sorts the record by it (#2477), and one such entry would roll
    back every batch from then on.
    """
    failed_events = metrics.get("failed_events") if isinstance(metrics, dict) else None
    if not isinstance(failed_events, list):
        return []
    return [
        entry
        for entry in failed_events
        if isinstance(entry, dict) and type(entry.get("event_id")) is int
    ]


def merge_failed_events(
    recorded: list[dict[str, Any]], new: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The row's record plus a batch's failures, oldest first, capped (#2254).

    A batch that fails on later events must not hide an older skipped event:
    the rewind target is the lowest id. An event that failed again keeps one
    entry, the new one.
    """
    by_event_id = {entry["event_id"]: entry for entry in [*recorded, *new]}
    return [by_event_id[event_id] for event_id in sorted(by_event_id)][:MAX_RECORDED_FAILED_EVENTS]


@dataclass
class IndexerMetrics:
    """Metrics from indexer run.

    ``failed_events`` is the row's record of the events runs gave up on
    (``event_id``, ``doc_id``, ``error_class``; no message, the row must not
    keep event content). Nothing retries them once the offset has moved past
    them, which happens as soon as a later event succeeds, so the list is the
    operator's rewind target (docs/ops/resource-indexer-backfill.md).
    ``process_incremental`` takes the record and returns it: a committed batch
    drops the entries it ran again and adds its own failures, any other run
    (held back, nothing pending, rolled back) leaves it as it was. A batch with
    no failures keeps it too; only an operator rewind or clear acts on it
    (#2477).

    ``batch_committed`` says the batch's outcome is durable, and
    ``stopped_at_busy_lock`` that the batch ended before an event whose lock
    was held (#2904; the job's drain stops there, #3038). Neither is stored.
    """

    applied_upserts: int = 0
    applied_deletes: int = 0
    lag_seconds: float = 0.0
    errors: int = 0
    duration_ms: int = 0
    skipped: bool = False
    reason: str | None = None
    failed_events: list[dict[str, Any]] = field(default_factory=list)
    batch_committed: bool = False
    stopped_at_busy_lock: bool = False

    def to_dict(self) -> dict:
        """Convert to dictionary for JSONB storage."""
        return {
            "applied_upserts": self.applied_upserts,
            "applied_deletes": self.applied_deletes,
            "lag_seconds": self.lag_seconds,
            "errors": self.errors,
            "duration_ms": self.duration_ms,
            "skipped": self.skipped,
            "reason": self.reason,
            "failed_events": self.failed_events[:MAX_RECORDED_FAILED_EVENTS],
        }


# Mirrors ``IndexerSkippedReason`` (Literal) in ``api/routes/resource_indexer.py``.
# Kept here so the read service can degrade unknown DB values to None *before*
# they hit the pydantic boundary — see the wire-shape Literal for the source
# of truth and add new enum values to BOTH places (the OpenAPI snapshot test
# fails when they drift).
_KNOWN_SKIPPED_REASONS: frozenset[str] = frozenset(
    {
        "no_pending_events",
        "schema_not_found",
        "context_not_found",
        "empty_valid_points",
        "resource_entity_missing",
        "memories_per_day_exceeded",  # #1549: batch deferred to the UTC reset
        "plan_suspended",  # #1939: the plan no longer carries this ingest
        "memory_limit_exceeded",  # #1939: workspace memory limit reached
    }
)


def _pending_after_offset(state_id: int) -> ColumnElement[bool]:
    """Events of one ``indexer_state`` row's resource after its committed offset.

    Read from the row in the same statement, so a caller never compares with
    an offset it read earlier. The resource is resolved as
    ``process_incremental`` resolves it (``resolve_resource_pk``: the slug in
    the context's workspace), so a legacy row whose ``resource_pk`` is NULL
    sees the events the indexer applies for it.
    """
    resolved_pk = (
        select(Resource.id)
        .join(Context, Context.workspace_id == Resource.workspace_id)
        .where(
            Context.id == IndexerState.context_id,
            Resource.resource_id == IndexerState.resource_id,
        )
        .correlate(IndexerState)
        .scalar_subquery()
    )
    return and_(
        IndexerState.id == state_id,
        ResourceEvent.resource_pk == resolved_pk,
        ResourceEvent.id > IndexerState.last_offset,
    )


async def has_pending_events(db: AsyncSession, state_id: int) -> bool:
    """Whether the resource of an ``indexer_state`` row has events after its offset (#3038)."""
    found = await db.scalar(
        select(exists().where(_pending_after_offset(state_id)).select_from(ResourceEvent))
    )
    return bool(found)


async def pending_event_count(
    db: AsyncSession, resource_pk: UUID, state_row: IndexerState | None
) -> int:
    """How many events of a resource the target has not applied yet (#3038).

    The events after the target's committed offset; all of the resource's
    events when the target has no ``indexer_state`` row yet (the indexer
    starts from offset 0).
    """
    offset = 0 if state_row is None else state_row.last_offset
    count = await db.scalar(
        select(func.count())
        .select_from(ResourceEvent)
        .where(ResourceEvent.resource_pk == resource_pk, ResourceEvent.id > offset)
    )
    return int(count or 0)


async def get_indexer_status_for_context(
    db: AsyncSession,
    context: Context,
    *,
    recent_event_limit: int = 5,
) -> dict[str, Any]:
    """Read-only snapshot of indexer state + recent ingest events for a Context.

    Issue #326: backing data for ``GET /resources/{id}/indexer-status``.

    The reader intentionally lives outside ``ResourceIndexer`` because that
    class wires up Qdrant + embedding clients eagerly in ``__init__`` — read
    endpoints shouldn't pay that setup cost or fail when Qdrant is down.

    Sort contract for the dual-row transition (Phase 1 shadow column, see
    ``models.resource`` module docstring): rows whose ``resource_pk`` is
    populated take precedence over legacy ``resource_pk=NULL`` rows sharing
    the same context. Under the partial UNIQUE index
    ``uq_indexer_state_resource_context`` this always yields at most one
    authoritative row; ordering by ``id DESC`` is the tiebreaker for the
    worst case during an in-flight writer migration.

    Args:
        db: Async DB session.
        context: Pre-resolved Context (caller already checked workspace access).
        recent_event_limit: Max ingest events to return, newest first.

    Returns:
        Dict with:
            ``resource_id``: echo of ``context.resource_id``.
            ``state``: indexer state dict or ``None`` if indexer never ran
                for this context.
            ``recent_events``: list of event dicts (up to ``recent_event_limit``).
            ``pending_events``: the resource's events after the target's
                offset (#3038), ``None`` when the Resource row is missing.
    """
    resource_id = context.resource_id
    assert resource_id is not None, "resolve_resource_by_slug returns only slugged contexts"

    # Cross-tenant safety (Copilot review #347): filter satellite tables by
    # the authoritative ``resources.id`` (UUID) rather than the slug. The
    # ``contexts.resource_id`` global UNIQUE only covers active rows — a
    # soft-deleted context releases the slug, so a string-only filter could
    # surface events from a previously-deleted resource (potentially a
    # different workspace) once the slug is reused. The Resource entity
    # row, by contrast, is workspace-scoped (``UniqueConstraint(workspace_id,
    # resource_id)``) and is what every satellite table's ``resource_pk``
    # FK actually points at.
    resource_pk = (
        await db.execute(
            select(Resource.id).where(
                Resource.workspace_id == context.workspace_id,
                Resource.resource_id == resource_id,
            )
        )
    ).scalar_one_or_none()

    # IndexerState lookup carries its own workspace boundary via
    # ``context_id`` (Context FK is workspace-scoped), so the dual-row
    # ordering contract from the docstring is restored here: prefer the
    # post-#323 row with ``resource_pk`` populated, fall back to a legacy
    # ``resource_pk IS NULL`` row scoped by slug + context_id when only the
    # legacy form exists. ``id DESC`` is the secondary tiebreaker.
    # Build the slug/pk predicate. The dual-row fallback is genuinely a
    # disjunction during Phase 1: when a Resource row is present, accept
    # either the ``resource_pk``-populated row OR the legacy ``resource_pk
    # IS NULL`` row that still carries the matching slug — both can exist
    # for the same logical state until the writer migration drains the
    # NULL bucket. Without the OR, a context that hasn't been re-written
    # since #323 would surface ``state: null`` despite legacy state being
    # present. When the Resource row is absent, fall back to slug-only
    # (workspace boundary still comes from context_id).
    state_row = await load_indexer_state_row(db, context.id, resource_pk, resource_id)

    # ResourceEvent has no context_id column, so the slug alone is NOT a
    # workspace boundary — a soft-deleted context can release its slug for
    # reuse and surface old events from a prior workspace. Filter strictly
    # by the authoritative ``resource_pk`` here. If the Resource entity row
    # is genuinely missing (shouldn't happen for a slug that resolved
    # through ``resolve_resource_by_slug``), fail-safe to empty events
    # rather than fall back to slug filtering — "no recent activity" is
    # always preferable to a cross-tenant leak.
    events: Sequence[ResourceEvent]
    if resource_pk is None:
        events = []
    else:
        events = (
            (
                await db.execute(
                    select(ResourceEvent)
                    .where(ResourceEvent.resource_pk == resource_pk)
                    .order_by(ResourceEvent.id.desc())
                    .limit(recent_event_limit)
                )
            )
            .scalars()
            .all()
        )

    state_dict = None if state_row is None else sanitized_indexer_state(state_row)

    event_dicts = []
    for ev in events:
        created_iso = to_utc_iso(ev.created_at)
        event_dicts.append(
            {
                "id": ev.id,
                "op": ev.op,
                "doc_id": ev.doc_id,
                "version": ev.version,
                "created_at": created_iso,
            }
        )

    return {
        "resource_id": resource_id,
        "state": state_dict,
        "recent_events": event_dicts,
        "pending_events": (
            None if resource_pk is None else await pending_event_count(db, resource_pk, state_row)
        ),
    }


async def load_indexer_state_row(
    db: AsyncSession, context_id: UUID, resource_pk: UUID | None, resource_id: str
) -> IndexerState | None:
    """The authoritative ``indexer_state`` row of one resource context, or ``None``.

    Prefers the row with ``resource_pk`` populated; falls back to a legacy
    ``resource_pk IS NULL`` row of the same slug and context (the Phase 1
    dual-row contract, see ``get_indexer_status_for_context``). The workspace
    boundary comes from ``context_id``.
    """
    if resource_pk is not None:
        state_predicate = or_(
            IndexerState.resource_pk == resource_pk,
            (IndexerState.resource_pk.is_(None)) & (IndexerState.resource_id == resource_id),
        )
    else:
        state_predicate = IndexerState.resource_id == resource_id

    return (
        await db.execute(
            select(IndexerState)
            .where(
                IndexerState.context_id == context_id,
                state_predicate,
            )
            .order_by(
                # Prefer rows with resource_pk populated when both exist.
                IndexerState.resource_pk.is_(None).asc(),
                IndexerState.id.desc(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()


def sanitized_indexer_state(state_row: IndexerState, now: datetime | None = None) -> dict[str, Any]:
    """The owner-visible indexer state of one row (#326), sanitised (#2679).

    ``lag_seconds`` is the age of the last run (``now - last_run_at``), not an
    ingest lag; ``None`` when the indexer never ran. ``metrics`` carries only
    counters and a known skip reason: no error text, no failed event ids (only
    their count), nothing else from the JSONB column.

    Args:
        state_row: The ``indexer_state`` row.
        now: Clock override (aware UTC); defaults to the current time.
    """
    last_run_at = state_row.last_run_at
    lag_seconds: float | None
    if last_run_at is None:
        lag_seconds = None
    else:
        # `last_run_at` is stored as naive UTC; compare against timezone-aware now().
        if last_run_at.tzinfo is None:
            last_run_at_utc = last_run_at.replace(tzinfo=UTC)
        else:
            last_run_at_utc = last_run_at
        lag_seconds = ((now or datetime.now(tz=UTC)) - last_run_at_utc).total_seconds()

    metrics_raw = state_row.metrics or {}
    # Coerce ``metrics.reason`` to the known enum set the API surfaces.
    # The wire schema (`IndexerSkippedReason` Literal in
    # ``api/routes/resource_indexer.py``) is a strict pydantic enum;
    # if an older DB row carries a reason string the API doesn't know
    # about, blindly passing it through would 500 on response_model
    # validation. Degrade unknowns to None so the panel gracefully
    # shows "skipped" without an Alert text — matching the behavior
    # the route's `IndexerSkippedReason` docstring promises.
    skipped_reason: str | None
    if metrics_raw.get("skipped"):
        raw_reason = metrics_raw.get("reason")
        skipped_reason = raw_reason if raw_reason in _KNOWN_SKIPPED_REASONS else None
    else:
        # Don't surface a stale reason after a successful re-run.
        skipped_reason = None

    return {
        "job_status": state_row.job_status,
        "last_run_at": to_utc_iso(last_run_at),
        "next_run_at": to_utc_iso(state_row.next_run_at),
        "active_version": state_row.active_version,
        "last_offset": state_row.last_offset,
        "lag_seconds": lag_seconds,
        "metrics": {
            "applied_upserts": int(metrics_raw.get("applied_upserts", 0) or 0),
            "applied_deletes": int(metrics_raw.get("applied_deletes", 0) or 0),
            "errors": int(metrics_raw.get("errors", 0) or 0),
            "failed_events": len(recorded_failed_events(metrics_raw)),
            "skipped_reason": skipped_reason,
        },
    }


def resource_point_source(resource_id: str, doc_id: str, version: int | None) -> str:
    """The natural key a resource point's id is derived from."""
    return f"{resource_id}:{doc_id}:v{version}"


def resource_point_id(resource_id: str, doc_id: str, version: int | None) -> UUID:
    """The vector store point id of one version of a resource document.

    Deterministic (uuid5), so indexing the same version twice writes the same
    point. The Memory row keeps it in ``summary_embedding_id`` (#1829).
    """
    return uuid5(NAMESPACE_DNS, resource_point_source(resource_id, doc_id, version))


def owns_resource_point(memory: Memory) -> bool:
    """Whether ``memory`` is a row the indexer wrote, owning an indexer point.

    ``details.resource_id`` alone does not say so: ``remember(external_id=...)``
    sets it on memories the API wrote, whose point is their own id. An indexer
    row carries the full natural key and names the point derived from it.
    For the code that addresses the indexer's point. Whether an automated pass
    leaves a row to its source is decided by
    ``models.memory.resource_owned_predicate`` instead (#2996), which does not
    check the uuid5: a row whose ``details`` key was edited after indexing is
    resource-owned there and not here.
    """
    return names_own_resource_point(
        memory.summary_embedding_id,
        memory.resource_id,
        memory.resource_doc_id,
        memory.resource_version,
    )


def owns_resource_point_by_details(memory: Any) -> bool:
    """``owns_resource_point`` read from ``details`` instead of the generated columns.

    For code that runs after an UPDATE in the same session: the generated
    columns (``resource_id``, ``resource_doc_id``, ``resource_version``) are
    expired by it, and reading one there would start a lazy load. Mirrors
    their SQL: the strings as stored, the version only when it is all digits.
    """
    details = memory.details if isinstance(memory.details, dict) else {}
    resource_id = details.get("resource_id")
    doc_id = details.get("doc_id")
    raw_version = details.get("version")
    version: int | None = None
    if isinstance(raw_version, (int, str)) and not isinstance(raw_version, bool):
        text = str(raw_version)
        if text.isascii() and text.isdigit():
            version = int(text)
    return names_own_resource_point(
        memory.summary_embedding_id,
        resource_id if isinstance(resource_id, str) else None,
        doc_id if isinstance(doc_id, str) else None,
        version,
    )


def names_own_resource_point(
    point_id: UUID | None,
    resource_id: str | None,
    doc_id: str | None,
    version: int | None,
) -> bool:
    """``owns_resource_point`` on a row's column values (#2065)."""
    if resource_id is None or doc_id is None or version is None:
        return False
    return point_id == resource_point_id(resource_id, doc_id, version)


async def unshared_point_id(db: AsyncSession, memory_id: UUID, point_id: UUID) -> UUID | None:
    """``point_id`` — the row ``memory_id``'s point — or ``None`` when another live row names it.

    A resource point's id is derived from the document (#1829), not from the
    context: two live rows can name one point. Deleting it for one row would
    leave the other unsearchable, so every delete path keeps a point another
    live row names. A row whose point is its own id (``point_id == memory_id``)
    skips the lookup. Not scoped by context on purpose: the row to find is one
    in ANOTHER context. Served by the partial index
    idx_memories_summary_embedding_live (#1869). The rule ``forget``, the
    Sleep archive and merge (#2065), the indexer's old-version cleanup, its
    deletes of a document (#2248) and the orphan sweep delete a point by.

    Who owns a shared point: the live row of the context that holds the slug
    (``contexts.resource_id`` equal to the row's resource id, the context
    live), see :func:`detach_resource_rows`. A context that is unpublished or
    changes its ``resource_id`` (``ContextService.update_context``) releases
    the slug and keeps its rows. When another context takes the slug, its
    indexer detaches the former holder's rows before it writes the point
    (``_apply_upsert``), and a rebuild of a row whose context no longer holds
    the slug writes the row's own point instead (``rebuild_point``). Rows a
    release before that rule left naming one point still meet this lookup.
    It is deliberately not scoped by collection: a scope that misreads a
    context mid embedding migration (its rows in two collections under the
    same ids) would delete a point a row still needs, and a false "shared"
    only keeps a point for the sweep.
    """
    if point_id == memory_id:
        return point_id
    # A SAVEPOINT: a failed lookup must not abort the caller's transaction
    # (the Sleep phases call this from a best-effort vector step).
    # One statement: another live row names the point, or the row's context
    # no longer holds the slug (the point is the holder's then).
    async with db.begin_nested():
        kept = await db.execute(
            select(
                or_(
                    exists().where(
                        Memory.summary_embedding_id == point_id,
                        Memory.id != memory_id,
                        Memory.deleted_at.is_(None),
                    ),
                    exists().where(Memory.id == memory_id, _released_row()),
                )
            )
        )
    if kept.scalar():
        logger.info("memory_point_shared_kept", memory_id=str(memory_id), point_id=str(point_id))
        return None
    return point_id


def _released_row() -> ColumnElement[bool]:
    """A row that names a resource point its context does not own.

    The row names a point other than its own id and carries a resource id,
    and its context is gone or no longer holds that slug (it was unpublished
    or took another ``resource_id``). The point is the holder's
    (:func:`detach_resource_rows`), so it is never this row's to write,
    patch or delete. A row without a context is left out (nothing to
    compare).
    """
    holds = exists().where(
        Context.id == Memory.context_id,
        Context.resource_id == Memory.resource_id,
        Context.deleted_at.is_(None),
    )
    return and_(
        Memory.context_id.is_not(None),
        Memory.resource_id.is_not(None),
        Memory.summary_embedding_id.is_not(None),
        Memory.summary_embedding_id != Memory.id,
        ~holds,
    )


async def released_resource_rows(db: AsyncSession, memory_ids: Sequence[UUID]) -> set[UUID]:
    """Those of ``memory_ids`` whose context no longer owns the resource point they name.

    See ``_released_row``. One query, in a SAVEPOINT like the
    shared-point lookups.
    """
    if not memory_ids:
        return set()
    async with db.begin_nested():
        rows = await db.execute(
            select(Memory.id).where(Memory.id.in_(list(memory_ids)), _released_row())
        )
    return {row[0] for row in rows}


async def unshared_point_ids(
    db: AsyncSession, rows: Sequence[tuple[UUID, UUID]]
) -> dict[UUID, UUID | None]:
    """:func:`unshared_point_id` for many rows, in one query (#2459).

    Args:
        db: The session; the lookup runs in a SAVEPOINT, like the single-row
            function, so a failure does not abort the caller's transaction.
        rows: ``(memory_id, point_id)`` pairs, the point each row names. The
            caller pages its input; this sends one ``IN`` list for it.

    Returns:
        Each ``memory_id`` mapped to its ``point_id``, or to ``None`` when
        another live row names that point or the row's context no longer
        holds the slug. The rule is the single-row one: a point under the
        row's own id skips the lookup, and the lookup is scoped by neither
        context nor collection.
    """
    result: dict[UUID, UUID | None] = {}
    lookup: dict[UUID, UUID] = {}
    for memory_id, point_id in rows:
        result[memory_id] = point_id
        if point_id != memory_id:
            lookup[memory_id] = point_id
    if not lookup:
        return result
    # One statement: the live rows naming the points, and the asked rows
    # themselves with whether their context still holds the slug.
    live_namer = and_(
        Memory.summary_embedding_id.in_(set(lookup.values())), Memory.deleted_at.is_(None)
    )
    async with db.begin_nested():
        found = await db.execute(
            select(
                Memory.id,
                Memory.summary_embedding_id,
                live_namer.label("names"),
                _released_row().label("released"),
            ).where(or_(live_namer, Memory.id.in_(list(lookup))))
        )
    named_by: dict[UUID, set[UUID]] = {}
    released: set[UUID] = set()
    for namer_id, point_id, names, is_released in found:
        if names:
            named_by.setdefault(point_id, set()).add(namer_id)
        if is_released and namer_id in lookup:
            released.add(namer_id)
    for memory_id, point_id in lookup.items():
        if named_by.get(point_id, set()) - {memory_id}:
            logger.info(
                "memory_point_shared_kept", memory_id=str(memory_id), point_id=str(point_id)
            )
            result[memory_id] = None
        elif memory_id in released:
            logger.info(
                "memory_point_shared_kept", memory_id=str(memory_id), point_id=str(point_id)
            )
            result[memory_id] = None
    return result


async def context_holds_slug(db: AsyncSession, context_id: UUID, resource_id: str) -> bool:
    """Whether the live context ``context_id`` holds the slug ``resource_id``, locked shared.

    The holder owns the resource points of the slug (:func:`detach_resource_rows`).
    The context row is locked ``FOR SHARE`` when it holds the slug, so a release
    (unpublish, a ``resource_id`` change) waits for the caller's transaction:
    the answer stays true until the point the caller writes is committed.
    """
    held = await db.scalar(
        select(Context.id)
        .where(
            Context.id == context_id,
            Context.resource_id == resource_id,
            Context.deleted_at.is_(None),
        )
        .with_for_update(read=True)
    )
    return held is not None


async def detach_resource_rows(
    db: AsyncSession,
    point_id: UUID,
    *,
    holder_context_id: UUID | None,
    memory_ids: Sequence[UUID] | None = None,
) -> int:
    """Turn the live rows outside ``holder_context_id`` that name ``point_id`` into plain memories.

    The rule: a resource point belongs to the live row of the context that
    holds its slug. A row of any other context that names it (a context that
    released the slug and kept its rows) is detached: it gets a point of its
    own under its row id, with the payload of a plain memory
    (``build_memory_point``) and its own workspace, context and author, and
    ``summary_embedding_id`` = its id. Its content, details and metadata are
    kept. From then on ``resource_owned_predicate()`` and
    ``owns_resource_point`` are false for it: every pass treats it as a plain
    memory.

    The dense vector comes from the shared point while that point still holds
    the row's context's document (its payload ``context_id``), from the row's
    own point when an earlier attempt already wrote one, and otherwise the
    row goes back to ``pending`` under its own id, for the embedding pipeline
    to embed. The keyword (``bm25``) vector is the plain memory's, built from
    the row like the payload, so the point, the row's keyword lengths and a
    later keyword rebuild agree. A row the feed fence or a running erasure
    keeps from a vector write goes back to ``pending`` the same way.

    The rows are locked ``FOR UPDATE NOWAIT`` in id order: a row another
    transaction holds fails the statement with ``lock_not_available``, which
    the indexer treats as a retry of the event (``sync_lock_busy``), so the
    caller never waits on a row of another context. Each row's own point is
    written before its row change is flushed; the caller commits. A retry
    after a rollback reuses the own point an earlier attempt wrote, so it
    never copies a vector the new holder wrote meanwhile.

    Backends: the reads and the write go through ``db.qdrant``, which the
    LanceDB store serves as well.

    Args:
        db: The caller's session; its transaction holds the row locks.
        point_id: The resource point.
        holder_context_id: The context that holds the slug, whose rows stay;
            ``None`` when only ``memory_ids`` are asked for.
        memory_ids: Only these rows (a row found released by its own caller).

    Returns:
        How many rows were detached.
    """
    stmt = select(Memory).where(
        Memory.summary_embedding_id == point_id,
        Memory.deleted_at.is_(None),
    )
    if holder_context_id is not None:
        stmt = stmt.where(Memory.context_id != holder_context_id)
    if memory_ids is not None:
        stmt = stmt.where(Memory.id.in_(list(memory_ids)))
    rows = list(
        (
            await db.execute(
                stmt.order_by(Memory.id)
                .with_for_update(nowait=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return 0
    # The own points are written before the rows' change commits: the orphan
    # sweep, which would take such a point for a stray of a row that still
    # names the shared point, stays out until the caller's transaction ends.
    await hold_point_writer_lock(db)
    by_collection: dict[str, list[Memory]] = {}
    for row in rows:
        collection = await resolve_collection_name(db, cast(UUID, row.context_id))
        by_collection.setdefault(collection, []).append(row)
    for collection, group in by_collection.items():
        found = await retrieve_vectors_and_contexts(
            collection, [str(point_id), *(str(row.id) for row in group)]
        )
        for row in group:
            # Read before the row changes: a flush expires its generated
            # columns, which the payload reads.
            lengths = await write_own_point(db, row, point_id, collection, found)
            row.summary_embedding_id = row.id
            if lengths is None:
                if row.embedding_suppressed_at is None:
                    row.embedding_status = "pending"
                vector = "queued"
            else:
                apply_keyword_lengths(row, lengths)
                vector = "copied"
            await db.flush()
            logger.info(
                "resource_row_detached",
                memory_id=str(row.id),
                point_id=str(point_id),
                vector=vector,
            )
    return len(rows)


async def write_own_point(
    db: AsyncSession,
    row: Memory,
    shared_point: UUID,
    collection: str,
    found: dict[str, tuple[list[float] | None, str | None]],
) -> dict[str, int | None] | None:
    """Write ``row``'s point under its own id from a vector already in ``collection``.

    The dense vector is the shared point's when its payload carries the
    row's context (it still holds that context's document), else the one of
    a point under the row's id (an earlier attempt's copy). The payload and
    the keyword vector are a plain memory's (``build_memory_point``). Nothing
    is written when neither vector is there, or the feed fence or a running
    erasure keeps the row from a vector write. The row itself is not changed.

    Args:
        found: ``retrieve_vectors_and_contexts`` of the shared point and the
            row's id in ``collection``.

    Returns:
        The keyword lengths of the point written, for the row; ``None`` when
        nothing was written (the row is the embedding pipeline's then).
    """
    # Local imports: memory_service imports this module.
    from services.memory_service import build_memory_point
    from services.vector_erasure import embedding_author_current, reconcile_erased_writer
    from utils.exceptions import ManagedDataLockedError

    shared_vector, shared_context = found.get(str(shared_point), (None, None))
    if shared_vector is not None and shared_context == str(row.context_id):
        dense: list[float] | None = shared_vector
    else:
        dense = found.get(str(row.id), (None, None))[0]
    if dense is None:
        return None
    try:
        if not await embedding_author_current(db, row):
            return None
    except ManagedDataLockedError:
        return None
    stats = await memory_field_stats(db, row.context_id)
    payload, sparse_indices, sparse_values = build_memory_point(row, stats)
    await add_memory_to_qdrant(
        user_id=row.user_id,
        memory_id=row.id,
        vector=dense,
        payload=payload,
        workspace_id=str(row.workspace_id),
        context_id=str(row.context_id),
        sparse_indices=sparse_indices,
        sparse_values=sparse_values,
        collection_name=collection,
    )
    await reconcile_erased_writer(db, row)
    return memory_keyword_lengths(payload)


# The ``Memory.source`` and ``Memory.type`` of a row the indexer creates.
INDEXER_SOURCE = "resource_ingest"
RESOURCE_MEMORY_TYPE = "resource_data"


# ``details`` keys the indexer never takes from worker lineage
# (``ResourceIndexer._extract_worker_lineage``): on a row they are user- or
# agent-authored by construction, so a same-version re-index keeps them
# (``_keeps_user_edits``, #2254).
ROW_AUTHORED_DETAILS_KEYS = frozenset({"external_blob", "trigger", "location", "tool_trigger"})


def _keeps_user_edits(
    memory: Memory, new_details: dict[str, Any], context_summary: str
) -> tuple[dict[str, Any], str]:
    """Carry a row's user-authored values over a same-version re-index (#2218).

    Returns the details and the ``context_summary`` the row and its point
    keep: a copy of ``new_details`` with the row's ``ROW_AUTHORED_DETAILS_KEYS``,
    and the row's or the indexer's ``context_summary``.

    - ``details.external_blob`` / ``trigger`` / ``location`` / ``tool_trigger``
      are always kept (#2254). The indexer strips them from worker lineage
      (``external_blob`` and ``trigger`` since #896, ``location`` since
      #1331, ``tool_trigger`` since #1619), so on a row indexed since then
      each is user- or agent-authored (``location``'s only writer is
      ``_apply_location``). Copied as stored; they were validated when
      written. Accepted edge: a row indexed before a key's strip may still
      carry a worker-supplied value, which a replay now keeps instead of
      clearing. A kept
      ``tool_trigger`` is never served as a guardrail while the row is a
      connector row: ``list_tool_triggered`` refuses
      ``source_type='connector'``, which the update branch stamps. Any
      other key comes from the event: worker lineage stays authoritative
      there, so a worker can still clear a key it set.
    - ``context_summary`` is kept when the row was edited since the indexer
      wrote it (``version > 1``: only an API edit or a rollback bumps it,
      #2043) or was not written by the indexer (a ``remember(external_id)``
      row matched by natural key, #2164), unless it is empty. Otherwise the
      indexer's ``context_summary`` (the new truncation) is returned.

    ``importance``, ``tags`` and ``type`` are not touched by a re-index at
    all (the update branch of ``_apply_upsert``).

    Accepted edges: an edit of another versioned field (importance, tags)
    also keeps the old truncation, which on the same version differs from
    the new one only if the schema's fulltext projection changed since; the
    row's ``content`` and the point's text are refreshed either way.
    """
    details = dict(new_details)
    row_details = memory.details or {}
    for key in ROW_AUTHORED_DETAILS_KEYS:
        if row_details.get(key) is not None:
            details[key] = row_details[key]
    user_authored = memory.version > 1 or memory.source != INDEXER_SOURCE
    if user_authored and memory.context_summary:
        return details, memory.context_summary
    return details, context_summary


def project_resource_payload(payload: dict, field_definitions: list[dict[str, Any]]) -> dict:
    """Project a document's fields into its searchable representation.

    Only fields ``field_definitions`` classify as public are kept (a field
    without a classification is public). The public search serves a stored
    point through this function with the resource's latest schema, so a field
    a newer schema made non-public is not served from an older point.

    Args:
        payload: The document's fields (the raw event payload, or the
            ``metadata`` a point stores: the fields public when it was
            indexed).
        field_definitions: The schema's field definitions.

    Returns:
        Dict with: {fulltext_content, facets, sortable, metadata}
    """
    fulltext_parts = []
    facets = {}
    sortable = {}
    metadata = {}

    for field_def in field_definitions:
        field_name = field_def.get("name")
        value = payload.get(field_name)

        if value is None:
            continue

        # Filter out non-public fields
        classification = field_def.get("classification", "public")
        if classification != "public":
            continue

        index_hint = field_def.get("index_hint", "")
        description = field_def.get("description", field_name)

        # Fulltext indexing
        if "fulltext" in index_hint or "vector" in index_hint:
            if isinstance(value, str):
                fulltext_parts.append(f"{description}: {value}")
            elif isinstance(value, (int, float)):
                fulltext_parts.append(f"{description}: {value}")

        # Facets (categorical fields)
        if "facet" in index_hint:
            facets[field_name] = value

        # Sortable (numeric/date fields)
        if "sort" in index_hint:
            sortable[field_name] = value

        # Metadata (all public fields)
        metadata[field_name] = value

    return {
        "fulltext_content": "\n".join(fulltext_parts),
        "facets": facets,
        "sortable": sortable,
        "metadata": metadata,
    }


def public_field_names(field_definitions: list[dict[str, Any]]) -> frozenset[str]:
    """The names of the fields ``field_definitions`` classify as public.

    The rule ``project_resource_payload`` applies: a field without a
    classification is public; a name no definition declares is not.
    """
    return frozenset(
        name
        for field_def in field_definitions
        if isinstance(name := field_def.get("name"), str)
        and field_def.get("classification", "public") == "public"
    )


def resource_document_text(projected: dict[str, Any], doc_id: str) -> str:
    """The text a resource document is embedded and BM25-indexed by.

    The projected fulltext, or a minimal stand-in naming the document when the
    schema projects none.
    """
    return projected["fulltext_content"] or f"Document ID: {doc_id}"


def build_resource_point(
    *,
    context: Context,
    resource_id: str,
    doc_id: str,
    version: int | None,
    content: str,
    projected: dict[str, Any],
    embedding: list[float],
    updated_at: datetime,
    memory_id: UUID,
    user_id: str | None = None,
    tags: list[str] | None = None,
    memory_type: str | None = None,
    context_summary: str | None = None,
    location: dict[str, float] | None = None,
    fulltext_tokens: str | None = None,
    keyword_avgdl: float | None = None,
) -> PointStruct:
    """Build the point of one resource document version.

    The one place the point's id, vectors and payload are put together: the
    indexer (``_apply_upsert``) and the rebuild of a row whose point is gone
    (``rebuild_point``, #1870) both use it, so a rebuilt point has the shape of
    an indexed one.

    Args:
        context: The context the document is indexed into.
        resource_id / doc_id / version: The document's natural key.
        content: ``resource_document_text`` of ``projected``; what
            ``embedding`` was computed from.
        projected: ``ResourceIndexer._project_payload`` of the document.
        embedding: Dense vector of ``content``.
        updated_at: When the document version was ingested.
        memory_id: The Memory row that owns the point.
        user_id: The owning row's author. ``None`` means the context's
            creator, whom a new row is written for; a row found by its
            natural key keeps its own (#2481).
        tags / memory_type / context_summary / location: The owning row's
            editable metadata (#2160, #2218), so an indexed, re-indexed or
            rebuilt point agrees with the row and recall's ``tags`` /
            ``type`` / geo filters match it. ``None`` omits the key (a row
            without a location has none). They are merged under the
            indexer's keys, so they can never shadow the identity or
            isolation keys.
        fulltext_tokens: ``tokenize_for_search(content)`` when the caller
            has it (it stores the token count on the row, #2984); tokenized
            here otherwise.
        keyword_avgdl: The context's average fulltext length of its resource
            points (``services.keyword_stats.resource_fulltext_avgdl``);
            ``None`` = saturation only.
    """
    # Issue #335: sparse BM25 vector from the same text as the dense
    # embedding, so resource points participate in hybrid search instead of
    # scoring zero on BM25. #2984: BM25-weighted with the context's average.
    sparse_indices, sparse_values = build_resource_sparse_vector(
        content, keyword_avgdl, tokens=fulltext_tokens
    )

    # kagura_memories collections are configured with named vectors
    # (dense + sparse bm25); anonymous vectors are rejected at upsert.
    point_vector: dict[str, Any] = {KAGURA_MEMORIES_VECTOR_NAME: embedding}
    if sparse_indices and sparse_values:
        point_vector[KAGURA_MEMORIES_BM25_VECTOR_NAME] = SparseVector(
            indices=sparse_indices, values=sparse_values
        )

    row_metadata: dict[str, Any] = {}
    if tags is not None:
        row_metadata["tags"] = list(tags)
    if memory_type is not None:
        row_metadata["type"] = memory_type
    if context_summary is not None:
        # Normalized like every other writer of this payload key (the memory
        # point build and the metadata patch), so its form never depends on
        # which path wrote the point last.
        row_metadata["context_summary"] = normalize_for_search(context_summary)
    if location is not None:
        row_metadata["location"] = dict(location)
    author = user_id if user_id is not None else str(context.created_by)

    # Qdrant requires a UUID or integer point id, not a string.
    return PointStruct(
        id=str(resource_point_id(resource_id, doc_id, version)),
        vector=point_vector,
        payload={
            # The row's metadata first: the indexer keys below win on a clash.
            **row_metadata,
            "workspace_id": str(context.workspace_id),  # 3-level isolation
            "context_id": str(context.id),  # 3-level isolation
            "user_id": author,  # 3-level isolation
            "resource_id": resource_id,
            "doc_id": doc_id,
            "version": version,
            "content": content,
            "facets": projected["facets"],
            "sortable": projected["sortable"],
            "metadata": projected["metadata"],
            # The event time: the updated_after / updated_before recall
            # filters read it. Not when the point was written.
            "updated_at": to_utc_iso(updated_at),
            # When the point was written (#1869): the orphan sweep's grace
            # period is measured from here, see the upsert in _apply_upsert.
            "indexed_at": to_utc_iso(utcnow()),
            "memory_id": str(memory_id),
            "point_id_source": resource_point_source(resource_id, doc_id, version),
        },
    )


def _fit_memory_room(
    events: Sequence[ResourceEvent],
    known_doc_ids: set[str],
    room: int | None,
    *,
    ignored_event_ids: set[int] | None = None,
) -> tuple[int, int]:
    """Longest prefix of ``events`` that fits ``room`` new memories (#1939).

    Walks the batch in event order, tracking which doc_ids have a live row:
    an upsert of a doc with no live row creates one; a delete of all versions
    (``version is None``) of a live doc frees one; a delete of one version
    frees nothing for certain, but the doc then counts as not live, so a later
    upsert of it is charged as a creation (conservative). Updates of live docs
    and the other deletes always fit. The prefix ends right before the first
    creation that would take the running net past ``room``.

    Args:
        events: The batch, in event order.
        known_doc_ids: doc_ids with a live row before the batch.
        room: Free memory slots in the workspace (may be negative when over
            the limit); ``None`` means unlimited.
        ignored_event_ids: Server-proven obsolete upserts, which neither
            change the live set nor reserve a creation, even across deletes.

    Returns:
        ``(prefix_len, creations)`` — how many leading events to apply and how
        many memories that prefix creates (what the daily quota charges).
    """
    live = set(known_doc_ids)
    net = 0
    creations = 0
    for index, event in enumerate(events):
        if ignored_event_ids and event.id in ignored_event_ids:
            continue
        if event.op == "upsert":
            if event.doc_id in live:
                continue
            if room is not None and net + 1 > room:
                return index, creations
            live.add(event.doc_id)
            net += 1
            creations += 1
        elif event.op == "delete" and event.doc_id in live:
            live.discard(event.doc_id)
            if event.version is None:
                net -= 1
    return len(events), creations


class ResourceRebuildError(Exception):
    """A resource-ingested row's point cannot be rebuilt from the row (#1870)."""


@dataclass(frozen=True)
class RetiredVersionRow:
    """A row the batch hard-deleted, whose version point goes after commit (#2248).

    Attributes:
        memory_id: The deleted row's id.
        version_point: ``resource_point_id`` of the row's version.
        collection: The context's collection.
    """

    memory_id: UUID
    version_point: UUID
    collection: str


def _dense_dimensions(point: PointStruct) -> int:
    """The dense vector's length of a point built by ``build_resource_point``."""
    vector = point.vector
    if isinstance(vector, dict):
        vector = vector.get(KAGURA_MEMORIES_VECTOR_NAME)
    return len(vector) if isinstance(vector, list) else 0


class ResourceIndexer:
    """Incremental indexer for public contexts.

    Issue #238: Processes resource events and updates Qdrant collections.
    """

    def __init__(self, db: AsyncSession):
        """Initialize resource indexer.

        Args:
            db: Database session
        """
        self.db = db
        self.embedding_service = EmbeddingService(db)
        self.qdrant_client = get_qdrant_client()
        # #2164: rows the running batch re-pointed onto their document's
        # point, as (memory_id, previous point id, collection). Drained after
        # the batch commits, cleared when it rolls back.
        self._repointed: list[tuple[UUID, UUID | None, str]] = []
        # #2248: rows the running batch hard-deleted (an old version replaced,
        # a version delete event), whose points are dropped after the batch
        # commits, cleared when it rolls back.
        self._retired: list[RetiredVersionRow] = []
        self._history_changes: Counter[str] = Counter()

    async def process_incremental(
        self,
        resource_id: str,
        context_id: UUID,
        batch_size: int = 100,
        *,
        failed_events: Sequence[dict[str, Any]] = (),
    ) -> IndexerMetrics:
        """Process pending events since last_offset.

        Args:
            resource_id: Resource identifier
            context_id: Context ID
            batch_size: Max events per run (default: 100)
            failed_events: The row's record of skipped events
                (``recorded_failed_events``). The batch commit writes it
                merged with the batch's outcome, so the record never waits for
                a later commit (#2477).

        Returns:
            IndexerMetrics with execution stats, ``failed_events`` the record
            as the row now holds it. A lock the batch could not take at once
            ends it before that event, which is not recorded (#2904).
        """
        start_time = utcnow()
        recorded = list(failed_events)
        metrics = IndexerMetrics(failed_events=list(recorded))
        run_failures: list[dict[str, Any]] = []
        self._repointed = []
        self._retired = []
        self._history_changes.clear()
        from services.quota_service import DailyReservation
        from utils.exceptions import RedisError

        # What the batch took off the daily quota (#2904). The events it does
        # not apply and will run again (a batch that does not commit, the rest
        # of one that stopped at a busy lock) give their share back, or every
        # retry would charge them once more.
        daily_charge: DailyReservation | None = None

        async def give_back(count: int) -> None:
            if daily_charge is None or count <= 0:
                return
            try:
                await QuotaService(self.db).release_memories_per_day(
                    DailyReservation(key=daily_charge.key, count=count)
                )
            except RedisError as e:
                # The charge then expires with the day key (over-counting is
                # the safe direction).
                logger.warning("indexer_daily_quota_release_failed", count=count, error=str(e))

        try:
            # 1. Resolve context first so workspace_id is available for
            # ``resource_pk`` lookup (Issue #390 Phase 2). All satellite
            # queries below filter by resource_pk to avoid the CWE-639
            # slug-reuse leak when a soft-deleted context releases its slug.
            context = await self._get_context(context_id)
            from services.sync_managed_guard import target_fence

            managed_fence = await target_fence(self.db, context_id)
            if managed_fence.legacy is not None:
                from utils.exceptions import ConflictError

                raise ConflictError("Enroll the retained synchronization target before indexing")

            from services.resource_lookup import resolve_resource_pk

            resource_pk = await resolve_resource_pk(self.db, context.workspace_id, resource_id)
            if resource_pk is None:
                # Pre-a97 orphan or writer gap: refuse to index rather than
                # surface potentially cross-tenant rows via slug fallback.
                metrics.skipped = True
                metrics.reason = "resource_entity_missing"
                logger.warning(
                    "indexer_resource_entity_missing",
                    resource_id=resource_id,
                    context_id=context_id,
                )
                return metrics

            # 2. Get or create indexer state
            state = await self._get_or_create_state(resource_id, context_id, resource_pk)
            from services.sync_feed_index import hold_sync_index_receipt

            await hold_sync_index_receipt(self.db, resource_pk, context_id)
            last_offset = state.last_offset

            # 3. Fetch pending events
            events = await self._fetch_events(resource_pk, after_id=last_offset, limit=batch_size)

            if not events:
                metrics.skipped = True
                metrics.reason = "no_pending_events"
                logger.debug(
                    "indexer_no_pending_events",
                    resource_id=resource_id,
                    context_id=context_id,
                    last_offset=last_offset,
                )
                return metrics

            # #1939: a workspace back on Free keeps its resources, but the
            # paid-only ingest is suspended. Nothing is applied and the offset
            # stays put, so the events survive until it re-subscribes; the job
            # re-queues the row (tasks/resource_indexer_job.py).
            if await self._plan_suspended(context, resource_pk):
                metrics.skipped = True
                metrics.reason = "plan_suspended"
                logger.info(
                    "indexer_plan_suspended",
                    resource_id=resource_id,
                    context_id=context_id,
                    workspace_id=str(context.workspace_id),
                )
                return metrics

            # 4. Load schema for JSONB projection
            schema = await self._get_latest_schema(resource_pk)
            if not schema:
                logger.warning(
                    "indexer_schema_not_found",
                    resource_id=resource_id,
                )
                metrics.skipped = True
                metrics.reason = "schema_not_found"
                return metrics

            # Resolve Qdrant collection + per-context EmbeddingService from the
            # same ContextSearchConfig (#334 Layer B + #338 Layer C). Single
            # SELECT per batch — all events share the same context_id.
            collection_name, embedding_service = await resolve_context_routing(
                self.db, context_id, default_service=self.embedding_service
            )

            # Issue #1549: charge the daily memory-creation quota ONCE for the
            # whole batch, up front, for the doc_ids that do not exist yet. A
            # re-index of a known doc (the update branch of _apply_upsert, or a
            # new version that replaces the old row) creates no net row and
            # must not burn the workspace's shared daily budget — one SELECT
            # splits the batch into new vs known. All-or-nothing: a batch that
            # does not fit is left untouched (offset unchanged) and the job
            # re-queues the row for the next UTC midnight, when the counter
            # resets (tasks/resource_indexer_job.py). Deletes create nothing.
            # A batch larger than the whole daily limit never fits, so an
            # operator lowering ``PLAN_*_MEMORIES_PER_DAY`` below ``batch_size``
            # must lower the batch size too.
            if any(event.op == "upsert" for event in events):
                known_doc_ids = await self._existing_resource_doc_ids(
                    resource_id, context, {event.doc_id for event in events}
                )
            else:
                known_doc_ids = set()
            from services.sync_feed_provenance import obsolete_sync_event_ids

            obsolete = await obsolete_sync_event_ids(self.db, events)
            from services.sync_managed_guard import event_applicable

            for event in events:
                if not await event_applicable(self.db, event, context_id):
                    obsolete.add(event.id)
            batch_len, new_count = _fit_memory_room(
                events, known_doc_ids, room=None, ignored_event_ids=obsolete
            )
            if new_count:
                # #1939: resource ingest creates memories too, so it honours the
                # workspace memory limit like remember does. Read BEFORE the
                # daily charge so a refused batch burns no daily budget, and
                # without the workspace row lock: the batch then embeds for a
                # while, and holding the lock that long would stall every
                # remember in the workspace (advisory, like the daily cap).
                # The batch applies its longest prefix, in event order, that
                # fits: a nearly full workspace still makes progress, and the
                # deletes in that prefix free room for the upserts after them.
                # Only when not even the first new doc fits is it held back.
                room = await self._workspace_memory_room(context.workspace_id)
                batch_len, new_count = _fit_memory_room(
                    events, known_doc_ids, room=room, ignored_event_ids=obsolete
                )
                if batch_len == 0:
                    metrics.skipped = True
                    metrics.reason = "memory_limit_exceeded"
                    logger.warning(
                        "indexer_memory_limit_exceeded",
                        resource_id=resource_id,
                        context_id=context_id,
                        workspace_id=str(context.workspace_id),
                        room=room,
                    )
                    return metrics
                if batch_len < len(events):
                    # Partial progress: the rest waits for room. The reason
                    # makes the job re-queue the row (not "skipped": the
                    # prefix did apply).
                    metrics.reason = "memory_limit_exceeded"
                    logger.info(
                        "indexer_memory_limit_partial_batch",
                        resource_id=resource_id,
                        context_id=context_id,
                        workspace_id=str(context.workspace_id),
                        applied_events=batch_len,
                        held_events=len(events) - batch_len,
                        room=room,
                    )
                    events = events[:batch_len]
            if new_count:
                from utils.exceptions import QuotaExceededError

                try:
                    daily_charge = await QuotaService(self.db).reserve_memories_per_day(
                        context.workspace_id, count=new_count
                    )
                except QuotaExceededError as quota_error:
                    metrics.skipped = True
                    metrics.reason = "memories_per_day_exceeded"
                    logger.warning(
                        "indexer_memories_per_day_exceeded",
                        resource_id=resource_id,
                        context_id=context_id,
                        workspace_id=str(context.workspace_id),
                        new_docs=new_count,
                        error=quota_error.message,
                    )
                    return metrics

            # 5. Process each event
            ran_through = events[-1].id
            stopped_at: int | None = None
            for index, event in enumerate(events):
                repointed_mark = len(self._repointed)
                retired_mark = len(self._retired)
                history_before = self._history_changes.copy()
                try:
                    # #2218: one SAVEPOINT per event. A failed event's flush is
                    # rolled back on its own and the session stays usable for
                    # the rest of the batch, so one poisoned event can neither
                    # sink the batch nor commit half of itself with it.
                    async with self.db.begin_nested():
                        from services.sync_feed_provenance import guard_sync_event

                        applicable = await guard_sync_event(self.db, event, context)
                        if applicable and event.op == "upsert":
                            await self._apply_upsert(
                                event, schema, context, collection_name, embedding_service
                            )
                        elif applicable and event.op == "delete":
                            await self._apply_delete(event, context, collection_name)
                    # Counted after RELEASE SAVEPOINT: a failed release must
                    # not count the event.
                    if event.op == "upsert":
                        metrics.applied_upserts += 1
                    elif event.op == "delete":
                        metrics.applied_deletes += 1

                    # Update offset after each successful event
                    state.last_offset = event.id

                except Exception as e:
                    # The event's re-points went with its savepoint: the rows
                    # still name their old points, which must stay (#2164).
                    del self._repointed[repointed_mark:]
                    del self._retired[retired_mark:]
                    self._history_changes = history_before
                    from services.sync_feed_provenance import sync_lock_busy

                    if sync_lock_busy(e):
                        # #2904: a lock taken without waiting was held (a
                        # worker's status poll, a feed transition), which says
                        # nothing about the event. Stop before it: the applied
                        # prefix commits, the offset stays on the last applied
                        # event, and nothing is recorded as failed. A later run
                        # starts from this event; for a sync target the outbox
                        # replay (services.sync_feed_index) re-queues the row.
                        logger.warning(
                            "indexer_event_lock_busy",
                            event_id=event.id,
                            doc_id=event.doc_id,
                        )
                        ran_through = event.id - 1
                        stopped_at = index
                        metrics.stopped_at_busy_lock = True
                        break
                    logger.error(
                        "indexer_event_failed",
                        event_id=event.id,
                        doc_id=event.doc_id,
                        error=str(e),
                    )
                    metrics.errors += 1
                    # Class only: the row keeps no event content (#2254). The
                    # cause, since a wrapper like QdrantError also carries
                    # Postgres failures.
                    run_failures.append(
                        {
                            "event_id": event.id,
                            "doc_id": event.doc_id,
                            "error_class": type(e.__cause__ or e).__name__,
                        }
                    )
                    # Continue processing (don't block on single event failure)

            # 6. Calculate lag
            if events:
                last_event_time = events[-1].created_at
                # Bugfix: Remove timezone for DB compatibility (TIMESTAMP WITHOUT TIME ZONE)
                current_time = utcnow()
                metrics.lag_seconds = (current_time - last_event_time).total_seconds()

            # 7. Update state
            # Bugfix: Remove timezone for DB compatibility (TIMESTAMP WITHOUT TIME ZONE)
            state.last_run_at = utcnow()
            # #2477: the record goes into this commit, not into the job's later
            # one, which a process can die before. An entry this batch ran
            # again (after a rewind, or a failure at the end of the last batch)
            # gives way to its new outcome; the rest stay until an operator
            # rewinds past them or clears them. A batch that stopped at a busy
            # lock ran nothing from that event on (#2904).
            ran_again = range(last_offset + 1, ran_through + 1)
            metrics.failed_events = merge_failed_events(
                [entry for entry in recorded if entry["event_id"] not in ran_again],
                run_failures,
            )
            state.metrics = metrics.to_dict()
            from services.operation_history_writer import record_operation

            for operation, count in self._history_changes.items():
                if count:
                    record_operation(
                        self.db,
                        operation=operation,
                        actor_user_id=None,
                        surface="system",
                        context=context,
                        count=count,
                    )
            await self.db.commit()
            metrics.batch_committed = True
            if stopped_at is not None and daily_charge is not None:
                # The creations of the applied prefix stay charged; the rest
                # of the batch is charged again when it runs.
                _prefix_len, applied_creations = _fit_memory_room(
                    events[:stopped_at], known_doc_ids, room=None, ignored_event_ids=obsolete
                )
                await give_back(daily_charge.count - applied_creations)
            # #2164 / #2248: only now that the re-points and the old-version
            # deletes are durable.
            await self._drop_repointed_points()
            await self._drop_retired_points()

            # 8. Calculate duration
            metrics.duration_ms = int((utcnow() - start_time).total_seconds() * 1000)

            logger.info(
                "indexer_run_completed",
                resource_id=resource_id,
                context_id=context_id,
                metrics=metrics.to_dict(),
            )

            return metrics

        except Exception as e:
            # #2164: a rolled-back re-point leaves the row naming its old
            # point, so that point and its chunks must stay.
            # #2248: so do the old-version rows the rollback brings back.
            self._repointed = []
            self._retired = []
            self._history_changes.clear()
            await self.db.rollback()
            if not metrics.batch_committed:
                # The offset went back too: the batch runs again, its failures
                # and the entries it ran with it (#2477), and charges its
                # creations again then (#2904).
                metrics.failed_events = recorded
                await give_back(daily_charge.count if daily_charge is not None else 0)
            logger.error(
                "indexer_run_failed",
                resource_id=resource_id,
                context_id=context_id,
                error=str(e),
            )
            metrics.errors += 1
            metrics.reason = str(e)
            return metrics

    async def _workspace_memory_room(self, workspace_id: UUID) -> int:
        """How many more memories the workspace may hold (#1939).

        The workspace's live memories (``services.memory_counts``, the same
        count the remember gate uses since #1946) against
        ``Workspace.effective_memory_limit``. No row lock: the batch embeds
        for a while after this read.

        Returns:
            ``limit - live``; zero or negative when the workspace is full or
            over (a missing workspace has no room).
        """
        workspace = await self.db.get(Workspace, workspace_id)
        if workspace is None:
            return 0
        live = await count_live_memories(self.db, workspace_id)
        return workspace.effective_memory_limit - live

    async def _plan_suspended(self, context: Context, resource_pk: UUID) -> bool:
        """Whether ingest into ``resource_pk`` is suspended on the plan (#1939).

        Args:
            context: The resource's context (carries ``workspace_id``).
            resource_pk: ``resources.id`` being indexed.

        Returns:
            True when the workspace's plan no longer carries the connector /
            resource ingest this resource needs.
        """
        workspace = await self.db.get(Workspace, context.workspace_id)
        if workspace is None:
            return False
        return await ingest_suspended(self.db, workspace, resource_pk)

    # ========================================================================
    # JSONB Projection
    # ========================================================================

    def _project_payload(self, payload: dict, schema: ResourceSchema) -> dict:
        """Project JSONB payload into searchable representation.

        Args:
            payload: Raw JSONB payload from event
            schema: Resource schema with field definitions

        Returns:
            Dict with: {fulltext_content, facets, sortable, metadata}
        """
        return project_resource_payload(payload, schema.field_definitions)

    # #896: details keys that drive persisted Computed columns the resource path
    # must NOT let a worker populate — a worker-supplied external_blob would make
    # external_blob_backend/ref non-NULL (triggering R2 blob/retention logic on a
    # non-blob memory), and trigger would make a resource_data memory surface as a
    # Time Memory. resource_id/doc_id are also computed-backed but the indexer
    # overwrites those itself, so they need no stripping.
    # #896 rule: details keys that drive generated columns / platform lanes
    # must never be worker-supplied. 'location' (#1331) drives
    # location_lat/lon — connector-ingested coordinates are stripped.
    # 'tool_trigger' marks a tool guardrail that client hooks inject into the
    # model's context: connector-ingested content must never become one, even
    # if the trusted-tier read gate were ever bypassed.
    _LINEAGE_RESERVED_KEYS = ROW_AUTHORED_DETAILS_KEYS

    def _extract_worker_lineage(self, event: ResourceEvent) -> tuple[dict[str, Any], str | None]:
        """Extract ai-worker lineage (#896) from event_metadata.

        Returns ``(memory_details, source_uri)``. Both default to empty/None for
        non-worker events. Malformed values are dropped with a warning rather
        than silently masked, so worker schema bugs surface in logs.
        """
        meta = event.event_metadata or {}

        raw_details = meta.get("memory_details")
        if raw_details is None:
            opaque_details: dict[str, Any] = {}
        elif isinstance(raw_details, dict):
            opaque_details = dict(raw_details)
            # Strip computed-column source keys (defense against pollution).
            reserved = self._LINEAGE_RESERVED_KEYS & opaque_details.keys()
            if reserved:
                logger.warning(
                    "ingest_event_lineage_reserved_keys_stripped",
                    event_id=event.id,
                    keys=sorted(reserved),
                )
                for key in reserved:
                    opaque_details.pop(key, None)
        else:
            logger.warning(
                "ingest_event_memory_details_not_dict",
                event_id=event.id,
                got_type=type(raw_details).__name__,
            )
            opaque_details = {}

        raw_uri = meta.get("source_uri")
        source_uri: str | None
        if raw_uri is None:
            source_uri = None
        elif not isinstance(raw_uri, str):
            logger.warning(
                "ingest_event_source_uri_not_str",
                event_id=event.id,
                got_type=type(raw_uri).__name__,
            )
            source_uri = None
        elif len(raw_uri) > _SOURCE_URI_MAX_LEN:
            # Drop (don't truncate — a corrupted slack:// prefix would break
            # find_by_channel) and don't poison the event with a flush DataError.
            logger.warning(
                "ingest_event_source_uri_too_long",
                event_id=event.id,
                length=len(raw_uri),
                max_length=_SOURCE_URI_MAX_LEN,
            )
            source_uri = None
        else:
            source_uri = raw_uri

        return opaque_details, source_uri

    async def _upsert_point(
        self, collection_name: str, point: PointStruct, dimensions: int
    ) -> None:
        """Write one point; create the collection once if Qdrant says it is missing (#2952).

        A context created without its model's collection (the first sync target
        on a fresh vector store, or an ensure that failed) would otherwise fail
        every event until an operator created it by hand. Qdrant answers 404
        only for a missing collection on upsert.
        """
        try:
            await self.qdrant_client.upsert(
                collection_name=collection_name, points=[point], wait=True
            )
        except UnexpectedResponse as e:
            if e.status_code != 404:
                raise
            logger.warning(
                "qdrant_collection_missing_ensuring", collection=collection_name, dim=dimensions
            )
            try:
                await ensure_kagura_memories_collection(dimensions, collection_name)
            except Exception as ensure_error:
                # Another writer may have created it between the check and the
                # create (409); the retried upsert tells whether it exists now.
                logger.warning(
                    "qdrant_collection_ensure_failed",
                    collection=collection_name,
                    error_class=type(ensure_error).__name__,
                )
            await self.qdrant_client.upsert(
                collection_name=collection_name, points=[point], wait=True
            )

    async def _apply_upsert(
        self,
        event: ResourceEvent,
        schema: ResourceSchema,
        context: Context,
        collection_name: str,
        embedding_service: EmbeddingService,
    ) -> None:
        """Apply upsert operation to Qdrant + PostgreSQL Memory.

        Args:
            event: Resource event
            schema: Resource schema
            context: Context object
            collection_name: Resolved Qdrant collection (per-context, see #334)
            embedding_service: Per-context EmbeddingService configured for the
                context's embedding_model/dimensions (see #338). Generated
                embedding dim must match collection_name's dim.
        """
        from db.point_writer_lock import hold_point_writer_lock

        # Context authorship must stay stable through the event commit.
        # Contexts precede memory locks, matching erasure's lock order.
        fresh = (
            await self.db.execute(
                select(Context)
                .where(Context.id == context.id, Context.deleted_at.is_(None))
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if fresh is None:
            return
        context = fresh
        if context.resource_id != event.resource_id:
            # The context released the slug (unpublished, or a new
            # ``resource_id``) after the event was queued for it. The slug's
            # points belong to the context that holds it now
            # (``detach_resource_rows``), so an upsert left in this
            # context's backlog writes nothing; its deletes still apply.
            logger.info(
                "upsert_event_slug_released",
                event_id=event.id,
                context_id=str(context.id),
                resource_id=event.resource_id,
            )
            return
        await hold_point_writer_lock(self.db)
        if not event.payload:
            logger.warning("upsert_event_has_no_payload", event_id=event.id)
            return

        # #896: opaque lineage passthrough. The ai-worker (resource-ingest write
        # path, worker #91 Option A) supplies the recall-contract lineage in
        # event_metadata so an ingest_event-written Memory is byte-equivalent in
        # details + source_uri to a remember()-written one:
        #   event_metadata["memory_details"] -> merged into Memory.details
        #   event_metadata["source_uri"]     -> Memory.source_uri
        # Both are optional; absent (non-worker resources) → legacy behavior.
        # event_metadata lives on the event, NOT in payload, so payload/content
        # stays pure document data (mirrors the ResourceEventRequest precedent).
        opaque_details, lineage_source_uri = self._extract_worker_lineage(event)

        # 1. Project payload
        projected = self._project_payload(event.payload, schema)

        # 2. Generate embedding for fulltext content
        # Use system user for public contexts (no personal API key needed)
        # TODO: Use workspace-scoped API key or system key
        if not projected["fulltext_content"]:
            logger.warning(
                "upsert_event_no_fulltext_content", event_id=event.id, doc_id=event.doc_id
            )
        # The fulltext, or the doc_id as minimal content
        content = resource_document_text(projected, event.doc_id)

        try:
            # Generate embedding using workspace-scoped or owner's API key
            # Bugfix: Context uses 'created_by' not 'owner_id'
            embedding = await embedding_service.embed(
                text=content,
                user_id=str(context.created_by),
                context_id=str(context.id),
                workspace_id=str(context.workspace_id) if context.workspace_id else None,
            )

        except Exception as e:
            logger.error("embedding_generation_failed", event_id=event.id, error=str(e))
            raise

        # 3. Prepare Qdrant point
        # Bugfix: Qdrant requires UUID or integer point_id, not string
        # Use uuid5 for deterministic UUID generation (idempotent)
        point_id_str = resource_point_source(event.resource_id, event.doc_id, event.version)
        point_id_uuid = resource_point_id(event.resource_id, event.doc_id, event.version)

        # Resolve the Memory row BEFORE the point is built, so the payload's
        # ``memory_id`` is the row's id on a re-index too (#1829). It used to be
        # a fresh uuid4() overwritten only after the upsert, so a re-indexed
        # point named an id no row carried and nothing could judge the point
        # by it (#1808).
        #
        # Idempotency lookup for re-indexing. Performance: generated columns
        # (Migration 061) instead of a JSONB search. Single Collection
        # Migration: workspace_id/context_id instead of collection_name.
        #
        # #2481: the natural key alone, whoever wrote the row. A
        # ``remember(external_id, details={doc_id, version})`` row of another
        # account (a linked account in a private context, #1803, or another
        # member) and a row a context merge copied in keep their own author;
        # matching the creator only re-created them as duplicates. The row
        # found keeps its author: it is updated in place, not re-owned, and
        # its point follows it.
        #
        # Locked: the context lock above fences only the creator's erasure.
        # Another author's erasure locks and scrubs its rows (details NULLed,
        # the natural key with them); the lookup waits for it, and the
        # re-checked row no longer matches, instead of the update writing the
        # details read before the scrub back into the erased row.
        #
        # #1549 review: tombstones are excluded so a doc the user forgot is
        # RE-CREATED on re-sync (a fresh, visible row — charged once by the
        # batch gate, which ignores tombstones the same way) instead of being
        # patched in place under its deleted_at and staying invisible.
        # Tombstones are terminal: the #1521 sweep hard-deletes them later.
        #
        # A context the creator-only lookup already split holds two live rows
        # of one key (no unique index): the creator's copy is the one updated,
        # as before, then the oldest; the other row is left as it is.
        try:
            existing_memory_query = await self.db.execute(
                select(Memory)
                .where(
                    Memory.workspace_id == context.workspace_id,
                    Memory.context_id == context.id,
                    Memory.resource_id == event.resource_id,  # Generated column (fast!)
                    Memory.resource_doc_id == event.doc_id,  # Generated column (fast!)
                    Memory.resource_version == event.version,  # Generated column (fast!)
                    Memory.deleted_at.is_(None),
                )
                .order_by(
                    case((Memory.user_id == str(context.created_by), 0), else_=1),
                    Memory.created_at,
                    Memory.id,
                )
                .limit(1)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        except Exception as e:
            logger.error(
                "resource_memory_lookup_failed",
                resource_id=event.resource_id,
                doc_id=event.doc_id,
                version=event.version,
                error=str(e),
            )
            raise
        existing_memory = existing_memory_query.scalar_one_or_none()
        from services.sync_feed_provenance import assert_sync_memory_ids, sync_candidate_lock

        assert_sync_memory_ids(self.db, event, [existing_memory] if existing_memory else [])
        memory_id = existing_memory.id if existing_memory else uuid4()

        # The row's values as this upsert leaves them, computed once for both
        # the row and the point. P2-10: safe truncation with ellipsis.
        context_summary = resource_context_summary(content)
        # #896: worker lineage keys first, indexer lifecycle keys layered on
        # top. The two sets are orthogonal (worker: connector_id / platform /
        # team_id / channel_id / thread_ts / source_message_ids; indexer:
        # resource_id / doc_id / version / indexed_at), so neither clobbers the
        # other — the spread order just makes the indexer's lifecycle identity
        # authoritative.
        new_details: dict[str, Any] = {
            **opaque_details,
            "resource_id": event.resource_id,
            "doc_id": event.doc_id,
            "version": event.version,
            # Bugfix: Keep timezone for ISO string
            "indexed_at": to_utc_iso(utcnow()),
        }

        # #2160 / #2218: the point carries the row's metadata as this upsert
        # leaves it, on both branches, so recall's ``tags`` / ``type`` / geo
        # filters match a fresh point the same way as a re-indexed or rebuilt
        # one. A create writes the indexer's defaults. A re-index of the same
        # version keeps the row's tags and type, and what the user edited
        # (``_keeps_user_edits``).
        if existing_memory is not None:
            tags = list(existing_memory.tags or [])
            memory_type = existing_memory.type
            new_details, context_summary = _keeps_user_edits(
                existing_memory, new_details, context_summary
            )
        else:
            tags, memory_type = [], RESOURCE_MEMORY_TYPE
        # Local import: memory_service imports this module.
        from services.memory_service import location_payload_from_details

        # The location comes from the details the row is left with, not
        # ``location_lat/lon``: those generated columns still hold the
        # pre-update value until the flush round-trips them.
        row_metadata: dict[str, Any] = {
            "tags": tags,
            "memory_type": memory_type,
            "context_summary": context_summary,
            "location": location_payload_from_details(new_details),
        }

        # #2984: the fulltext is tokenized once, for the point's BM25 vector
        # and for the length the row keeps (the context's average). In a thread:
        # a document is not cut, and a long one takes seconds (#3307).
        fulltext_tokens = await asyncio.to_thread(tokenize_for_search, content)
        keyword_lengths = resource_keyword_lengths(fulltext_tokens)
        point = build_resource_point(
            context=context,
            resource_id=event.resource_id,
            doc_id=event.doc_id,
            version=event.version,
            content=content,
            projected=projected,
            embedding=embedding,
            updated_at=event.created_at,
            memory_id=memory_id,
            # #2481: the author of the row the point names, as the rebuild
            # writes it (``rebuild_point``); erasure finds a point by it.
            user_id=existing_memory.user_id if existing_memory is not None else None,
            fulltext_tokens=fulltext_tokens,
            keyword_avgdl=await resource_fulltext_avgdl(self.db, context.id),
            **row_metadata,
        )

        # The point belongs to this context, which holds the slug (the share
        # lock above keeps it held until the batch commits): a live row of
        # another context that still names it (a context that released the
        # slug) gets a point of its own first, so this write takes no row's
        # vector away and no other context's row ever resolves to it.
        await detach_resource_rows(self.db, point_id_uuid, holder_context_id=context.id)

        # 4. Upsert to Qdrant (per-context collection, see #334). The point is
        # written before the row that owns it commits (once per batch); the
        # orphan sweep, which judges resource points by their rows (#1829),
        # never takes a point for an orphan until its payload ``indexed_at`` —
        # the write time, not ``updated_at``, which is the event time and can
        # be far in the past on a backlog (#1869) — is older than the grace
        # period. Since #2407 the batch also holds the #1798 point-writer lock
        # shared (taken above, before the first upsert, held to the batch
        # commit) to fence erasure; so ``forget``'s post-commit point delete
        # and this indexer's own post-commit drains, which never wait for the
        # lock, defer while a batch runs — forget's to the deferred point
        # delete drain (#2476), the drains' to the sweep.
        try:
            await self._upsert_point(collection_name, point, len(embedding))

            # Code quality: Use info for important business events
            logger.info(
                "qdrant_upsert_success",
                point_id=str(point_id_uuid),
                point_id_source=point_id_str,
                collection=collection_name,
            )

        except Exception as e:
            logger.error(
                "qdrant_upsert_failed",
                point_id=str(point_id_uuid),
                point_id_source=point_id_str,
                error=str(e),
            )
            raise QdrantError(f"Failed to upsert point: {e}") from e

        # ========================================================================
        # 5. Issue #262: Create or update Memory entry
        # ========================================================================
        # P1-4 / #2218: the event runs in its own SAVEPOINT
        # (``process_incremental``). If a Memory operation fails, only this
        # event's row changes roll back; the Qdrant point written above stays.
        # This is acceptable because:
        # 1. Qdrant upsert is idempotent (same point_id): a re-sent or
        #    replayed event rewrites the same point. A failed event is not
        #    retried when a later event of the batch succeeds (the offset
        #    moves past it).
        # 2. A point left without a row is swept once its ``indexed_at`` is
        #    older than the sweep's grace period: the sweep judges resource
        #    points by their row (#1829).

        try:
            if existing_memory:
                previous_values = (
                    existing_memory.summary,
                    existing_memory.context_summary,
                    existing_memory.content,
                    existing_memory.details,
                    existing_memory.source_uri,
                    existing_memory.source_type,
                )
                # Update existing memory (re-indexing case)
                # P1-5: Truncate summary to 500 chars (database limit)
                summary = f"[{event.resource_id}] {event.doc_id} v{event.version}"
                existing_memory.summary = summary[:500]
                # Issue #887: keep connector provenance on re-index — a row
                # backfilled to 'manual' (pre-#887) or any stale value is
                # restamped 'connector' so provenance reflects the ingest path.
                existing_memory.source_type = SOURCE_TYPE_CONNECTOR
                existing_memory.context_summary = context_summary
                existing_memory.content = json.dumps(event.payload, ensure_ascii=False)
                # #2254: ``importance`` is left as the row has it. A same-version
                # event cannot carry a new value (one upsert per natural key,
                # RESOURCE_EVENTS_UPSERT_UNIQUE), so this branch only sees a
                # replay or a ``remember(external_id)`` row's first match;
                # overwriting would undo a user edit or Sleep's re-evaluation.
                existing_memory.details = new_details
                # Always assign (mirrors the create branch) — re-indexing a doc
                # whose event carries no lineage must clear a stale source_uri,
                # not leave it matching spurious source_uri_prefix queries.
                existing_memory.source_uri = lineage_source_uri
                # Bugfix: Remove timezone for DB compatibility
                existing_memory.updated_at = utcnow()
                existing_memory.embedding_status = "success"
                # #2164: the point the row named before this update. A
                # ``remember(external_id, details={doc_id, version})`` row matched
                # by natural key names its own id and may carry content chunks.
                previous_point = existing_memory.summary_embedding_id
                # Bugfix: Use UUID format for summary_embedding_id
                existing_memory.summary_embedding_id = point_id_uuid
                # #2996: the row now names the indexer's point, so its source
                # owns its lifecycle (``resource_owned_predicate``): a working
                # row (a ``remember(external_id)`` row taken over here, or one
                # written before f62) becomes persistent, stamped like the
                # create branch's; a persistent row keeps its stamp.
                if existing_memory.scope != "persistent":
                    existing_memory.scope = "persistent"
                    existing_memory.promoted_at = utcnow()
                apply_keyword_lengths(existing_memory, keyword_lengths)

                if previous_values != (
                    existing_memory.summary,
                    existing_memory.context_summary,
                    existing_memory.content,
                    existing_memory.details,
                    existing_memory.source_uri,
                    existing_memory.source_type,
                ):
                    self._history_changes["memory.updated"] += 1

                await self.db.flush()
                if previous_point != point_id_uuid:
                    self._repointed.append((existing_memory.id, previous_point, collection_name))

                logger.info(
                    "resource_memory_updated",
                    memory_id=str(existing_memory.id),
                    resource_id=event.resource_id,
                    doc_id=event.doc_id,
                    version=event.version,
                )
            else:
                # Create new memory
                # P1-5: Truncate summary to 500 chars (database limit)
                summary = f"[{event.resource_id}] {event.doc_id} v{event.version}"
                memory = Memory(
                    id=memory_id,
                    user_id=str(context.created_by),
                    workspace_id=context.workspace_id,
                    context_id=context.id,
                    summary=summary[:500],
                    context_summary=context_summary,
                    content=json.dumps(event.payload, ensure_ascii=False),
                    details=new_details,
                    # #896: source_uri from worker lineage (slack://…) so
                    # source_uri_prefix queries (find_by_channel) work; NULL for
                    # non-worker resources (legacy behavior).
                    source_uri=lineage_source_uri,
                    type=memory_type,
                    # P0-2: Fix - use 'is not None' to allow importance=0.0
                    importance=event.importance if event.importance is not None else 0.6,
                    # #2996: the source owns the row's lifecycle, so it is
                    # persistent from creation, stamped as PROMOTE stamps a
                    # promotion. Every page change creates a new row (a new
                    # version); the update branch above converts a working
                    # row it takes over, and f62 moved the rows created
                    # working before.
                    scope="persistent",
                    promoted_at=utcnow(),
                    source=INDEXER_SOURCE,  # Issue #262: Track provenance
                    # Issue #887: server-stamped provenance — connector/external
                    # ingestion is 'connector', never client-set. (Trust is
                    # authoritative at the context level; this is provenance.)
                    source_type=SOURCE_TYPE_CONNECTOR,
                    tags=tags,
                    context={"context_id": str(context.id)},
                    client="resource_indexer",
                    # Bugfix: Use UUID format for summary_embedding_id
                    summary_embedding_id=point_id_uuid,
                    embedding_status="success",
                    **keyword_lengths,
                )

                self.db.add(memory)
                await self.db.flush()
                self._history_changes["memory.created"] += 1

                logger.info(
                    "resource_memory_created",
                    memory_id=str(memory_id),
                    resource_id=event.resource_id,
                    doc_id=event.doc_id,
                    version=event.version,
                    importance=memory.importance,
                )

            # ==================================================================
            # 6. Issue #355: Auto-cleanup old versions of same doc_id
            # ==================================================================
            # #2218: its own SAVEPOINT. The event already runs in one, and a
            # failed flush deactivates the savepoint it ran in: swallowing the
            # error inside the event's savepoint would fail the event's release
            # (and lose the row written above) instead of being non-blocking.
            # #2248: the old rows' points are queued once the row deletes are
            # flushed and dropped only after the batch commits: a failed
            # flush, a failed event or a rolled-back batch brings the rows
            # back, and they must keep their points. The version's point goes
            # to ``_drop_retired_points``. A row that did not own it (a
            # ``remember(external_id)`` row, #2164) also leaves its own-id
            # point and its chunks, which ``_drop_repointed_points`` drops by
            # the same rule as for a re-pointed row. #2481: every author's old
            # versions, like the idempotency lookup above.
            try:
                retired: list[RetiredVersionRow] = []
                unowned: list[tuple[UUID, UUID | None, str]] = []
                async with self.db.begin_nested():
                    old_memories_result = await self.db.execute(
                        sync_candidate_lock(
                            select(Memory).where(
                                Memory.workspace_id == context.workspace_id,
                                Memory.context_id == context.id,
                                Memory.resource_id == event.resource_id,
                                Memory.resource_doc_id == event.doc_id,
                                Memory.resource_version != event.version,
                            ),
                            event,
                        )
                    )
                    old_memories = old_memories_result.scalars().all()
                    assert_sync_memory_ids(self.db, event, old_memories)

                    if old_memories:
                        for old_mem in old_memories:
                            from services.sync_feed_provenance import preserve_manual_tombstone

                            if preserve_manual_tombstone(self.db, event, old_mem):
                                continue
                            version_point = resource_point_id(
                                event.resource_id, event.doc_id, old_mem.resource_version
                            )
                            retired.append(
                                RetiredVersionRow(
                                    memory_id=old_mem.id,
                                    version_point=version_point,
                                    collection=collection_name,
                                )
                            )
                            if old_mem.summary_embedding_id != version_point:
                                unowned.append(
                                    (old_mem.id, old_mem.summary_embedding_id, collection_name)
                                )
                            await self.db.delete(old_mem)

                        await self.db.flush()
                self._retired.extend(retired)
                self._history_changes["memory.deleted"] += len(retired)
                self._repointed.extend(unowned)
                if retired:
                    logger.info(
                        "old_versions_cleaned",
                        resource_id=event.resource_id,
                        doc_id=event.doc_id,
                        current_version=event.version,
                        cleaned_count=len(retired),
                    )
            except Exception as cleanup_err:
                from services.sync_feed_provenance import sync_lock_busy

                if (
                    isinstance(event.event_metadata, dict)
                    and "sync_run_id" in event.event_metadata
                    and sync_lock_busy(cleanup_err)
                ):
                    # #2904: a sync event takes the old versions without
                    # waiting (``sync_candidate_lock``). A held row says
                    # nothing about the event, and going on would commit the
                    # new version beside the old one while the offset moves
                    # past the event, so nothing would retire it. The event
                    # rolls back instead and the batch stops before it, as at
                    # every other busy lock of a sync event.
                    from utils.exceptions import SyncLockBusyError

                    raise SyncLockBusyError() from cleanup_err
                # Non-blocking: any other cleanup failure does not block the upsert
                logger.warning(
                    "old_version_cleanup_failed",
                    resource_id=event.resource_id,
                    doc_id=event.doc_id,
                    error=str(cleanup_err),
                )

        except Exception as e:
            # P1-4: Log Memory creation/update failure. The event's SAVEPOINT
            # rolls back its row changes; the Qdrant point remains (see above).
            logger.error(
                "resource_memory_operation_failed",
                resource_id=event.resource_id,
                doc_id=event.doc_id,
                version=event.version,
                error=str(e),
            )
            # Re-raise to trigger transaction rollback
            raise

    async def _drop_repointed_points(self) -> None:
        """Delete the stray points of the rows this batch re-pointed (#2164).

        Also of the old-version rows it deleted that did not own their
        version's point (#2248): the same points are strays for the same
        reason.

        Runs after the batch commit, never on rollback: deleting first and then
        rolling back would leave a live row naming its own id with no point and
        no chunks, which only the event retry restores. A row now owns its
        document's point (or is gone), so its content chunks (``chunk_of`` =
        row id) and a previous point under its own id are strays. Any other previous id (the
        point of another natural key) may be another row's, so it is kept for
        the orphan sweep. Best effort: a failure is logged and the next entry
        goes on; a crash before the drain leaves strays the sweep removes.
        """
        repointed, self._repointed = self._repointed, []
        for memory_id, previous_point, collection in repointed:
            try:
                await delete_chunk_points([memory_id], collection)
                if previous_point is None or previous_point == memory_id:
                    # A row-id point belongs to that row alone.
                    await delete_points_from_qdrant([str(memory_id)], collection)
                else:
                    logger.info(
                        "resource_repoint_previous_point_kept",
                        memory_id=str(memory_id),
                        point_id=str(previous_point),
                        collection=collection,
                    )
            except Exception as e:  # noqa: BLE001 — best effort, the sweep is the backstop
                logger.warning(
                    "resource_repoint_cleanup_failed",
                    memory_id=str(memory_id),
                    collection=collection,
                    error_class=type(e).__name__,
                )
                continue
            logger.info(
                "resource_repoint_points_dropped",
                memory_id=str(memory_id),
                collection=collection,
            )

    async def _drop_retired_points(self) -> None:
        """Delete the version points of the rows this batch removed (#2248).

        The rows of an old version a new one replaced, and of a ``version=N``
        delete event. Runs after the batch commit, never on rollback, like
        ``_drop_repointed_points``: a rolled-back delete leaves the row live,
        and it must keep its point. A version's point (``resource_point_id``)
        goes unless another live row names it, the ``unshared_point_id`` rule
        in one lookup for the batch: the deleted rows no longer count once
        committed, so a row found is a real second row (see
        ``unshared_point_id`` for how one can exist) and its point is kept.

        In a session of its own, holding the point writers out exclusively
        from the lookup to the deletes: a writer that upserts a point before
        its row commits (another context's indexer that took over the slug, a
        restore) is either finished and seen by the lookup, or waits for this
        short section. When one is mid-transaction the points are left to the
        sweep rather than queueing every writer behind this drain
        (``try_exclude_point_writers``). Once it holds the lock, every new
        writer queues behind it, so ``RETIRED_POINT_DELETE_TIMEOUT_SECONDS``
        bounds the whole section (#2478): past it the session closes, which
        releases the lock, and the points not yet deleted are left to the
        sweep. The batch's session is not touched, so a failure here never
        leaves it needing a rollback.

        Best effort: a failure is logged and the rest goes on; a crash before
        the drain leaves strays the sweep removes.
        """
        retired, self._retired = self._retired, []
        if not retired:
            return
        points = {row.version_point for row in retired}
        shared: set[UUID | None] = set()
        dropped: set[str] = set()
        bound = asyncio.timeout(RETIRED_POINT_DELETE_TIMEOUT_SECONDS)
        try:
            async with bound:
                async with isolated_session(self.db) as session:
                    if not await try_exclude_point_writers(session):
                        logger.info("old_version_points_deferred", rows=len(retired))
                        return
                    named = await session.execute(
                        select(Memory.summary_embedding_id).where(
                            Memory.summary_embedding_id.in_(points),
                            Memory.deleted_at.is_(None),
                        )
                    )
                    shared = set(named.scalars().all())
                    await self._delete_unshared_version_points(retired, shared, dropped)
                    await session.commit()
        except Exception as e:  # noqa: BLE001 — best effort, the sweep is the backstop
            # Only the bound's own expiry is a timeout here: a TimeoutError
            # the driver raises (a connect timeout) is a failure like any other.
            if bound.expired():
                logger.warning(
                    "old_version_point_drain_timed_out",
                    timeout_seconds=RETIRED_POINT_DELETE_TIMEOUT_SECONDS,
                    points_dropped=len(dropped),
                    # Not deleted and not known to be shared: the sweep's to judge.
                    points_left=len({str(point) for point in points - shared} - dropped),
                )
                return
            logger.warning(
                "old_version_point_lookup_failed",
                rows=len(retired),
                error_class=type(e).__name__,
            )

    @staticmethod
    async def _delete_unshared_version_points(
        retired: list[RetiredVersionRow], shared: set[UUID | None], dropped: set[str]
    ) -> None:
        """Delete ``retired``'s version points that no live row names, one call per collection.

        Each collection's ids are added to ``dropped`` once its delete
        returns, so a caller cut off mid-way still knows what went.
        """
        by_collection: dict[str, list[str]] = {}
        for row in retired:
            if row.version_point in shared:
                logger.info(
                    "memory_point_shared_kept",
                    memory_id=str(row.memory_id),
                    point_id=str(row.version_point),
                )
                continue
            by_collection.setdefault(row.collection, []).append(str(row.version_point))
        for collection, point_ids in by_collection.items():
            try:
                await delete_points_from_qdrant(point_ids, collection)
            except Exception as e:  # noqa: BLE001 — best effort, the sweep is the backstop
                logger.warning(
                    "old_version_point_cleanup_failed",
                    points=len(point_ids),
                    collection=collection,
                    error_class=type(e).__name__,
                )
                continue
            dropped.update(point_ids)
            logger.info("old_version_points_dropped", points=len(point_ids), collection=collection)

    async def rebuild_point(
        self,
        memory: Memory,
        *,
        collection_name: str,
        embedding_service: EmbeddingService,
        usage: dict[str, int] | None = None,
        canonical_rebuild: bool = False,
        keyword_lengths: dict[str, int | None] | None = None,
    ) -> UUID:
        """Write the point of a resource-ingested row again, from the row (#1870).

        For a row whose point is gone while its events are already consumed —
        a restored context's (#1804) — so the indexer will not come back to
        it. The row holds the document as it was ingested (``content`` is the
        event payload), so the point is rebuilt the way ``_apply_upsert`` built
        it: the payload projected through the resource's latest schema, the
        projected text embedded, and ``build_resource_point`` under the id the
        row already names (``Memory.point_id``), carrying the row's tags, type,
        context_summary and location (#2160). The row itself is not touched.

        The row is the source, as it is for recall's hydration: a row whose
        content was edited into another JSON object is rebuilt from what it
        holds now, not checked against the event it came from (events carry
        no context and may be pruned).

        The generic embedding path must not take such a row: it would embed
        the row's summary, which is only the label ``[resource] doc vN``, and
        store it under the row id, leaving ``Memory.point_id`` naming nothing.

        Args:
            memory: A row for which ``owns_resource_point`` holds.
            collection_name: The context's collection (``resolve_context_routing``).
            embedding_service: The context's EmbeddingService.
            usage: Optional out-parameter for a caller that accounts embedding
                cost (Sleep reindex, #2053): ``usage["tokens"]`` is set to the
                embedding's token count (0 on a cache hit).
            canonical_rebuild: The embedding pipeline's restore (#2908). On a
                ``feed`` / ``stopping`` target the rebuild is written only when
                the row holds its own unchanged canonical content, checked
                under the feed fence before the embedding and again before the
                upsert; without it any feed-managed row is refused.
            keyword_lengths: #2984: filled with the point's keyword lengths
                (``Memory.keyword_*_len``) once it is written, for the caller
                to store (the row is not touched here). The point is
                BM25-weighted with the context's cached fulltext average.

        Returns:
            The id of the point written, equal to ``memory.point_id``.

        Raises:
            ResourceRebuildError: The row does not own a resource point, its
                resource or schema is gone, or its content is not a JSON
                object. Ingesting the document again (a newer
                version; the same one is refused as a duplicate) rebuilds it.
            QdrantError: The upsert failed.
            ManagedDataLockedError: The row is feed-managed and this is not a
                canonical rebuild of it.
        """
        from services.sync_managed_guard import assert_context_mutable
        from services.vector_erasure import embedding_author_current, reconcile_erased_writer

        if not canonical_rebuild:
            # A canonical rebuild fences the in-hand context in the guard below.
            await assert_context_mutable(self.db, memory.context_id)

        if not await embedding_author_current(self.db, memory, canonical_rebuild=canonical_rebuild):
            return memory.point_id
        if not owns_resource_point(memory):
            raise ResourceRebuildError(f"Memory {memory.id} does not own a resource point")
        resource_id = cast(str, memory.resource_id)
        doc_id = cast(str, memory.resource_doc_id)
        version = cast(int, memory.resource_version)

        from services.resource_lookup import resolve_resource_pk

        context = await self._get_context(memory.context_id)
        resource_pk = await resolve_resource_pk(self.db, context.workspace_id, resource_id)
        schema = await self._get_latest_schema(resource_pk) if resource_pk else None
        if not await context_holds_slug(self.db, context.id, resource_id):
            # The row's context released the slug: the document's point is the
            # holder's (``detach_resource_rows``). The row is detached here
            # and gets a point of its own instead.
            return await self._rebuild_detached(
                memory,
                schema=schema,
                collection_name=collection_name,
                embedding_service=embedding_service,
                usage=usage,
                canonical_rebuild=canonical_rebuild,
                keyword_lengths=keyword_lengths,
            )
        if resource_pk is None or schema is None:
            raise ResourceRebuildError(
                f"Resource '{resource_id}' has no schema to project document "
                f"'{doc_id}' with; ingest the document again as a newer version to rebuild its vector"
            )
        try:
            document = json.loads(memory.content or "")
        except ValueError:
            document = None
        if not isinstance(document, dict):
            raise ResourceRebuildError(
                f"Memory {memory.id} does not hold a JSON document for "
                f"'{doc_id}' v{version}; ingest the document again as a newer version to rebuild its vector"
            )

        projected = self._project_payload(document, schema)
        content = resource_document_text(projected, doc_id)
        embed_kwargs: dict[str, Any] = {
            "text": content,
            "user_id": memory.user_id,
            "context_id": str(context.id),
            "workspace_id": str(context.workspace_id) if context.workspace_id else None,
        }
        if usage is None:
            embedding = await embedding_service.embed(**embed_kwargs)
        else:
            embedding, usage["tokens"] = await embedding_service.embed_with_usage(**embed_kwargs)

        # The indexer stamps the point with the event's time. The event is
        # still there unless it was pruned; the row's own time (set when the
        # event was indexed) stands in for it then.
        ingested_at = (
            await self.db.execute(
                select(ResourceEvent.created_at)
                .where(
                    ResourceEvent.resource_pk == resource_pk,
                    ResourceEvent.doc_id == doc_id,
                    ResourceEvent.version == version,
                    ResourceEvent.op == "upsert",
                )
                .order_by(ResourceEvent.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

        fulltext_tokens = await asyncio.to_thread(tokenize_for_search, content)
        point = build_resource_point(
            context=context,
            resource_id=resource_id,
            doc_id=doc_id,
            version=version,
            content=content,
            projected=projected,
            embedding=embedding,
            fulltext_tokens=fulltext_tokens,
            keyword_avgdl=await resource_fulltext_avgdl(self.db, context.id),
            updated_at=ingested_at or memory.updated_at or memory.created_at or utcnow(),
            memory_id=memory.id,
            # #2160: the row's editable metadata, so a rebuilt point agrees
            # with the row it is rebuilt from. The location comes from the
            # PG-validated generated columns (see location_payload_from_details).
            tags=list(memory.tags or []),
            memory_type=memory.type,
            context_summary=memory.context_summary,
            location=(
                {"lat": float(memory.location_lat), "lon": float(memory.location_lon)}
                if memory.location_lat is not None and memory.location_lon is not None
                else None
            ),
        )
        if not await embedding_author_current(self.db, memory, canonical_rebuild=canonical_rebuild):
            return memory.point_id
        # The context holds the slug (locked shared since the check above): a
        # live row of another context that still names the point is detached
        # first, so the upsert takes no row's vector away.
        await detach_resource_rows(self.db, memory.point_id, holder_context_id=context.id)
        # Rebuild follows the row author, including an explicit restored pseudonym.
        if point.payload is not None:
            point.payload["user_id"] = memory.user_id
        try:
            await self._upsert_point(collection_name, point, _dense_dimensions(point))
        except Exception as e:
            raise QdrantError(f"Failed to upsert point: {e}") from e
        if keyword_lengths is not None:
            keyword_lengths.update(resource_keyword_lengths(fulltext_tokens))

        await reconcile_erased_writer(self.db, memory)
        logger.info(
            "resource_point_rebuilt",
            memory_id=str(memory.id),
            point_id=str(point.id),
            collection=collection_name,
        )
        return memory.point_id

    async def _rebuild_detached(
        self,
        memory: Memory,
        *,
        schema: ResourceSchema | None,
        collection_name: str,
        embedding_service: EmbeddingService,
        usage: dict[str, int] | None,
        canonical_rebuild: bool,
        keyword_lengths: dict[str, int | None] | None,
    ) -> UUID:
        """``rebuild_point`` for a row whose context no longer holds the slug.

        The row is detached (see ``detach_resource_rows``): its point is
        written under its own id with a plain memory's payload and keyword
        vector, and ``summary_embedding_id`` is set to its id in the caller's
        transaction (a Core UPDATE: some callers hold the row outside the
        session). The document's point is not touched. The dense vector is
        the embedding of the document the row holds, projected like the
        indexer projects it, or of its summary when it holds no document the
        resource's schema can project. The point is written before the row
        change; a retry writes the same point again. When ``collection_name``
        is not the context's routing collection (an embedding migration's
        target), the row's point is written in the routing collection as well
        (``write_own_point``), or the row is queued for the embedding pipeline.

        Returns:
            The row id, the point it names now.
        """
        from services.memory_service import build_memory_point
        from services.vector_erasure import embedding_author_current, reconcile_erased_writer

        text_to_embed = memory.summary or ""
        if schema is not None:
            try:
                document = json.loads(memory.content or "")
            except ValueError:
                document = None
            if isinstance(document, dict):
                text_to_embed = resource_document_text(
                    self._project_payload(document, schema), cast(str, memory.resource_doc_id)
                )
        embed_kwargs: dict[str, Any] = {
            "text": text_to_embed,
            "user_id": memory.user_id,
            "context_id": str(memory.context_id),
            "workspace_id": str(memory.workspace_id) if memory.workspace_id else None,
        }
        if usage is None:
            embedding = await embedding_service.embed(**embed_kwargs)
        else:
            embedding, usage["tokens"] = await embedding_service.embed_with_usage(**embed_kwargs)
        if not await embedding_author_current(self.db, memory, canonical_rebuild=canonical_rebuild):
            return memory.point_id

        payload, sparse_indices, sparse_values = build_memory_point(
            memory, await memory_field_stats(self.db, memory.context_id)
        )
        # The own point is written before ``summary_embedding_id`` changes in
        # the caller's transaction: keep the orphan sweep's delete pass out
        # until that transaction ends (``detach_resource_rows`` does the same).
        await hold_point_writer_lock(self.db)
        try:
            await add_memory_to_qdrant(
                user_id=memory.user_id,
                memory_id=memory.id,
                vector=embedding,
                payload=payload,
                workspace_id=str(memory.workspace_id),
                context_id=str(memory.context_id),
                sparse_indices=sparse_indices,
                sparse_values=sparse_values,
                collection_name=collection_name,
            )
        except QdrantError:
            raise
        except Exception as e:
            raise QdrantError(f"Failed to write point: {e}") from e
        shared_point = memory.point_id
        values: dict[str, Any] = {"summary_embedding_id": memory.id}
        routing = await resolve_collection_name(self.db, cast(UUID, memory.context_id))
        if routing != collection_name:
            # An embedding migration writes its target; the context still
            # serves from its routing collection (and goes back to it on a
            # rollback), where the row's point must be under its id too. The
            # vector there is copied like a detach copies it, or the row is
            # queued for the embedding pipeline, which writes the routing
            # collection.
            found = await retrieve_vectors_and_contexts(
                routing, [str(shared_point), str(memory.id)]
            )
            if await write_own_point(self.db, memory, shared_point, routing, found) is None:
                if memory.embedding_suppressed_at is None:
                    values["embedding_status"] = "pending"
        await self.db.execute(
            update(Memory)
            .where(Memory.id == memory.id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        set_committed_value(memory, "summary_embedding_id", memory.id)
        if "embedding_status" in values:
            set_committed_value(memory, "embedding_status", values["embedding_status"])
        if keyword_lengths is not None:
            keyword_lengths.update(memory_keyword_lengths(payload))

        await reconcile_erased_writer(self.db, memory)
        logger.info(
            "resource_row_detached",
            memory_id=str(memory.id),
            point_id=str(shared_point),
            vector="embedded",
        )
        return memory.id

    async def _apply_delete(
        self,
        event: ResourceEvent,
        context: Context,
        collection_name: str,
    ) -> None:
        """Apply delete operation to Qdrant + PostgreSQL Memory.

        Behavior:
            - version=NULL: Delete all versions of doc_id
            - version=N: Delete only version N

        Args:
            event: Resource event
            context: Context object
            collection_name: Resolved Qdrant collection (per-context, see #334)
        """
        # A context that released the slug deletes its rows but never the
        # slug's document points: those are the holder's (``detach_resource_rows``).
        holds_slug = context.resource_id == event.resource_id
        try:
            if event.version is None:
                # ================================================================
                # Delete all versions (new behavior)
                # ================================================================

                # Delete from Memory table with 3-level isolation
                # Performance: Use generated columns (Migration 061) instead of JSONB search
                result = await self.db.execute(
                    select(Memory).where(
                        Memory.workspace_id == context.workspace_id,
                        Memory.context_id == context.id,
                        Memory.resource_id == event.resource_id,  # Generated column (fast!)
                        Memory.resource_doc_id == event.doc_id,  # Generated column (fast!)
                    )
                )
                memories_to_delete = result.scalars().all()
                # The points the deleted rows name, dropped once the deletes
                # are durable and only where no other live row names them
                # (the ``unshared_point_id`` rule, ``_drop_retired_points``):
                # a version's point can be named by a row of another context,
                # so a delete by payload filter could take that row's vector.
                retired = [
                    RetiredVersionRow(
                        memory_id=memory.id,
                        version_point=memory.point_id,
                        collection=collection_name,
                    )
                    for memory in memories_to_delete
                    if holds_slug or memory.point_id == memory.id
                ]

                for memory in memories_to_delete:
                    await self.db.delete(memory)

                await self.db.flush()
                self._retired.extend(retired)

                # Code quality: Use info for important business events
                logger.info(
                    "resource_memories_deleted_all_versions",
                    doc_id=event.doc_id,
                    resource_id=event.resource_id,
                    deleted_count=len(memories_to_delete),
                    collection=collection_name,
                )
                self._history_changes["memory.deleted"] += len(memories_to_delete)

            else:
                # ================================================================
                # Delete specific version (new behavior)
                # ================================================================

                point_id_str = resource_point_source(event.resource_id, event.doc_id, event.version)
                point_id_uuid = resource_point_id(event.resource_id, event.doc_id, event.version)

                # Delete from Memory table with 3-level isolation
                # Performance: Use generated columns (Migration 061) instead of JSONB search
                from services.sync_feed_provenance import (
                    assert_sync_memory_ids,
                    sync_candidate_lock,
                )

                result = await self.db.execute(
                    sync_candidate_lock(
                        select(Memory).where(
                            Memory.workspace_id == context.workspace_id,
                            Memory.context_id == context.id,
                            Memory.resource_id == event.resource_id,  # Generated column (fast!)
                            Memory.resource_doc_id == event.doc_id,  # Generated column (fast!)
                            Memory.resource_version == event.version,  # Generated column (fast!)
                        ),
                        event,
                    )
                )
                # Several rows: a forgotten document synced again has a live
                # row beside its tombstone, at one version.
                memories = result.scalars().all()
                assert_sync_memory_ids(self.db, event, memories)

                if not memories:
                    # Not this context's point to delete: the sweep judges it.
                    logger.info(
                        "qdrant_delete_version_point_kept",
                        point_id=str(point_id_uuid),
                        point_id_source=point_id_str,
                        collection=collection_name,
                    )
                    return

                # A detached row (a context that released the slug) names a
                # point under its own id: it goes with the row, like on a
                # whole-document delete.
                own_points: list[RetiredVersionRow] = []
                for memory in memories:
                    from services.sync_feed_provenance import preserve_manual_tombstone

                    if preserve_manual_tombstone(self.db, event, memory):
                        continue
                    if memory.point_id == memory.id:
                        own_points.append(
                            RetiredVersionRow(
                                memory_id=memory.id,
                                version_point=memory.id,
                                collection=collection_name,
                            )
                        )
                    await self.db.delete(memory)
                await self.db.flush()
                self._history_changes["memory.deleted"] += len(memories)
                self._retired.extend(own_points)

                # The rule of the other delete paths (``unshared_point_id``),
                # applied once the deletes are durable: a rolled-back row must
                # keep its point.
                if holds_slug:
                    self._retired.append(
                        RetiredVersionRow(
                            memory_id=memories[0].id,
                            version_point=point_id_uuid,
                            collection=collection_name,
                        )
                    )

                logger.info(
                    "resource_memory_deleted_version",
                    memory_id=str(memories[0].id),
                    doc_id=event.doc_id,
                    version=event.version,
                    deleted_count=len(memories),
                )

        except Exception as e:
            logger.error("qdrant_delete_failed", doc_id=event.doc_id, error=str(e))
            raise QdrantError(f"Failed to delete document: {e}") from e

    # ========================================================================
    # Helper Methods
    # ========================================================================

    async def _existing_resource_doc_ids(
        self,
        resource_id: str,
        context: Context,
        doc_ids: set[str],
    ) -> set[str]:
        """Which of ``doc_ids`` already have a live memory in this context (#1549).

        One SELECT on the generated ``resource_doc_id`` column, scoped exactly
        like ``_apply_upsert``'s existing-memory lookup minus the version, so
        the daily quota charges only doc_ids the batch will actually create.
        Like that lookup it matches any author's row (#2481): a row the upsert
        updates or retires is no creation. Soft-deleted rows do not count: a
        doc the user forgot is a creation again when the connector re-syncs it.
        """
        if not doc_ids:
            return set()
        result = await self.db.execute(
            select(Memory.resource_doc_id)
            .where(
                Memory.workspace_id == context.workspace_id,
                Memory.context_id == context.id,
                Memory.resource_id == resource_id,
                Memory.resource_doc_id.in_(doc_ids),
                Memory.deleted_at.is_(None),
            )
            .distinct()
        )
        return {doc_id for doc_id in result.scalars().all() if doc_id is not None}

    async def _get_or_create_state(
        self,
        resource_id: str,
        context_id: UUID,
        resource_pk: UUID,
    ) -> IndexerState:
        """Get or create indexer state.

        Issue #390 Phase 2: lookup uses the dual-row OR fallback pattern
        (resource_indexer.get_indexer_status_for_context:156-162) so
        legacy ``resource_pk IS NULL`` rows still resolve correctly during
        the writer transition. Newly created rows populate both columns,
        satisfying the before_insert invariant listener.

        Args:
            resource_id: Resource ID (slug, legacy mirror)
            context_id: Context ID (workspace-scoped FK)
            resource_pk: Authoritative ``resources.id`` UUID

        Returns:
            IndexerState record
        """
        # Prefer rows with resource_pk populated; fall back to legacy
        # ``resource_pk IS NULL`` rows scoped by slug + context_id during
        # the Phase 1 → Phase 2 transition window.
        result = await self.db.execute(
            select(IndexerState)
            .where(
                IndexerState.context_id == context_id,
                or_(
                    IndexerState.resource_pk == resource_pk,
                    (IndexerState.resource_pk.is_(None))
                    & (IndexerState.resource_id == resource_id),
                ),
            )
            .order_by(
                # Populated rows sort before legacy NULLs; id DESC is the
                # tiebreaker if an in-flight writer leaves both shapes.
                IndexerState.resource_pk.is_(None).asc(),
                IndexerState.id.desc(),
            )
            .limit(1)
        )
        state = result.scalar_one_or_none()

        if not state:
            state = IndexerState(
                resource_pk=resource_pk,
                resource_id=resource_id,
                context_id=context_id,
                last_offset=0,
                job_status="idle",
            )
            self.db.add(state)
            await self.db.flush()

        return state

    async def _fetch_events(
        self,
        resource_pk: UUID,
        after_id: int,
        limit: int,
    ) -> list[ResourceEvent]:
        """Fetch pending events since last_offset.

        ResourceEvent has no ``context_id`` column, so slug is not a
        workspace boundary — filter strictly by ``resource_pk``.
        """
        result = await self.db.execute(
            select(ResourceEvent)
            .where(
                ResourceEvent.resource_pk == resource_pk,
                ResourceEvent.id > after_id,
            )
            .order_by(ResourceEvent.id)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def _get_latest_schema(
        self,
        resource_pk: UUID,
    ) -> ResourceSchema | None:
        """Get latest schema version for resource (strict resource_pk filter)."""
        result = await self.db.execute(
            select(ResourceSchema)
            .where(ResourceSchema.resource_pk == resource_pk)
            .order_by(ResourceSchema.schema_version.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def _get_context(self, context_id: UUID) -> Context:
        """Get context by ID.

        Args:
            context_id: Context ID

        Returns:
            Context record

        Raises:
            ValueError: If context not found
        """
        context = await self.db.get(Context, context_id)
        if not context:
            raise ValueError(f"Context {context_id} not found")
        return context
