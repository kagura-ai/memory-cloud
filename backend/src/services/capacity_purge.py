"""Capacity-over purge for Free workspaces (#1969).

The capacity-over lock (#1941, ``services/capacity_lock.py``) pauses a Free,
billing-managed workspace that holds more than Free allows. Policy: if it
stays over for 30 consecutive days, memory-cloud deletes its memories,
contexts and files; the account and an empty Free workspace remain.

memory-cloud owns the clock — ``workspaces.capacity_locked_since``:

* ``stamp_capacity_locks`` (daily) evaluates every lock candidate with the
  lock's own ``capacity_lock_state``; a workspace over the cap is stamped on
  its first sighting and the stamp is kept; one within the cap, or no longer
  a candidate (re-subscribed, admin-managed), is cleared. A cleanup therefore
  restarts the 30 days.
* ``send_due_purge_notices`` normally mails on days 0/7/14/23/27/29 of the
  stamp; a late start shifts the 7/3/1-day warnings to the real deadline
  (one claim per workspace × stamp × stage in Redis, like the
  pre-expiry notice in ``api/routes/internal_billing.py``).
  The first mail of a lock is recorded in
  ``workspaces.capacity_purge_first_notice_at`` and the final one ("1 day
  left") in ``workspaces.capacity_purge_final_notice_at``.
* ``purge_expired_workspaces`` deletes the data of a workspace stamped 30
  days ago or more whose final notice went out on an earlier calendar day
  and whose first notice went out at least :data:`MIN_WARNING_DAYS` days
  before, after re-checking the lock, and mails the completion. Without
  those notices nothing is deleted — so the purge flag alone, with the notices off, never
  deletes anything.

``run_capacity_purge_sweep`` runs the three in that order; the task in
``tasks/capacity_purge_tasks.py`` schedules it once a day under single-flight.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from models.auth import AuditLog, Context, User, Workspace
from models.memory import DELETED_BY_TURN_RETENTION, Memory
from services.capacity_lock import (
    CapacityLock,
    capacity_lock_state,
    is_lock_candidate,
    lock_candidate_predicate,
)
from services.context_service import CAPACITY_PURGE_ACTOR, ContextService, WorkspacePurgeReport
from services.workspace_slot_gate import slot_suspended
from services.workspace_slots import suspended_workspace_ids
from utils.datetime import to_utc_iso, utcnow
from utils.logger import get_logger

logger = get_logger(__name__)

#: Days of continuous capacity-over after which the data is deleted (policy #12).
PURGE_AFTER = timedelta(days=30)
#: Hour (UTC) of the daily sweep (``tasks/capacity_purge_tasks.py``); the
#: deletion date shown to the owner is that run on calendar day 30.
SWEEP_HOUR_UTC = 4
#: How long after :data:`SWEEP_HOUR_UTC` the day's run counts as possibly in
#: progress for :func:`purge_at` (a run that purges must not show tomorrow).
SWEEP_WINDOW = timedelta(hours=1)
#: Days after the stamp on which the owner gets a "N days left" mail (policy #13).
NOTICE_DAYS: tuple[int, ...] = (0, 7, 14, 23, 27, 29)
#: The last of them; the purge waits until a calendar day after it went out.
FINAL_NOTICE_DAY = NOTICE_DAYS[-1]
#: Calendar days the first notice of a lock must precede the purge by: a notice
#: flag turned on late (or mail down for weeks) never yields a one-day warning.
MIN_WARNING_DAYS = 7
#: Stamp sweep commits every this many workspaces (load: no long transaction).
STAMP_COMMIT_EVERY = 100
#: Workspaces purged per run at most; the rest stay stamped and go tomorrow (load).
PURGE_MAX_WORKSPACES_PER_RUN = 5
#: Lifetime of a notice claim in Redis: past the 30 days, so no stage repeats.
NOTICE_KEY_TTL_SECONDS = 45 * 24 * 3600


def purge_at(
    locked_since: datetime | None,
    *,
    first_notice_at: datetime | None,
    final_notice_at: datetime | None,
    now: datetime,
) -> datetime | None:
    """The run that deletes the data if the lock holds — ``None`` while not locked.

    The :data:`SWEEP_HOUR_UTC` run on the first calendar day :func:`purge_due`
    says yes to, whatever time of day the stamp or the mails were written:
    the latest of

    * calendar day 30 of the stamp,
    * :data:`MIN_WARNING_DAYS` days after the lock's first notice,
    * the day after its valid final ("1 day left") notice,

    and never before the next run (today's until :data:`SWEEP_WINDOW` past
    the hour, as it may still be running). A notice not sent yet is projected onto
    the run that sends it: the first one onto the next run, the final one onto
    the day before the later of stamp + 30 / first notice + 7, or the next
    run if later (#2321). An old prematurely recorded final notice does not
    count. On time —
    first mail on day 0, the rest on schedule — that is day 30, and the day-29
    mail says "1 day left"; a stamp more than 23 days old at its first mail
    is purged later, and this is the date the mails, the usage payload and the
    banner show. Naive UTC.

    Args:
        locked_since: ``workspaces.capacity_locked_since``.
        first_notice_at: ``workspaces.capacity_purge_first_notice_at``.
        final_notice_at: ``workspaces.capacity_purge_final_notice_at``.
        now: The clock (naive UTC); decides which run is the next one.
    """
    if locked_since is None:
        return None
    return _purge_run(
        locked_since, first_notice_at=first_notice_at, final_notice_at=final_notice_at, now=now
    )


def _purge_run(
    locked_since: datetime,
    *,
    first_notice_at: datetime | None,
    final_notice_at: datetime | None,
    now: datetime,
) -> datetime:
    """:func:`purge_at` for a running lock clock."""
    sweep = time(SWEEP_HOUR_UTC)
    # Until SWEEP_WINDOW past the hour, today's run may still be in progress:
    # counting it as the next run errs early, never late.
    in_window = now < datetime.combine(now.date(), sweep) + SWEEP_WINDOW
    next_run = now.date() if in_window else now.date() + timedelta(days=1)
    stamp_day = locked_since.date()
    first = first_notice_at.date() if first_notice_at is not None else next_run
    final = (
        final_notice_at.date()
        if final_notice_at is not None and _valid_final_notice(first_notice_at, final_notice_at)
        else max(
            stamp_day + timedelta(days=FINAL_NOTICE_DAY),
            first + timedelta(days=MIN_WARNING_DAYS - 1),
            next_run,
        )
    )
    day = max(
        stamp_day + PURGE_AFTER,
        first + timedelta(days=MIN_WARNING_DAYS),
        final + timedelta(days=1),
        next_run,
    )
    return datetime.combine(day, sweep)


def workspace_purge_at(ws: Workspace, *, now: datetime) -> datetime | None:
    """:func:`purge_at` for a workspace row."""
    return purge_at(
        ws.capacity_locked_since,
        first_notice_at=ws.capacity_purge_first_notice_at,
        final_notice_at=ws.capacity_purge_final_notice_at,
        now=now,
    )


@dataclass(frozen=True)
class StampCounts:
    """What one stamp sweep did.

    ``evaluated`` also counts candidates that were within capacity and never
    stamped, so it is at least ``stamped + cleared + kept + failed``.
    ``failed``: evaluating the workspace raised; logged, left as it was.
    """

    evaluated: int
    stamped: int
    cleared: int
    kept: int
    failed: int = 0


async def stamp_capacity_locks(db: AsyncSession, *, now: datetime) -> StampCounts:
    """Set / keep / clear ``capacity_locked_since`` on every lock candidate.

    Rows visited: every live Free + external-billing workspace (the candidate
    set) PLUS every stamped live workspace whatever its plan, so a workspace
    that left the candidate set while stamped is cleared. Commits every
    :data:`STAMP_COMMIT_EVERY` workspaces and once at the end, so no single
    transaction spans the whole sweep (sessions are ``expire_on_commit=False``,
    so the rows loaded up front stay usable across those commits). Each
    workspace is evaluated inside its own SAVEPOINT: one that raises (a
    plain error, or a database error that aborts the transaction) is logged
    as ``capacity_lock_stamp_failed`` and left as it was, without undoing the
    other stamps of the batch or stopping the pass. Clearing
    the stamp also clears ``capacity_purge_first_notice_at`` and
    ``capacity_purge_final_notice_at``: the next lock needs its own notices.

    Args:
        db: Session to read and write with; committed by this function.
        now: The sweep's clock (naive UTC); written as the stamp on a first
            sighting.

    Returns:
        The per-outcome counts of this run.
    """
    rows = await db.execute(
        select(Workspace)
        .where(
            Workspace.deleted_at.is_(None),
            or_(Workspace.capacity_locked_since.isnot(None), lock_candidate_predicate()),
        )
        .order_by(Workspace.id)
    )
    # Ids read now, while the rows are loaded: the failure log must not touch
    # an instance a savepoint rollback may have expired (a lazy load there is
    # MissingGreenlet on AsyncSession and would end the pass).
    batch = [(ws, ws.id) for ws in rows.scalars().all()]
    # #2918: the slot-suspended ones among them, in one statement (none
    # unless the mode is enforce).
    suspended = await suspended_workspace_ids(db, [ws_id for _ws, ws_id in batch])
    evaluated = stamped = cleared = kept = failed = 0
    for ws, ws_id in batch:
        evaluated += 1
        if evaluated % STAMP_COMMIT_EVERY == 0:
            await db.commit()  # keep the transaction short
        try:
            async with db.begin_nested():
                outcome = await _stamp_one(db, ws, now=now, suspended=ws_id in suspended)
        except Exception:  # noqa: BLE001 — one workspace must not stop the pass
            logger.exception("capacity_lock_stamp_failed", workspace_id=str(ws_id))
            failed += 1
            continue
        if outcome == "stamped":
            stamped += 1
        elif outcome == "cleared":
            cleared += 1
        elif outcome == "kept":
            kept += 1
    await db.commit()
    logger.info(
        "capacity_lock_stamp_sweep",
        evaluated=evaluated,
        stamped=stamped,
        cleared=cleared,
        kept=kept,
        failed=failed,
    )
    return StampCounts(
        evaluated=evaluated, stamped=stamped, cleared=cleared, kept=kept, failed=failed
    )


async def _stamp_one(
    db: AsyncSession, ws: Workspace, *, now: datetime, suspended: bool | None = None
) -> str | None:
    """Set / keep / clear one workspace's stamp; returns what it did (``None``:
    within capacity and not stamped). Does not commit.

    #2918: a slot-suspended workspace is no candidate: it is never stamped and
    an existing stamp is cleared (its owner cannot clean it up while it is
    suspended), so the lock clock starts afresh once it is resumed.
    ``suspended`` is the sweep's batch answer; ``None`` looks it up.
    """
    if suspended is None:
        suspended = await slot_suspended(db, ws)
    candidate = is_lock_candidate(ws) and not suspended
    lock = await capacity_lock_state(db, ws) if candidate else None
    if lock is None:
        if ws.capacity_locked_since is None:
            return None
        _clear_stamp(ws)
        logger.info("capacity_lock_cleared", workspace_id=str(ws.id))
        return "cleared"
    if ws.capacity_locked_since is not None:
        return "kept"
    ws.capacity_locked_since = now
    logger.info(
        "capacity_lock_stamped",
        workspace_id=str(ws.id),
        over_memories=lock.over_memories,
        over_bytes=lock.over_bytes,
    )
    return "stamped"


def _clear_stamp(ws: Workspace) -> None:
    """End the lock clock: no stamp, and no first or final notice for it."""
    ws.capacity_locked_since = None
    ws.capacity_purge_first_notice_at = None
    ws.capacity_purge_final_notice_at = None


def notice_stage(elapsed_days: int, *, days_since_first_notice: int | None = None) -> int | None:
    """The latest :data:`NOTICE_DAYS` entry due after ``elapsed_days`` — one mail per run.

    When given, ``days_since_first_notice`` shifts the remaining countdown
    to preserve the minimum warning week. Pass 0 before the first mail.
    ``None`` keeps the original stamp-only arithmetic for callers that do
    not have notice state. A future stamp yields ``None``.
    """
    if days_since_first_notice is not None:
        elapsed_days = min(
            elapsed_days, PURGE_AFTER.days - MIN_WARNING_DAYS + days_since_first_notice
        )
    due = [d for d in NOTICE_DAYS if d <= elapsed_days]
    return max(due) if due else None


def _valid_final_notice(first: datetime | None, final: datetime | None) -> bool:
    """Reject legacy final records sent before the last day of the warning week.

    Before #2321 a late first mail could also be recorded as the final one,
    even though it said "7 days left". Such a record must not authorize deletion.
    """
    return (
        first is not None
        and final is not None
        and _days_between(first, final) >= MIN_WARNING_DAYS - 1
    )


def notice_key(workspace_id: UUID, locked_since: datetime, stage: int) -> str:
    """Redis claim: one mail per workspace × lock start × stage.

    A cleared and re-stamped lock has a new ``locked_since`` and therefore
    fresh keys — the countdown restarts at day 0.
    """
    return (
        f"capacity_purge_notice:{workspace_id}:{locked_since.isoformat(timespec='seconds')}:{stage}"
    )


def _days_between(start: datetime, end: datetime) -> int:
    """Calendar days from ``start`` to ``end`` (UTC dates).

    The sweep runs once a day at a fixed time, but the stamp is written a few
    seconds into its run: counting whole 24-hour periods would put every later
    run on the previous day and send each mail a day late.
    """
    return (end.date() - start.date()).days


@dataclass(frozen=True)
class NoticeCounts:
    """What one notice pass did.

    ``sent`` includes deliveries whose outcome is uncertain (the claim is kept).
    ``skipped``: no stage due, within capacity / no longer a candidate, or no
    owner e-mail. ``failed``: delivery failed (claim released) or Redis down.
    """

    considered: int
    sent: int
    already_sent: int
    skipped: int
    failed: int


async def _stamped_workspaces(db: AsyncSession) -> list[Workspace]:
    """Every live workspace with a lock clock running."""
    rows = await db.execute(
        select(Workspace).where(
            Workspace.deleted_at.is_(None),
            Workspace.capacity_locked_since.isnot(None),
        )
    )
    return list(rows.scalars().all())


async def _owner_contact(db: AsyncSession, workspace: Workspace) -> tuple[str, str] | None:
    """The owner's ``(email, locale)``, or ``None`` when there is no address."""
    row = (
        await db.execute(
            select(User.email, User.locale).where(User.user_id == workspace.owner_user_id)
        )
    ).one_or_none()
    if row is None or not row[0]:
        return None
    return str(row[0]), str(row[1] or "en")


async def _release_claim(redis: Any, key: str, workspace_id: UUID) -> None:
    try:
        await redis.delete(key)
    except Exception as exc:  # noqa: BLE001 — the TTL still bounds it
        logger.warning(
            "capacity_purge_notice_release_failed",
            workspace_id=str(workspace_id),
            error_type=type(exc).__name__,
        )


async def send_due_purge_notices(
    db: AsyncSession, *, now: datetime, redis: Any, email: Any
) -> NoticeCounts:
    """Mail the owner of every stamped workspace whose latest due stage is unclaimed.

    The lock is re-read (``capacity_lock_state``) so a workspace cleaned up or
    re-subscribed since the stamp run is skipped — the stamp sweep clears it
    next run. One mail per workspace per run: the LATEST due stage, so a sweep
    that missed days catches up with a single message. A failed delivery
    releases the claim; an uncertain one (``TimeoutError``) counts as possibly
    delivered. Redis unavailable fails closed (no mail, counted as failed).

    Only after successful or uncertain delivery, record the first notice
    (once) and, for the final mail, the final notice. A hard delivery failure
    never writes a timestamp that could authorize deletion. If the record
    cannot commit, roll back and release the claim for retry
    (``capacity_purge_notice_persist_failed``). That retry may duplicate a
    delivered warning; it cannot shorten the warning period. The purge
    requires both recorded notices, so a lost record postpones deletion.

    Args:
        db: Session to read and write with; commits delivered notice records.
        now: The sweep's clock (naive UTC).
        redis: Async Redis client (``set(nx, ex)`` / ``delete``).
        email: An ``EmailService``.

    Returns:
        The per-outcome counts of this pass.
    """
    from config.settings import get_settings

    base_url = get_settings().frontend_url.strip().rstrip("/")
    contexts_url = f"{base_url}/workspace/contexts"
    considered = sent = already = skipped = failed = 0
    # Ids read now, while the rows are loaded: a rollback expires every
    # instance, and a lazy load outside a try (MissingGreenlet on AsyncSession)
    # would end the pass. After one, each later row is refreshed first.
    batch = [(ws, ws.id) for ws in await _stamped_workspaces(db)]
    # #2918: no countdown mail and no notice record for a slot-suspended
    # workspace (its stamp is cleared by the next stamp pass).
    suspended = await suspended_workspace_ids(db, [ws_id for _ws, ws_id in batch])
    expired = False
    for ws, ws_id in batch:
        considered += 1
        if ws_id in suspended:
            skipped += 1
            logger.info("capacity_purge_notice_skipped_slot_suspended", workspace_id=str(ws_id))
            continue
        if expired:
            try:
                await db.refresh(ws)
            except InvalidRequestError:  # hard-deleted meanwhile
                skipped += 1
                continue
        since = ws.capacity_locked_since
        if since is None:
            skipped += 1
            continue
        stage = notice_stage(
            _days_between(since, now),
            days_since_first_notice=_days_between(ws.capacity_purge_first_notice_at or now, now),
        )
        if stage is None:
            skipped += 1
            continue
        lock = await capacity_lock_state(db, ws) if is_lock_candidate(ws) else None
        if lock is None:
            skipped += 1
            continue
        contact = await _owner_contact(db, ws)
        if contact is None:
            logger.warning("capacity_purge_notice_no_owner_email", workspace_id=str(ws_id))
            skipped += 1
            continue
        to_email, locale = contact
        ws_name = ws.name
        previous = (ws.capacity_purge_first_notice_at, ws.capacity_purge_final_notice_at)
        key = notice_key(ws_id, since, stage)
        if (
            stage == FINAL_NOTICE_DAY
            and previous[0] is not None
            and _days_between(since, previous[0]) > PURGE_AFTER.days - MIN_WARNING_DAYS
        ):
            # The old stage-29 claim may belong to a premature "7 days left"
            # mail. Use the same separate claim before and after correction,
            # including retries after delivery or record failures.
            key += ":warning-week"
        try:
            claimed = await redis.set(key, "1", nx=True, ex=NOTICE_KEY_TTL_SECONDS)
        except Exception as exc:  # noqa: BLE001 — fail closed: never risk a duplicate
            logger.warning(
                "capacity_purge_notice_dedup_unavailable",
                workspace_id=str(ws_id),
                error_type=type(exc).__name__,
            )
            failed += 1
            continue
        if not claimed:
            already += 1
            continue
        # Project the record this mail will earn. Do not persist it until
        # delivery: a failed send plus failed DB revert could permit deletion.
        deadline = _purge_run(
            since,
            first_notice_at=previous[0] or now,
            final_notice_at=now if stage == FINAL_NOTICE_DAY else previous[1],
            now=now,
        )
        try:
            delivered = await email.send_capacity_purge_notice(
                to_email=to_email,
                workspace_name=ws_name,
                locale=locale,
                purge_at=deadline,
                days_left=max(_days_between(now, deadline), 0),
                over_memories=lock.over_memories,
                over_bytes=lock.over_bytes,
                cleanup_url=lock.cleanup_url,
                contexts_url=contexts_url,
            )
        except asyncio.CancelledError:
            # No durable record yet: allow the next sweep to retry the warning.
            await asyncio.shield(_release_claim(redis, key, ws_id))
            raise
        except TimeoutError:
            # The provider may have accepted it: record this outcome, too.
            logger.warning("capacity_purge_notice_delivery_uncertain", workspace_id=str(ws_id))
            delivered = True
        except Exception as exc:  # noqa: BLE001 — implementations must not raise; be safe
            logger.warning(
                "capacity_purge_notice_send_raised",
                workspace_id=str(ws_id),
                error_type=type(exc).__name__,
            )
            delivered = False
        if not delivered:
            await _release_claim(redis, key, ws_id)
            failed += 1
            continue
        try:
            await _record_notice(db, ws, stage=stage, now=now)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(db.rollback())
            finally:
                await asyncio.shield(_release_claim(redis, key, ws_id))
            raise
        except Exception as exc:  # noqa: BLE001 — one workspace must not stop the pass
            logger.warning(
                "capacity_purge_notice_persist_failed",
                workspace_id=str(ws_id),
                error_type=type(exc).__name__,
            )
            await db.rollback()
            expired = True
            await _release_claim(redis, key, ws_id)
            failed += 1
            continue
        sent += 1
        logger.info(
            "capacity_purge_notice_sent",
            workspace_id=str(ws_id),
            stage=stage,
            purge_at=deadline.isoformat(),
        )
    logger.info(
        "capacity_purge_notice_pass",
        considered=considered,
        sent=sent,
        already_sent=already,
        skipped=skipped,
        failed=failed,
    )
    return NoticeCounts(
        considered=considered, sent=sent, already_sent=already, skipped=skipped, failed=failed
    )


async def _record_notice(db: AsyncSession, ws: Workspace, *, stage: int, now: datetime) -> None:
    """After delivery: record the first / final notice; commit if either changed."""
    changed = False
    if ws.capacity_purge_first_notice_at is None:
        ws.capacity_purge_first_notice_at = now
        changed = True
    if stage == FINAL_NOTICE_DAY:
        ws.capacity_purge_final_notice_at = now
        changed = True
    if changed:
        await db.commit()


def _lock_expired(locked_since: datetime | None, now: datetime) -> bool:
    """Calendar day 30 or later of the lock (:func:`_days_between`).

    Calendar days, like the notices: the stamp lands a few seconds into the
    04:00 run, so the day-30 run starts a few seconds short of 30 x 24 hours
    and would otherwise purge a day late — after the "1 day left" mail of day
    29 promised otherwise.
    """
    return locked_since is not None and _days_between(locked_since, now) >= PURGE_AFTER.days


def _final_notice_given(final_notice_at: datetime | None, now: datetime) -> bool:
    """The day-29 mail went out on an earlier calendar day than ``now``."""
    return final_notice_at is not None and _days_between(final_notice_at, now) >= 1


def _warned_long_enough(first_notice_at: datetime | None, now: datetime) -> bool:
    """The lock's first notice went out :data:`MIN_WARNING_DAYS` calendar days ago or more."""
    return first_notice_at is not None and _days_between(first_notice_at, now) >= MIN_WARNING_DAYS


def _warned(
    final_notice_at: datetime | None, first_notice_at: datetime | None, now: datetime
) -> bool:
    return (
        _valid_final_notice(first_notice_at, final_notice_at)
        and _final_notice_given(final_notice_at, now)
        and _warned_long_enough(first_notice_at, now)
    )


def purge_due(
    locked_since: datetime | None,
    now: datetime,
    *,
    final_notice_at: datetime | None,
    first_notice_at: datetime | None,
) -> bool:
    """Whether a lock stamped at ``locked_since`` is due for the purge at ``now``.

    Calendar day 30 of the lock or later, AND the final ("1 day left") notice
    recorded at ``final_notice_at`` went out on an earlier calendar day, AND
    the lock's first notice (``first_notice_at``) went out
    :data:`MIN_WARNING_DAYS` calendar days ago or more: no data is deleted
    without a real warning — a missed or failed day-29 mail postpones the
    purge to the day after it finally goes out, and notices that started late
    postpone it to a week after the first one.
    """
    return _lock_expired(locked_since, now) and _warned(final_notice_at, first_notice_at, now)


@dataclass(frozen=True)
class PurgeCounts:
    """What one purge pass did.

    ``due`` counts every workspace on calendar day 30 or later this run,
    including the ones past :data:`PURGE_MAX_WORKSPACES_PER_RUN` that wait for
    tomorrow and the ``awaiting_notice`` ones. ``awaiting_notice``: day 30 or
    later, but the final notice has not gone out on an earlier calendar day,
    or the first notice less than :data:`MIN_WARNING_DAYS` days ago (notices
    off or started late, or the day-29 mail failed) — nothing deleted, still
    stamped.
    ``skipped_within``: within capacity / no longer a candidate at purge time
    (un-stamped). ``failed``: the purge or its audit commit raised (stays
    stamped, retried next run), or the commit of its ``capacity_purge_started``
    row did (nothing deleted). ``aborted``: stopped mid-way by a
    re-subscribe, an erasure or the owner's own cleanup.
    ``nothing_to_delete``: due and over, but the purge removed no context,
    memory or file (e.g. the retry after a lost audit commit) — un-stamped
    and audited, no completion mail.
    """

    due: int
    purged: int
    skipped_within: int
    failed: int
    aborted: int
    nothing_to_delete: int = 0
    awaiting_notice: int = 0


async def _workspace_state(db: AsyncSession, ws: Workspace) -> str:
    """Re-read the workspace row: ``"purgeable"``, ``"left"`` or ``"gone"``.

    ``"left"``: re-subscribed (no longer Free + billing-managed), soft-deleted
    or slot-suspended (#2918: the purge pauses). ``"gone"``: the row no longer
    exists (hard-deleted by an erasure) — the instance must not be touched
    again, its attributes are expired.
    """
    try:
        await db.refresh(ws)
    except InvalidRequestError:
        return "gone"
    if ws.deleted_at is None and is_lock_candidate(ws) and not await slot_suspended(db, ws):
        return "purgeable"
    return "left"


async def _owner_cleaned_up(db: AsyncSession, ws_id: UUID, *, since: datetime) -> bool:
    """Whether anyone but the purge soft-deleted a memory or a context of the
    workspace at ``since`` or later — the owner getting back within capacity
    themselves while the purge runs.

    One query, two ``EXISTS``: both lead on ``workspace_id``
    (``ix_memories_workspace_id`` / ``ix_contexts_workspace_id``), and a
    workspace over the Free cap holds little. ``deleted_by`` NULL counts as
    not the purge. A stored turn the retention job removed
    (``DELETED_BY_TURN_RETENTION``, #3091) is not the owner cleaning up
    either: that job runs on its own schedule, also during a purge run.
    ``file_objects`` has no ``deleted_by``, so a file deleted by the owner
    alone does not stop the purge.
    """

    def not_by_purge(column: Any) -> Any:
        return or_(column.is_(None), column != CAPACITY_PURGE_ACTOR)

    memory_deleted = (
        select(Memory.id)
        .where(
            Memory.workspace_id == ws_id,
            Memory.deleted_at >= since,
            or_(
                Memory.deleted_by.is_(None),
                Memory.deleted_by.not_in([CAPACITY_PURGE_ACTOR, DELETED_BY_TURN_RETENTION]),
            ),
        )
        .exists()
    )
    context_deleted = (
        select(Context.id)
        .where(
            Context.workspace_id == ws_id,
            Context.deleted_at >= since,
            not_by_purge(Context.deleted_by),
        )
        .exists()
    )
    return bool(await db.scalar(select(or_(memory_deleted, context_deleted))))


async def purge_expired_workspaces(db: AsyncSession, *, now: datetime, email: Any) -> PurgeCounts:
    """Delete the data of every workspace stamped :data:`PURGE_AFTER` ago or more.

    Due on calendar day 30 of the stamp once the final notice went out on an
    earlier calendar day and the first one :data:`MIN_WARNING_DAYS` days ago
    or more (:func:`purge_due`); a workspace past day 30 without that is
    counted as ``awaiting_notice``, logged and left alone. At most
    :data:`PURGE_MAX_WORKSPACES_PER_RUN` workspaces per run, oldest stamp
    first; the rest stay stamped and go on a later run.

    Each workspace row is re-read first, then the lock: a workspace that left
    the candidate set or is within capacity now is un-stamped and left alone
    (the stamp sweep runs before this in the same run, so this is a second
    guard). The purge itself (``ContextService.purge_workspace_data``) asks
    before each context and after every memory chunk whether the row is still
    live and a candidate and whether the owner deleted a memory or a context
    themselves since the purge started (:func:`_owner_cleaned_up`), and stops
    if not (re-subscribe / erasure / the owner's own cleanup / a slot
    suspension mid-run): the stamp is cleared, the audit row says ``aborted``
    with its ``aborted_reason`` (``resubscribed`` / ``erased`` /
    ``owner_cleanup`` / ``slot_suspended``), and no completion mail goes out.

    Before any deletion a ``capacity_purge_started`` audit row (lock start,
    over counts, purge start) is written and committed; if that commit fails
    the workspace is skipped — nothing deleted, counted failed, retried next
    run. The ``capacity_purge`` result row follows the purge.

    Each workspace is purged and audited on its own; a failure of the purge
    or of the commit that clears the stamp and writes the audit row is logged
    and rolled back (contexts already committed stay deleted), the workspace
    stays stamped and is retried next run, and the next workspace proceeds.
    The completion mail is sent once, after that commit — best-effort, with
    no Redis claim: the cleared stamp means the workspace is not selected
    again for this lock. A purge that removed nothing (no context, memory or
    file — typically the retry after a lost audit commit) is un-stamped and
    audited but sends no mail, so the owner never gets a zero-count message.
    After a purge that was not aborted the lock is measured once more; still
    over is logged (``capacity_purge_still_over``), not retried.

    Args:
        db: Session to read and write with; committed by this function.
        now: The sweep's clock (naive UTC).
        email: An ``EmailService``.

    Returns:
        The per-outcome counts of this pass.
    """
    expired = [
        ws for ws in await _stamped_workspaces(db) if _lock_expired(ws.capacity_locked_since, now)
    ]
    awaiting = [
        ws
        for ws in expired
        if not _warned(ws.capacity_purge_final_notice_at, ws.capacity_purge_first_notice_at, now)
    ]
    for ws in awaiting:
        logger.warning(
            "capacity_purge_awaiting_final_notice",
            workspace_id=str(ws.id),
            locked_since=to_utc_iso(ws.capacity_locked_since),
            first_notice_at=to_utc_iso(ws.capacity_purge_first_notice_at),
            final_notice_at=to_utc_iso(ws.capacity_purge_final_notice_at),
        )
    all_due = sorted(
        (ws for ws in expired if ws not in awaiting),
        key=lambda w: (w.capacity_locked_since, str(w.id)),
    )
    # Ids read now, while the rows are loaded: a rollback on an earlier
    # workspace expires every instance, and reading ``ws.id`` after it would
    # lazy-load outside any try (MissingGreenlet on AsyncSession) and end the pass.
    batch = [(ws, ws.id) for ws in all_due[:PURGE_MAX_WORKSPACES_PER_RUN]]
    purged = skipped = failed = aborted = nothing = 0
    for ws, ws_id in batch:
        # Fresh row: a rollback on an earlier workspace expired it, and it may
        # have re-subscribed or been cleaned up since the list was read.
        state = await _workspace_state(db, ws)
        if state != "purgeable":
            if state == "left" and ws.capacity_locked_since is not None:
                _clear_stamp(ws)
                await db.commit()
            skipped += 1
            logger.info(
                "capacity_purge_skipped_not_candidate", workspace_id=str(ws_id), state=state
            )
            continue
        ws_name, since = ws.name, ws.capacity_locked_since
        if since is None or not purge_due(
            since,
            now,
            final_notice_at=ws.capacity_purge_final_notice_at,
            first_notice_at=ws.capacity_purge_first_notice_at,
        ):
            skipped += 1
            continue
        lock = await capacity_lock_state(db, ws)
        if lock is None:
            _clear_stamp(ws)
            await db.commit()
            skipped += 1
            logger.info("capacity_purge_skipped_within_capacity", workspace_id=str(ws_id))
            continue
        contact = await _owner_contact(db, ws)
        last_state = ["purgeable"]
        # Why the purge stopped, if it did: "resubscribed", "erased",
        # "owner_cleanup" or "slot_suspended" (#2918).
        reason: list[str | None] = [None]
        purge_started_at = utcnow()

        async def should_continue(
            ws: Workspace = ws,
            ws_id: UUID = ws_id,
            last_state: list[str] = last_state,
            reason: list[str | None] = reason,
            started: datetime = purge_started_at,
        ) -> bool:
            last_state[0] = await _workspace_state(db, ws)
            if last_state[0] == "gone":
                reason[0] = "erased"
                return False
            if last_state[0] == "left":
                if ws.deleted_at is not None:
                    reason[0] = "erased"
                elif await slot_suspended(db, ws):
                    reason[0] = "slot_suspended"
                else:
                    reason[0] = "resubscribed"
                return False
            if await _owner_cleaned_up(db, ws_id, since=started):
                reason[0] = "owner_cleanup"
                return False
            return True

        try:
            await _commit_purge_intent(
                db,
                ws_id=ws_id,
                user_email=contact[0] if contact else "",
                since=since,
                lock=lock,
                started=purge_started_at,
            )
        except Exception:  # noqa: BLE001 — no durable trace, no deletion
            logger.exception("capacity_purge_intent_failed", workspace_id=str(ws_id))
            await db.rollback()
            failed += 1
            continue
        try:
            report = await ContextService(db).purge_workspace_data(
                ws_id, actor=CAPACITY_PURGE_ACTOR, should_continue=should_continue
            )
        except Exception:  # noqa: BLE001 — one workspace must not stop the sweep
            logger.exception("capacity_purge_failed", workspace_id=str(ws_id))
            await db.rollback()
            failed += 1
            continue
        try:
            await _clear_stamp_and_audit(
                db,
                ws,
                ws_id=ws_id,
                clear=last_state[0] != "gone",
                user_email=contact[0] if contact else "",
                since=since,
                lock=lock,
                report=report,
                aborted_reason=reason[0] if report.aborted else None,
            )
        except Exception:  # noqa: BLE001 — one workspace must not stop the sweep
            logger.exception("capacity_purge_audit_failed", workspace_id=str(ws_id))
            await db.rollback()
            failed += 1
            continue
        if report.aborted:
            aborted += 1
            logger.warning(
                "capacity_purge_aborted",
                workspace_id=str(ws_id),
                aborted_reason=reason[0],
                contexts_deleted=report.contexts_deleted,
                memories_deleted=report.memories_deleted,
            )
            continue
        await _log_if_still_over(db, ws, ws_id=ws_id)
        if not (report.contexts_deleted or report.memories_deleted or report.files_deleted):
            nothing += 1
            logger.info(
                "capacity_purge_nothing_to_delete",
                workspace_id=str(ws_id),
                bytes_released=report.bytes_released,
            )
            continue
        purged += 1
        logger.info(
            "capacity_purge_completed",
            workspace_id=str(ws_id),
            contexts_deleted=report.contexts_deleted,
            memories_deleted=report.memories_deleted,
            files_deleted=report.files_deleted,
            bytes_released=report.bytes_released,
        )
        if contact is None:
            logger.warning("capacity_purge_complete_no_owner_email", workspace_id=str(ws_id))
            continue
        # Best-effort: the outcome is logged under the workspace (the provider's
        # own log carries only a recipient hash), so a lost mail can be alerted on.
        try:
            delivered = await email.send_capacity_purge_complete(
                to_email=contact[0],
                workspace_name=ws_name,
                locale=contact[1],
                purged_at=now,
                contexts_deleted=report.contexts_deleted,
                memories_deleted=report.memories_deleted,
                files_deleted=report.files_deleted,
                cleanup_url=lock.cleanup_url,
            )
        except Exception as exc:  # noqa: BLE001 — the purge is done; the mail is best-effort
            logger.warning(
                "capacity_purge_complete_send_raised",
                workspace_id=str(ws_id),
                error_type=type(exc).__name__,
            )
            continue
        if delivered:
            logger.info("capacity_purge_complete_mail_sent", workspace_id=str(ws_id))
        else:
            logger.warning("capacity_purge_complete_mail_failed", workspace_id=str(ws_id))
    counts = PurgeCounts(
        due=len(expired),
        purged=purged,
        skipped_within=skipped,
        failed=failed,
        aborted=aborted,
        nothing_to_delete=nothing,
        awaiting_notice=len(awaiting),
    )
    logger.info(
        "capacity_purge_pass",
        due=counts.due,
        awaiting_notice=counts.awaiting_notice,
        purged=purged,
        skipped_within=skipped,
        failed=failed,
        aborted=aborted,
        nothing_to_delete=nothing,
    )
    return counts


async def _log_if_still_over(db: AsyncSession, ws: Workspace, *, ws_id: UUID) -> None:
    """Measure the lock once more after a completed purge; warn if still over.

    The purge should leave nothing the lock counts. If it is still on (data
    the purge cannot reach), the next stamp run restarts the clock — this log
    is the alert for it. No second purge here: the next cycle handles it.
    """
    try:
        lock = await capacity_lock_state(db, ws)
    except Exception as exc:  # noqa: BLE001 — diagnostics only; the purge is done
        logger.warning(
            "capacity_purge_recheck_failed", workspace_id=str(ws_id), error_type=type(exc).__name__
        )
        return
    if lock is not None:
        logger.warning(
            "capacity_purge_still_over",
            workspace_id=str(ws_id),
            memory_count=lock.memory_count,
            memory_limit=lock.memory_limit,
            over_memories=lock.over_memories,
            used_bytes=lock.used_bytes,
            storage_limit_bytes=lock.storage_limit_bytes,
            over_bytes=lock.over_bytes,
        )


async def _commit_purge_intent(
    db: AsyncSession,
    *,
    ws_id: UUID,
    user_email: str,
    since: datetime,
    lock: CapacityLock,
    started: datetime,
) -> None:
    """Write and commit the ``capacity_purge_started`` audit row before any
    deletion: if the result row is lost later, the purge still left a trace."""
    db.add(
        AuditLog(
            user_email=user_email,
            user_id=CAPACITY_PURGE_ACTOR,
            action="capacity_purge_started",
            resource=f"workspace:{ws_id}",
            user_metadata={
                "locked_since": since.isoformat(),
                "over_memories": lock.over_memories,
                "over_bytes": lock.over_bytes,
                "purge_started_at": started.isoformat(),
            },
        )
    )
    await db.commit()


async def _clear_stamp_and_audit(
    db: AsyncSession,
    ws: Workspace,
    *,
    ws_id: UUID,
    clear: bool,
    user_email: str,
    since: datetime,
    lock: CapacityLock,
    report: WorkspacePurgeReport,
    aborted_reason: str | None = None,
) -> None:
    """Clear the stamp and its final notice (unless the row is gone) and write
    the purge's audit row; commits."""
    if clear:
        _clear_stamp(ws)
    db.add(
        AuditLog(
            user_email=user_email,
            user_id=CAPACITY_PURGE_ACTOR,
            action="capacity_purge",
            resource=f"workspace:{ws_id}",
            user_metadata={
                "locked_since": since.isoformat(),
                "over_memories": lock.over_memories,
                "over_bytes": lock.over_bytes,
                "contexts_deleted": report.contexts_deleted,
                "contexts_emptied": report.contexts_emptied,
                "memories_deleted": report.memories_deleted,
                "files_deleted": report.files_deleted,
                "bytes_released": report.bytes_released,
                "aborted": report.aborted,
                "aborted_reason": aborted_reason,
            },
        )
    )
    await db.commit()


@dataclass(frozen=True)
class SweepCounts:
    """One daily run: the stamp pass always; notices / purge ``None`` when flagged off."""

    stamp: StampCounts
    notices: NoticeCounts | None
    purge: PurgeCounts | None


#: ``EMAIL_PROVIDER`` values that actually deliver mail. The default
#: ``logging`` stub reports every send as delivered without sending anything.
REAL_MAIL_PROVIDERS: frozenset[str] = frozenset({"resend"})


def mail_provider_configured(settings: Any) -> bool:
    """Whether ``settings.email_provider`` delivers mail to a human.

    Fail closed: only the providers in :data:`REAL_MAIL_PROVIDERS` count, so a
    provider added later gates the notices and the purge until listed here.
    """
    return settings.email_provider in REAL_MAIL_PROVIDERS


async def run_capacity_purge_sweep(db: AsyncSession, *, now: datetime) -> SweepCounts:
    """Stamp, then notify, then purge — each later stage behind its flag.

    ``CAPACITY_PURGE_NOTICE_ENABLED`` gates the countdown mails and
    ``CAPACITY_PURGE_ENABLED`` the deletion; stamping always runs, so the clock
    is correct the day either flag is turned on.

    Both later stages also need a mail provider that really delivers
    (:func:`mail_provider_configured`). With the default logging stub every
    "send" succeeds, so the final notice would be recorded and the purge would
    follow without anyone having been warned: the run logs
    ``capacity_purge_no_mail_provider`` once and skips both stages.
    """
    from config.settings import get_settings
    from db.redis import get_redis_client
    from services.email_service import get_email_service

    settings = get_settings()
    stamp = await stamp_capacity_locks(db, now=now)
    notice_on = bool(settings.capacity_purge_notice_enabled)
    purge_on = bool(settings.capacity_purge_enabled)
    if (notice_on or purge_on) and not mail_provider_configured(settings):
        logger.warning(
            "capacity_purge_no_mail_provider",
            email_provider=str(settings.email_provider),
            notice_enabled=notice_on,
            purge_enabled=purge_on,
        )
        return SweepCounts(stamp=stamp, notices=None, purge=None)
    notices = None
    if notice_on:
        notices = await send_due_purge_notices(
            db, now=now, redis=get_redis_client(), email=get_email_service()
        )
    purge = None
    if purge_on:
        purge = await purge_expired_workspaces(db, now=now, email=get_email_service())
    return SweepCounts(stamp=stamp, notices=notices, purge=purge)
