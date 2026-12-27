"""MCP tools for the HOW-MUCH measurement lane (Issues #1333, #3344).

``record_measurement`` / ``recall_series`` / ``list_measurement_metrics`` /
``list_measurements`` over the dedicated ``measurements``
table — an append-only numeric time-series lane that is structurally excluded
from ``recall()`` and untouchable by Sleep consolidation.

Access control composes the same proven helpers as the state lane (#889):
``_resolve_context_for_read`` verifies the caller can reach the context at all
(uniform ``context_not_found`` on deny — CWE-639), and, for the write tool,
``_check_viewer_permission`` blocks read-only viewers plus the #1275
subtractive agent-binding WRITE gate.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from mcp.types import TextContent

from mcp_server.tools._errors import _tool_exception_response, is_caller_value_error
from mcp_server.tools._helpers import (
    _budget_error_response,
    _check_viewer_permission,
    _ContextNotFoundError,
    _error_response,
    _resolve_context_for_read,
    _resolve_context_id,
    _success_response,
)
from services import plan_seats

# Matches the measurements.metric column length (VARCHAR(64)). Enforced in the
# handlers too so an overlong metric returns a structured error, not a DB 500.
from services.measurement_service import METRIC_MAX_LEN as _METRIC_MAX_LEN
from utils.datetime import to_utc_iso
from utils.response_budget import BudgetArgumentError, parse_limit

if TYPE_CHECKING:
    from services.measurement_service import (
        MeasurementPage,
        MeasurementReadScope,
        MeasurementService,
    )


def _validate_metric_arg(metric: Any) -> list[TextContent] | None:
    """Return an error response if ``metric`` is not a valid series name."""
    if not isinstance(metric, str) or not metric:
        return _error_response("validation_error", "'metric' must be a non-empty string")
    if len(metric) > _METRIC_MAX_LEN:
        return _error_response(
            "validation_error", f"'metric' must be at most {_METRIC_MAX_LEN} characters"
        )
    return None


def _parse_iso_arg(raw: Any, field: str) -> datetime:
    """Parse an ISO-8601 argument (``Z`` suffix accepted).

    Raises:
        ValueError: When the value is not a parseable ISO-8601 string.
    """
    if not isinstance(raw, str):
        raise ValueError(f"'{field}' must be an ISO 8601 datetime string")
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"'{field}' is not a valid ISO 8601 datetime: {raw!r}") from None


async def _read_scope(db: Any, user_id: str, context: Any) -> "MeasurementReadScope":
    """The caller's access facts for the lane's reads, once ``context`` is resolved (#3345)."""
    from services.agent_binding_service import binding_memory_sql_predicate
    from services.measurement_service import MeasurementReadScope

    return MeasurementReadScope(
        owner_user_id=user_id if context.is_private else None,
        binding=await binding_memory_sql_predicate(db),
    )


async def handle_record_measurement(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Append one numeric observation to a metric's series (plain INSERT)."""
    if "metric" not in args or "value" not in args:
        return _error_response("missing_fields", "Missing required fields: metric, value")
    # These handlers have no pydantic request model, so validate the loosely
    # typed args explicitly rather than letting bad values reach SQL.
    metric = args["metric"]
    metric_error = _validate_metric_arg(metric)
    if metric_error:
        return metric_error
    value = args["value"]
    # #1322 parity: some MCP clients JSON-stringify scalar args, and
    # _arg_coercion leaves numbers to pydantic — which this handler doesn't
    # have. Coerce numeric strings here so the tool behaves like every
    # pydantic-backed tool would.
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return _error_response("validation_error", "'value' must be a number")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return _error_response("validation_error", "'value' must be a number")
    measured_at: datetime | None = None
    if args.get("measured_at") is not None:
        try:
            measured_at = _parse_iso_arg(args["measured_at"], "measured_at")
        except ValueError as exc:
            return _error_response("validation_error", str(exc))
    unit = args.get("unit")
    details = args.get("details")

    from db.base import get_db
    from services.measurement_service import MeasurementService

    async for db in get_db():
        # Defense-in-depth: the dispatcher already validates context_id for
        # non-exempt tools, but guard here too so a direct handler call returns
        # a structured error instead of raising KeyError/ValueError.
        raw_ctx = args.get("context_id")
        if not raw_ctx:
            return _error_response("missing_fields", "Missing required field: context_id")
        try:
            context_id = _resolve_context_id(str(raw_ctx))
        except ValueError as exc:
            return _error_response("invalid_context_id_format", str(exc))
        try:
            # Verify the caller can reach the context (IDOR guard) ...
            context = await _resolve_context_for_read(db, user_id, context_id)
        except _ContextNotFoundError as exc:
            return exc.to_response()
        # ... and is not a read-only viewer (write gate, mirrors set_state), on
        # the context's own workspace, whatever the session's is.
        perm_error = await _check_viewer_permission(
            db, user_id, context.workspace_id, "record measurement"
        )
        if perm_error:
            return perm_error

        # #1943: a content write — the context must hold a writable slot on the
        # plan. After the role gate, so a viewer still gets permission_denied.
        await plan_seats.ensure_context_writable(db, context)

        # Issue #1275: recording is a WRITE against the context — apply the
        # subtractive binding gate so a read-only-bound agent (can_read=true,
        # write_policy='deny') cannot append measurements in a context whose
        # binding forbids writes. _resolve_context_for_read above only checks
        # the READ side. No-op for non-agent credentials.
        from auth.workspace_roles import ACCESS_WRITE
        from services.agent_binding_service import agent_binding_permits

        if not await agent_binding_permits(db, context_id, ACCESS_WRITE):
            return _ContextNotFoundError(context_id, "Context not found.").to_response()

        try:
            row = await MeasurementService(db).record(
                context_id,
                metric,
                value,
                measured_at=measured_at,
                unit=unit,
                details=details,
            )
        except ValueError as exc:
            # #1742: only the service's own ValueError is the caller's; a
            # subclass from server code is a server failure (outcome unknown).
            if not is_caller_value_error(exc):
                # get_db() commits on a normal return: drop anything the failed
                # insert may have flushed before reporting an unknown outcome.
                await db.rollback()
                return _tool_exception_response("record_measurement", exc)
            return _error_response("validation_error", str(exc))
        return _success_response(
            measurement_id=str(row.id),
            metric=row.metric,
            measured_at=to_utc_iso(row.measured_at),
            value=float(row.value),
            unit=row.unit,
        )

    return _error_response("internal_error", "Database session unavailable")


async def handle_recall_series(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """Read one metric's series bucketed by period with an aggregate."""
    if "metric" not in args:
        return _error_response("missing_fields", "Missing required field: metric")
    metric = args["metric"]
    metric_error = _validate_metric_arg(metric)
    if metric_error:
        return metric_error
    period = args.get("period", "day")
    agg = args.get("agg", "avg")
    start: datetime | None = None
    end: datetime | None = None
    try:
        if args.get("start") is not None:
            start = _parse_iso_arg(args["start"], "start")
        if args.get("end") is not None:
            end = _parse_iso_arg(args["end"], "end")
    except ValueError as exc:
        return _error_response("validation_error", str(exc))

    from db.base import get_db
    from services.measurement_service import MeasurementService

    async for db in get_db():
        # Defense-in-depth context_id guard (see handle_record_measurement).
        raw_ctx = args.get("context_id")
        if not raw_ctx:
            return _error_response("missing_fields", "Missing required field: context_id")
        try:
            context_id = _resolve_context_id(str(raw_ctx))
        except ValueError as exc:
            return _error_response("invalid_context_id_format", str(exc))
        try:
            context = await _resolve_context_for_read(db, user_id, context_id)
        except _ContextNotFoundError as exc:
            return exc.to_response()
        access = await _read_scope(db, user_id, context)

        try:
            series = await MeasurementService(db).recall_series(
                context_id,
                metric,
                access,
                period=period,
                agg=agg,
                start=start,
                end=end,
            )
        except ValueError as exc:
            if not is_caller_value_error(exc):  # #1742: see handle_record_measurement
                return _tool_exception_response("recall_series", exc)
            return _error_response("validation_error", str(exc))
        return _success_response(
            metric=metric,
            period=period,
            agg=agg,
            series=[
                {
                    "bucket": to_utc_iso(item["bucket"]),
                    "value": item["value"],
                    "count": item["count"],
                }
                for item in series
            ],
            count=len(series),
        )

    return _error_response("internal_error", "Database session unavailable")


async def _read_measurement_page(
    tool: str,
    args: dict[str, Any],
    user_id: str,
    read: "Callable[[MeasurementService, UUID, MeasurementReadScope], Awaitable[MeasurementPage]]",
) -> "MeasurementPage | list[TextContent]":
    """Resolve the caller's access, then read one page with ``read``.

    Runs for every page, a follow-up with a cursor included, and before the
    cursor is looked at: a context the caller cannot reach answers the uniform
    not-found whatever the cursor says. Returns the error envelope on a refusal.
    """
    from db.base import get_db
    from services.measurement_service import MeasurementService

    async for db in get_db():
        # Defense-in-depth context_id guard (see handle_record_measurement).
        raw_ctx = args.get("context_id")
        if not raw_ctx:
            return _error_response("missing_fields", "Missing required field: context_id")
        try:
            context_id = _resolve_context_id(str(raw_ctx))
        except ValueError as exc:
            return _error_response("invalid_context_id_format", str(exc))
        try:
            context = await _resolve_context_for_read(db, user_id, context_id)
        except _ContextNotFoundError as exc:
            return exc.to_response()
        access = await _read_scope(db, user_id, context)
        try:
            return await read(MeasurementService(db), context_id, access)
        except ValueError as exc:
            if not is_caller_value_error(exc):  # #1742: see handle_record_measurement
                return _tool_exception_response(tool, exc)
            return _error_response("validation_error", str(exc))

    return _error_response("internal_error", "Database session unavailable")


async def handle_list_measurement_metrics(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """List the exact (metric, unit) pairs of a context with count and latest value (#3344)."""
    from services.measurement_service import (
        DEFAULT_PAGE_SIZE,
        MAX_PAGE_SIZE,
        MeasurementPage,
        build_measurement_filter,
    )

    try:
        limit = parse_limit(args.get("limit"), default=DEFAULT_PAGE_SIZE, maximum=MAX_PAGE_SIZE)
    except BudgetArgumentError as exc:
        return _budget_error_response(exc)
    try:
        flt = build_measurement_filter(
            tags=args.get("tags"),
            tags_match=args.get("tags_match"),
            source_ref=args.get("source_ref"),
        )
    except ValueError as exc:
        return _error_response("validation_error", str(exc))
    page = await _read_measurement_page(
        "list_measurement_metrics",
        args,
        user_id,
        lambda service, context_id, access: service.list_metrics(
            context_id, flt, access, limit=limit, cursor=args.get("cursor")
        ),
    )
    if not isinstance(page, MeasurementPage):
        return page
    return _success_response(
        metrics=[
            {**item, "latest_measured_at": to_utc_iso(item["latest_measured_at"])}
            for item in page.items
        ],
        count=len(page.items),
        has_more=page.has_more,
        next_cursor=page.next_cursor,
    )


async def handle_list_measurements(
    args: dict[str, Any], user_id: str, workspace_id: UUID | None
) -> list[TextContent]:
    """List the raw observations of a context, newest first (#3344)."""
    from services.measurement_service import (
        DEFAULT_PAGE_SIZE,
        MAX_PAGE_SIZE,
        MeasurementPage,
        build_measurement_filter,
    )

    try:
        limit = parse_limit(args.get("limit"), default=DEFAULT_PAGE_SIZE, maximum=MAX_PAGE_SIZE)
    except BudgetArgumentError as exc:
        return _budget_error_response(exc)
    try:
        flt = build_measurement_filter(
            metric=args.get("metric"),
            unit_mode=args.get("unit_mode"),
            unit=args.get("unit"),
            start=_parse_iso_arg(args["start"], "start") if args.get("start") is not None else None,
            end=_parse_iso_arg(args["end"], "end") if args.get("end") is not None else None,
            tags=args.get("tags"),
            tags_match=args.get("tags_match"),
            source_ref=args.get("source_ref"),
        )
    except ValueError as exc:
        return _error_response("validation_error", str(exc))
    page = await _read_measurement_page(
        "list_measurements",
        args,
        user_id,
        lambda service, context_id, access: service.list_observations(
            context_id, flt, access, limit=limit, cursor=args.get("cursor")
        ),
    )
    if not isinstance(page, MeasurementPage):
        return page
    return _success_response(
        measurements=[
            {**item, "measured_at": to_utc_iso(item["measured_at"])} for item in page.items
        ],
        count=len(page.items),
        has_more=page.has_more,
        next_cursor=page.next_cursor,
    )
