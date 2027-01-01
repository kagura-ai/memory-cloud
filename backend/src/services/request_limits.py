"""Per-account request limits of the REST API.

Two counters in Redis, read against the plan of the caller's workspace:

- per minute and account, by plan, with smaller limits of their own for some
  route groups (``config.rate_limits``);
- per UTC day and workspace: the memory routes against the plan's MCP calls,
  every other route against its REST calls (``config.plan_tiers``, add-ons
  included).

Who is counted, and where the account comes from:

- a web session: ``api.middleware.rate_limit``, from what the session
  middleware put on the request. Its requests to other than the memory routes
  are the web UI and spend no REST calls of the day;
- an API key or OAuth access token: the REST dependencies
  (``auth.dependencies``), once they accepted the credential. Nothing here
  reads a credential.

Not counted: the paths ``config.rate_limits.should_rate_limit_path`` leaves out
(health, docs, the MCP endpoints and the public API, which have limits of their
own), a system admin's session, and principals that are no account (resource
tokens, share keys, service credentials). The MCP endpoint of an additional host
profile keeps counts of its own (``mcp_server.profile_limits``) and uses
``count_request`` and ``counted_requests`` for them.

``REQUEST_LIMITS_MODE=report`` counts the same way and logs
``request_limit_would_refuse`` in place of refusing. A counter that cannot be
read never refuses a request.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal, NoReturn
from uuid import UUID

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from auth.host_profile import request_profile_id
from config.host_profiles import DEFAULT_PROFILE_ID
from config.plan_tiers import PlanName, plan_display_name
from config.rate_limits import get_endpoint_limit, should_rate_limit_path
from config.settings import get_settings
from db.redis import incrby_counter, increment_counter, read_counter
from models.auth import User, Workspace
from services.workspace_side import in_scope_clause
from utils.datetime import utcnow
from utils.exceptions import QuotaExceededError, RateLimitError, RedisError
from utils.logger import get_logger
from utils.url_redact import redact_invite_tokens

logger = get_logger(__name__)

RequestCaller = Literal["session", "api_key", "oauth_bearer"]

_MEMORY_PREFIX = "/api/v1/memory/"
_MINUTE = 60
_DAY = 86400


@dataclass(frozen=True)
class RequestAllowance:
    """The limits of one workspace (``free`` and no id for an account without one)."""

    plan: PlanName = PlanName.FREE
    workspace_id: str | None = None
    mcp_addon: int = 0
    rest_addon: int = 0

    def per_day(self, mode: Literal["mcp", "rest"]) -> int:
        """Calls per UTC day, add-ons included, as the plan page shows them."""
        workspace = Workspace(
            plan_name=self.plan.value,
            addon_mcp_quota_bonus=self.mcp_addon,
            addon_rest_quota_bonus=self.rest_addon,
        )
        if mode == "mcp":
            return workspace.effective_mcp_calls_per_day
        return workspace.effective_rest_calls_per_day


_ALLOWANCE = select(
    Workspace.id,
    Workspace.plan_name,
    Workspace.addon_mcp_quota_bonus,
    Workspace.addon_rest_quota_bonus,
)


async def _read_allowance(db: AsyncSession, statement) -> RequestAllowance:
    row = (await db.execute(statement)).one_or_none()
    if row is None:
        return RequestAllowance()
    return RequestAllowance(
        plan=PlanName(row.plan_name or PlanName.FREE),
        workspace_id=str(row.id),
        mcp_addon=row.addon_mcp_quota_bonus or 0,
        rest_addon=row.addon_rest_quota_bonus or 0,
    )


async def workspace_allowance(db: AsyncSession, workspace_id: UUID | None) -> RequestAllowance:
    """The limits of a workspace: one statement, none without a workspace."""
    if workspace_id is None:
        return RequestAllowance()
    return await _read_allowance(db, _ALLOWANCE.where(Workspace.id == workspace_id))


async def session_allowance(db: AsyncSession, user_id: str, host_profile: str) -> RequestAllowance:
    """The limits of a web session's workspace, chosen as the REST dependencies do.

    One statement on the default host profile (the account's current
    workspace), two on another one (its workspace there).
    """
    if host_profile != DEFAULT_PROFILE_ID:
        from services.profile_workspace import owned_profile_workspace_id

        return await workspace_allowance(
            db, await owned_profile_workspace_id(db, user_id, host_profile=host_profile)
        )
    return await _read_allowance(
        db,
        # #3423: a current workspace the request does not reach gives no row,
        # so the allowance of an account without one.
        _ALLOWANCE.join(User, User.current_workspace_id == Workspace.id).where(
            User.user_id == user_id, *in_scope_clause()
        ),
    )


async def limit_session_request(request: Request, db: AsyncSession, user_id: str) -> None:
    """Count one request of a web session; raises as ``_limit`` does."""
    await _limit(
        request,
        user_id,
        "session",
        lambda: session_allowance(db, user_id, request_profile_id(request)),
    )


async def limit_bearer_request(
    request: Request, db: AsyncSession, user: dict, caller: RequestCaller
) -> None:
    """Count one request of an accepted API key or access token.

    ``user`` is the principal the dependency built: the counted workspace is
    the one the request acts in (a scoped key's own). Raises as ``_limit``
    does. A failed read of the plan leaves ``db`` usable and the request
    unlimited.
    """

    async def load() -> RequestAllowance:
        try:
            return await workspace_allowance(db, user["current_workspace_id"])
        except SQLAlchemyError:
            await db.rollback()
            raise

    await _limit(request, user["user_id"], caller, load)


async def _limit(
    request: Request,
    user_id: str,
    caller: RequestCaller,
    load: Callable[[], Awaitable[RequestAllowance]],
) -> None:
    """Count one request and refuse it when a limit is used up.

    Anything unexpected is logged and lets the request through.

    Raises:
        RateLimitError: 429 ``RATE-001``, the per-minute limit.
        QuotaExceededError: 429 ``QUOTA-001``, the daily quota.
    """
    if not should_rate_limit_path(request.scope["path"]):
        return
    try:
        await _count(request, user_id, caller, await load())
    except (RateLimitError, QuotaExceededError) as refusal:
        refusal.response_headers = {
            **request.state.rate_limit_headers,
            "Retry-After": str(refusal.details["retry_after"]),
        }
        refusal.logged = True  # ``_log_refusal`` wrote the line
        raise
    except Exception as exc:
        logger.error(
            "rate_limit_middleware_unexpected_error",
            error=type(exc).__name__,
            user_id=user_id,
            path=redact_invite_tokens(request.scope["path"]),
        )


async def _count(
    request: Request, user_id: str, caller: RequestCaller, allowance: RequestAllowance
) -> None:
    """Move the counters; raise when a limit is used up and limits are enforced.

    A request over its per-minute limit is not counted for the day, in either
    mode, so a report shows the day counts enforcement would have.
    """
    path = request.scope["path"]
    enforced = get_settings().request_limits_mode == "enforce"
    log = {
        "user_id": user_id,
        "path": redact_invite_tokens(path),
        "caller": caller,
        "plan": allowance.plan.value,
        "workspace_id": allowance.workspace_id,
    }

    group, limit = get_endpoint_limit(path, allowance.plan, request.method)
    bucket = f"minute-{group}" if group else "minute"
    key = f"rate_limit:user:{user_id}:{bucket}:{utcnow():%Y-%m-%d-%H-%M}"
    count = await _increment(request, key, _MINUTE, quota="per_minute", log=log)
    if count is None:
        return
    reset = int(time.time()) + _MINUTE
    headers = {
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(max(0, limit - count)),
        "X-RateLimit-Reset": str(reset),
    }
    if enforced:
        # Put on the response by the middleware, whatever the answer is.
        request.state.rate_limit_headers = headers
    if count > limit:
        _log_refusal(request, enforced, "rate_limit_exceeded", "per_minute", count, limit, log)
        if enforced:
            refusal = RateLimitError(
                f"Rate limit exceeded: {count}/{limit} requests per minute", retry_after=_MINUTE
            )
            refusal.details.update(limit=limit, remaining=0, reset=reset)
            raise refusal
        return

    if path.startswith(_MEMORY_PREFIX):
        mode: Literal["mcp", "rest"] = "mcp"
    elif caller == "session":
        return
    else:
        mode = "rest"
    limit = allowance.per_day(mode)
    count = 0
    if limit > 0:
        scope = f"ws:{allowance.workspace_id}" if allowance.workspace_id else f"user:{user_id}"
        key = f"quota:{scope}:{mode}:{utcnow().date().isoformat()}"
        used = await _increment(request, key, _DAY, quota=f"daily_{mode}", log=log)
        if used is None or used <= limit:
            return
        count = used
    _log_refusal(request, enforced, "daily_quota_exceeded", f"daily_{mode}", count, limit, log)
    if enforced:
        refuse_day(mode, allowance.plan, count, limit)


async def _increment(
    request: Request, key: str, ttl: int, *, quota: str, log: dict[str, str | None]
) -> int | None:
    """Add this request to a counter, at most once per request and counter.

    None as ``count_request`` answers it: the check then admits the request.
    """
    counted: dict[str, int] | None = getattr(request.state, "request_limit_counts", None)
    if counted is None:
        counted = request.state.request_limit_counts = {}
    if key in counted:
        return counted[key]
    count = await count_request(key, ttl, quota=quota, log=log)
    if count is not None:
        counted[key] = count
    return count


async def count_request(
    key: str, ttl: int, *, quota: str, log: Mapping[str, str | None], amount: int = 1
) -> int | None:
    """Add ``amount`` to a counter and return its value.

    None when Redis cannot be reached (or the wait for a pooled connection
    timed out), with exactly one ``quota_check_failed_open`` warning, the event
    operators alert on (#1556). ``log`` names the ``user_id`` and the ``path``.
    """
    try:
        if amount == 1:
            return await increment_counter(key, ttl=ttl)
        return await incrby_counter(key, amount, ttl=ttl)
    except RedisError as exc:
        _warn_failed_open(key, exc, quota=quota, log=log)
        return None


async def counted_requests(key: str, *, quota: str, log: Mapping[str, str | None]) -> int | None:
    """The value of a counter, 0 for none yet; None as ``count_request`` answers it."""
    try:
        return await read_counter(key)
    except RedisError as exc:
        _warn_failed_open(key, exc, quota=quota, log=log)
        return None


def _warn_failed_open(
    key: str, exc: RedisError, *, quota: str, log: Mapping[str, str | None]
) -> None:
    """``key_prefix`` drops the time bucket so the field stays low-cardinality."""
    cause = exc.__cause__ or exc
    logger.warning(
        "quota_check_failed_open",
        quota=quota,
        key_prefix=key.rsplit(":", 1)[0],
        error_class=type(cause).__name__,
        error=str(exc),
        user_id=log["user_id"],
        path=log["path"],
    )


def _log_refusal(
    request: Request,
    enforced: bool,
    event: str,
    quota: str,
    count: int,
    limit: int,
    log: dict[str, str | None],
) -> None:
    """One line per request: the first limit it meets is the one that refuses it.

    In report mode the request goes on, and may be counted again for a second
    credential.
    """
    if getattr(request.state, "request_limit_logged", False):
        return
    request.state.request_limit_logged = True
    logger.warning(
        event if enforced else "request_limit_would_refuse",
        quota=quota,
        count=count,
        limit=limit,
        **log,
    )


def refuse_day(mode: Literal["mcp", "rest"], plan: PlanName, count: int, limit: int) -> NoReturn:
    """Refuse for a used-up daily quota, or for one the plan does not have.

    The counts stay out of ``details`` on purpose: this family's numbers are a
    per-day counter, and the wire contract (#1644) keeps ``current`` /
    ``limit`` for the caps a client can render as "N of M used".
    """
    name = mode.upper()
    if limit <= 0:
        # No counts: a zero-limit tier has nothing to count (#1644).
        message = f"The {plan_display_name(plan)} plan does not include {name} API calls."
    else:
        message = f"Daily {name} quota exceeded: {count}/{limit}. Resets at midnight UTC."
    raise QuotaExceededError(
        message,
        quota_type="api_mcp_daily" if mode == "mcp" else "api_rest_daily",
        retry_after=_DAY,
    )
