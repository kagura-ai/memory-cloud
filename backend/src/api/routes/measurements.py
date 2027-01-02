"""REST routes for the measurement reads of a context (Issues #3344, #3380).

Three routes, the REST companions of the ``list_measurement_metrics``,
``list_measurements`` and ``recall_series`` MCP tools:

* ``GET /api/v1/contexts/{context_id}/measurements/metrics``
* ``GET /api/v1/contexts/{context_id}/measurements``
* ``GET /api/v1/contexts/{context_id}/measurements/series``

Both surfaces call the same ``MeasurementService`` methods, so rows, order,
validation messages and cursors are the same: a ``next_cursor`` of one surface
continues on the other. Differences: MCP clamps an out-of-range ``limit`` where
this answers 422, and wraps the page in its own envelope. Three parameters are
REST additions the MCP tools do not take: the unit selection of the series
(without one it is the tool's series), ``start`` / ``end`` on the metric summary
and ``memory_id`` on the observation list.

Access is the ``get_measurement_access`` dependency
(``PermissionService.resolve_context_for_workspace_read``), on every page and
before the filters and the cursor are looked at: an unreachable context is the uniform 404
whatever the arguments say (CWE-639), as in the MCP handlers.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.tag_groups_query import TagGroupsParam, tag_groups_param
from auth.dependencies import APIKeyOrSessionUser
from auth.profile_reads import read_context, read_workspace
from db.base import get_db
from models.api_base import TZAwareBaseModel
from services.agent_binding_service import binding_memory_sql_predicate
from services.capacity_lock import CapacityPolicy
from services.measurement_service import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    MeasurementReadScope,
    MeasurementService,
    build_measurement_filter,
    parse_iso_argument,
)
from services.permission_service import PermissionService
from services.workspace_side import additional_profile
from utils.exceptions import ValidationError
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/contexts", tags=["measurements"])


# === Schemas ===============================================================
class MeasurementMetricItem(TZAwareBaseModel):
    """One exact ``(metric, unit)`` pair."""

    metric: str
    unit: str | None = Field(description="null: recorded without a unit")
    count: int = Field(description="Observations of the pair the caller can read")
    latest_value: float = Field(
        description="Value of the newest observation (equal times: the highest id)"
    )
    latest_measured_at: datetime


class MeasurementItem(TZAwareBaseModel):
    """One observation. Its free-form ``details`` are not returned."""

    id: UUID
    metric: str
    value: float
    unit: str | None = Field(description="null: recorded without a unit")
    measured_at: datetime
    memory_id: UUID | None = Field(
        description="The memory the observation was stored with; null: a standalone observation"
    )


class _PageFields(BaseModel):
    count: int = Field(description="Rows on this page")
    has_more: bool
    next_cursor: str | None = Field(
        description="Pass as cursor for the next page; null on the last"
    )


class MeasurementMetricListResponse(_PageFields):
    """A page of the metrics recorded in a context."""

    metrics: list[MeasurementMetricItem]


class MeasurementListResponse(_PageFields):
    """A page of raw observations, newest first."""

    measurements: list[MeasurementItem]


class MeasurementSeriesBucket(TZAwareBaseModel):
    """One bucket of a series."""

    bucket: datetime = Field(description="Start of the period (UTC)")
    value: float = Field(description="The aggregate of the bucket's observations")
    count: int = Field(description="Observations in the bucket")


class MeasurementSeriesResponse(BaseModel):
    """One metric, bucketed and aggregated. Empty buckets are omitted."""

    metric: str
    period: str
    agg: str
    unit_mode: str = Field(
        description="`all`: every unit of the metric together; `unitless`; or `exact`"
    )
    unit: str | None = Field(description="The unit of an `exact` selection, else null")
    series: list[MeasurementSeriesBucket]
    count: int = Field(description="Buckets returned")


# === Dependency factories ==================================================
async def get_measurement_service(db: AsyncSession = Depends(get_db)) -> MeasurementService:
    return MeasurementService(db)


async def get_permission_service(db: AsyncSession = Depends(get_db)) -> PermissionService:
    return PermissionService(db)


async def get_measurement_access(
    context_id: UUID,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
    perm: PermissionService = Depends(get_permission_service),
) -> MeasurementReadScope:
    """The caller's access facts; the uniform 404 when the context is not readable."""
    user_id = user["user_id"]
    await read_context(db, user, context_id)
    context = await perm.resolve_context_for_workspace_read(
        user_id,
        context_id,
        key_workspace_id=read_workspace(user),
        capacity=CapacityPolicy.BLOCKED,
    )
    return MeasurementReadScope(
        owner_user_id=user_id if context.is_private else None,
        binding=await binding_memory_sql_predicate(db),
    )


Tags = Annotated[
    list[str] | None,
    Query(
        description="Observations stored with a memory that has these tags now (exact spelling, "
        "repeat the parameter, at most 50). A standalone observation never matches."
    ),
]
TagsMatch = Annotated[
    str | None, Query(description="`any` (default) or `all` of `tags`; needs `tags`")
]
TagGroups = Annotated[TagGroupsParam, Depends(tag_groups_param)]
_NO_TAG_GROUPS = TagGroupsParam()
SourceRef = Annotated[
    str | None,
    Query(
        description="Observations stored with a memory of this creation source (its "
        "`source_ref`), or `unknown`: of a memory without a recorded one. A standalone "
        "observation never matches."
    ),
]
# Strings: a ``datetime`` parameter would read digits alone as a Unix time.
Start = Annotated[str | None, Query(description="ISO 8601, inclusive; naive = UTC")]
End = Annotated[str | None, Query(description="ISO 8601, exclusive; naive = UTC")]
MemoryId = Annotated[
    UUID | None,
    Query(
        description="Only observations stored with this memory. An id the caller cannot "
        "read in this context matches nothing."
    ),
]
Limit = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE, description="Rows per page")]


def _bound(raw: str | None, field: str) -> datetime | None:
    """A window bound as given, read the way the MCP tools read it."""
    return None if raw is None else parse_iso_argument(raw, field)


def _failure(context_id: UUID, error: Exception) -> Exception:
    """The error to raise for ``error``.

    The service refuses an argument with a plain ``ValueError`` (422); a
    subclass (a decode or pydantic error) is a server failure like any other.
    """
    if type(error) is ValueError:
        return ValidationError(str(error))
    logger.error(
        "measurements_list_failed", context_id=str(context_id), error_class=type(error).__name__
    )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Failed to list measurements",
    )


# === Routes ================================================================
@router.get(
    "/{context_id}/measurements/metrics",
    response_model=MeasurementMetricListResponse,
)
async def list_measurement_metrics(
    context_id: UUID,
    start: Start = None,
    end: End = None,
    tags: Tags = None,
    tags_match: TagsMatch = None,
    tag_groups: TagGroups = _NO_TAG_GROUPS,
    source_ref: SourceRef = None,
    limit: Limit = DEFAULT_PAGE_SIZE,
    cursor: str | None = Query(
        None, description="next_cursor of the previous page, same context and filters"
    ),
    access: MeasurementReadScope = Depends(get_measurement_access),
    service: MeasurementService = Depends(get_measurement_service),
) -> Any:
    """List the metrics recorded in a context.

    One row per exact `(metric, unit)` pair, sorted by metric then unit in byte
    order, unitless first. Units are never merged or converted. `count` and the
    latest value are of the observations the caller can read that match `tags`
    (or `tag_groups`) and `source_ref` and lie in the window from `start`
    (inclusive) to `end` (exclusive); a pair with no observation in it has no
    row. There is no default window. Takes no metric or unit filter.
    """
    try:
        flt = build_measurement_filter(
            start=_bound(start, "start"),
            end=_bound(end, "end"),
            tags=tags,
            tags_match=tags_match,
            tag_groups=tag_groups.parse(),
            source_ref=source_ref,
        )
        page = await service.list_metrics(context_id, flt, access, limit=limit, cursor=cursor)
    except Exception as e:
        raise _failure(context_id, e) from e
    return MeasurementMetricListResponse(
        metrics=[MeasurementMetricItem.model_validate(item) for item in page.items],
        count=len(page.items),
        has_more=page.has_more,
        next_cursor=page.next_cursor,
    )


@router.get("/{context_id}/measurements/series", response_model=MeasurementSeriesResponse)
async def read_measurement_series(
    context_id: UUID,
    metric: Annotated[str, Query(description="Exact series name")],
    period: Annotated[
        str, Query(description="Bucket size: `day`, `week` or `month`, on UTC boundaries")
    ] = "day",
    agg: Annotated[
        str,
        Query(description="`avg`, `min`, `max`, `sum`, `count` or `last` (newest of the bucket)"),
    ] = "avg",
    unit_mode: Annotated[
        str | None,
        Query(
            description="`all`, `unitless` (recorded without a unit) or `exact`. "
            "Default: `exact` when `unit` is given, else `all`."
        ),
    ] = None,
    unit: Annotated[
        str | None,
        Query(description="Exact unit as recorded (case-sensitive, no conversion)"),
    ] = None,
    start: Start = None,
    end: End = None,
    access: MeasurementReadScope = Depends(get_measurement_access),
    service: MeasurementService = Depends(get_measurement_service),
) -> Any:
    """Read one metric as a time series.

    The observations of the metric in `[start, end)`, grouped into UTC buckets
    and reduced to one value per bucket, oldest first. The default window is the
    last 30 days; a window is at most 365 days. Empty buckets are omitted.

    Without a unit selection every unit of the metric is aggregated together, as
    the `recall_series` MCP tool does, and the reply says `unit_mode: all`. Select
    `unit`, or `unit_mode=unitless`, to keep units apart.
    """
    try:
        # Resolved here because the reply states it; the service checks it again.
        flt = build_measurement_filter(metric=metric, unit_mode=unit_mode, unit=unit)
        # An additional host profile shows a person their own values: never a mix of units.
        if flt.unit_mode == "all" and additional_profile() is not None:
            raise ValueError(
                "select unit, or unit_mode=unitless: units are not aggregated together"
            )
        series = await service.recall_series(
            context_id,
            metric,
            access,
            period=period,
            agg=agg,
            start=_bound(start, "start"),
            end=_bound(end, "end"),
            unit_mode=flt.unit_mode,
            unit=flt.unit,
        )
    except Exception as e:
        raise _failure(context_id, e) from e
    return MeasurementSeriesResponse(
        metric=metric,
        period=period,
        agg=agg,
        unit_mode=flt.unit_mode,
        unit=flt.unit,
        series=[MeasurementSeriesBucket.model_validate(item) for item in series],
        count=len(series),
    )


@router.get("/{context_id}/measurements", response_model=MeasurementListResponse)
async def list_measurements(
    context_id: UUID,
    metric: str | None = Query(None, description="Exact series name"),
    unit_mode: str | None = Query(
        None,
        description="`all`, `unitless` (recorded without a unit) or `exact`. "
        "Default: `exact` when `unit` is given, else `all`.",
    ),
    unit: str | None = Query(
        None, description="Exact unit as recorded (case-sensitive, no conversion)"
    ),
    # Strings: a ``datetime`` parameter would read digits alone as a Unix time.
    start: str | None = Query(None, description="ISO 8601, inclusive; naive = UTC"),
    end: str | None = Query(None, description="ISO 8601, exclusive; naive = UTC"),
    tags: Tags = None,
    tags_match: TagsMatch = None,
    tag_groups: TagGroups = _NO_TAG_GROUPS,
    source_ref: SourceRef = None,
    memory_id: MemoryId = None,
    limit: Limit = DEFAULT_PAGE_SIZE,
    cursor: str | None = Query(
        None, description="next_cursor of the previous page, same context and filters"
    ),
    access: MeasurementReadScope = Depends(get_measurement_access),
    service: MeasurementService = Depends(get_measurement_service),
) -> Any:
    """List the raw observations of a context, newest first.

    Equal times are ordered by descending id. Without filters the pages cover
    every retained observation the caller can read; the observations of a memory
    in the trash are not among them. `memory_id` lists the observations of one
    memory; an id the caller cannot read in this context is an empty list.
    `details` are not returned.
    """
    try:
        flt = build_measurement_filter(
            metric=metric,
            unit_mode=unit_mode,
            unit=unit,
            start=_bound(start, "start"),
            end=_bound(end, "end"),
            tags=tags,
            tags_match=tags_match,
            tag_groups=tag_groups.parse(),
            source_ref=source_ref,
            memory_id=memory_id,
        )
        page = await service.list_observations(context_id, flt, access, limit=limit, cursor=cursor)
    except Exception as e:
        raise _failure(context_id, e) from e
    return MeasurementListResponse(
        measurements=[MeasurementItem.model_validate(item) for item in page.items],
        count=len(page.items),
        has_more=page.has_more,
        next_cursor=page.next_cursor,
    )
