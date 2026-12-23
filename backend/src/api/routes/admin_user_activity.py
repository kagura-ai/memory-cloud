"""System-admin read of activity per user and per day (#3301).

``GET /api/v1/admin/users/activity`` lists the users with their activity in a window;
``GET /api/v1/admin/users/{user_id}/activity`` answers one user's days. Both read only
and answer counts and times, never a memory's text. What each number counts is defined
in ``services.user_activity_service``.

Included before ``api.routes.admin``: its ``/admin/users/{user_id}`` would otherwise
answer ``/admin/users/activity``.
"""

from __future__ import annotations

from datetime import date, datetime
from enum import IntEnum
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Response
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import AdminUser
from db.base import get_db
from models.api_base import TZAwareBaseModel
from services.user_activity_service import (
    ActivitySort,
    ActivityWindow,
    SortOrder,
    UserActivity,
    get_user_activity,
    list_user_activity,
)
from utils.datetime import utcnow
from utils.exceptions import NotFoundException
from utils.logger import get_logger
from utils.query_bounds import MAX_OFFSET, NO_NUL_PATTERN
from utils.user_prefs import TIMEZONE_MAX_LENGTH, is_valid_timezone

logger = get_logger(__name__)

router = APIRouter(prefix="/admin/users", tags=["admin"])


class WindowDays(IntEnum):
    WEEK = 7
    MONTH = 30
    QUARTER = 90


def _known_timezone(value: str) -> str:
    if not is_valid_timezone(value):
        raise ValueError("must be an IANA time zone name, for example Asia/Tokyo")
    return value


TimezoneName = Annotated[
    str,
    AfterValidator(_known_timezone),
    Query(
        max_length=TIMEZONE_MAX_LENGTH,
        description="IANA time zone whose calendar days are counted.",
    ),
]

_ADDED = (
    "Memories of the user's own created {when} that are live now. Ingested memories, "
    "conversation turns and memories restored by an administrator are not counted."
)
_INGESTED = "Live memories created {when} by a resource or a connector."
_TURNS = "Live stored conversation turns created {when}."
_CALLS = (
    "MCP tool calls {when} made with the user's sign-in or API keys, a connector's key "
    "included, as recorded in the usage statistics. Tools that are not recorded there are not counted: agent state, "
    "measurements, feedback, file transfers, the agent registry and the guides."
)
_TIMEOUT = (
    "A read that takes longer than 9 seconds is `503` with `error` `user_activity_query_timeout`."
)
_AT_DAY_END = "at the end of the day, as far as the deleted rows are still stored."


class AdminActivityWindow(BaseModel):
    from_: date = Field(alias="from", description="First day.")
    to: date = Field(description="Last day: today in `timezone`, up to `as_of`.")
    timezone: str


class AdminUserActivityDay(BaseModel):
    date: date
    memories_added: int = Field(description=_ADDED.format(when="that day"))
    memories_ingested: int = Field(description=_INGESTED.format(when="that day"))
    turns_added: int = Field(description=_TURNS.format(when="that day"))


class AdminUserActivityItem(TZAwareBaseModel):
    user_id: str
    email: str
    name: str | None
    created_at: datetime
    memories_total: int = Field(
        description=(
            "Live memories the user owns now: their own, ingested ones, conversation turns "
            "and restored ones."
        )
    )
    memories_added: int = Field(description=_ADDED.format(when="in the window"))
    memories_added_7d: int = Field(description="`memories_added` of the last 7 days of the window.")
    memories_ingested: int = Field(description=_INGESTED.format(when="in the window"))
    memories_ingested_total: int = Field(
        description="The part of `memories_total` created by a resource or a connector."
    )
    turns_added: int = Field(description=_TURNS.format(when="in the window"))
    last_memory_at: datetime | None = Field(
        description="When the newest live memory of the user's own was created, at any time."
    )
    active_days: int = Field(
        description=(
            "Days of the window with an MCP call (a connector's included), a memory counted in `memories_added` or a "
            "turn counted in `turns_added`."
        )
    )
    last_active_at: datetime | None = Field(
        description=(
            "The newest MCP call (a connector's included), own memory or conversation turn, at any time. Web requests "
            "do not count."
        )
    )
    mcp_calls: int = Field(description=_CALLS.format(when="in the window"))
    daily: list[AdminUserActivityDay] = Field(description="Every day of the window, oldest first.")


class AdminUserActivityListResponse(TZAwareBaseModel):
    items: list[AdminUserActivityItem]
    total: int = Field(description="Number of users.")
    limit: int
    offset: int
    window: AdminActivityWindow
    as_of: datetime


class AdminUserActivityUser(TZAwareBaseModel):
    user_id: str
    email: str
    name: str | None
    created_at: datetime


class AdminUserActivityDetailDay(AdminUserActivityDay):
    memories_total: int = Field(description=f"Memories the user owned {_AT_DAY_END}")
    memories_ingested_total: int = Field(
        description=f"Ingested memories the user owned {_AT_DAY_END}"
    )
    turns_total: int = Field(description=f"Conversation turns the user owned {_AT_DAY_END}")
    mcp_calls: int = Field(description=_CALLS.format(when="that day"))
    web_requests: int = Field(
        description=(
            "Requests of the signed-in web app that day, its automatic refreshes included. "
            "Public search and resource events are not counted."
        )
    )
    active: bool = Field(
        description=(
            "Whether the day has an MCP call (a connector's included), a memory counted in `memories_added` or a turn "
            "counted in `turns_added`."
        )
    )


class AdminUserActivityDetailResponse(TZAwareBaseModel):
    user: AdminUserActivityUser
    window: AdminActivityWindow
    as_of: datetime
    daily: list[AdminUserActivityDetailDay] = Field(
        description="Every day of the window, oldest first."
    )


def _window_response(window: ActivityWindow) -> AdminActivityWindow:
    return AdminActivityWindow.model_validate(
        {"from": window.dates[0], "to": window.dates[-1], "timezone": window.timezone}
    )


def _item(user: UserActivity) -> AdminUserActivityItem:
    return AdminUserActivityItem.model_validate(user, from_attributes=True)


@router.get(
    "/activity",
    response_model=AdminUserActivityListResponse,
    summary="List users with their activity",
    description=(
        "Every user with what they added and used in the last `days` calendar days of "
        "`timezone`, today included. Users without a value for the sort field come last in "
        "both orders; equal values are ordered by `user_id`. " + _TIMEOUT
    ),
)
async def list_activity(
    admin: AdminUser,
    response: Response,
    db: AsyncSession = Depends(get_db),
    days: WindowDays = Query(WindowDays.MONTH, description="Length of the window."),
    timezone: TimezoneName = "UTC",
    sort: ActivitySort = "last_memory_at",
    order: SortOrder = "desc",
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=MAX_OFFSET),
) -> AdminUserActivityListResponse:
    response.headers["Cache-Control"] = "no-store"
    window = ActivityWindow.ending_at(utcnow(), days=days, timezone=timezone)
    users, total = await list_user_activity(
        db, window, sort=sort, order=order, limit=limit, offset=offset
    )
    logger.info(
        "admin_user_activity_listed",
        admin_user=str(admin["user_id"]),
        days=len(window.dates),
        sort=sort,
        count=len(users),
        offset=offset,
    )
    return AdminUserActivityListResponse(
        items=[_item(user) for user in users],
        total=total,
        limit=limit,
        offset=offset,
        window=_window_response(window),
        as_of=window.as_of,
    )


@router.get(
    "/{user_id}/activity",
    response_model=AdminUserActivityDetailResponse,
    summary="Read one user's activity per day",
    description=(
        "The last `days` calendar days of `timezone`, today included. An unknown `user_id` "
        "is `404` with `error` `RES-001`. " + _TIMEOUT
    ),
)
async def read_activity(
    admin: AdminUser,
    response: Response,
    user_id: Annotated[str, Path(pattern=NO_NUL_PATTERN)],
    db: AsyncSession = Depends(get_db),
    days: int = Query(30, ge=7, le=90, description="Length of the window."),
    timezone: TimezoneName = "UTC",
) -> AdminUserActivityDetailResponse:
    response.headers["Cache-Control"] = "no-store"
    window = ActivityWindow.ending_at(utcnow(), days=days, timezone=timezone)
    user = await get_user_activity(db, window, user_id)
    if user is None:
        raise NotFoundException("User", user_id)
    logger.info(
        "admin_user_activity_read",
        admin_user=str(admin["user_id"]),
        target_user=user_id,
        days=days,
    )
    return AdminUserActivityDetailResponse(
        user=AdminUserActivityUser.model_validate(user, from_attributes=True),
        window=_window_response(window),
        as_of=window.as_of,
        daily=[
            AdminUserActivityDetailDay.model_validate(d, from_attributes=True) for d in user.daily
        ],
    )
