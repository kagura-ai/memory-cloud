"""HOW-MUCH measurement lane service (Issue #1333).

Append-only writes, bucketed reads and paged row reads over the dedicated ``measurements``
table — a numeric time-series lane structurally excluded from ``recall()``
(it lives in its own table, not ``memories``, and is never embedded) and
untouchable by Sleep consolidation.

``record`` is a plain INSERT (no upsert — a series is history, not state).
``add_observations`` (#3345) adds the observations a new memory was stored with,
inside that memory's transaction (``MemoryService.remember``).
``copy_observations`` copies a context's observations into another one, inside
the transaction of a context merge (``ContextService.merge_contexts``).
``recall_series`` buckets with PostgreSQL ``date_trunc`` and aggregates with
an allowlist-gated aggregate, capped to a bounded lookback window. It takes an
optional unit selection (#3380), the rule of the observation list; left out,
every unit of the metric is aggregated together.
``list_metrics`` / ``list_observations`` (#3344) enumerate what a context
holds, keyset-paged and without a lookback window: every page is bounded by
its row limit. The first takes an optional time window, the second also a
``memory_id`` (#3380). Both take one ``MeasurementFilter`` (what the caller chose; it
is fingerprinted into the cursor) and one ``MeasurementReadScope`` (what the
caller may read; resolved again for every page, never part of the cursor).

Visibility (#3345): an observation attached to a memory is read, by all three
reads, only while the caller can read that memory now: a trashed memory hides
its observations and a restore brings back those that are left. A tag filter
(``tags`` or ``tag_groups``) matches the memory's current tags and a source
filter (#3346) its creation source, so a standalone observation never matches
either, ``unknown`` included.
``count_measurements_by_memory`` (#3372) puts the same rows' number on the
memories a read reply shows.

Retention (#1355): **unbounded by default** — series completeness is the
lane's value, so nothing expires unless the operator opts in. Growth
control is ``SLEEP_MEASUREMENT_RETENTION_DAYS`` (0 = retain forever):
when > 0, the sleep ``measurement_retention`` phase hard-deletes
observations older than the window for the run's context. The workspace
MCP rate limiter remains the only ingestion ceiling; ``recall_series``
deliberately stays rate-limited (NOT in ``_RATE_LIMIT_EXEMPT_TOOLS`` —
strict-side default, unlike the deterministic id-keyed siblings).
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from typing import cast as type_cast
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    DateTime,
    Select,
    and_,
    cast,
    column,
    func,
    insert,
    literal,
    literal_column,
    or_,
    select,
    tuple_,
)
from sqlalchemy.dialects.postgresql import ARRAY, DOUBLE_PRECISION, aggregate_order_by
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from db.qdrant import _MAX_FILTER_TAGS
from models.measurement import Measurement
from models.memory import Memory
from services.memory_listing import listing_scope, tag_groups_predicates
from services.memory_source import parse_source_ref_filter, source_ref_predicate
from utils.datetime import utcnow
from utils.logger import get_logger
from utils.tag_groups import CONFLICT_MESSAGE, parse_tag_groups

logger = get_logger(__name__)

# Matches the measurements.metric column length (VARCHAR(64)).
METRIC_MAX_LEN = 64
# Matches the measurements.unit column length (VARCHAR(32)).
UNIT_MAX_LEN = 32

# Allowed period values map to PostgreSQL ``date_trunc`` precision tokens.
# Bound to a literal allowlist before reaching the SQL — even though the
# value is bound (not interpolated), passing arbitrary strings would 500
# the query when ``date_trunc`` rejects them. (Precedent:
# ``services.cost_aggregation_service.VALID_PERIODS``.)
VALID_PERIODS: tuple[str, ...] = ("day", "week", "month")

# Aggregate name → SQL fragment. The fragment is selected from this module
# constant by allowlisted key — user input never reaches the SQL text, only
# the key lookup. ``::float8`` so asyncpg returns floats, not Decimals. A ``sum``
# can exceed the float8 range, where the cast fails the statement and with it
# the transaction: it stays exact and ``_series_value`` converts it.
_AGG_SQL: dict[str, str] = {
    "avg": "AVG(value)::float8",
    "min": "MIN(value)::float8",
    "max": "MAX(value)::float8",
    "sum": "SUM(value)",
    "count": "COUNT(value)::float8",
    "last": "(ARRAY_AGG(value ORDER BY measured_at DESC, id DESC))[1]::float8",
}
VALID_AGGS: tuple[str, ...] = tuple(_AGG_SQL)

# Maximum span of a single series request, in days. Defense-in-depth window
# cap mirroring ``cost_aggregation_service.MAX_LOOKBACK_DAYS`` (#528): a
# non-UI caller (curl / SDK / MCP) must not be able to scan years of
# ``measurements`` in one query.
MAX_LOOKBACK_DAYS = 365

# Default half-open window when the caller gives no bounds: [now - 30d, now).
DEFAULT_WINDOW_DAYS = 30

# Page size of the row reads (#3344).
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100

TAGS_MATCH_MODES: tuple[str, ...] = ("any", "all")

# ``all``: any unit; ``unitless``: rows recorded without one; ``exact``: the
# given unit, compared as stored (no trimming, case folding or conversion).
UNIT_MODES: tuple[str, ...] = ("all", "unitless", "exact")

_CURSOR_VERSION = 1
# A metrics cursor carries a stored metric (64) and unit (32), each character
# up to 6 bytes of JSON, base64-encoded: about 820 characters at most.
CURSOR_MAX_CHARS = 1024
_OP_METRICS = "m"
_OP_OBSERVATIONS = "o"
_OPERATION_NAMES = {
    _OP_METRICS: "list_measurement_metrics",
    _OP_OBSERVATIONS: "list_measurements",
}


def window_exceeds_cap(start: datetime, end: datetime) -> bool:
    """True if the half-open window ``[start, end)`` is wider than the cap.

    ``> timedelta`` (not ``.days >``) rejects a sub-day overage too, which a
    direct service caller could pass (same rationale as
    ``cost_aggregation_service.window_exceeds_cap``).
    """
    return end - start > timedelta(days=MAX_LOOKBACK_DAYS)


def _series_value(value: float | Decimal, agg: str) -> float:
    """A bucket's aggregate as a float; an exact sum no float can hold is refused."""
    converted = float(value)
    if not math.isfinite(converted):
        raise ValueError(f"{agg} is out of range for this window")
    return converted


def _to_naive_utc(dt: datetime) -> datetime:
    """Normalize an aware datetime to the project's naive-UTC convention."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _validate_metric(metric: Any) -> str:
    """Return ``metric`` if it is a non-empty string within the column cap."""
    if not isinstance(metric, str) or not metric:
        raise ValueError("'metric' must be a non-empty string")
    if len(metric) > METRIC_MAX_LEN:
        raise ValueError(f"'metric' must be at most {METRIC_MAX_LEN} characters")
    return metric


def _validate_unit(unit: Any) -> str:
    """Return ``unit`` if it is a non-empty string within the column cap."""
    if not isinstance(unit, str) or not unit:
        raise ValueError("'unit' must be a non-empty string when provided")
    if len(unit) > UNIT_MAX_LEN:
        raise ValueError(f"'unit' must be at most {UNIT_MAX_LEN} characters")
    return unit


def _require_storable(value: str, field: str) -> str:
    """Refuse text no stored row can hold (NUL, a lone surrogate) before SQL does."""
    if "\x00" in value or any("\ud800" <= c <= "\udfff" for c in value):
        raise ValueError(f"'{field}' contains characters that cannot be stored")
    return value


def parse_iso_argument(raw: Any, field: str) -> datetime:
    """Parse an ISO 8601 argument (``Z`` suffix accepted), the same on MCP and REST.

    Digits alone are read as ISO 8601 reads them (``20260310`` is a date), never
    as a Unix time.

    Raises:
        ValueError: When the value is not a parseable ISO 8601 string.
    """
    if not isinstance(raw, str):
        raise ValueError(f"'{field}' must be an ISO 8601 datetime string")
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"'{field}' is not a valid ISO 8601 datetime: {raw!r}") from None


def _validate_bound(value: datetime | None, field: str) -> datetime | None:
    """A window bound as naive UTC."""
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise ValueError(f"'{field}' must be a datetime when provided")
    try:
        return _to_naive_utc(value)
    except OverflowError as exc:  # year 1 or 9999 with an offset
        raise ValueError(f"'{field}' is out of range") from exc


@dataclass(frozen=True)
class ObservationInput:
    """One validated observation; ``measured_at`` is naive UTC, or None for "now"."""

    metric: str
    value: float
    unit: str | None
    measured_at: datetime | None


def validate_observation(
    metric: Any, value: Any, *, unit: Any = None, measured_at: Any = None
) -> ObservationInput:
    """The rules of one observation, the same for every write path.

    Raises:
        ValueError: On any invalid argument.
    """
    _require_storable(_validate_metric(metric), "metric")
    # bool is an int subclass — reject explicitly before the isinstance
    # check; NaN/inf are numbers but poison every aggregate.
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("'value' must be a number")
    try:
        finite = math.isfinite(value)
    except OverflowError as exc:
        # A JSON integer is arbitrary-precision; one beyond float range
        # makes isfinite() raise OverflowError, which the MCP boundary
        # does not map — normalize to the documented validation error.
        raise ValueError("'value' must be finite (NaN and infinity are rejected)") from exc
    if not finite:
        raise ValueError("'value' must be finite (NaN and infinity are rejected)")
    if unit is not None:
        _require_storable(_validate_unit(unit), "unit")
    return ObservationInput(
        metric=metric,
        value=float(value),
        unit=unit,
        measured_at=_validate_bound(measured_at, "measured_at"),
    )


@dataclass(frozen=True)
class MeasurementFilter:
    """What the caller asked for; build it with :func:`build_measurement_filter`.

    Every field that is set is fingerprinted into the cursor
    (:func:`_fingerprint`), so a page token only continues the same question.
    """

    metric: str | None = None
    unit_mode: str = "all"
    unit: str | None = None
    start: datetime | None = None  # naive UTC, inclusive
    end: datetime | None = None  # naive UTC, exclusive
    tags: tuple[str, ...] = ()  # of the parent memory; sorted, no duplicates
    tags_match: str = "any"
    # Of the parent memory, instead of ``tags``: a tag of every group. Tags sorted
    # inside a group and groups sorted, as their order has no meaning.
    tag_groups: tuple[tuple[str, ...], ...] = ()
    source_ref: str | None = None  # of the parent memory; 'unknown' = none recorded
    memory_id: UUID | None = None  # the memory an observation was stored with

    @property
    def needs_parent(self) -> bool:
        """Whether a filter is about the memory an observation belongs to, so
        that a standalone observation cannot match it."""
        return (
            bool(self.tags or self.tag_groups)
            or self.source_ref is not None
            or self.memory_id is not None
        )


@dataclass(frozen=True, eq=False)
class MeasurementReadScope:
    """What the caller may read in a context it has already been resolved for.

    ``owner_user_id`` is the caller in a private context and ``None`` in a
    shared one; ``binding`` is ``binding_memory_sql_predicate``'s result (the
    agent-binding filter over ``Memory``, ``None`` when unbound). Both are
    access facts: the entry point derives them again on every page, and they
    never reach the cursor.
    """

    owner_user_id: str | None
    binding: ColumnElement[bool] | None


@dataclass(frozen=True)
class MeasurementPage:
    """One page of rows and the token of the next (``None`` on the last)."""

    items: list[dict[str, Any]]
    next_cursor: str | None

    @property
    def has_more(self) -> bool:
        return self.next_cursor is not None


def _validate_tags(tags: Any, tags_match: Any) -> tuple[tuple[str, ...], str]:
    """The tag filter as ``(sorted distinct tags, match mode)``.

    Exact spelling, as recall's and the list's ``tags`` filter without
    ``tags_normalize``.
    """
    if tags_match is not None and tags_match not in TAGS_MATCH_MODES:
        raise ValueError("tags_match must be 'any' or 'all'")
    if tags is None:
        if tags_match is not None:
            raise ValueError("tags_match needs a tags filter to apply to")
        return (), "any"
    if not isinstance(tags, list) or not tags or not all(isinstance(t, str) and t for t in tags):
        raise ValueError("tags must be a non-empty list of non-empty strings")
    distinct = sorted({_require_storable(tag, "tags") for tag in tags})
    if len(distinct) > _MAX_FILTER_TAGS:
        raise ValueError(f"tags holds {len(distinct)} tags; the limit is {_MAX_FILTER_TAGS}")
    return tuple(distinct), tags_match or "any"


def _validate_tag_groups(
    tag_groups: Any, tags: Any, tags_match: Any
) -> tuple[tuple[str, ...], ...]:
    """The groups in canonical order; ``()`` when the caller sent none."""
    if tag_groups is None:
        return ()
    if tags is not None or tags_match is not None:
        raise ValueError(CONFLICT_MESSAGE)
    return tuple(sorted(tuple(sorted(group)) for group in parse_tag_groups(tag_groups)))


def build_measurement_filter(
    *,
    metric: Any = None,
    unit_mode: Any = None,
    unit: Any = None,
    start: datetime | None = None,
    end: datetime | None = None,
    tags: Any = None,
    tags_match: Any = None,
    tag_groups: Any = None,
    source_ref: Any = None,
    memory_id: Any = None,
) -> MeasurementFilter:
    """Validate the caller's filters (MCP arguments or REST query parameters).

    ``unit_mode`` left out means ``exact`` when ``unit`` is given, else ``all``.
    ``tag_groups`` (``utils.tag_groups``) cannot be given beside ``tags`` or
    ``tags_match``. ``memory_id`` is a ``UUID``: one the caller cannot read
    matches nothing.

    Raises:
        ValueError: On any invalid value or combination.
    """
    if metric is not None:
        _require_storable(_validate_metric(metric), "metric")
    if unit is not None:
        _require_storable(_validate_unit(unit), "unit")
    if unit_mode is None:
        unit_mode = "exact" if unit is not None else "all"
    elif unit_mode not in UNIT_MODES:
        raise ValueError(f"Invalid unit_mode {unit_mode!r}. Valid: {', '.join(UNIT_MODES)}")
    if unit_mode == "exact" and unit is None:
        raise ValueError("'unit' is required when unit_mode is 'exact'")
    if unit_mode != "exact" and unit is not None:
        raise ValueError("'unit' is only accepted with unit_mode 'exact'")
    start_at = _validate_bound(start, "start")
    end_at = _validate_bound(end, "end")
    if start_at is not None and end_at is not None and start_at >= end_at:
        raise ValueError("'start' must be before 'end'")
    groups = _validate_tag_groups(tag_groups, tags, tags_match)
    tag_filter, match = _validate_tags(tags, tags_match)
    if memory_id is not None and not isinstance(memory_id, UUID):
        raise ValueError("'memory_id' must be a UUID")
    return MeasurementFilter(
        metric=metric,
        unit_mode=unit_mode,
        unit=unit,
        start=start_at,
        end=end_at,
        tags=tag_filter,
        tags_match=match,
        tag_groups=groups,
        source_ref=None if source_ref is None else parse_source_ref_filter(source_ref),
        memory_id=memory_id,
    )


def _fingerprint(op: str, context_id: UUID, flt: MeasurementFilter) -> str:
    """A digest of the question a cursor belongs to.

    Only filters that are set are keys, so a filter added later leaves the
    fingerprint of a question that does not use it unchanged.
    """
    f: dict[str, Any] = {}
    if flt.metric is not None:
        f["metric"] = flt.metric
    if flt.unit_mode != "all":
        f["unit_mode"] = flt.unit_mode
    if flt.unit is not None:
        f["unit"] = flt.unit
    if flt.start is not None:
        f["start"] = flt.start.isoformat()
    if flt.end is not None:
        f["end"] = flt.end.isoformat()
    if flt.tags:
        f["tags"] = list(flt.tags)
        f["tags_match"] = flt.tags_match
    if flt.tag_groups:
        f["tag_groups"] = [list(group) for group in flt.tag_groups]
    if flt.source_ref is not None:
        f["source_ref"] = flt.source_ref
    if flt.memory_id is not None:
        f["memory_id"] = str(flt.memory_id)
    raw = json.dumps(
        {"c": str(context_id), "op": op, "f": f},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _encode_cursor(
    op: str, context_id: UUID, flt: MeasurementFilter, key: tuple[str, str | None]
) -> str:
    """The token after the row at ``key``: base64url of ``[version, op, fingerprint, *key]``.

    Unsigned, like every cursor here: it is a position, not a credential. The
    caller's access is resolved on every page.
    """
    raw = json.dumps(
        [_CURSOR_VERSION, op, _fingerprint(op, context_id, flt), *key],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(
    cursor: Any, op: str, context_id: UUID, flt: MeasurementFilter
) -> tuple[Any, Any]:
    """The keyset position in ``cursor``: ``(metric, unit)`` or ``(measured_at, id)``.

    Raises:
        ValueError: Not a token this operation issued for this context and
            these filters. One message for every cause.
    """
    try:
        if not isinstance(cursor, str) or not 0 < len(cursor) <= CURSOR_MAX_CHARS:
            raise ValueError
        padded = cursor + "=" * (-len(cursor) % 4)
        parts = json.loads(base64.b64decode(padded, altchars=b"-_", validate=True).decode())
        if not isinstance(parts, list) or len(parts) != 5:
            raise ValueError
        version, got_op, fingerprint, first, second = parts
        if type(version) is not int or version != _CURSOR_VERSION or got_op != op:
            raise ValueError
        if fingerprint != _fingerprint(op, context_id, flt):
            raise ValueError
        if op == _OP_METRICS:
            metric = _require_storable(_validate_metric(first), "metric")
            unit = None if second is None else _require_storable(_validate_unit(second), "unit")
            return metric, unit
        if not isinstance(first, str) or not isinstance(second, str):
            raise ValueError
        at = datetime.fromisoformat(first)
        if at.tzinfo is not None:  # stored observation times are naive UTC
            raise ValueError
        return at, UUID(second)
    except (ValueError, RecursionError) as exc:
        raise ValueError(
            f"cursor must be the next_cursor of a previous {_OPERATION_NAMES[op]} "
            "response with the same context and filters"
        ) from exc


def _readable_parent(
    context_id: UUID, flt: MeasurementFilter, access: MeasurementReadScope
) -> ColumnElement[bool]:
    """The observation's memory exists in this context, the caller can read it
    now, and it matches the filters about it.

    An ``EXISTS``, so a memory that matches several tags still counts each of
    its observations once.
    """
    where = [
        Memory.id == Measurement.memory_id,
        *listing_scope(
            context_id=context_id,
            owner_user_id=access.owner_user_id,
            binding=access.binding,
            include_turns=True,
        ),
    ]
    if flt.tags:
        tags = cast(list(flt.tags), Memory.tags.type)
        where.append(
            Memory.tags.contains(tags) if flt.tags_match == "all" else Memory.tags.overlap(tags)
        )
    where.extend(tag_groups_predicates([list(group) for group in flt.tag_groups]))
    if flt.source_ref is not None:
        where.append(source_ref_predicate(flt.source_ref))
    return (
        select(literal_column("1"))
        .select_from(Memory)
        .where(*where)
        .correlate(Measurement)
        .exists()
    )


def _scope(
    context_id: UUID, flt: MeasurementFilter, access: MeasurementReadScope
) -> list[ColumnElement[bool]]:
    """The rows every read of the lane runs over, before the page position.

    The one place a filter or a visibility rule becomes SQL, so the metric
    summary counts exactly the rows the observation list shows and
    ``recall_series`` aggregates. ``access`` restricts rows that belong to a
    memory; an observation with none is governed by the context alone, which
    the caller has already resolved.
    """
    parent = _readable_parent(context_id, flt, access)
    where: list[ColumnElement[bool]] = [
        Measurement.context_id == context_id,
        parent if flt.needs_parent else or_(Measurement.memory_id.is_(None), parent),
    ]
    if flt.metric is not None:
        where.append(Measurement.metric == flt.metric)
    if flt.unit_mode == "unitless":
        where.append(Measurement.unit.is_(None))
    elif flt.unit_mode == "exact":
        where.append(Measurement.unit == flt.unit)
    if flt.memory_id is not None:
        where.append(Measurement.memory_id == flt.memory_id)
    if flt.start is not None:
        where.append(Measurement.measured_at >= flt.start)
    if flt.end is not None:
        where.append(Measurement.measured_at < flt.end)
    return where


def _count_statement(memory_ids: Collection[UUID]) -> Select[UUID | None, int]:
    """Observations per memory: a live memory's rows in the memory's own context."""
    return (
        select(Measurement.memory_id, func.count())
        .join(Memory, Memory.id == Measurement.memory_id)
        .where(
            Measurement.memory_id.in_(memory_ids),
            # Implied by the join; it lets the planner reach ``memories`` by primary key.
            Memory.id.in_(memory_ids),
            Measurement.context_id == Memory.context_id,
            Memory.deleted_at.is_(None),
        )
        .group_by(Measurement.memory_id)
    )


async def count_measurements_by_memory(
    db: AsyncSession, memory_ids: Iterable[UUID]
) -> dict[UUID, int]:
    """How many observations each of these memories carries (#3372).

    The ids must be memories the reply already shows to the caller. An attached
    observation is readable exactly while its memory is (``_readable_parent``),
    so this counts the rows ``list_observations`` shows for each of them: the
    memory is live and the row is in the memory's own context.

    One statement for the whole page, however many contexts it spans, none for
    an empty one. Fail-soft, in a savepoint: a read must not fail for an
    annotation, so an error is logged and no memory gets a count.

    Args:
        db: The request's session.
        memory_ids: The memories the reply ships.

    Returns:
        Memory id to count. A memory without observations has no entry.
    """
    ids = set(memory_ids)
    if not ids:
        return {}
    try:
        async with db.begin_nested():
            rows = (await db.execute(_count_statement(ids))).all()
    except Exception as exc:  # noqa: BLE001 — an annotation never fails a read
        logger.warning("measurement_count_failed", error_class=type(exc).__name__)
        return {}
    return {memory_id: count for memory_id, count in rows if memory_id is not None}


async def attach_measurement_counts(db: AsyncSession, rows: Iterable[Any]) -> None:
    """Set ``measurement_count`` on each ``MemoryResponse`` that carries observations."""
    rows = list(rows)
    counts = await count_measurements_by_memory(db, (row.memory_id for row in rows))
    for row in rows:
        if count := counts.get(row.memory_id):
            row.measurement_count = count


def _clamp_page_size(limit: int) -> int:
    return max(1, min(limit, MAX_PAGE_SIZE))


class MeasurementService:
    """Record, aggregate and list numeric measurement series, scoped to a context."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def record(
        self,
        context_id: UUID,
        metric: str,
        value: float,
        *,
        measured_at: datetime | None = None,
        unit: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> Measurement:
        """Append one measurement observation (plain INSERT, never upsert).

        Args:
            context_id: Owning context (rows cascade with it).
            metric: Series name, e.g. ``"weight_kg"`` (max 64 chars).
            value: Finite number. Bools, NaN and infinities are rejected.
            measured_at: Observation time; defaults to now (UTC). Aware
                datetimes are normalized to naive UTC.
            unit: Optional display unit (max 32 chars).
            details: Optional free-form JSON metadata (device, source, ...).

        Returns:
            The persisted ``Measurement`` row.

        Raises:
            ValueError: On any invalid argument.
        """
        observation = validate_observation(metric, value, unit=unit, measured_at=measured_at)
        if details is not None and not isinstance(details, dict):
            raise ValueError("'details' must be an object when provided")

        row = Measurement(
            context_id=context_id,
            metric=metric,
            measured_at=observation.measured_at or utcnow(),
            value=value,
            unit=unit,
            details=details,
        )
        self.db.add(row)
        await self.db.commit()
        # Ids only — metric names are free-form user data and must not land
        # in log aggregation (memory_service convention: ids/enums only).
        logger.info(
            "measurement_recorded",
            context_id=str(context_id),
            measurement_id=str(row.id),
        )
        return row

    async def add_observations(
        self,
        context_id: UUID,
        memory_id: UUID,
        items: Sequence[ObservationInput],
        *,
        now: datetime,
    ) -> list[UUID]:
        """Add the observations a new memory is stored with (#3345); no commit.

        Args:
            context_id: The memory's context.
            memory_id: The memory, flushed in this transaction.
            items: Observations from :func:`validate_observation`.
            now: Observation time of the items without one (naive UTC). The
                n-th such item gets ``now`` plus n microseconds, so several
                values of one metric keep the order they were sent in: the
                reads order by time, and equal times would fall back to the
                random row id.

        Returns:
            The new ids, in the order of ``items``.
        """
        rows: list[Measurement] = []
        defaulted = 0
        for item in items:
            measured_at = item.measured_at
            if measured_at is None:
                measured_at = now + timedelta(microseconds=defaulted)
                defaulted += 1
            rows.append(
                Measurement(
                    id=uuid4(),
                    context_id=context_id,
                    memory_id=memory_id,
                    metric=item.metric,
                    measured_at=measured_at,
                    value=item.value,
                    unit=item.unit,
                )
            )
        self.db.add_all(rows)
        await self.db.flush()
        logger.info(
            "observations_recorded",
            context_id=str(context_id),
            memory_id=str(memory_id),
            count=len(rows),
        )
        return [row.id for row in rows]

    async def copy_observations(
        self,
        source_context_id: UUID,
        target_context_id: UUID,
        memory_copies: Mapping[UUID, UUID],
    ) -> int:
        """Copy a context's observations into another one (#3345); no commit.

        An attached observation goes under the copy of its memory; one whose
        memory was not copied stays behind. A standalone one stays standalone.
        The copies get new ids and keep every other column, ``created_at``
        included.

        One statement, whatever the number of rows: the ids travel as two
        arrays, not as a list of parameters.

        Args:
            source_context_id: Context the observations are read from.
            target_context_id: Context the copies belong to.
            memory_copies: Source memory id to the id of its copy in the
                target, flushed in this transaction.

        Returns:
            The number of observations copied.
        """
        ids = ARRAY(PG_UUID(as_uuid=True))
        copied = (
            func.unnest(
                literal(list(memory_copies.keys()), ids),
                literal(list(memory_copies.values()), ids),
            )
            .table_valued(
                column("source_id", PG_UUID(as_uuid=True)),
                column("copy_id", PG_UUID(as_uuid=True)),
            )
            .render_derived(name="copied")
        )
        # From the table, so that a column added later is copied too.
        kept = [
            col
            for col in Measurement.__table__.columns
            if col.name not in {"id", "context_id", "memory_id"}
        ]
        rows = (
            select(
                func.gen_random_uuid(),
                literal(target_context_id, PG_UUID(as_uuid=True)),
                copied.c.copy_id,
                *kept,
            )
            .select_from(Measurement)
            .outerjoin(copied, copied.c.source_id == Measurement.memory_id)
            .where(
                Measurement.context_id == source_context_id,
                or_(Measurement.memory_id.is_(None), copied.c.copy_id.is_not(None)),
            )
        )
        result = type_cast(
            "CursorResult[Any]",
            await self.db.execute(
                insert(Measurement).from_select(
                    ["id", "context_id", "memory_id", *(col.name for col in kept)],
                    rows,
                    include_defaults=False,
                )
            ),
        )
        return result.rowcount

    async def recall_series(
        self,
        context_id: UUID,
        metric: str,
        access: MeasurementReadScope,
        *,
        period: str = "day",
        agg: str = "avg",
        start: datetime | None = None,
        end: datetime | None = None,
        unit_mode: str | None = None,
        unit: str | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregate one metric's series into time buckets.

        Args:
            context_id: Owning context.
            metric: Series name to aggregate.
            access: The caller's access facts; observations of a memory the
                caller cannot read now are left out of every bucket.
            period: Bucket size — one of ``VALID_PERIODS``.
            agg: Aggregate — one of ``VALID_AGGS`` (``last`` = most recent
                value in the bucket by ``measured_at``).
            start: Window start (inclusive); defaults to ``end - 30 days``.
            end: Window end (exclusive); defaults to now (UTC).
            unit_mode: One of ``UNIT_MODES``; left out it is ``exact`` with a
                ``unit``, else ``all``: every unit of the metric together.
            unit: The exact unit as recorded. Values are never converted.

        Returns:
            ``[{"bucket": datetime, "value": float, "count": int}, ...]``
            ordered by bucket ascending. Empty buckets are omitted.

        Raises:
            ValueError: On bad metric/period/agg, a unit selection that does
                not fit, a bound out of range, an inverted/oversized window or
                a bucket whose sum no float can hold (maps to
                ``validation_error`` at the MCP boundary).
        """
        _require_storable(_validate_metric(metric), "metric")
        if period not in VALID_PERIODS:
            raise ValueError(f"Invalid period {period!r}. Valid: {', '.join(VALID_PERIODS)}")
        if agg not in _AGG_SQL:
            raise ValueError(f"Invalid agg {agg!r}. Valid: {', '.join(VALID_AGGS)}")

        end_at = _validate_bound(end, "end")
        if end_at is None:
            end_at = utcnow()
        start_at = _validate_bound(start, "start")
        if start_at is None:
            try:
                start_at = end_at - timedelta(days=DEFAULT_WINDOW_DAYS)
            except OverflowError as exc:  # an end in the first days of year 1
                raise ValueError("'end' is out of range") from exc
        if start_at >= end_at:
            raise ValueError("'start' must be before 'end'")
        if window_exceeds_cap(start_at, end_at):
            raise ValueError(f"Window too wide: maximum lookback is {MAX_LOOKBACK_DAYS} days")
        flt = build_measurement_filter(
            metric=metric, unit_mode=unit_mode, unit=unit, start=start_at, end=end_at
        )

        # The aggregate fragment comes from the module-constant _AGG_SQL map
        # keyed by the allowlisted ``agg`` — never from user input. Everything
        # user-controlled (period, metric, unit, window, context) is a bind param.
        # Grouped by the column alias: a second ``date_trunc`` would bind
        # ``period`` again, and PostgreSQL does not take the two as equal.
        rows = (
            await self.db.execute(
                select(
                    func.date_trunc(period, Measurement.measured_at).label("bucket"),
                    literal_column(_AGG_SQL[agg]).label("value"),
                    cast(func.count(), BigInteger).label("row_count"),
                )
                .where(*_scope(context_id, flt, access))
                .group_by(literal_column("bucket"))
                .order_by(literal_column("bucket").asc())
            )
        ).all()
        return [
            {"bucket": row.bucket, "value": _series_value(row.value, agg), "count": row.row_count}
            for row in rows
        ]

    async def list_metrics(
        self,
        context_id: UUID,
        flt: MeasurementFilter,
        access: MeasurementReadScope,
        *,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None,
    ) -> MeasurementPage:
        """One row per exact ``(metric, unit)`` pair of a context (#3344).

        Ordered by metric then unit in byte order (``COLLATE "C"``, the same
        on every deployment), unitless first. ``count`` and the latest value
        are of the rows visible to the caller that match ``flt``; the latest
        is the newest ``measured_at``, then the highest id. The groups past
        the cursor are aggregated on every page.

        Args:
            context_id: A context the caller has been resolved for.
            flt: Tag, source and time filters. With a window, ``count`` and the
                latest value are of the observations in it, and a pair with none
                in it has no row. Metric and unit filters belong to
                :meth:`list_observations` and are refused.
            access: The caller's access facts.
            limit: Page size, clamped to 1..``MAX_PAGE_SIZE``.
            cursor: ``next_cursor`` of the previous page.

        Returns:
            Items ``{metric, unit, count, latest_value, latest_measured_at}``.

        Raises:
            ValueError: On a refused filter or a cursor of another question.
        """
        if flt.metric is not None or flt.unit_mode != "all":
            raise ValueError("list_measurement_metrics takes no metric or unit filter")
        limit = _clamp_page_size(limit)
        metric_c = Measurement.metric.collate("C")
        unit_c = Measurement.unit.collate("C")
        where = _scope(context_id, flt, access)
        if cursor is not None:
            after_metric, after_unit = _decode_cursor(cursor, _OP_METRICS, context_id, flt)
            # Unitless sorts first: after it come all named units of the metric.
            later_unit = (
                Measurement.unit.is_not(None) if after_unit is None else unit_c > after_unit
            )
            where.append(
                or_(metric_c > after_metric, and_(Measurement.metric == after_metric, later_unit))
            )
        latest_value = func.array_agg(
            aggregate_order_by(
                Measurement.value, Measurement.measured_at.desc(), Measurement.id.desc()
            )
        )
        rows = (
            await self.db.execute(
                select(
                    Measurement.metric,
                    Measurement.unit,
                    cast(func.count(), BigInteger).label("row_count"),
                    cast(latest_value[1], DOUBLE_PRECISION).label("latest_value"),
                    func.max(Measurement.measured_at).label("latest_measured_at"),
                )
                .where(*where)
                .group_by(Measurement.metric, Measurement.unit)
                .order_by(metric_c.asc(), unit_c.asc().nulls_first())
                .limit(limit + 1)
            )
        ).all()
        kept = rows[:limit]
        next_cursor = None
        if len(rows) > limit:
            last = kept[-1]
            next_cursor = _encode_cursor(_OP_METRICS, context_id, flt, (last.metric, last.unit))
        return MeasurementPage(
            items=[
                {
                    "metric": row.metric,
                    "unit": row.unit,
                    "count": row.row_count,
                    "latest_value": row.latest_value,
                    "latest_measured_at": row.latest_measured_at,
                }
                for row in kept
            ],
            next_cursor=next_cursor,
        )

    async def list_observations(
        self,
        context_id: UUID,
        flt: MeasurementFilter,
        access: MeasurementReadScope,
        *,
        limit: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None,
    ) -> MeasurementPage:
        """The raw observations of a context, newest first, ties by descending id (#3344).

        Unlike :meth:`recall_series` there is no default window and no lookback
        cap. ``details`` is never selected.

        Args:
            context_id: A context the caller has been resolved for.
            flt: Metric, unit, time, tag, source and memory filters.
            access: The caller's access facts.
            limit: Page size, clamped to 1..``MAX_PAGE_SIZE``.
            cursor: ``next_cursor`` of the previous page.

        Returns:
            Items ``{id, metric, value, unit, measured_at, memory_id}``;
            ``unit`` is ``None`` for an observation recorded without one,
            ``memory_id`` for a standalone one.

        Raises:
            ValueError: On a cursor of another question.
        """
        limit = _clamp_page_size(limit)
        where = _scope(context_id, flt, access)
        if cursor is not None:
            after_at, after_id = _decode_cursor(cursor, _OP_OBSERVATIONS, context_id, flt)
            where.append(
                tuple_(Measurement.measured_at, Measurement.id)
                < tuple_(literal(after_at, DateTime()), literal(after_id, PG_UUID(as_uuid=True)))
            )
        rows = (
            await self.db.execute(
                select(
                    Measurement.id,
                    Measurement.metric,
                    cast(Measurement.value, DOUBLE_PRECISION).label("value"),
                    Measurement.unit,
                    Measurement.measured_at,
                    Measurement.memory_id,
                )
                .where(*where)
                .order_by(Measurement.measured_at.desc(), Measurement.id.desc())
                .limit(limit + 1)
            )
        ).all()
        kept = rows[:limit]
        next_cursor = None
        if len(rows) > limit:
            last = kept[-1]
            next_cursor = _encode_cursor(
                _OP_OBSERVATIONS, context_id, flt, (last.measured_at.isoformat(), str(last.id))
            )
        return MeasurementPage(
            items=[
                {
                    "id": str(row.id),
                    "metric": row.metric,
                    "value": row.value,
                    "unit": row.unit,
                    "measured_at": row.measured_at,
                    "memory_id": str(row.memory_id) if row.memory_id is not None else None,
                }
                for row in kept
            ],
            next_cursor=next_cursor,
        )
