"""HOW-MUCH measurement lane service (Issue #1333).

Append-only writes, bucketed reads and paged row reads over the dedicated ``measurements``
table — a numeric time-series lane structurally excluded from ``recall()``
(it lives in its own table, not ``memories``, and is never embedded) and
untouchable by Sleep consolidation.

``record`` is a plain INSERT (no upsert — a series is history, not state).
``recall_series`` buckets with PostgreSQL ``date_trunc`` and aggregates with
an allowlist-gated aggregate, capped to a bounded lookback window.
``list_metrics`` / ``list_observations`` (#3344) enumerate what a context
holds, keyset-paged and without a lookback window: every page is bounded by
its row limit. Both take one ``MeasurementFilter`` (what the caller chose; it
is fingerprinted into the cursor) and one ``MeasurementReadScope`` (what the
caller may read; resolved again for every page, never part of the cursor).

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
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    DateTime,
    and_,
    cast,
    func,
    literal,
    or_,
    select,
    text,
    tuple_,
)
from sqlalchemy.dialects.postgresql import DOUBLE_PRECISION, aggregate_order_by
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from models.measurement import Measurement
from utils.datetime import utcnow
from utils.logger import get_logger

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
# the key lookup. ``::float8`` so asyncpg returns floats, not Decimals.
_AGG_SQL: dict[str, str] = {
    "avg": "AVG(value)::float8",
    "min": "MIN(value)::float8",
    "max": "MAX(value)::float8",
    "sum": "SUM(value)::float8",
    "count": "COUNT(value)::float8",
    "last": "(ARRAY_AGG(value ORDER BY measured_at DESC))[1]::float8",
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


def build_measurement_filter(
    *,
    metric: Any = None,
    unit_mode: Any = None,
    unit: Any = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> MeasurementFilter:
    """Validate the caller's filters (MCP arguments or REST query parameters).

    ``unit_mode`` left out means ``exact`` when ``unit`` is given, else ``all``.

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
    return MeasurementFilter(
        metric=metric, unit_mode=unit_mode, unit=unit, start=start_at, end=end_at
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


def _scope(
    context_id: UUID, flt: MeasurementFilter, access: MeasurementReadScope
) -> list[ColumnElement[bool]]:
    """The rows both paged reads run over, before the page position.

    The one place a filter or a visibility rule becomes SQL, so the metric
    summary counts exactly the rows the observation list shows. ``access``
    restricts rows that belong to a memory; an observation with none is
    governed by the context alone, which the caller has already resolved.
    """
    where: list[ColumnElement[bool]] = [Measurement.context_id == context_id]
    if flt.metric is not None:
        where.append(Measurement.metric == flt.metric)
    if flt.unit_mode == "unitless":
        where.append(Measurement.unit.is_(None))
    elif flt.unit_mode == "exact":
        where.append(Measurement.unit == flt.unit)
    if flt.start is not None:
        where.append(Measurement.measured_at >= flt.start)
    if flt.end is not None:
        where.append(Measurement.measured_at < flt.end)
    return where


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
        _validate_metric(metric)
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
            _validate_unit(unit)
        if details is not None and not isinstance(details, dict):
            raise ValueError("'details' must be an object when provided")
        if measured_at is not None and not isinstance(measured_at, datetime):
            raise ValueError("'measured_at' must be a datetime when provided")

        row = Measurement(
            context_id=context_id,
            metric=metric,
            measured_at=_to_naive_utc(measured_at) if measured_at is not None else utcnow(),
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

    async def recall_series(
        self,
        context_id: UUID,
        metric: str,
        *,
        period: str = "day",
        agg: str = "avg",
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregate one metric's series into time buckets.

        Args:
            context_id: Owning context.
            metric: Series name to aggregate.
            period: Bucket size — one of ``VALID_PERIODS``.
            agg: Aggregate — one of ``VALID_AGGS`` (``last`` = most recent
                value in the bucket by ``measured_at``).
            start: Window start (inclusive); defaults to ``end - 30 days``.
            end: Window end (exclusive); defaults to now (UTC).

        Returns:
            ``[{"bucket": datetime, "value": float, "count": int}, ...]``
            ordered by bucket ascending. Empty buckets are omitted.

        Raises:
            ValueError: On bad metric/period/agg or an inverted/oversized
                window (maps to ``validation_error`` at the MCP boundary).
        """
        _validate_metric(metric)
        if period not in VALID_PERIODS:
            raise ValueError(f"Invalid period {period!r}. Valid: {', '.join(VALID_PERIODS)}")
        if agg not in _AGG_SQL:
            raise ValueError(f"Invalid agg {agg!r}. Valid: {', '.join(VALID_AGGS)}")

        end_at = _to_naive_utc(end) if end is not None else utcnow()
        start_at = (
            _to_naive_utc(start)
            if start is not None
            else end_at - timedelta(days=DEFAULT_WINDOW_DAYS)
        )
        if start_at >= end_at:
            raise ValueError("'start' must be before 'end'")
        if window_exceeds_cap(start_at, end_at):
            raise ValueError(f"Window too wide: maximum lookback is {MAX_LOOKBACK_DAYS} days")

        # The aggregate fragment comes from the module-constant _AGG_SQL map
        # keyed by the allowlisted ``agg`` — never from user input. Everything
        # user-controlled (period, metric, window, context) is a bind param.
        sql = (
            "SELECT date_trunc(:period, measured_at) AS bucket, "
            + _AGG_SQL[agg]
            + " AS value, COUNT(*)::bigint AS count "
            "FROM measurements "
            "WHERE context_id = :context_id AND metric = :metric "
            "AND measured_at >= :start AND measured_at < :end "
            "GROUP BY bucket ORDER BY bucket ASC"
        )
        rows = (
            await self.db.execute(
                text(sql),
                {
                    "period": period,
                    "context_id": context_id,
                    "metric": metric,
                    "start": start_at,
                    "end": end_at,
                },
            )
        ).all()
        return [{"bucket": row.bucket, "value": row.value, "count": row.count} for row in rows]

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
            flt: Filters of the summary. Metric, unit and time filters belong
                to :meth:`list_observations` and are refused.
            access: The caller's access facts.
            limit: Page size, clamped to 1..``MAX_PAGE_SIZE``.
            cursor: ``next_cursor`` of the previous page.

        Returns:
            Items ``{metric, unit, count, latest_value, latest_measured_at}``.

        Raises:
            ValueError: On a refused filter or a cursor of another question.
        """
        if (
            flt.metric is not None
            or flt.unit_mode != "all"
            or flt.start is not None
            or flt.end is not None
        ):
            raise ValueError("list_measurement_metrics takes no metric, unit or time filter")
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
            flt: Metric, unit and time filters.
            access: The caller's access facts.
            limit: Page size, clamped to 1..``MAX_PAGE_SIZE``.
            cursor: ``next_cursor`` of the previous page.

        Returns:
            Items ``{id, metric, value, unit, measured_at}``; ``unit`` is
            ``None`` for an observation recorded without one.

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
                }
                for row in kept
            ],
            next_cursor=next_cursor,
        )
