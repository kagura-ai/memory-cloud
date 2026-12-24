"""Service notices over MCP (Issue #2762): consent, notices, delivery.

A deployment's administrators can put a short plain-text notice (a
maintenance window, a change that needs action) in front of the people who
asked for it, at the start of their next AI session:

- ``MCP_NOTICES_ENABLED`` (default off) decides whether the deployment offers
  notices. While it is off nobody is asked, nobody can opt in and nothing is
  delivered (``bootstrap`` runs no notice query). Turning the setting OFF in
  account settings works either way; the admin routes work either way, so a
  notice can be prepared before delivery starts.
- Each person decides for themselves (off by default). Every answer is a row
  in ``mcp_notice_consents`` (append-only, newest row wins), the #2761 shape in
  a table of its own. A "yes" counts for the wording it was given to (#3322):
  after a bump of :data:`MCP_NOTICES_WORDING_VERSION` an earlier "yes" gets no
  notice and shows as off until the person says "yes" again.
- The one-time question (#3324): while notices are offered, a web session of
  an account with no answer, or with a "yes" to an earlier wording, is asked
  once per wording version (:func:`mcp_notice_prompt_version`, read by
  ``/auth/me``). :func:`record_mcp_notice_prompt_outcome` records "yes" and
  "no" with source ``prompt``; closing it without an answer writes no consent
  row. Nothing is ever recorded for an account that did not answer.
- A notice is written by whoever passes ``require_admin`` (a system admin in
  ``session`` mode, an operator console in ``service`` mode). Its text passes
  ``services.mcp_notice_text.normalize_notice_text`` and is immutable; every
  create and withdraw writes an ``audit_logs`` row in the same transaction
  (the text's sha256, never the text). Caps: :data:`MCP_NOTICE_MAX_ACTIVE`
  live or scheduled, :data:`MCP_NOTICE_MAX_DAYS` long, scheduled at most
  :data:`MCP_NOTICE_MAX_SCHEDULE_DAYS` ahead, at most
  :data:`MCP_NOTICE_MAX_CREATED_PER_DAY` created in any 24 hours (withdrawn
  ones count). Both counts run under one transaction-level advisory lock.
  A notice may name plans (#2800, :func:`normalize_notice_plans`: tier keys,
  stored in tier order); without plans it is for everyone. Targeted notices
  count toward both caps like any other.
- Delivery: ``bootstrap`` reads the candidates (:func:`read_notice_candidates`)
  and, after the reply is otherwise built, claims the ones that fit with
  :func:`claim_notice_deliveries`: one ``INSERT ... SELECT ... ON CONFLICT DO
  NOTHING RETURNING`` that re-checks activeness, the person's newest answer,
  that no erasure request is pending, cooling off or in progress, the plan
  and first delivery, together. Only the returned ids are placed, so a notice
  reaches a person at most once across every client. The plan is that of the
  workspace of the context the ``bootstrap`` call opens, read in the read and
  again in the claim (a plain read, no lock on the workspace); without a
  workspace id only notices without plans are offered or claimed. All times
  are the database's ``now()``.

Nothing here is reachable from the anonymous public MCP endpoint, share keys,
agent-bound or connector keys, or any tool but ``bootstrap``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal, get_args

from sqlalchemy import String, and_, any_, case, exists, func, literal, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from config.plan_tiers import PLAN_ORDER, PLAN_TIERS
from config.settings import get_settings
from models.auth import AuditLog, User, Workspace
from models.erasure import STATUS_COOLING_OFF, STATUS_IN_PROGRESS, STATUS_PENDING, ErasureRequest
from models.mcp_notice import (
    McpNotice,
    McpNoticeConsent,
    McpNoticeConsentSource,
    McpNoticeDelivery,
)
from services.mcp_notice_text import NoticeTextError, normalize_notice_text
from utils.exceptions import (
    McpNoticeActiveLimitError,
    McpNoticeDailyLimitError,
    McpNoticeNotFoundError,
    McpNoticeTextRejectedError,
    McpNoticeWindowInvalidError,
    NotFoundException,
)
from utils.hashing import sha256_hex

__all__ = [
    "MCP_NOTICES_WORDING_VERSION",
    "MCP_NOTICE_BUDGET_SHARE",
    "MCP_NOTICE_MAX_ACTIVE",
    "MCP_NOTICE_MAX_CREATED_PER_DAY",
    "MCP_NOTICE_MAX_DAYS",
    "MCP_NOTICE_MAX_SCHEDULE_DAYS",
    "McpNoticeConsentRecordResult",
    "McpNoticeConsentState",
    "McpNoticePromptAnswer",
    "McpNoticePromptOutcome",
    "NoticeActor",
    "NoticeCandidate",
    "NoticeListState",
    "NoticeView",
    "claim_notice_deliveries",
    "create_notice",
    "current_mcp_notice_consent",
    "current_mcp_notice_wording_version",
    "list_notices",
    "mcp_notice_prompt_version",
    "mcp_notices_enabled",
    "normalize_notice_plans",
    "read_notice_candidates",
    "record_mcp_notice_consent",
    "record_mcp_notice_prompt_outcome",
    "withdraw_notice",
]

# The version of the consent copy (``profile.mcpNotices.*`` in the message
# catalogs). Bump it in the same change as the copy and the constant of the
# same name in frontend/src/lib/api/mcpNotices.ts; a "yes" records the
# version the person saw. After a bump an earlier "yes" no longer counts, so
# bump it for a change of what the notices are for, not for a typo.
MCP_NOTICES_WORDING_VERSION: Final = "2026-12-25"

# Documented caps (docs/deployment.md, "Service notices over MCP").
MCP_NOTICE_MAX_ACTIVE: Final = 3
MCP_NOTICE_MAX_DAYS: Final = 30
MCP_NOTICE_MAX_SCHEDULE_DAYS: Final = 90
MCP_NOTICE_MAX_CREATED_PER_DAY: Final = 5
# ``starts_at`` may lie this far in the past (clock skew), no further.
MCP_NOTICE_BACKDATE_SECONDS: Final = 60
# The notices block takes at most ``max_chars // MCP_NOTICE_BUDGET_SHARE`` of a
# bootstrap reply (the plan_headroom rule).
MCP_NOTICE_BUDGET_SHARE: Final = 4
# More rows than this are never read for one reply (the cap keeps it at 3).
_CANDIDATE_LIMIT: Final = 10

# Serialises creates so the two counts cannot both pass for two writers.
_CREATE_LOCK_SQL: Final = text(
    "SELECT pg_advisory_xact_lock(hashtextextended('mcp_notices_create', 0))"
)
_CLAIM_LOCK_TIMEOUT_SQL: Final = text("SET LOCAL lock_timeout = '1s'")
_CLAIM_STATEMENT_TIMEOUT_SQL: Final = text("SET LOCAL statement_timeout = '2s'")

_ACTIVE_ERASURE_STATUSES: Final = (STATUS_PENDING, STATUS_COOLING_OFF, STATUS_IN_PROGRESS)

# What the one-time question reports: an answer, or closed without one (#3324).
McpNoticePromptAnswer = Literal["yes", "no", "dismissed"]
_PROMPT_ANSWERS: Final = frozenset(get_args(McpNoticePromptAnswer))

NoticeState = Literal["scheduled", "active", "ended"]
NoticeListState = Literal["active", "scheduled", "ended", "all"]


# ---------------------------------------------------------------------------
# Offer and consent
# ---------------------------------------------------------------------------


def mcp_notices_enabled() -> bool:
    """Whether the deployment offers service notices over MCP."""
    return bool(get_settings().mcp_notices_enabled)


def current_mcp_notice_wording_version() -> str | None:
    """The consent copy version to show and send back, or ``None`` while off."""
    if not mcp_notices_enabled():
        return None
    return MCP_NOTICES_WORDING_VERSION


@dataclass(frozen=True)
class McpNoticeConsentState:
    """The newest consent row of one user."""

    value: bool
    source: str
    wording_version: str | None
    recorded_at: datetime

    @property
    def in_effect(self) -> bool:
        """A "yes" to the current wording; one to an earlier wording is not (#3322)."""
        return self.value and self.wording_version == MCP_NOTICES_WORDING_VERSION


@dataclass(frozen=True)
class McpNoticeConsentRecordResult:
    """What :func:`record_mcp_notice_consent` did (``recorded`` false: unchanged)."""

    state: McpNoticeConsentState
    recorded: bool


async def current_mcp_notice_consent(
    session: AsyncSession, user_id: str
) -> McpNoticeConsentState | None:
    """The user's newest answer, or ``None`` when they never answered."""
    row = (
        await session.execute(
            select(
                McpNoticeConsent.value,
                McpNoticeConsent.source,
                McpNoticeConsent.wording_version,
                McpNoticeConsent.recorded_at,
            )
            .where(McpNoticeConsent.user_id == user_id)
            .order_by(McpNoticeConsent.id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return McpNoticeConsentState(
        value=row.value,
        source=row.source,
        wording_version=row.wording_version,
        recorded_at=row.recorded_at,
    )


async def _lock_user(session: AsyncSession, user_id: str) -> None:
    """Lock the ``users`` row before an answer is read and appended.

    Serialises the changes of one user, so two of them cannot both read the
    same newest row. The lock is ``FOR NO KEY UPDATE``, the repository's lock
    for a ``users`` row before inserting rows that reference it: it serialises
    two changes and waits on an erasure's ``FOR UPDATE``, but not on the ``FOR
    KEY SHARE`` that any open insert of a row referencing the user holds (a
    delivery claim, say).

    Raises:
        NotFoundException: No ``users`` row (the account is gone).
    """
    locked = await session.scalar(
        select(User.user_id).where(User.user_id == user_id).with_for_update(key_share=True)
    )
    if locked is None:
        raise NotFoundException("User", user_id)


async def _append_consent(
    session: AsyncSession,
    *,
    user_id: str,
    value: bool,
    source: McpNoticeConsentSource,
    wording_version: str | None,
) -> McpNoticeConsentState:
    """Append one row and return it as the newest answer. Flushes.

    A "no" stores no wording version.
    """
    row = McpNoticeConsent(
        user_id=user_id,
        value=value,
        source=source,
        wording_version=wording_version if value else None,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row, attribute_names=["recorded_at"])
    return McpNoticeConsentState(
        value=row.value,
        source=row.source,
        wording_version=row.wording_version,
        recorded_at=row.recorded_at,
    )


async def record_mcp_notice_consent(
    session: AsyncSession,
    *,
    user_id: str,
    value: bool,
    wording_version: str | None,
) -> McpNoticeConsentRecordResult:
    """Record an answer (source ``settings``). Flushes; the caller commits.

    Serialised per user (:func:`_lock_user`). Appends only when the answer
    changes ("the same": the same value and, for a "yes", the same wording
    version). A withdrawal stores no wording version.

    Raises:
        ValueError: ``value`` is true without a ``wording_version``.
        NotFoundException: No ``users`` row (the account is gone).
    """
    if value and not wording_version:
        raise ValueError("an opt-in must name the wording version the person saw")
    await _lock_user(session, user_id)
    current = await current_mcp_notice_consent(session, user_id)
    if current is not None and current.value == value:
        if not value or current.wording_version == wording_version:
            return McpNoticeConsentRecordResult(state=current, recorded=False)
    state = await _append_consent(
        session, user_id=user_id, value=value, source="settings", wording_version=wording_version
    )
    return McpNoticeConsentRecordResult(state=state, recorded=True)


async def mcp_notice_prompt_version(session: AsyncSession, user: User) -> str | None:
    """The wording version when this account is to be asked, else ``None`` (#3324).

    Asked while notices are offered, the account was not yet asked about this
    wording, and its newest answer is absent or a "yes" to an earlier wording.
    A "no" is never questioned again. No statement runs while notices are off
    or once the account was asked; otherwise one read of the newest answer
    (also for an account that answered in account settings instead).
    """
    version = current_mcp_notice_wording_version()
    if version is None or user.mcp_notice_prompt_seen_version == version:
        return None
    current = await current_mcp_notice_consent(session, user.user_id)
    if current is None or (current.value and not current.in_effect):
        return version
    return None


@dataclass(frozen=True)
class McpNoticePromptOutcome:
    """What :func:`record_mcp_notice_prompt_outcome` did.

    ``state``: the newest answer after the call, ``None`` when there is none.
    ``recorded``: a consent row was written.
    """

    state: McpNoticeConsentState | None
    recorded: bool


async def record_mcp_notice_prompt_outcome(
    session: AsyncSession,
    *,
    user_id: str,
    answer: McpNoticePromptAnswer,
    wording_version: str | None,
) -> McpNoticePromptOutcome:
    """Record how the one-time question was closed (#3324). Flushes; the caller commits.

    ``wording_version`` is the version of the copy on screen, for every
    ``answer``:

    - ``yes`` appends a row (source ``prompt``) when there is no answer or the
      newest is a "yes" to an earlier wording. After a "no" given elsewhere it
      changes nothing.
    - ``no`` appends when there is no answer or the newest is any "yes".
    - ``dismissed`` appends nothing.

    Every outcome marks the current wording as asked, but only when
    ``wording_version`` is the current one: a page with an earlier wording did
    not show the current one. Whether a "yes" may be recorded (offered,
    current wording) is the caller's check. Serialised per user
    (:func:`_lock_user`).

    Raises:
        ValueError: An unknown ``answer``, or ``yes`` without a
            ``wording_version``.
        NotFoundException: No ``users`` row (the account is gone).
    """
    if answer not in _PROMPT_ANSWERS:
        raise ValueError(f"unknown prompt answer: {answer!r}")
    if answer == "yes" and not wording_version:
        raise ValueError("an opt-in must name the wording version the person saw")
    await _lock_user(session, user_id)
    state = await current_mcp_notice_consent(session, user_id)
    if answer == "yes":
        records = state is None or (state.value and state.wording_version != wording_version)
    else:
        records = answer == "no" and (state is None or state.value)
    if records:
        state = await _append_consent(
            session,
            user_id=user_id,
            value=answer == "yes",
            source="prompt",
            wording_version=wording_version,
        )
    if wording_version == MCP_NOTICES_WORDING_VERSION:
        await session.execute(
            update(User)
            .where(
                User.user_id == user_id,
                User.mcp_notice_prompt_seen_version.is_distinct_from(wording_version),
            )
            .values(mcp_notice_prompt_seen_version=wording_version)
        )
    return McpNoticePromptOutcome(state=state, recorded=records)


# ---------------------------------------------------------------------------
# Writing notices (admin)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NoticeActor:
    """Who writes: the admin's email / user_id, or ``operator:<address>`` twice."""

    email: str
    user_id: str
    ip_address: str | None = None
    user_agent: str | None = None


@dataclass(frozen=True)
class NoticeView:
    """A notice as the admin routes show it (``delivered_count`` is an aggregate).

    ``plans``: the tier keys it is for, in tier order, or ``None`` for every plan.
    """

    id: uuid.UUID
    text: str
    starts_at: datetime
    expires_at: datetime
    withdrawn_at: datetime | None
    created_at: datetime
    state: NoticeState
    delivered_count: int
    plans: list[str] | None


# One fixed text: it never includes the input (the 422 handler returns
# ``msg``, so an echo would reflect the request).
_PLANS_REFUSED: Final = (
    f"plans must be a non-empty list of distinct plan names, each one of: {', '.join(PLAN_ORDER)}"
)


def normalize_notice_plans(values: Sequence[str]) -> list[str]:
    """The plan list as stored: distinct tier keys in tier order (#2800).

    Every entry must be a string and a key of ``PLAN_TIERS``, compared exactly
    (no stripping, no case folding). A list naming every tier stays a list:
    unlike ``None`` it does not cover a tier added later. Returns plain
    ``str`` values (the registry holds ``PlanName`` members).

    Raises:
        ValueError: An empty list, a non-string entry, an unknown name or a
            repeated name. Only ``ValueError`` (pydantic turns it into a 422);
            the message lists the allowed keys and never the input.
    """
    chosen: set[str] = set()
    for value in values:
        if not isinstance(value, str) or value not in PLAN_TIERS or value in chosen:
            raise ValueError(_PLANS_REFUSED)
        chosen.add(value)
    if not chosen:
        raise ValueError(_PLANS_REFUSED)
    return [str(p) for p in PLAN_ORDER if p in chosen]


def _state_at(
    now: datetime, starts_at: datetime, expires_at: datetime, withdrawn_at: datetime | None
) -> NoticeState:
    if withdrawn_at is not None or expires_at <= now:
        return "ended"
    if starts_at > now:
        return "scheduled"
    return "active"


def _check_window(now: datetime, starts_at: datetime, expires_at: datetime) -> None:
    if expires_at <= starts_at:
        raise McpNoticeWindowInvalidError(
            "ends_before_start", "expires_at must be later than starts_at."
        )
    if expires_at <= now:
        raise McpNoticeWindowInvalidError("already_expired", "expires_at is in the past.")
    if starts_at < now - timedelta(seconds=MCP_NOTICE_BACKDATE_SECONDS):
        raise McpNoticeWindowInvalidError(
            "starts_in_the_past", "starts_at may not lie in the past; omit it to start now."
        )
    if starts_at > now + timedelta(days=MCP_NOTICE_MAX_SCHEDULE_DAYS):
        raise McpNoticeWindowInvalidError(
            "starts_too_far_ahead",
            f"starts_at may be at most {MCP_NOTICE_MAX_SCHEDULE_DAYS} days ahead.",
        )
    if expires_at - starts_at > timedelta(days=MCP_NOTICE_MAX_DAYS):
        raise McpNoticeWindowInvalidError(
            "too_long", f"A notice may run for at most {MCP_NOTICE_MAX_DAYS} days."
        )


def _audit(
    actor: NoticeActor, action: str, notice_id: uuid.UUID, notice_text: str, **meta: Any
) -> AuditLog:
    return AuditLog(
        user_email=actor.email,
        user_id=actor.user_id,
        action=action,
        resource=f"mcp_notice:{notice_id}",
        new_value_hash=sha256_hex(notice_text),
        user_metadata={"text_chars": len(notice_text), **meta},
        ip_address=actor.ip_address[:45] if actor.ip_address else None,
        user_agent=actor.user_agent[:512] if actor.user_agent else None,
    )


async def create_notice(
    session: AsyncSession,
    *,
    raw_text: str,
    expires_at: datetime,
    starts_at: datetime | None,
    plans: Sequence[str] | None,
    actor: NoticeActor,
) -> NoticeView:
    """Write a notice and its audit row. Flushes; the caller commits.

    ``starts_at`` absent = now. ``plans`` ``None`` = every plan; otherwise
    it passes :func:`normalize_notice_plans`. The text and the plans are
    normalised first (nothing is locked for a value that is refused), then
    the create lock is taken and the window, the active count and the
    24-hour count are checked against the database clock. Targeted notices
    count toward both caps.

    Raises:
        McpNoticeTextRejectedError: 422 ``MCPNOTICE-001``.
        McpNoticeWindowInvalidError: 422 ``MCPNOTICE-002``.
        McpNoticeActiveLimitError: 409 ``MCPNOTICE-003``.
        McpNoticeDailyLimitError: 409 ``MCPNOTICE-007``.
        ValueError: ``plans`` refused (the request model checks it first).
    """
    try:
        notice_text = normalize_notice_text(raw_text)
    except NoticeTextError as exc:
        raise McpNoticeTextRejectedError(exc.reason) from None
    notice_plans = normalize_notice_plans(plans) if plans is not None else None

    await session.execute(_CREATE_LOCK_SQL)
    now: datetime = (await session.execute(select(func.now()))).scalar_one()
    start = starts_at if starts_at is not None else now
    _check_window(now, start, expires_at)

    active = (
        await session.execute(
            select(func.count())
            .select_from(McpNotice)
            .where(McpNotice.withdrawn_at.is_(None), McpNotice.expires_at > now)
        )
    ).scalar_one()
    if active >= MCP_NOTICE_MAX_ACTIVE:
        raise McpNoticeActiveLimitError(MCP_NOTICE_MAX_ACTIVE)
    created = (
        await session.execute(
            select(func.count())
            .select_from(McpNotice)
            .where(McpNotice.created_at > now - timedelta(hours=24))
        )
    ).scalar_one()
    if created >= MCP_NOTICE_MAX_CREATED_PER_DAY:
        raise McpNoticeDailyLimitError(MCP_NOTICE_MAX_CREATED_PER_DAY)

    notice = McpNotice(
        id=uuid.uuid4(),
        text=notice_text,
        starts_at=start,
        expires_at=expires_at,
        created_at=now,
        plans=notice_plans,
    )
    session.add(notice)
    session.add(
        _audit(
            actor,
            "mcp_notice.created",
            notice.id,
            notice_text,
            starts_at=start.isoformat(),
            expires_at=expires_at.isoformat(),
            plans=notice_plans,
        )
    )
    await session.flush()
    return NoticeView(
        id=notice.id,
        text=notice_text,
        starts_at=start,
        expires_at=expires_at,
        withdrawn_at=None,
        created_at=now,
        state=_state_at(now, start, expires_at, None),
        delivered_count=0,
        plans=notice_plans,
    )


def _delivered_count() -> Any:
    return (
        select(func.count())
        .select_from(McpNoticeDelivery)
        .where(McpNoticeDelivery.notice_id == McpNotice.id)
        .correlate(McpNotice)
        .scalar_subquery()
    )


def _state_column() -> Any:
    now = func.now()
    return case(
        (McpNotice.withdrawn_at.is_not(None), literal("ended")),
        (McpNotice.expires_at <= now, literal("ended")),
        (McpNotice.starts_at > now, literal("scheduled")),
        else_=literal("active"),
    )


def _view_query() -> Any:
    return select(
        McpNotice.id,
        McpNotice.text,
        McpNotice.starts_at,
        McpNotice.expires_at,
        McpNotice.withdrawn_at,
        McpNotice.created_at,
        _state_column().label("state"),
        _delivered_count().label("delivered_count"),
        McpNotice.plans,
    )


def _view(row: Any) -> NoticeView:
    return NoticeView(
        id=row.id,
        text=row.text,
        starts_at=row.starts_at,
        expires_at=row.expires_at,
        withdrawn_at=row.withdrawn_at,
        created_at=row.created_at,
        state=row.state,
        delivered_count=int(row.delivered_count),
        plans=list(row.plans) if row.plans is not None else None,
    )


async def list_notices(
    session: AsyncSession, *, state: NoticeListState = "all", limit: int = 50
) -> list[NoticeView]:
    """Notices, newest first, with an aggregate ``delivered_count`` each."""
    query = _view_query().order_by(McpNotice.created_at.desc(), McpNotice.id.desc()).limit(limit)
    if state != "all":
        query = query.where(_state_column() == state)
    return [_view(row) for row in (await session.execute(query)).all()]


async def withdraw_notice(
    session: AsyncSession, *, notice_id: uuid.UUID, actor: NoticeActor
) -> tuple[NoticeView, bool]:
    """End a notice now. Idempotent. Flushes; the caller commits.

    Returns the notice and whether this call withdrew it. An ended notice
    (withdrawn, or expired on its own) is returned unchanged and writes no
    audit row, so an expired notice keeps saying it expired. Whether it has
    ended is decided once, on the locked row against the transaction's
    ``now()``. Every claim that starts after the withdrawal commits skips the
    notice (the claim re-checks ``withdrawn_at``); a claim already running
    may still deliver it once, as may a reply already on its way.

    Raises:
        McpNoticeNotFoundError: 404 ``MCPNOTICE-004``.
    """
    row = (
        await session.execute(
            select(
                McpNotice.id,
                McpNotice.text,
                (McpNotice.withdrawn_at.is_(None) & (McpNotice.expires_at > func.now())).label(
                    "live_or_scheduled"
                ),
            )
            .where(McpNotice.id == notice_id)
            .with_for_update()
        )
    ).first()
    if row is None:
        raise McpNoticeNotFoundError()
    changed = bool(row.live_or_scheduled)
    if changed:
        await session.execute(
            update(McpNotice).where(McpNotice.id == notice_id).values(withdrawn_at=func.now())
        )
        session.add(_audit(actor, "mcp_notice.withdrawn", notice_id, row.text))
        await session.flush()
    view = (await session.execute(_view_query().where(McpNotice.id == notice_id))).one()
    return _view(view), changed


# ---------------------------------------------------------------------------
# Delivery (bootstrap)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NoticeCandidate:
    """A notice that may be placed in this person's reply."""

    id: uuid.UUID
    text: str
    starts_at: datetime
    expires_at: datetime
    created_at: datetime


def _plan_matches(workspace_id: uuid.UUID | None) -> Any:
    """#2800: no plans, or the plan of ``workspace_id`` is one of them.

    The only plan check. The plan is read in the statement that uses it (an
    uncorrelated scalar subquery: one primary-key lookup, no lock), so a plan
    change is seen at the next read or claim. A missing workspace, or a
    ``NULL`` element, matches nothing (fails closed). Without a workspace id
    only notices without plans pass.
    """
    if workspace_id is None:
        return McpNotice.plans.is_(None)
    plan = select(Workspace.plan_name).where(Workspace.id == workspace_id).scalar_subquery()
    return or_(McpNotice.plans.is_(None), plan == any_(McpNotice.plans))


def _deliverable_to(user_id: str, workspace_id: uuid.UUID | None) -> list[Any]:
    """Live now, the person's newest answer is "yes" to the current wording, no
    erasure under way, and for the plan of ``workspace_id`` (:func:`_plan_matches`)."""
    now = func.now()
    newest_answer = (
        select(
            and_(
                McpNoticeConsent.value.is_(True),
                McpNoticeConsent.wording_version == MCP_NOTICES_WORDING_VERSION,
            )
        )
        .where(McpNoticeConsent.user_id == user_id)
        .order_by(McpNoticeConsent.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    erasing = exists().where(
        ErasureRequest.user_id == user_id,
        ErasureRequest.status.in_(_ACTIVE_ERASURE_STATUSES),
    )
    return [
        McpNotice.withdrawn_at.is_(None),
        McpNotice.starts_at <= now,
        McpNotice.expires_at > now,
        newest_answer.is_(True),
        ~erasing,
        _plan_matches(workspace_id),
    ]


async def read_notice_candidates(
    session: AsyncSession, user_id: str, *, workspace_id: uuid.UUID | None
) -> list[NoticeCandidate]:
    """Notices to offer this person now, in delivery order. Read only.

    Order: ``expires_at``, then ``starts_at``, then ``id``. Nothing when the
    person never turned notices on for the current wording, turned them off,
    has an erasure request under way, or already got every live notice. ``workspace_id`` is the
    workspace of the context the ``bootstrap`` call opens: a notice with
    plans is offered only when that workspace is on one of them; ``None``
    offers only notices without plans (#2800).
    """
    delivered = exists().where(
        McpNoticeDelivery.user_id == user_id,
        McpNoticeDelivery.notice_id == McpNotice.id,
    )
    rows = (
        await session.execute(
            select(
                McpNotice.id,
                McpNotice.text,
                McpNotice.starts_at,
                McpNotice.expires_at,
                McpNotice.created_at,
            )
            .where(*_deliverable_to(user_id, workspace_id), ~delivered)
            .order_by(McpNotice.expires_at, McpNotice.starts_at, McpNotice.id)
            .limit(_CANDIDATE_LIMIT)
        )
    ).all()
    return [
        NoticeCandidate(
            id=row.id,
            text=row.text,
            starts_at=row.starts_at,
            expires_at=row.expires_at,
            created_at=row.created_at,
        )
        for row in rows
    ]


async def claim_notice_deliveries(
    session: AsyncSession,
    *,
    user_id: str,
    notice_ids: list[uuid.UUID],
    workspace_id: uuid.UUID | None,
) -> set[uuid.UUID]:
    """Claim the fitted notices for this person and commit; returns the ids won.

    ONE statement decides activeness, the newest answer, the erasure state,
    the plan of ``workspace_id`` and first delivery together (``INSERT ...
    SELECT ... ON CONFLICT DO NOTHING RETURNING``), so a withdraw, an opt-out,
    a plan change or a concurrent session start between the read and this
    call removes the notice instead of delivering it twice, against the
    person's answer or outside its plans (it stays for a later call). ``None``
    claims only notices without plans (#2800). The database bounds the wait
    (``lock_timeout`` 1 s, ``statement_timeout`` 2 s, set first in the
    transaction); no client-side timeout wraps the insert or the commit.

    ``session`` must be a fresh session of its own: the caller opens it only
    when there is something to claim, catches every exception, closes it and
    never retries.
    """
    if not notice_ids:
        return set()
    await session.execute(_CLAIM_LOCK_TIMEOUT_SQL)
    await session.execute(_CLAIM_STATEMENT_TIMEOUT_SQL)
    chosen = select(literal(user_id, type_=String(255)), McpNotice.id).where(
        McpNotice.id.in_(notice_ids), *_deliverable_to(user_id, workspace_id)
    )
    statement = (
        pg_insert(McpNoticeDelivery)
        .from_select(["user_id", "notice_id"], chosen)
        .on_conflict_do_nothing()
        .returning(McpNoticeDelivery.notice_id)
    )
    won = set((await session.execute(statement)).scalars().all())
    await session.commit()
    return won
