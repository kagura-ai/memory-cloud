"""Daily retention purge of ``audit_logs`` (#3166).

Off by default: ``AUDIT_LOG_RETENTION_DAYS=0`` keeps every row, as earlier
releases did. A value of 90 or more makes this job delete rows older than that
many days, once a day at 05:25 UTC (after the 05:10 operation history purge),
leader-only like every scheduled job and single-flight across processes.

**Keep-list.** Some code reads ``audit_logs`` rows back as state, not as a log:
the erasure re-run and the pseudonym re-key find an erasure by its own row, the
erasure rebuilds a subject's former addresses from the e-mail sync rows, the
``transfer_context_creator`` repair pass finds what an earlier run moved, and
``delegated_credentials --mark`` finds which keys an owner provisioned. Those
actions (``AUDIT_PURGE_KEPT_ACTIONS``) are never purged;
``tests/tasks/test_audit_log_purge_keep_list.py`` walks ``backend/src`` and
fails on a new reader of an action that is neither kept nor exempt (a
display-only read, or one bound to the rows it reads).
The rows of an erased account are never purged either, whatever their action:
its own rows (its pseudonym in ``user_id``) and rows about it
(``user:<pseudonym>`` in ``resource``). An erasure re-run starts the account's
tenure at its first audit row (``erasure_details._first_activity``); without
it a younger mention of the account's address would be left raw. The account's
own rows hold pseudonyms and no IP address or user agent; a row about it that
another actor (an admin) wrote keeps that actor's address, IP address and user
agent, and is kept with the rest.
So are the rows that still carry an erased account's id (in ``user_id`` or as
``user:<id>``): an erasure interrupted after its Postgres commit and before its
audit-log step (v0.124.x or before, #2287) left the id on the account's rows,
and ``reprocess_erasures`` starts the tenure at the first of them before it
pseudonymizes them. Each run finds those ids as the re-run does: a value of
those columns whose erasure pseudonym is one an erasure request stands for
(``erased_account_ids``, one read of the distinct values older than the
cut-off). An account re-created under such an id keeps its older rows too.

``AUDIT_RETENTION_PURGES_SUSPENDED`` holds the job (it skips its runs).
``python -m src.cli.audit_log_purge --dry-run`` counts what it would delete.

Deletes in batches selected by id with ``SKIP LOCKED`` (a row an erasure is
rewriting waits for the next day) and committed one by one, until nothing
older is left or the time budget is spent. Each batch's select starts after the
last id the run selected, so the run reads the table once: kept rows are not
read again by every batch. Each batch is idempotent, so a rerun or an
interrupted run is harmless.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import ColumnElement, String, and_, any_, bindparam, delete, func, select, union
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from config.retention import AUDIT_LOG_MIN_RETENTION_DAYS
from config.settings import get_settings
from db.base import get_db
from models.auth import AuditLog
from services.erasure_details import (
    EMAIL_SYNC_ACTION,
    ERASURE_WRITER_ACTIONS,
    USER_RESOURCE_PREFIX,
    erasure_pseudonym,
    erasure_request_pseudonyms,
)
from tasks.job_runs import JobResult, job_failed
from tasks.single_flight import single_flight
from utils.hashing import SHA256_HEX_PATTERN
from utils.logger import get_logger

logger = get_logger(__name__)

# The actions code reads back as state; never purged (see the module docstring).
AUDIT_PURGE_KEPT_ACTIONS: tuple[str, ...] = (
    # the erasure's and the re-run's own rows: the re-run, the re-key
    *ERASURE_WRITER_ACTIONS,
    # the chain of a subject's former addresses, which the erasure rebuilds
    EMAIL_SYNC_ACTION,
    # ``cli.transfer_context_creator``'s repair pass (``_previously_transferred``)
    "context_creator_transferred",
    # ``cli.delegated_credentials --mark`` (``db.key_issuer_backfill``)
    "member_api_key_provisioned",
)

# ``resource`` of a row about an erased account (``erasure_pseudonym`` is 64 hex).
ERASED_ACCOUNT_RESOURCE_PATTERN = "^user:" + SHA256_HEX_PATTERN.removeprefix("^")

PURGE_BATCH_SIZE = 5_000
# Wall-clock budget of one run; the rest waits for the next day.
PURGE_TIME_BUDGET_SECONDS = 600.0
PURGE_HOUR_UTC = 5
PURGE_MINUTE_UTC = 25
_LOCK_KEY = "audit_log_purge"


def audit_log_cutoff(now: datetime, days: int) -> datetime:
    """The purge's cut-off: ``days`` before ``now``, naive UTC as
    ``audit_logs.created_at``.

    Args:
        now: Current time, aware (any zone) or naive UTC.
        days: The retention.

    Returns:
        Rows created before it are older than the retention.
    """
    at = now.astimezone(UTC).replace(tzinfo=None) if now.tzinfo is not None else now
    return at - timedelta(days=days)


def _check_days(days: int) -> None:
    if days < AUDIT_LOG_MIN_RETENTION_DAYS:
        raise ValueError(
            f"audit_logs retention must be at least {AUDIT_LOG_MIN_RETENTION_DAYS} days"
        )


def erased_account_row() -> ColumnElement[bool]:
    """A row of an erased account: its own (pseudonym ``user_id``) or about it
    (``user:<pseudonym>`` resource). Kept by the purge (module docstring)."""
    return AuditLog.user_id.regexp_match(SHA256_HEX_PATTERN) | AuditLog.resource.regexp_match(
        ERASED_ACCOUNT_RESOURCE_PATTERN
    )


async def erased_account_ids(db: AsyncSession, cutoff: datetime) -> list[str]:
    """The erased accounts' ids that rows older than ``cutoff`` still carry
    in ``user_id`` or as ``user:<id>`` (module docstring).

    Found as ``reprocess_erasures`` finds them (``_audit_subs``): a value
    whose erasure pseudonym is one an erasure request stands for
    (``erasure_request_pseudonyms``: a finalized erasure, one that failed
    after its Postgres step, the sweep's note rows, one running after that
    step). A value with the pseudonym's shape is kept by
    ``erased_account_row`` already and is not hashed.

    Args:
        db: Async session.
        cutoff: The purge's cut-off; younger rows are not read.

    Returns:
        The ids, sorted; empty when no erasure ran.
    """
    erased = set((await erasure_request_pseudonyms(db)).values())
    if not erased:
        return []
    older = AuditLog.created_at < cutoff
    named = func.substr(AuditLog.resource, len(USER_RESOURCE_PREFIX) + 1)
    values = union(
        select(AuditLog.user_id.label("value")).where(older),
        select(named.label("value")).where(
            older, AuditLog.resource.startswith(USER_RESOURCE_PREFIX, autoescape=True)
        ),
    ).subquery()
    rows = await db.stream(
        select(values.c.value).where(~values.c.value.regexp_match(SHA256_HEX_PATTERN)),
        execution_options={"yield_per": 1000},
    )
    found = {value async for (value,) in rows if erasure_pseudonym(value) in erased}
    return sorted(found)


def _carries_any(ids: Sequence[str]) -> ColumnElement[bool]:
    """A row with one of ``ids`` in ``user_id`` or as ``user:<id>``."""
    resources = [f"{USER_RESOURCE_PREFIX}{value}" for value in ids]
    return (AuditLog.user_id == any_(bindparam("erased_ids", list(ids), ARRAY(String)))) | (
        AuditLog.resource == any_(bindparam("erased_resources", resources, ARRAY(String)))
    )


def _purgeable(cutoff: datetime, erased_ids: Sequence[str]) -> tuple[ColumnElement[bool], ...]:
    kept = erased_account_row()
    if erased_ids:
        kept = kept | _carries_any(erased_ids)
    return (
        AuditLog.created_at < cutoff,
        AuditLog.action.not_in(AUDIT_PURGE_KEPT_ACTIONS),
        ~kept,
    )


@dataclass(frozen=True)
class AuditLogPurgePlan:
    """What a purge at ``cutoff`` would delete and keep, per action; counts only.

    ``kept``: the rows older than the cut-off the purge leaves, the keep-list
    actions and the rows of erased accounts (also those that still carry
    the account id).
    """

    cutoff: datetime
    purgeable: dict[str, int]
    kept: dict[str, int]


async def audit_log_purge_plan(
    db: AsyncSession, now: datetime | None = None, *, days: int
) -> AuditLogPurgePlan:
    """Count the rows older than ``days`` per action; deletes nothing.

    Args:
        db: Async session.
        now: Current time (defaults to now). Tests pin it.
        days: The retention to count against.

    Returns:
        The rows a purge would delete and the keep-list rows it would leave.
    """
    _check_days(days)
    cutoff = audit_log_cutoff(now or datetime.now(UTC), days)
    purge = and_(*_purgeable(cutoff, await erased_account_ids(db, cutoff))).label("purge")
    rows = await db.execute(
        select(AuditLog.action, purge, func.count())
        .where(AuditLog.created_at < cutoff)
        .group_by(AuditLog.action, purge)
        .order_by(AuditLog.action)
    )
    purgeable: dict[str, int] = {}
    kept: dict[str, int] = {}
    for action, purged, count in rows.all():
        bucket = purgeable if purged else kept
        bucket[action] = bucket.get(action, 0) + int(count)
    return AuditLogPurgePlan(cutoff, purgeable, kept)


async def purge_audit_logs(
    db: AsyncSession,
    now: datetime | None = None,
    *,
    days: int,
    batch_size: int = PURGE_BATCH_SIZE,
    time_budget_seconds: float = PURGE_TIME_BUDGET_SECONDS,
) -> dict[str, int]:
    """Delete rows older than ``days`` in batches, committing after each.

    Each batch is selected by id (oldest first, ``SKIP LOCKED``) and then
    deleted by id, the shape of the sync prune: a limited locking subquery
    inside ``IN`` can be evaluated more than once. Each select starts after
    the last id the run selected (keyset): the rows it kept, or skipped
    because another transaction held them, are not read again in this run;
    a skipped row is the next day's.

    Args:
        db: Async session.
        now: Current time (defaults to now). Tests pin it.
        days: The retention, at least ``AUDIT_LOG_MIN_RETENTION_DAYS``.
        batch_size: Rows per DELETE statement.
        time_budget_seconds: Stop starting new batches after this long.

    Returns:
        ``deleted`` rows, ``batches`` that deleted something, and
        ``budget_exhausted`` (1 when the run stopped at its budget).

    Raises:
        ValueError: ``days`` is below the minimum.
    """
    _check_days(days)
    cutoff = audit_log_cutoff(now or datetime.now(UTC), days)
    started = time.monotonic()
    purgeable = _purgeable(cutoff, await erased_account_ids(db, cutoff))
    deleted = batches = budget_exhausted = last_id = 0
    while True:
        ids = list(
            await db.scalars(
                select(AuditLog.id)
                .where(*purgeable, AuditLog.id > bindparam("last_id", last_id))
                .order_by(AuditLog.id)
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
        )
        if ids:
            await db.execute(
                delete(AuditLog)
                .where(AuditLog.id.in_(ids))
                .execution_options(synchronize_session=False)
            )
        await db.commit()
        if not ids:
            break
        last_id = ids[-1]
        deleted += len(ids)
        batches += 1
        if len(ids) < batch_size:
            break
        if time.monotonic() - started >= time_budget_seconds:
            budget_exhausted = 1
            break
    counts = {"deleted": deleted, "batches": batches, "budget_exhausted": budget_exhausted}
    logger.info("audit_log_purged", retention_days=days, **counts)
    return counts


async def purge_audit_logs_task() -> JobResult:
    """APScheduler entry point: owns its session, one process at a time.

    Skips while ``AUDIT_LOG_RETENTION_DAYS`` is 0 (keep every row) or
    ``AUDIT_RETENTION_PURGES_SUSPENDED`` is on.
    """
    settings = get_settings()
    days = settings.audit_log_retention_days
    if days == 0:
        logger.debug("audit_log_purge_skipped", reason="retention_off")
        return {"skipped": 1}
    if settings.audit_retention_purges_suspended:
        logger.info("audit_log_purge_skipped", reason="suspended")
        return {"skipped": 1}
    async with single_flight(_LOCK_KEY) as acquired:
        if not acquired:
            logger.info("audit_log_purge_skipped", reason="single_flight")
            return {"skipped": 1}
        async for db in get_db():
            try:
                counts = await purge_audit_logs(db, days=days)
            except Exception as exc:
                logger.exception("audit_log_purge_failed")
                await db.rollback()
                return job_failed(exc)
            return counts
    return None


def schedule_audit_log_tasks(scheduler: AsyncIOScheduler) -> None:
    """Register the daily ``audit_logs`` retention purge (05:25 UTC).

    Registered whatever ``AUDIT_LOG_RETENTION_DAYS`` is: a run with retention
    0 returns at once, and a change of the setting needs only a restart.

    Args:
        scheduler: The shared APScheduler instance.
    """
    scheduler.add_job(
        purge_audit_logs_task,
        trigger=CronTrigger(hour=PURGE_HOUR_UTC, minute=PURGE_MINUTE_UTC, timezone="UTC"),
        id="purge_audit_logs",
        name="Purge audit_logs rows past AUDIT_LOG_RETENTION_DAYS (#3166)",
        replace_existing=True,
    )
    logger.info("scheduled_audit_log_purge", cron_utc="05:25")
