"""Plan headroom notice on the MCP write responses and bootstrap (#2615).

An MCP client used to learn about a plan limit only when it was hit:
``remember`` answers ``quota_exceeded`` once the live memory count or the
day's creations reach the cap, and every metered tool answers
``rate_limit_exceeded`` once the day's MCP calls are used up. The success
envelope of ``remember``, ``remember_batch``, ``update_memory`` and
``bootstrap`` now carries ``plan_headroom``: one entry per dimension at or
above 80 % (``warning``, the flag ``QuotaService.get_quota_status`` sets) or
95 % (``critical``) of its *effective* limit. The effective limits already
hold the add-on and referral bonuses (``Workspace.effective_*``), so an
add-on raises the headroom and the notice recedes on the next call with
nothing to reset.

Where the numbers come from: the MCP dispatcher opens one
:class:`PlanHeadroomCounts` per tool call (``open_plan_headroom_counts``,
next to the capacity policy it sets) and puts the day's MCP calls its rate
limit just counted in it; the quota checks the write runs record what they
read into it (``record_quota_reading``, a no-op outside a tool call). A
``remember`` therefore issues no extra statement for the notice. A dimension
nothing recorded — an in-place ``update_memory``, ``bootstrap`` — is read
once, the way ``get_usage`` reads it.

Throttle: at most one notice per (workspace, dimension, level) per hour, a
Redis key ``plan_headroom:<workspace_id>:<dimension>:<level>`` set with NX
and a 3600 s TTL, so a busy session sees it at the crossing and then hourly.
``bootstrap`` neither reads nor arms the key (a session start always carries
the notice). A Redis failure fails open: the notice is shown.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any
from uuid import UUID

from config.constants import NEVER_DELIVERED_AGE_DAYS
from config.plan_tiers import PLAN_ORDER, get_plan_tier, plan_rank
from db.redis import set_if_absent
from services.memory_counts import count_live_memories
from utils.datetime import next_utc_midnight_iso, utcnow
from utils.exceptions import RedisError
from utils.logger import get_logger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger(__name__)

MEMORIES = "memories"
MEMORIES_PER_DAY = "memories_per_day"
MCP_CALLS_PER_DAY = "mcp_calls_per_day"
# #3091: the stored-turn pool. Its refusal carries remedies built by the rule of
# the memory cap; it has no headroom notice, so it is not in DIMENSIONS.
TURN_MEMORIES = "turn_memories"
# Wire order of the entries.
DIMENSIONS = (MEMORIES, MEMORIES_PER_DAY, MCP_CALLS_PER_DAY)
# The ``PlanTier`` field each dimension's effective limit is built on.
_TIER_LIMIT = {
    MEMORIES: "memory_limit",
    MEMORIES_PER_DAY: "memories_per_day",
    MCP_CALLS_PER_DAY: "mcp_calls_per_day",
    TURN_MEMORIES: "turn_memory_limit",
}

WARNING = "warning"
CRITICAL = "critical"
WARNING_PERCENT = 80
CRITICAL_PERCENT = 95
THROTTLE_TTL_SECONDS = 3600
# The notice is advisory: its reads and throttle round trips give up after
# this long and leave the field out (``_plan_headroom_field``).
READ_TIMEOUT_SECONDS = 2.0

# Remedies, in the order the help text names them. Deleting memories frees
# the total cap only: the day counters count creations and calls, which a
# forget does not give back, so their remedy is the reset. ``upgrade`` needs
# a tier above the plan that raises this dimension's limit and a deployment
# whose plan page can upgrade (the billing handoff is configured); without
# billing the administrator raises the tier's limit (``admin``). Add-ons are
# not on sale; when they are, an "addon" remedy joins here behind a
# plan-feature or settings switch.
_CLEANUP = "cleanup"
_WAIT = "wait"
_UPGRADE = "upgrade"
_ADMIN = "admin"
_REMEDY_TEXT = {
    _CLEANUP: (
        "free capacity: forget memories the user no longer needs (memory_ids takes up to 50) "
        "or delete unused contexts"
    ),
    _WAIT: "wait for the daily reset at {resets_at}",
    _UPGRADE: (
        "upgrade the plan from the workspace plan page in the web UI (Workspace settings → Plan)"
    ),
    _ADMIN: "ask the deployment's administrator to raise the plan's limit",
}
# What starts failing at 100 %.
_AT_LIMIT = {
    MEMORIES: "At 100 % remember will be refused.",
    MEMORIES_PER_DAY: "At 100 % remember will be refused until the reset.",
    MCP_CALLS_PER_DAY: (
        "At 100 % the metered MCP tools (remember, recall, …) will be refused until the reset."
    ),
}
# The same help without a tool name or a call recipe: the ``google`` tool
# profile (#2773) serves a surface that never points at another tool. Each
# text is at most as long as the one it replaces, so swapping it in after
# bootstrap budgeted the standard help never grows a reply.
_NEUTRAL_REMEDY_TEXT = {
    **_REMEDY_TEXT,
    _CLEANUP: "free capacity by removing memories or contexts the user no longer needs",
}
_NEUTRAL_AT_LIMIT = {
    MEMORIES: "At 100 % new memories are refused.",
    MEMORIES_PER_DAY: "At 100 % new memories are refused until the reset.",
    MCP_CALLS_PER_DAY: "At 100 % metered calls will be refused until the reset.",
}


@dataclass(frozen=True)
class QuotaReading:
    """One dimension as a quota check read it, counting the write it gates.

    Attributes:
        workspace_id: The workspace whose cap this is (the row's workspace for
            the memory caps, the session's for the MCP calls).
        used: The count once this write has landed.
        limit: The effective limit (tier + add-on and referral bonuses).
        plan: The workspace's plan name; ``None`` when the recorder did not
            have the row (the dispatcher's MCP count) — resolved later.
        resets_at: Next UTC midnight for the daily dimensions.
    """

    workspace_id: UUID
    used: int
    limit: int
    plan: str | None = None
    resets_at: str | None = None


@dataclass
class PlanHeadroomCounts:
    """The readings one MCP write collected, by dimension (the last one wins)."""

    readings: dict[str, QuotaReading] = field(default_factory=dict)


_collector: ContextVar[PlanHeadroomCounts | None] = ContextVar("plan_headroom_counts", default=None)


def _new_counts(mcp_calls: QuotaReading | None) -> PlanHeadroomCounts:
    counts = PlanHeadroomCounts()
    if mcp_calls is not None:
        counts.readings[MCP_CALLS_PER_DAY] = mcp_calls
    return counts


def open_plan_headroom_counts(
    mcp_calls: QuotaReading | None = None,
) -> Token[PlanHeadroomCounts | None]:
    """Start the running tool call's collector; pass the token to ``close_plan_headroom_counts``.

    The object is shared, not copied, with the tasks the call starts
    (``execute_with_timeout``), so a quota check running in one records into
    it.

    Args:
        mcp_calls: The day's MCP calls the dispatcher's rate limit counted
            (``mcp_calls_reading``), or None for an exempt tool.
    """
    return _collector.set(_new_counts(mcp_calls))


def close_plan_headroom_counts(token: Token[PlanHeadroomCounts | None]) -> None:
    """Restore the collector that was in effect before ``open_plan_headroom_counts``."""
    _collector.reset(token)


@contextmanager
def collect_plan_headroom_counts(
    mcp_calls: QuotaReading | None = None,
) -> Iterator[PlanHeadroomCounts]:
    """``open_plan_headroom_counts`` / ``close_plan_headroom_counts`` as a block."""
    counts = _new_counts(mcp_calls)
    token = _collector.set(counts)
    try:
        yield counts
    finally:
        _collector.reset(token)


def current_plan_headroom_counts() -> PlanHeadroomCounts | None:
    """The running tool call's collector; None outside the dispatcher."""
    return _collector.get()


def record_quota_reading(dimension: str, reading: QuotaReading) -> None:
    """Keep ``reading`` for the running tool call; a no-op anywhere else.

    Several writes in one call (``remember_batch``): the last reading wins.
    """
    counts = _collector.get()
    if counts is not None:
        counts.readings[dimension] = reading


def drop_quota_reading(dimension: str) -> None:
    """Forget a recorded reading the call made stale, so the notice reads it again.

    ``update_memory``'s external_id replacement records remember's count + 1
    and then deletes the row it replaced: the live count did not grow.
    """
    counts = _collector.get()
    if counts is not None:
        counts.readings.pop(dimension, None)


def mcp_calls_reading(workspace_id: UUID, used_before: int, limit: int) -> QuotaReading:
    """The day's MCP calls once this call is counted.

    Args:
        workspace_id: The session workspace the rate limit metered.
        used_before: The rate-limit check's count, which excludes this call.
        limit: ``effective_mcp_calls_per_day``.
    """
    return QuotaReading(
        workspace_id=workspace_id,
        used=used_before + 1,
        limit=limit,
        resets_at=next_utc_midnight_iso(utcnow().date()),
    )


def _level(reading: QuotaReading) -> str | None:
    """``critical`` at 95 %, ``warning`` at 80 %, else None; a limit of 0 never."""
    if reading.limit <= 0:
        return None
    if reading.used * 100 >= reading.limit * CRITICAL_PERCENT:
        return CRITICAL
    if reading.used * 100 >= reading.limit * WARNING_PERCENT:
        return WARNING
    return None


def _upgrade_raises(dimension: str, plan: str | None) -> bool:
    """Whether a tier above ``plan`` has a higher base limit for ``dimension``.

    Bases, not effective limits: an add-on or referral bonus stays on top of
    the new tier's base (#3111: an add-on is independent of the plan), so the
    upgrade raises the limit exactly when the base grows. This is the notice's
    question; a refusal asks whether a tier holds what the write needs
    (``config.plan_tiers.upgrade_tier_holding``) and passes that answer in.
    """
    attr = _TIER_LIMIT[dimension]
    rank = plan_rank(plan)
    own = getattr(get_plan_tier(PLAN_ORDER[rank]), attr)
    return any(getattr(get_plan_tier(name), attr) > own for name in PLAN_ORDER[rank + 1 :])


def _remedies(
    dimension: str, plan: str | None, *, billing: bool, upgrade: bool | None = None
) -> list[str]:
    remedies = [_CLEANUP if dimension in (MEMORIES, TURN_MEMORIES) else _WAIT]
    if not billing:
        remedies.append(_ADMIN)
    elif _upgrade_raises(dimension, plan) if upgrade is None else upgrade:
        remedies.append(_UPGRADE)
    return remedies


def billing_configured() -> bool:
    """Whether the plan page can upgrade: the billing handoff it uses is configured.

    The same switch the page's upgrade action reads (``BillingHandoffSigner``);
    a deployment without it changes a plan's limits through ``PLAN_<KEY>_*``.
    """
    from auth.billing_handoff import BillingHandoffSigner

    return BillingHandoffSigner().is_configured


def _help(
    dimension: str, remedies: list[str], resets_at: str | None, *, neutral: bool = False
) -> str:
    remedy_text = _NEUTRAL_REMEDY_TEXT if neutral else _REMEDY_TEXT
    at_limit = _NEUTRAL_AT_LIMIT if neutral else _AT_LIMIT
    phrases = [remedy_text[r].format(resets_at=resets_at or "UTC midnight") for r in remedies]
    text = ", or ".join(phrases)
    return f"{text[0].upper()}{text[1:]}. {at_limit[dimension]}"


def tool_neutral_help(notice: Mapping[str, Any]) -> str | None:
    """A notice's ``help`` without a tool name or a call recipe (the ``google`` profile).

    Built from the notice's own ``dimension``, ``remedies`` and ``resets_at``;
    ``None`` when the notice is not one :func:`headroom_notices` makes.
    """
    dimension, remedies = notice.get("dimension"), notice.get("remedies")
    resets_at = notice.get("resets_at")
    if (
        dimension not in _NEUTRAL_AT_LIMIT
        or not isinstance(remedies, list)
        or not remedies
        or not all(r in _NEUTRAL_REMEDY_TEXT for r in remedies)
        or not (resets_at is None or isinstance(resets_at, str))
    ):
        return None
    return _help(dimension, remedies, resets_at, neutral=True)


# ----------------------------------------------------- the total cap refusal
# #3022: when the total cap refuses a write, the refusal carries the same
# remedies as the notice above, the caller's never-delivered count in the
# target context (``services.memory_cap_refusal``) and a help text built here,
# from the same phrases, so the wording stays one table.
_REVIEW_TEXT = (
    "Review them with list(context_id, filters={'never_delivered': true}) and, with the "
    "user's approval, forget the ones no longer needed (memory_ids takes up to 50)."
)
_NEUTRAL_REVIEW_TEXT = (
    "Review them and, with the user's approval, remove the ones no longer needed."
)


def memory_cap_remedies(plan: str | None, *, upgrade: bool | None = None) -> list[str]:
    """The remedies of a total-cap refusal: ``cleanup``, then ``upgrade`` / ``admin`` / none.

    ``upgrade``: whether the refusal names a tier (its ``required_plan``, #3111),
    so ``upgrade`` is offered exactly when the hint is present; ``None`` falls
    back to the base comparison of the notice.
    """
    return _remedies(MEMORIES, plan, billing=billing_configured(), upgrade=upgrade)


def turn_cap_remedies(plan: str | None, *, upgrade: bool | None = None) -> list[str]:
    """The remedies of a full stored-turn pool (#3091): the memory cap's rule
    on ``turn_memory_limit``. Never ``wait`` (that token is the daily reset).
    ``upgrade`` as in :func:`memory_cap_remedies`."""
    return _remedies(TURN_MEMORIES, plan, billing=billing_configured(), upgrade=upgrade)


def never_delivered_sentence(count: int) -> str:
    """The tool-free sentence naming the caller's never-delivered count."""
    one = count == 1
    return (
        f"{count} of your memories in this context {'is' if one else 'are'} over "
        f"{NEVER_DELIVERED_AGE_DAYS} days old and {'was' if one else 'were'} never delivered."
    )


def memory_cap_help(count: int | None, remedies: list[str], *, neutral: bool = False) -> str:
    """The ``help`` of a total-cap refusal on MCP.

    With a count above 0: the count sentence first (tool-free, so it survives
    the google profile's pointer drop), how to review and delete, then the
    plan remedy. Without one (0, or the count could not be read): the remedy
    list of the headroom notice, without its "at 100 %" sentence.

    Args:
        count: The caller's never-delivered memories in the target context.
        remedies: The refusal's remedies (``memory_cap_remedies``).
        neutral: The wording without a tool name or a call recipe.
    """
    remedy_text = _NEUTRAL_REMEDY_TEXT if neutral else _REMEDY_TEXT
    plan_remedies = [r for r in remedies if r != _CLEANUP]
    if count:
        parts = [
            never_delivered_sentence(count),
            _NEUTRAL_REVIEW_TEXT if neutral else _REVIEW_TEXT,
        ]
        parts.extend(f"Or {remedy_text[r]}." for r in plan_remedies)
        return " ".join(parts)
    text = ", or ".join(remedy_text[r] for r in [_CLEANUP, *plan_remedies])
    return f"{text[0].upper()}{text[1:]}."


def memory_cap_neutral_help(payload: Mapping[str, Any]) -> str | None:
    """A total-cap refusal's ``help`` without a tool name (the ``google`` profile).

    Built from the reply's own ``remedies`` and ``never_delivered_count``;
    ``None`` when the reply is not such a refusal (its remedies must start
    with ``cleanup``, which only the memory cap offers).
    """
    remedies = payload.get("remedies")
    if (
        not isinstance(remedies, list)
        or not remedies
        or remedies[0] != _CLEANUP
        or not all(r in (_CLEANUP, _UPGRADE, _ADMIN) for r in remedies)
    ):
        return None
    count = payload.get("never_delivered_count")
    if not isinstance(count, int) or isinstance(count, bool):
        count = None
    return memory_cap_help(count, list(remedies), neutral=True)


def _notice(dimension: str, reading: QuotaReading, *, billing: bool) -> dict[str, Any] | None:
    level = _level(reading)
    if level is None:
        return None
    remedies = _remedies(dimension, reading.plan, billing=billing)
    return {
        "dimension": dimension,
        "level": level,
        "used": reading.used,
        "limit": reading.limit,
        # Rounded down to one decimal: 94.97 % reads 94.9, never a 95.0 that
        # ``level`` (the exact ratio) calls a warning.
        "percentage": reading.used * 1000 // reading.limit / 10,
        **({"resets_at": reading.resets_at} if reading.resets_at else {}),
        **({"plan": reading.plan} if reading.plan else {}),
        "remedies": remedies,
        "help": _help(dimension, remedies, reading.resets_at),
    }


def headroom_notices(
    readings: Mapping[str, QuotaReading], *, billing: bool = True
) -> list[dict[str, Any]]:
    """The entries for the dimensions at or above 80 %, in wire order.

    Pure over the numbers. Each entry is ``{dimension, level, used, limit,
    percentage, resets_at?, plan, remedies, help}``.

    Args:
        readings: One reading per dimension.
        billing: Whether the deployment's plan page can upgrade
            (``billing_configured``); False names the administrator instead.
    """
    notices = []
    for dimension in DIMENSIONS:
        reading = readings.get(dimension)
        notice = _notice(dimension, reading, billing=billing) if reading is not None else None
        if notice is not None:
            notices.append(notice)
    return notices


def throttle_key(workspace_id: UUID, dimension: str, level: str) -> str:
    """The hourly throttle key of one (workspace, dimension, level)."""
    return f"plan_headroom:{workspace_id}:{dimension}:{level}"


async def _first_this_hour(workspace_id: UUID, dimension: str, level: str) -> bool:
    """Arm the throttle key; True when it was free. Fails open on a Redis error."""
    key = throttle_key(workspace_id, dimension, level)
    try:
        return await set_if_absent(key, "1", ttl=THROTTLE_TTL_SECONDS)
    except RedisError as e:
        logger.warning("plan_headroom_throttle_unavailable", key=key, error=str(e))
        return True


async def _complete_readings(
    db: AsyncSession,
    workspace_id: UUID | None,
    session_workspace_id: UUID | None,
    counts: PlanHeadroomCounts | None,
) -> dict[str, QuotaReading]:
    """The recorded readings plus a read of each dimension nothing recorded.

    Reads, at most once each and only for a dimension with a limit: the
    workspace row (``AsyncSession.get``, free when the request already loaded
    it), the live memory COUNT, the day counter GET and the MCP-call COUNT.
    A reading recorded without a plan takes the plan of a reading or row of
    the same workspace; the row is read only when that reading crosses a
    threshold.
    """
    from models.auth import Workspace
    from services.daily_limit_reset import memories_per_day_today
    from services.quota_service import QuotaService

    readings = dict(counts.readings) if counts is not None else {}
    rows: dict[UUID, Any] = {}

    async def row(ws_id: UUID) -> Any:
        if ws_id not in rows:
            rows[ws_id] = await db.get(Workspace, ws_id)
        return rows[ws_id]

    today = utcnow().date()
    resets_at = next_utc_midnight_iso(today)
    if workspace_id is not None and not {MEMORIES, MEMORIES_PER_DAY} <= readings.keys():
        ws = await row(workspace_id)
        if ws is not None:
            if MEMORIES not in readings and ws.effective_memory_limit > 0:
                readings[MEMORIES] = QuotaReading(
                    workspace_id,
                    await count_live_memories(db, workspace_id),
                    ws.effective_memory_limit,
                    ws.plan_name,
                )
            # #3260: today's allowance, as the write gate reads it (daily
            # limit resets used today included).
            daily_limit = memories_per_day_today(ws, today)
            if MEMORIES_PER_DAY not in readings and daily_limit > 0:
                readings[MEMORIES_PER_DAY] = QuotaReading(
                    workspace_id,
                    await QuotaService(db).count_memories_created_today(workspace_id, today=today),
                    daily_limit,
                    ws.plan_name,
                    resets_at,
                )
    if MCP_CALLS_PER_DAY not in readings and session_workspace_id is not None:
        ws = await row(session_workspace_id)
        if ws is not None and ws.effective_mcp_calls_per_day > 0:
            readings[MCP_CALLS_PER_DAY] = QuotaReading(
                session_workspace_id,
                await QuotaService(db).count_mcp_calls_today(session_workspace_id),
                ws.effective_mcp_calls_per_day,
                ws.plan_name,
                resets_at,
            )

    plans = {r.workspace_id: r.plan for r in readings.values() if r.plan}
    for dimension, reading in list(readings.items()):
        if reading.plan is not None or _level(reading) is None:
            continue
        plan = plans.get(reading.workspace_id)
        if plan is None:
            ws = await row(reading.workspace_id)
            plan = ws.plan_name if ws is not None else None
        readings[dimension] = replace(reading, plan=plan)
    return readings


async def plan_headroom(
    db: AsyncSession,
    *,
    workspace_id: UUID | None,
    session_workspace_id: UUID | None = None,
    counts: PlanHeadroomCounts | None = None,
    throttle: bool = True,
) -> list[dict[str, Any]]:
    """The ``plan_headroom`` entries for one MCP response.

    Args:
        db: The handler's session (after its commit, or before any lane runs).
        workspace_id: The workspace the memory caps belong to — the context's.
        session_workspace_id: The MCP call's workspace, whose MCP-call cap the
            dispatcher metered.
        counts: What the write's quota checks recorded; None reads everything.
        throttle: False for ``bootstrap``: the key is neither read nor armed.

    Returns:
        The entries at or above 80 %, the throttled ones removed; ``[]``
        when there is nothing to say.

    Raises:
        Whatever a read raises; ``_plan_headroom_field`` (the MCP helper)
        turns that into an absent field.
    """
    readings = await _complete_readings(db, workspace_id, session_workspace_id, counts)
    notices = headroom_notices(readings, billing=billing_configured())
    if not throttle or not notices:
        return notices
    first = await asyncio.gather(
        *(
            _first_this_hour(readings[n["dimension"]].workspace_id, n["dimension"], n["level"])
            for n in notices
        )
    )
    return [notice for notice, shown in zip(notices, first, strict=True) if shown]
