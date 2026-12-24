"""The signed-in user's opt-in for service notices over MCP (Issues #2762, #3324).

``/me/mcp-notices`` — session auth only (``SessionUser``), like the rest of
``/me``: an API key or an OAuth bearer token cannot opt a person in. The body
is JSON, so a cross-site form post cannot reach the writes, and the session
cookie is ``SameSite=Lax``.

- ``GET`` — the current answer and whether the deployment offers notices.
- ``PUT`` — record a new answer (source ``settings``). Turning it ON needs
  ``MCP_NOTICES_ENABLED`` (409 ``MCPNOTICE-005``) and the current wording
  version (409 ``MCPNOTICE-006``; the page asks for a reload); turning it OFF always
  works. An unchanged answer writes nothing. Requests that turn it ON are
  limited per user (429); a request that turns it OFF is neither counted nor
  ever refused, so withdrawing consent cannot be blocked by the limit.
- ``POST /prompt`` — how the one-time question after sign-in was closed
  (#3324): ``yes`` / ``no`` record an answer with source ``prompt``,
  ``dismissed`` records none. ``yes`` has the PUT's rules and shares its
  limit; ``no`` and ``dismissed`` are never refused or counted. The web UI
  learns whether to ask from ``mcp_notice_prompt_version`` on ``/auth/me``.

The answer is kept in ``mcp_notice_consents``, apart from the announcement
email answers (#2761).
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import SessionUser
from db.base import get_db
from db.redis import increment_counter
from models.api_base import TZAwareBaseModel
from services.mcp_notice_service import (
    McpNoticePromptAnswer,
    current_mcp_notice_consent,
    current_mcp_notice_wording_version,
    record_mcp_notice_consent,
    record_mcp_notice_prompt_outcome,
)
from utils.exceptions import (
    McpNoticesNotOfferedError,
    McpNoticeWordingStaleError,
    RateLimitError,
    RedisError,
)
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/me/mcp-notices", tags=["mcp-notices"])

# Bounds the append-only history a script could grow. Only requests that turn
# the setting on are counted: an OFF answer appends a row only right after an
# ON one, so the history stays bounded without ever refusing a withdrawal.
_PREF_WINDOW_SECONDS = 60 * 60
_PREF_CHANGES_PER_USER = 20


class McpNoticesResponse(TZAwareBaseModel):
    """The signed-in user's service-notice setting.

    Attributes:
        offered: Whether the deployment offers notices (``MCP_NOTICES_ENABLED``).
            Turning the setting off works either way.
        mcp_notices: The current answer (false when never answered, or when
            the "yes" was given to an earlier wording).
        answered: Whether the user ever answered.
        source: Where the current answer came from (``settings`` or
            ``prompt``), null when never answered.
        recorded_at: When the current answer was recorded.
        wording_version: The consent copy version to send back when turning it
            on; null while the deployment does not offer notices.
    """

    offered: bool
    mcp_notices: bool
    answered: bool
    source: str | None = None
    recorded_at: datetime | None = None
    wording_version: str | None = None


class McpNoticesUpdateResponse(McpNoticesResponse):
    """``recorded`` is false when the answer was already the current one."""

    recorded: bool


class McpNoticesUpdateRequest(BaseModel):
    """A new answer. ``wording_version`` is required to turn it on."""

    model_config = ConfigDict(extra="forbid")

    mcp_notices: StrictBool
    wording_version: str | None = Field(None, max_length=64)


class McpNoticesPromptRequest(BaseModel):
    """How the one-time question was closed (#3324).

    Attributes:
        answer: ``yes`` / ``no`` (an explicit choice) or ``dismissed`` (closed
            without choosing; no answer is recorded).
        wording_version: The version of the wording on screen, for every
            answer. ``yes`` needs the current one.
    """

    model_config = ConfigDict(extra="forbid")

    answer: McpNoticePromptAnswer
    wording_version: str | None = Field(None, max_length=64)


class McpNoticesPromptResponse(TZAwareBaseModel):
    """The user's answer after the one-time question was closed.

    Attributes:
        recorded: Whether an answer was written (false for ``dismissed`` and
            for a late answer that changes nothing).
        mcp_notices: The current answer (false when never answered, or when
            the "yes" was given to an earlier wording).
        answered: Whether the user ever answered.
        source: Where the current answer came from, null when never answered.
        recorded_at: When the current answer was recorded.
    """

    recorded: bool
    mcp_notices: bool
    answered: bool
    source: str | None = None
    recorded_at: datetime | None = None


async def _over_limit(user_id: str) -> bool:
    """Count one request that turns it on; True when over the hourly limit.

    Every such request counts, an unchanged answer included, so the limit is
    on requests, not changes. Never called for a request that turns it off.
    Fails open.
    """
    try:
        count = await increment_counter(f"mcp_notice_pref_user:{user_id}", ttl=_PREF_WINDOW_SECONDS)
    except RedisError as exc:
        logger.warning("mcp_notices_rate_limit_unavailable", error_type=type(exc).__name__)
        return False
    return count > _PREF_CHANGES_PER_USER


async def _check_turn_on(user_id: str, wording_version: str | None) -> None:
    """The rules of every request that turns it on, the setting and the question.

    Raises:
        McpNoticesNotOfferedError: 409, the deployment does not offer notices.
        McpNoticeWordingStaleError: 409, not the current wording version.
        RateLimitError: 429, over the per-user hourly limit.
    """
    current = current_mcp_notice_wording_version()
    if current is None:
        raise McpNoticesNotOfferedError()
    if wording_version != current:
        raise McpNoticeWordingStaleError()
    if await _over_limit(user_id):
        raise RateLimitError(
            "Too many changes to this setting. Please try again later.",
            retry_after=_PREF_WINDOW_SECONDS,
        )


@router.get("", response_model=McpNoticesResponse)
async def get_mcp_notices(
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> McpNoticesResponse:
    """The signed-in user's service-notice setting."""
    version = current_mcp_notice_wording_version()
    current = await current_mcp_notice_consent(db, user["user_id"])
    return McpNoticesResponse(
        offered=version is not None,
        mcp_notices=bool(current and current.in_effect),
        answered=current is not None,
        source=current.source if current else None,
        recorded_at=current.recorded_at if current else None,
        wording_version=version,
    )


@router.put("", response_model=McpNoticesUpdateResponse)
async def update_mcp_notices(
    payload: McpNoticesUpdateRequest,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> McpNoticesUpdateResponse:
    """Turn service notices in AI tools on or off for the signed-in user.

    Raises:
        McpNoticesNotOfferedError: 409 ``MCPNOTICE-005``, turning it on while
            the deployment does not offer notices.
        McpNoticeWordingStaleError: 409 ``MCPNOTICE-006``, turning it on with
            a wording version other than the current one.
        RateLimitError: 429, more than 20 requests that turn it on in an
            hour (unchanged answers count too). A request that turns it off
            is not counted and never refused.
        NotFoundException: 404, the account is gone.
    """
    user_id = user["user_id"]
    value = payload.mcp_notices
    version = current_mcp_notice_wording_version()
    if value:
        await _check_turn_on(user_id, payload.wording_version)

    result = await record_mcp_notice_consent(
        db,
        user_id=user_id,
        value=value,
        wording_version=version if value else None,
    )
    await db.commit()
    if result.recorded:
        logger.info("mcp_notices_setting_changed", user_id=user_id, value=value)
    state = result.state
    return McpNoticesUpdateResponse(
        offered=version is not None,
        mcp_notices=state.value,
        answered=True,
        source=state.source,
        recorded_at=state.recorded_at,
        wording_version=version,
        recorded=result.recorded,
    )


@router.post("/prompt", response_model=McpNoticesPromptResponse)
async def close_mcp_notices_prompt(
    payload: McpNoticesPromptRequest,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> McpNoticesPromptResponse:
    """Record how the one-time question about service notices was closed (#3324).

    ``yes`` records an answer (source ``prompt``) when there is none or only a
    "yes" to an earlier wording; after a "no" given elsewhere it changes
    nothing. ``no`` records one when there is none or the current one is a
    "yes". ``dismissed`` records no answer. A request that names the current
    wording version marks it as asked, so the question is not shown again for
    that wording on any device.

    Raises:
        McpNoticesNotOfferedError: 409 ``MCPNOTICE-005``, ``yes`` while the
            deployment does not offer notices.
        McpNoticeWordingStaleError: 409 ``MCPNOTICE-006``, ``yes`` with a
            wording version other than the current one.
        RateLimitError: 429, ``yes`` past the per-user limit shared with the
            setting. ``no`` and ``dismissed`` are never counted or refused.
        NotFoundException: 404, the account is gone.
    """
    user_id = user["user_id"]
    if payload.answer == "yes":
        await _check_turn_on(user_id, payload.wording_version)

    result = await record_mcp_notice_prompt_outcome(
        db, user_id=user_id, answer=payload.answer, wording_version=payload.wording_version
    )
    await db.commit()
    logger.info(
        "mcp_notices_prompt_closed",
        user_id=user_id,
        outcome=payload.answer,
        recorded=result.recorded,
    )
    state = result.state
    return McpNoticesPromptResponse(
        recorded=result.recorded,
        mcp_notices=bool(state and state.in_effect),
        answered=state is not None,
        source=state.source if state else None,
        recorded_at=state.recorded_at if state else None,
    )
