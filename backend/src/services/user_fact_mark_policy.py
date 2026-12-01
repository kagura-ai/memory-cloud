"""Whether the user-fact mark runs for a context's workspace (#3076).

Where the deployment gates the mark by plan (``USER_FACT_MARK_REQUIRE_PLAN``,
default off), the plan of the context's workspace must have the
``user_fact_mark`` feature: the mark task judges no memory of a workspace
without it, and the user facts lane reads its ``fact`` rows only (marks stored
earlier are kept and not read until the plan has the feature again). Nothing
is refused: ``user_facts_lane`` can be turned on on every plan.

One predicate for the three readers (the mark task, the lane and the search
config's ``user_fact_mark_state``): the plan of the context's workspace, read
at call time. Nothing here is cached (#2061). With the mark off, or the gate
off, no function runs a query.
"""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.plan_tiers import PlanName, has_feature
from models.auth import Context, Workspace
from utils.logger import get_logger

logger = get_logger(__name__)

#: The plan feature (``config.plan_tiers``).
USER_FACT_MARK_FEATURE = "user_fact_mark"

#: What the search config reports: the deployment does not run the mark
#: (``off``), it runs for this workspace (``on``), or the deployment gates it
#: by plan and this workspace's plan lacks the feature (``plan``).
MarkState = Literal["off", "on", "plan"]


def mark_gated() -> bool:
    """Whether this deployment gates the mark by plan (``USER_FACT_MARK_REQUIRE_PLAN``)."""
    from config.settings import get_settings

    return bool(get_settings().user_fact_mark_require_plan)


def plan_allows_mark(plan_name: str | None) -> bool:
    """Whether ``plan_name`` has the ``user_fact_mark`` feature (``None`` reads as free,
    an unknown name has none)."""
    return has_feature(plan_name or PlanName.FREE, USER_FACT_MARK_FEATURE)


async def context_plan_name(db: AsyncSession, context_id: Any) -> str | None:
    """The plan of the context's workspace (one primary-key join), ``None`` when
    there is no such context. A failed read raises."""
    return await db.scalar(
        select(Workspace.plan_name)
        .select_from(Context)
        .join(Workspace, Workspace.id == Context.workspace_id)
        .where(Context.id == context_id)
    )


def _mark_enabled() -> bool:
    from services import user_fact_mark

    return user_fact_mark.mark_enabled()


async def mark_runs_for_context(db: AsyncSession, context_id: Any) -> bool:
    """Whether the mark runs for the context's workspace: the mark is on and,
    where gated, the plan has the feature. No query unless both the mark and
    the gate are on; a failed read raises."""
    if not _mark_enabled():
        return False
    if not mark_gated():
        return True
    return plan_allows_mark(await context_plan_name(db, context_id))


async def mark_state(db: AsyncSession, context_id: Any) -> MarkState:
    """The mark's state for the context's workspace. A failed read raises."""
    if not _mark_enabled():
        return "off"
    if not mark_gated():
        return "on"
    return "on" if plan_allows_mark(await context_plan_name(db, context_id)) else "plan"


async def reported_mark_state(db: AsyncSession, context_id: Any) -> MarkState | None:
    """:func:`mark_state` for a response: the plan read runs in a savepoint and a
    failed read answers ``None`` (not determined) with one warning, leaving the
    caller's transaction usable. Never ``off`` or ``plan`` on a failed read: the
    field says whether memory text is sent to the judge model."""
    if not _mark_enabled():
        return "off"
    if not mark_gated():
        return "on"
    try:
        async with db.begin_nested():
            return await mark_state(db, context_id)
    except Exception as e:  # noqa: BLE001 — informational field only
        logger.warning(
            "user_fact_mark_state_load_failed",
            context_id=str(context_id),
            error_class=type(e).__name__,
        )
        return None
