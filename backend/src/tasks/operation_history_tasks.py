"""Daily purge of expired workspace operation history (#2739).

Every entitled workspace keeps its history for the base number of days
(``OPERATION_HISTORY_RETENTION_DAYS``, default 90, #3166) plus its
``history_retention_days`` add-on. The read API already hides older rows; this
job deletes them. A row whose workspace row no longer exists uses the base.
A downgraded workspace's rows expire the same way, nothing else deletes them.
``AUDIT_RETENTION_PURGES_SUSPENDED`` holds the job (#3166): it skips its runs
and deletes nothing.

Runs once a day at 05:10 UTC (after the 04:xx jobs; nothing else is scheduled
in that hour), leader-only like every scheduled job and single-flight across
processes. Deletes in bounded batches, committing each, until nothing expired
is left or the time budget is spent; the next day continues. Each batch is
idempotent, so a rerun or an interrupted run is harmless.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from uuid import UUID

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import ColumnElement, DateTime, Join, Select, delete, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.retention import (
    OPERATION_HISTORY_MAX_RETENTION_BONUS_DAYS,
    operation_history_base_days,
)
from config.settings import get_settings
from db.base import get_db
from models.auth import Workspace
from models.operation_history import OperationHistory as Event
from tasks.job_runs import JobResult, job_failed
from tasks.single_flight import single_flight
from utils.logger import get_logger

logger = get_logger(__name__)

PURGE_BATCH_SIZE = 5_000
# Wall-clock budget of one run; the rest waits for the next day.
PURGE_TIME_BUDGET_SECONDS = 600.0
PURGE_HOUR_UTC = 5
PURGE_MINUTE_UTC = 10
_LOCK_KEY = "operation_history_purge"


def _expired(now: datetime, base_days: int) -> tuple[ColumnElement[bool], ...]:
    """The rows older than their workspace's retention, for a ``SELECT`` over
    the history outer-joined to ``workspaces``.

    Mirrors ``config.retention.operation_history_retention_days`` in SQL: the
    base plus the add-on bonus, clamped to ``[0, max]``; no workspace row means
    no bonus. The first predicate (older than the base) holds for every expired
    row and lets the scan skip recent rows without the join.
    """
    at = literal(now, DateTime(timezone=True))
    bonus = func.least(
        func.greatest(func.coalesce(Workspace.addon_history_retention_days_bonus, 0), 0),
        OPERATION_HISTORY_MAX_RETENTION_BONUS_DAYS,
    )
    return (
        Event.occurred_at < at - func.make_interval(0, 0, 0, base_days),
        Event.occurred_at < at - func.make_interval(0, 0, 0, base_days + bonus),
    )


def _with_workspaces() -> Join:
    return Event.__table__.outerjoin(Workspace, Workspace.id == Event.workspace_id)


def _expired_batch(now: datetime, batch_size: int, base_days: int) -> Select[UUID]:
    """Ids of at most ``batch_size`` rows older than their workspace's retention."""
    return (
        select(Event.id)
        .select_from(_with_workspaces())
        .where(*_expired(now, base_days))
        .limit(batch_size)
    )


async def count_expired_operation_history(
    db: AsyncSession, now: datetime | None = None, *, base_days: int | None = None
) -> dict[str, int]:
    """Rows the purge would delete, per operation; deletes nothing (#3166).

    The dry run of ``cli.audit_log_purge --trail operation_history``: what a
    base of ``base_days`` (default: the setting) would remove, add-on bonuses
    included.

    Args:
        db: Async session.
        now: Current time (aware UTC; defaults to now).
        base_days: The base retention to count against.

    Returns:
        ``{operation: rows}``, operations with no expired row left out.
    """
    now = now or datetime.now(UTC)
    base = operation_history_base_days() if base_days is None else base_days
    rows = await db.execute(
        select(Event.operation, func.count())
        .select_from(_with_workspaces())
        .where(*_expired(now, base))
        .group_by(Event.operation)
        .order_by(Event.operation)
    )
    return {operation: int(count) for operation, count in rows.all()}


async def purge_operation_history(
    db: AsyncSession,
    now: datetime | None = None,
    *,
    base_days: int | None = None,
    batch_size: int = PURGE_BATCH_SIZE,
    time_budget_seconds: float = PURGE_TIME_BUDGET_SECONDS,
) -> dict[str, int]:
    """Delete expired history rows in batches, committing after each.

    Args:
        db: Async session.
        now: Current time (aware UTC; defaults to now). Tests pin it.
        base_days: The base retention; ``None`` reads the setting once for
            the whole run.
        batch_size: Rows per DELETE statement.
        time_budget_seconds: Stop starting new batches after this long.

    Returns:
        ``deleted`` rows, ``batches`` that deleted something, and
        ``budget_exhausted`` (1 when the run stopped at its budget).
    """
    now = now or datetime.now(UTC)
    base = operation_history_base_days() if base_days is None else base_days
    started = time.monotonic()
    deleted = batches = budget_exhausted = 0
    while True:
        result = await db.execute(
            delete(Event)
            .where(Event.id.in_(_expired_batch(now, batch_size, base).scalar_subquery()))
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        count = int(getattr(result, "rowcount", 0) or 0)
        if count == 0:
            break
        deleted += count
        batches += 1
        if count < batch_size:
            break
        if time.monotonic() - started >= time_budget_seconds:
            budget_exhausted = 1
            break
    counts = {"deleted": deleted, "batches": batches, "budget_exhausted": budget_exhausted}
    logger.info("operation_history_purged", **counts)
    return counts


async def purge_operation_history_task() -> JobResult:
    """APScheduler entry point: owns its session, one process at a time.

    Skips while ``AUDIT_RETENTION_PURGES_SUSPENDED`` is on (#3166).
    """
    if get_settings().audit_retention_purges_suspended:
        logger.info("operation_history_purge_skipped", reason="suspended")
        return {"skipped": 1}
    async with single_flight(_LOCK_KEY) as acquired:
        if not acquired:
            logger.info("operation_history_purge_skipped", reason="single_flight")
            return {"skipped": 1}
        async for db in get_db():
            try:
                counts = await purge_operation_history(db)
            except Exception as exc:
                logger.exception("operation_history_purge_failed")
                await db.rollback()
                return job_failed(exc)
            return counts
    return None


def schedule_operation_history_tasks(scheduler: AsyncIOScheduler) -> None:
    """Register the daily expired-history purge (05:10 UTC).

    Args:
        scheduler: The shared APScheduler instance.
    """
    scheduler.add_job(
        purge_operation_history_task,
        trigger=CronTrigger(hour=PURGE_HOUR_UTC, minute=PURGE_MINUTE_UTC, timezone="UTC"),
        id="purge_operation_history",
        name="Purge expired operation history (#2739)",
        replace_existing=True,
    )
    logger.info("scheduled_operation_history_purge", cron_utc="05:10")
