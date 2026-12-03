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

The third condition is the context's own setting (#3095): a context whose
search config has ``user_fact_mark = 'off'`` is not judged and its lane reads
its ``fact`` rows only (marks stored earlier are kept and not read). The
readers take the stored setting from the search-config row they already hold
(:func:`stored_mark_setting`); the mark task reads it together with the lane
switch (``user_fact_mark.context_block``).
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

#: The stored values of a context's ``user_fact_mark`` setting (#3095).
MARK_SETTING_AUTO = "auto"
MARK_SETTING_OFF = "off"
MarkSetting = Literal["auto", "off"]

#: What the search config reports: the deployment does not run the mark
#: (``off``), it runs for this workspace (``on``), the deployment gates it
#: by plan and this workspace's plan lacks the feature (``plan``), or the mark
#: is available and this context's ``user_fact_mark`` is off (``context_off``,
#: #3095). Availability comes first.
MarkState = Literal["off", "on", "plan", "context_off"]


def stored_mark_setting(config: object) -> MarkSetting:
    """#3095: a context's stored ``user_fact_mark``.

    Three cases:

    * no row (``None``), or an object without the attribute: ``auto``, the
      default. A row loaded from the database always has the attribute, so
      this is a context that never got a row, or a plain test object.
    * the attribute is exactly ``"auto"``: ``auto``.
    * the attribute is anything else: ``off``. Fail closed for a value the
      CHECK should have refused (nothing is sent). A ``MagicMock`` config
      lands here too (its attribute is a mock, not ``"auto"``), so a test
      double for a search config is a ``SimpleNamespace`` or sets the
      attribute.
    """
    if config is None:
        return MARK_SETTING_AUTO
    value = getattr(config, "user_fact_mark", MARK_SETTING_AUTO)
    return MARK_SETTING_AUTO if value == MARK_SETTING_AUTO else MARK_SETTING_OFF


def _available_state(setting: MarkSetting) -> MarkState:
    """The state where the mark is available for the workspace."""
    return "on" if setting == MARK_SETTING_AUTO else "context_off"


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
    the gate are on; a failed read raises.

    The deployment-and-plan half only: the context's own switches (the lane
    and its ``user_fact_mark``, #3095) are ``user_fact_mark.context_block``."""
    if not _mark_enabled():
        return False
    if not mark_gated():
        return True
    return plan_allows_mark(await context_plan_name(db, context_id))


async def mark_state(db: AsyncSession, context_id: Any, *, setting: MarkSetting) -> MarkState:
    """The mark's state for the context. ``setting`` is the context's stored
    ``user_fact_mark`` (:func:`stored_mark_setting`); availability (``off``,
    then ``plan``) comes before it. A failed read raises."""
    if not _mark_enabled():
        return "off"
    if not mark_gated():
        return _available_state(setting)
    if not plan_allows_mark(await context_plan_name(db, context_id)):
        return "plan"
    return _available_state(setting)


async def reported_mark_state(
    db: AsyncSession, context_id: Any, *, setting: MarkSetting
) -> MarkState | None:
    """:func:`mark_state` for a response: the plan read runs in a savepoint and a
    failed read answers ``None`` (not determined) with one warning, leaving the
    caller's transaction usable. Never ``off`` or ``plan`` on a failed read: the
    field says whether memory text is sent to the judge model."""
    if not _mark_enabled():
        return "off"
    if not mark_gated():
        return _available_state(setting)
    try:
        async with db.begin_nested():
            return await mark_state(db, context_id, setting=setting)
    except Exception as e:  # noqa: BLE001 — informational field only
        logger.warning(
            "user_fact_mark_state_load_failed",
            context_id=str(context_id),
            error_class=type(e).__name__,
        )
        return None
