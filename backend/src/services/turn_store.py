"""Stored conversation turns: the per-context ``store_turns`` setting (#3091).

A context owner can let connected clients store whole conversation turns in a
private context. A turn arrives as a memory of type ``conversation``; where
the setting is on and effective, the write path stamps the row
``source = 'conversation_turn'`` (``models.memory.TURN_SOURCE``), counts it in
a pool of its own (``turn_memory_limit``, ``turns_per_day``) and keeps it out
of the automated passes and of the default lists.

This module holds the setting (turning it on and off, the notice, the
guards), the state the write path reads, and the block clients read. It is
a leaf below ``memory_service``, ``context_service`` and the routes.

Rules it enforces:

* Effective = the stored setting AND the deployment switch
  (:func:`deployment_enabled`) AND the user-fact mark running for the
  context's workspace (the deployment runs it and, where the deployment gates
  it by plan, the plan has the ``user_fact_mark`` feature).
* A context that stores turns, or still holds live stored turns, stays
  private: not shared, not public, no ``resource_id``, not a connector write
  target, no live share key, trusted. The workspace row lock
  (``workspace_locks.lock_workspace_for_update``) serialises the turn write
  (its pool gate takes it), :func:`set_store_turns` and every guard
  (:func:`refuse_if_turns`); the order is always the workspace row, then the
  context row.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, NoReturn
from uuid import UUID

from sqlalchemy import ColumnElement, and_, exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import GATE_DEPLOYMENT
from models.auth import AuditLog, Context, ShareKey, User
from models.config import ContextSearchConfig
from models.memory import MEMORY_TYPE_CONVERSATION
from utils.datetime import utcnow
from utils.exceptions import AuthorizationError, ConflictError, FeatureNotAvailableError
from utils.logger import get_logger

logger = get_logger(__name__)

#: The version of the notice a caller acknowledges to turn the setting on.
#: Version 2 (#3098) names the hold for turns the judge model has not judged.
TURN_NOTICE_VERSION = "2"
#: The longest retention period a context can set (days).
TURN_RETENTION_MAX_DAYS = 365

#: ``details.reason`` of the 409 refusals.
REASON_PRIVATE_ONLY = "store_turns_private_only"
REASON_SHARE_KEY = "store_turns_share_key"
REASON_MARK_OFF = "store_turns_mark_off"
REASON_NOTICE_REQUIRED = "store_turns_notice_required"
REASON_ON = "store_turns_on"
REASON_ROWS_REMAIN = "stored_turns_remain"
REASON_CHANGED = "store_turns_changed"
#: The refusals of a change a context that stores turns (or holds stored
#: turns) does not take; every surface answers them as ``conflict``.
GUARD_REASONS = frozenset({REASON_ON, REASON_ROWS_REMAIN})

AGENT_CREDENTIAL_MESSAGE = (
    "store_turns is changed with a user credential; an agent credential cannot change it."
)
OWNER_ONLY_MESSAGE = "Only the context owner or a workspace owner/admin can change store_turns."
TURN_OFF_FIRST_MESSAGE = "Turn store_turns off first."
ROWS_REMAIN_MESSAGE = (
    "This context still holds stored conversation turns. "
    "Delete them or wait for their retention period."
)
CHANGED_MESSAGE = "store_turns changed while this was being written. Nothing was stored."
CREATOR_CHANGED_MESSAGE = (
    "This context changed hands while store_turns was being changed. Nothing changed; "
    "read the context again."
)
PRIVATE_ONLY_MESSAGE = (
    "store_turns is for private contexts only: not shared, not public, "
    "not a resource or connector context."
)
TURN_WRITE_REFUSED_MESSAGE = (
    "A stored conversation turn cannot be pinned, be a guardrail, supersede or link "
    "another memory when it is written."
)

Via = Literal["web", "api", "mcp"]
EnableBlocker = Literal["deployment", "not_private", "share_key", "plan", "mark_off"]


# ------------------------------------------------------------------ switches


def deployment_enabled() -> bool:
    """Whether this deployment stores conversation turns: the switch
    ``STORE_TURNS_ENABLED`` and the retention job
    (``TURN_RETENTION_SWEEP_ENABLED``) both on. A deployment that stops the
    retention job pauses turn storage with it."""
    from config.settings import get_settings

    settings = get_settings()
    return bool(settings.store_turns_enabled) and bool(settings.turn_retention_sweep_enabled)


def warn_if_paused_without_retention(settings: Any) -> None:
    """One startup warning when ``STORE_TURNS_ENABLED`` is set but the
    retention job is off, so turn storage is paused (called where the
    settings are first built)."""
    if getattr(settings, "store_turns_enabled", False) and not getattr(
        settings, "turn_retention_sweep_enabled", True
    ):
        logger.warning(
            "store_turns_paused_no_retention",
            reason="TURN_RETENTION_SWEEP_ENABLED is off",
        )


def retention_default_days() -> int:
    from config.settings import get_settings

    return int(get_settings().turn_retention_days)


def tombstone_grace_days() -> int:
    from config.settings import get_settings

    return int(get_settings().turn_tombstone_grace_days)


def unjudged_hold_days() -> int:
    """``TURN_UNJUDGED_HOLD_DAYS`` (#3098): days past the period an unjudged turn is kept."""
    from config.settings import get_settings

    return int(get_settings().turn_unjudged_hold_days)


def effective_retention_days(context: Any) -> int:
    """The context's own retention period, else the deployment default."""
    own = getattr(context, "turn_retention_days", None)
    return int(own) if own is not None else retention_default_days()


def _removal_paragraph(retention_days: int, grace_days: int, hold_days: int) -> str:
    if hold_days <= 0:
        return (
            "Turns that are not marked that way, pinned or linked are removed "
            f"{retention_days} days after they were stored and erased {grace_days} days later. "
            "Marked turns are kept until you delete them."
        )
    return (
        "Turns that are not marked that way, pinned or linked are removed "
        f"{retention_days} days after they were stored, or up to {hold_days} days later "
        "while the judge model has not judged them yet, and erased "
        f"{grace_days} days after removal. Marked turns are kept until you delete them."
    )


def turn_notice_text(retention_days: int, grace_days: int, hold_days: int = 0) -> str:
    """The notice (version :data:`TURN_NOTICE_VERSION`), one paragraph per line.

    With ``hold_days`` above 0 (``TURN_UNJUDGED_HOLD_DAYS``, #3098) the third
    paragraph names the hold; with 0 it is the version 1 paragraph."""
    return "\n".join(
        (
            "Turning this on stores every conversation turn a connected client sends to this "
            "context: your message and the assistant's reply, unchanged. That includes whatever "
            "is said, such as health, family, work and details about other people.",
            "Each stored turn is sent to this deployment's judge model, which decides whether "
            "it states something about you.",
            _removal_paragraph(retention_days, grace_days, hold_days),
            "The context has to stay private, without share keys, while it holds stored turns.",
            "You can turn this off at any time. Turning it off deletes nothing; stored turns can "
            "be deleted from the memory list.",
        )
    )


def notice_for(context: Any) -> str:
    return turn_notice_text(
        effective_retention_days(context), tombstone_grace_days(), unjudged_hold_days()
    )


def _agent_scope() -> Any:
    from auth.agent_scope import get_agent_scope

    return get_agent_scope()


def require_user_credential() -> None:
    """Refuse a change made with an agent credential (403)."""
    if _agent_scope() is not None:
        raise AuthorizationError(AGENT_CREDENTIAL_MESSAGE, reason="store_turns_agent_credential")


# ----------------------------------------------------------- the enable check


async def mark_blocker(
    db: AsyncSession, context: Context
) -> Literal["deployment", "plan", "mark_off"] | None:
    """Why the mark would not judge this context's rows once its lane is on:
    "deployment" (the mark is off for the deployment), "plan" (gated and the plan lacks the
    feature), "mark_off" (the context's user_fact_mark is off), or None.

    The one place that names #3095's per-context setting.
    """
    from services import user_fact_mark, user_fact_mark_policy

    if not user_fact_mark.mark_enabled():
        return "deployment"
    if user_fact_mark_policy.mark_gated() and not user_fact_mark_policy.plan_allows_mark(
        await user_fact_mark_policy.context_plan_name(db, context.id)
    ):
        return "plan"
    stored = await db.scalar(
        select(ContextSearchConfig.user_fact_mark).where(
            ContextSearchConfig.context_id == context.id
        )
    )
    if stored is not None and stored != user_fact_mark_policy.MARK_SETTING_AUTO:
        return "mark_off"
    return None


async def has_live_share_key(db: AsyncSession, context_id: UUID) -> bool:
    """Whether any live share key (not revoked, not expired, any creator) is
    bound to the context."""
    return bool(
        await db.scalar(
            select(
                exists().where(
                    ShareKey.context_id == context_id,
                    ShareKey.revoked_at.is_(None),
                    ShareKey.expires_at > utcnow(),
                )
            )
        )
    )


async def _is_private_target(db: AsyncSession, context: Context) -> bool:
    from models.auth import CONTEXT_TRUST_TIER_TRUSTED
    from services.connector_contexts import connector_write_targets_among

    if not (
        context.is_private is True
        and context.is_public is not True
        and context.resource_id is None
        and context.trust_tier == CONTEXT_TRUST_TIER_TRUSTED
    ):
        return False
    return context.id not in await connector_write_targets_among(db, [context.id])


def turn_restore_allowed_clause(context_id: Any) -> ColumnElement[bool]:
    """SQL twin of :func:`_is_private_target` plus "no live share key": a
    forgotten stored turn may become live again in ``context_id`` (a column
    or a bound value) only while this holds. ``rollback_session`` plans with
    it and its un-forget statement repeats it, under the workspace row lock
    the guards take."""
    from models.auth import CONTEXT_TRUST_TIER_TRUSTED
    from models.resource import WorkspaceConnector, WorkspaceConnectorChannelRoute

    return and_(
        exists().where(
            Context.id == context_id,
            Context.is_private.is_(True),
            Context.is_public.is_not(True),
            Context.resource_id.is_(None),
            Context.trust_tier == CONTEXT_TRUST_TIER_TRUSTED,
        ),
        ~exists().where(
            ShareKey.context_id == context_id,
            ShareKey.revoked_at.is_(None),
            ShareKey.expires_at > utcnow(),
        ),
        ~exists().where(WorkspaceConnector.context_id == context_id),
        ~exists().where(WorkspaceConnectorChannelRoute.context_id == context_id),
    )


def is_guard_refusal(exc: BaseException) -> bool:
    """Whether ``exc`` is a stored-turn guard's refusal (:data:`GUARD_REASONS`)."""
    return isinstance(exc, ConflictError) and exc.details.get("reason") in GUARD_REASONS


async def turn_restore_allowed(db: AsyncSession, context_id: UUID) -> bool:
    """Whether a forgotten stored turn may become live again in the context
    (:func:`turn_restore_allowed_clause`)."""
    return bool(await db.scalar(select(turn_restore_allowed_clause(context_id))))


async def enable_blocker(db: AsyncSession, context: Context) -> EnableBlocker | None:
    """The first of the enable checks 4 to 7 that fails, as a reason (for a
    response's ``can_change``), or None. Read without locks; the change
    decides again under them."""
    if not deployment_enabled():
        return "deployment"
    if not await _is_private_target(db, context):
        return "not_private"
    if await has_live_share_key(db, context.id):
        return "share_key"
    blocker = await mark_blocker(db, context)
    if blocker is not None:
        return blocker
    return None


async def validate_target(db: AsyncSession, context: Context) -> None:
    """The enable checks 4 to 7, in order; the first that fails raises."""
    if not deployment_enabled():
        raise FeatureNotAvailableError.for_deployment(
            "This deployment does not store conversation turns.", "store_turns"
        )
    if not await _is_private_target(db, context):
        raise ConflictError(PRIVATE_ONLY_MESSAGE, reason=REASON_PRIVATE_ONLY)
    if await has_live_share_key(db, context.id):
        raise ConflictError("Revoke this context's share keys first.", reason=REASON_SHARE_KEY)
    blocker = await mark_blocker(db, context)
    if blocker == "deployment":
        raise FeatureNotAvailableError.for_deployment(
            "store_turns needs the user-fact mark, which this deployment does not run.",
            "store_turns",
        )
    if blocker == "plan":
        from config.plan_tiers import feature_gate_details
        from services.user_fact_mark_policy import USER_FACT_MARK_FEATURE, context_plan_name

        plan_name = await context_plan_name(db, context.id)
        raise FeatureNotAvailableError(
            "store_turns needs the user-fact mark, which this workspace's plan does not include.",
            **feature_gate_details(plan_name, USER_FACT_MARK_FEATURE),
        )
    if blocker == "mark_off":
        raise ConflictError(
            "This context has user_fact_mark off. Set it to auto first.",
            reason=REASON_MARK_OFF,
        )


# ------------------------------------------------------------ the change


@dataclass(frozen=True)
class SetResult:
    """What :func:`set_store_turns` did."""

    changed: bool
    notice_required: bool = False
    lane_turned_on: bool = False


async def _lock(db: AsyncSession, context_id: UUID) -> Context | None:
    """The workspace row, then the context row (the order of every path)."""
    from services.workspace_locks import lock_workspace_for_update

    workspace_id = await db.scalar(select(Context.workspace_id).where(Context.id == context_id))
    if workspace_id is None:
        return None
    await lock_workspace_for_update(db, workspace_id)
    return (
        await db.execute(
            select(Context)
            .where(Context.id == context_id, Context.deleted_at.is_(None))
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _audit(
    db: AsyncSession,
    context: Context,
    *,
    user_id: str,
    action: str,
    via: str,
    lane_turned_on: bool = False,
) -> None:
    email = await db.scalar(select(User.email).where(User.user_id == user_id))
    db.add(
        AuditLog(
            user_email=email or user_id,
            user_id=user_id,
            action=action,
            resource=f"context:{context.id}",
            user_metadata={
                "via": via,
                "notice_version": TURN_NOTICE_VERSION,
                "retention_days": effective_retention_days(context),
                # #3098: the third paragraph of version 2 names the hold (0: the
                # version 1 sentence), so the version alone does not say which
                # text was acknowledged.
                "unjudged_hold_days": unjudged_hold_days(),
                "lane_turned_on": lane_turned_on,
            },
        )
    )


def _history(
    db: AsyncSession, context: Context, *, user_id: str | None, field: str, surface: str | None
) -> None:
    from services.operation_history_writer import record_operation

    record_operation(
        db,
        operation="context.updated",
        actor_user_id=user_id,
        context=context,
        target_id=context.id,
        changed_fields=[field],
        surface=surface,
    )


async def _turn_lane_on(db: AsyncSession, context_id: UUID) -> bool:
    """Make sure the context has a search config and its lane is on; whether
    this changed the lane. A statement, not an ORM attribute, so a stale
    object in the identity map cannot undo a concurrent change."""
    from config.settings import get_settings
    from repositories.config_repository import search_config_defaults

    present = await db.scalar(
        select(ContextSearchConfig.context_id).where(ContextSearchConfig.context_id == context_id)
    )
    if present is None:
        db.add(ContextSearchConfig(context_id=context_id, **search_config_defaults(get_settings())))
        await db.flush()
    result = await db.execute(
        update(ContextSearchConfig)
        .where(
            ContextSearchConfig.context_id == context_id,
            ContextSearchConfig.user_facts_lane.is_not(True),
        )
        .values(user_facts_lane=True)
        .execution_options(synchronize_session=False)
    )
    return bool(getattr(result, "rowcount", 0))


async def set_store_turns(
    db: AsyncSession,
    context_id: UUID,
    *,
    user_id: str,
    enabled: bool,
    ack: str | None,
    via: Via,
    authorised_creator: str | None,
) -> SetResult:
    """Turn the setting on or off. No commit: the caller commits (or rolls
    back on ``notice_required``).

    The caller has checked the owner role and the credential, and passes the
    context's ``created_by`` as it read it then (``authorised_creator``).
    Takes the workspace row lock, then the context row, re-checks the enable
    conditions under them, and writes the columns, one audit row, one
    operation history event and a log line. Sending the stored value
    changes nothing.

    Raises:
        NotFoundException: the context is gone.
        FeatureNotAvailableError / ConflictError: an enable check failed, or
            (``store_turns_changed``) the context was handed over to another
            person after the caller's check: the hand-over turned the setting
            off for a creator who has not acknowledged the notice.
    """
    from utils.exceptions import NotFoundException

    context = await _lock(db, context_id)
    if context is None:
        raise NotFoundException("Context")
    if bool(context.store_turns) == enabled:
        return SetResult(changed=False)
    lane_turned_on = False
    if enabled:
        if context.created_by != authorised_creator:
            raise ConflictError(CREATOR_CHANGED_MESSAGE, reason=REASON_CHANGED)
        await validate_target(db, context)
        if ack != TURN_NOTICE_VERSION:
            return SetResult(changed=False, notice_required=True)
        lane_turned_on = await _turn_lane_on(db, context.id)
    context.store_turns = enabled
    context.store_turns_changed_at = datetime.now(UTC)
    context.store_turns_changed_by = user_id
    await _audit(
        db,
        context,
        user_id=user_id,
        action="context.store_turns_enabled" if enabled else "context.store_turns_disabled",
        via=via,
        lane_turned_on=lane_turned_on,
    )
    _history(db, context, user_id=user_id, field="store_turns", surface=None)
    logger.info(
        "store_turns_changed",
        context_id=str(context.id),
        workspace_id=str(context.workspace_id),
        enabled=enabled,
        via=via,
    )
    return SetResult(changed=True, lane_turned_on=lane_turned_on)


async def set_turn_retention_days(
    db: AsyncSession, context_id: UUID, *, user_id: str, days: int | None, via: Via
) -> bool:
    """Set (or, with None, reset) the context's retention period. No commit.
    Returns whether it changed."""
    from utils.exceptions import NotFoundException

    context = await _lock(db, context_id)
    if context is None:
        raise NotFoundException("Context")
    if context.turn_retention_days == days:
        return False
    context.turn_retention_days = days
    await _audit(db, context, user_id=user_id, action="context.turn_retention_changed", via=via)
    _history(db, context, user_id=user_id, field="turn_retention_days", surface=None)
    logger.info(
        "turn_retention_changed",
        context_id=str(context.id),
        workspace_id=str(context.workspace_id),
        retention_days=effective_retention_days(context),
        via=via,
    )
    return True


# ------------------------------------------------------------- the guards


async def refuse_lane_or_mark_off(
    db: AsyncSession, context_id: UUID, update_dict: dict[str, Any]
) -> None:
    """Refuse a search-config update that turns the lane off or sets the
    user-fact mark to ``off`` while the context stores turns.

    Reads ``store_turns`` ``FOR SHARE``: it waits for a concurrent
    :func:`set_store_turns` (which holds the row ``FOR NO KEY UPDATE``).
    """
    from services.user_fact_mark_policy import MARK_SETTING_OFF

    if not (
        update_dict.get("user_facts_lane") is False
        or update_dict.get("user_fact_mark") == MARK_SETTING_OFF
    ):
        return
    on = await db.scalar(
        select(Context.store_turns).where(Context.id == context_id).with_for_update(read=True)
    )
    if on is True:
        raise ConflictError(TURN_OFF_FIRST_MESSAGE, reason=REASON_ON)


async def refuse_if_turns(db: AsyncSession, context_id: UUID, *, rows: bool = True) -> None:
    """Refuse making the context shared, public, a resource or connector
    target, a merge party or a share-key target while it stores turns (or,
    with ``rows``, still holds live stored turns).

    Takes the workspace row lock first (a guard so waits for a turn write in
    flight and counts its row), then reads with fresh statements.

    Raises:
        ConflictError: ``store_turns_on`` or ``stored_turns_remain``.
        LockBusyError / NotFoundException: as the workspace lock answers.
    """
    from services.memory_counts import count_live_turns_in_context
    from services.workspace_locks import lock_workspace_for_update

    workspace_id = await db.scalar(select(Context.workspace_id).where(Context.id == context_id))
    if workspace_id is None:
        return
    await lock_workspace_for_update(db, workspace_id)
    on = await db.scalar(select(Context.store_turns).where(Context.id == context_id))
    if on is True:
        raise ConflictError(TURN_OFF_FIRST_MESSAGE, reason=REASON_ON)
    if rows and await count_live_turns_in_context(db, workspace_id, context_id) > 0:
        raise ConflictError(ROWS_REMAIN_MESSAGE, reason=REASON_ROWS_REMAIN)


async def refuse_merge_if_turns(
    db: AsyncSession, source_context_id: UUID, target_context_id: UUID
) -> None:
    """The guard of ``merge_contexts``: the source by its setting or its live
    stored turns, the target by its setting. Workspace rows in ascending id
    order (one lock when both contexts share a workspace)."""
    rows = (
        await db.execute(
            select(Context.id, Context.workspace_id).where(
                Context.id.in_([source_context_id, target_context_id])
            )
        )
    ).all()
    workspace_of = {row.id: row.workspace_id for row in rows}
    order = sorted(
        (str(workspace_of[ctx]), 0 if ctx == source_context_id else 1, ctx)
        for ctx in (source_context_id, target_context_id)
        if ctx in workspace_of
    )
    for _ws, position, ctx in order:
        await refuse_if_turns(db, ctx, rows=position == 0)


async def still_on(db: AsyncSession, context_id: UUID) -> bool:
    """The setting as committed now (a column select, never a loaded object).
    The write path reads it after its pool gate took the workspace lock."""
    return (await db.scalar(select(Context.store_turns).where(Context.id == context_id))) is True


async def turn_off_for_handover(db: AsyncSession, context: Context) -> bool:
    """A hand-over of the context to another person turns the setting off
    where it is on (no audit row: that table needs a user). The site calls it
    right after assigning the new ``created_by``. Returns whether it changed.

    Decided by the database, never by the loaded object (the site may have
    read it before an enable committed): the flush writes the new creator,
    which holds the row to the commit (an enable that waits behind it meets
    the new creator and is refused, see :func:`set_store_turns`), then one
    UPDATE turns the setting off on the row as it is committed now.
    """
    from sqlalchemy.orm.attributes import set_committed_value

    await db.flush()
    values = {
        "store_turns": False,
        "store_turns_changed_at": datetime.now(UTC),
        "store_turns_changed_by": None,
    }
    turned_off = await db.scalar(
        update(Context)
        .where(Context.id == context.id, Context.store_turns.is_(True))
        .values(**values)
        .returning(Context.id)
        .execution_options(synchronize_session=False)
    )
    if turned_off is None:
        return False
    for name, value in values.items():
        set_committed_value(context, name, value)
    _history(db, context, user_id=None, field="store_turns", surface="system")
    logger.info(
        "store_turns_changed",
        context_id=str(context.id),
        workspace_id=str(context.workspace_id),
        enabled=False,
        via="handover",
    )
    return True


# ------------------------------------------------------ the write path state


@dataclass(frozen=True)
class ContextTurnState:
    """A context's turn state for one write (or one batch)."""

    kind: Literal["off", "on", "paused"]
    reason: Literal["deployment", "plan"] | None = None


TurnKind = Literal["ordinary", "off", "turn", "paused"]
_OFF = ContextTurnState("off")


async def context_turn_state(db: AsyncSession, context: Any) -> ContextTurnState:
    """``off`` (setting off, no query), ``paused`` (on, but the deployment or
    the plan does not allow it) or ``on``. The per-context mark setting is not
    read: it cannot be ``off`` while the setting is on."""
    if getattr(context, "store_turns", False) is not True:
        return _OFF
    from services import user_fact_mark, user_fact_mark_policy

    if not deployment_enabled() or not user_fact_mark.mark_enabled():
        return ContextTurnState("paused", "deployment")
    if user_fact_mark_policy.mark_gated() and not user_fact_mark_policy.plan_allows_mark(
        await user_fact_mark_policy.context_plan_name(db, context.id)
    ):
        return ContextTurnState("paused", "plan")
    return ContextTurnState("on")


def item_turn_kind(state: ContextTurnState, memory_type: str | None) -> TurnKind:
    """``ordinary`` unless the type is exactly ``conversation``; else the
    state's kind (``on`` gives ``turn``)."""
    if memory_type != MEMORY_TYPE_CONVERSATION:
        return "ordinary"
    return "turn" if state.kind == "on" else state.kind


async def raise_paused(db: AsyncSession, context: Any, reason: str | None) -> NoReturn:
    """Refuse a ``conversation`` write to a paused context (nothing stored)."""
    if reason == "plan":
        from config.plan_tiers import feature_gate_details
        from services.user_fact_mark_policy import USER_FACT_MARK_FEATURE, context_plan_name

        plan_name = await context_plan_name(db, context.id)
        raise FeatureNotAvailableError(
            "This context stores conversation turns, but the workspace's plan no longer "
            "includes the user-fact mark. Nothing was stored.",
            **feature_gate_details(plan_name, USER_FACT_MARK_FEATURE),
            store_turns_paused="plan",
        )
    raise FeatureNotAvailableError(
        "This context stores conversation turns, but turn storage is switched off on this "
        "deployment. Nothing was stored.",
        feature="store_turns",
        gate=GATE_DEPLOYMENT,
        store_turns_paused="deployment",
    )


def check_turn_write(request: Any) -> None:
    """A turn write carries no pin, guardrail, supersede or link."""
    details = getattr(request, "details", None)
    if (
        getattr(request, "delivery_mode", None) == "always"
        or (isinstance(details, dict) and details.get("tool_trigger") is not None)
        or getattr(request, "supersedes", None)
        or getattr(request, "linked_memory_ids", None)
        or getattr(request, "linked_source_uris", None)
    ):
        raise ValueError(TURN_WRITE_REFUSED_MESSAGE)


# --------------------------------------------------------------- the block


async def store_turns_block(db: AsyncSession, context: Any) -> dict[str, Any] | None:
    """The ``store_turns`` block of ``get_context_info`` and ``bootstrap``:
    present only while the stored setting is on (a missing key means "do not
    send")."""
    if getattr(context, "store_turns", False) is not True:
        return None
    state = await context_turn_state(db, context)
    block: dict[str, Any] = {"enabled": True, "send": state.kind == "on"}
    if state.kind != "on":
        block["reason"] = state.reason
    block["type"] = MEMORY_TYPE_CONVERSATION
    block["retention_days"] = effective_retention_days(context)
    return block


async def store_turns_status(
    db: AsyncSession, context: Context, *, can_change_role: bool
) -> dict[str, Any]:
    """The fields of ``StoreTurnsResponse`` (REST ``GET``/``PUT``)."""
    from services.memory_counts import count_turns_in_context

    enabled = context.store_turns is True
    reason: str | None
    if not enabled:
        send, reason = False, "off"
    else:
        state = await context_turn_state(db, context)
        send, reason = state.kind == "on", state.reason
    disabled_reason: str | None
    if not can_change_role:
        disabled_reason = "permission"
    else:
        disabled_reason = await enable_blocker(db, context)
    turn_count, unjudged_count = await count_turns_in_context(db, context.workspace_id, context.id)
    return {
        "enabled": enabled,
        "send": send,
        "reason": None if send else reason,
        "type": MEMORY_TYPE_CONVERSATION,
        "retention_days": effective_retention_days(context),
        "turn_retention_days": context.turn_retention_days,
        "retention_default_days": retention_default_days(),
        "tombstone_grace_days": tombstone_grace_days(),
        "changed_at": context.store_turns_changed_at,
        "changed_by": context.store_turns_changed_by,
        "turn_count": turn_count,
        # #3098: stored turns the user-fact mark has not judged yet, and how
        # long past the period retention keeps them where the mark runs.
        "unjudged_count": unjudged_count,
        "unjudged_hold_days": unjudged_hold_days(),
        "can_change": disabled_reason is None,
        "disabled_reason": disabled_reason,
        "notice": notice_for(context),
        "notice_version": TURN_NOTICE_VERSION,
    }
