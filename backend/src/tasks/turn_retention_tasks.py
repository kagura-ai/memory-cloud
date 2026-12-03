"""Daily retention of stored conversation turns (#3091).

Runs ``services.turn_retention.run_turn_retention`` once a day at 03:30 UTC,
before the 04:00 tombstone cleanup (which erases this job's tombstones after
``TURN_TOMBSTONE_GRACE_DAYS``) and the 04:30 orphan vector sweep. Outside
Sleep: it also covers contexts Sleep never visits. Off with
``TURN_RETENTION_SWEEP_ENABLED=false``, which also pauses turn storage
(``services.turn_store.deployment_enabled``). Leader-only like every
scheduled job and single-flight across processes; a contended tick skips.
"""

from __future__ import annotations

from dataclasses import asdict

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from config.settings import get_settings
from db.base import get_db
from services.turn_retention import run_turn_retention
from tasks.job_runs import JobResult, job_failed
from tasks.single_flight import single_flight
from utils.datetime import utcnow
from utils.logger import get_logger

logger = get_logger(__name__)

_LOCK_KEY = "turn_retention_sweep"
SWEEP_HOUR_UTC = 3
SWEEP_MINUTE_UTC = 30


async def turn_retention_sweep() -> JobResult:
    """The scheduled job. Returns the run's integer counts."""
    try:
        if not get_settings().turn_retention_sweep_enabled:
            logger.info("turn_retention_sweep_skipped", reason="disabled")
            return {"skipped": 1}
        async with single_flight(_LOCK_KEY) as acquired:
            if not acquired:
                logger.info("turn_retention_sweep_skipped", reason="single_flight")
                return {"skipped": 1}
            async for db in get_db():
                result = await run_turn_retention(db, now=utcnow())
                return asdict(result)
    except Exception as exc:
        logger.exception("turn_retention_sweep_failed")
        return job_failed(exc)
    return None


def schedule_turn_retention_tasks(scheduler: AsyncIOScheduler) -> None:
    """Register the daily retention of stored turns (03:30 UTC).

    Args:
        scheduler: The shared APScheduler instance.
    """
    scheduler.add_job(
        turn_retention_sweep,
        trigger=CronTrigger(hour=SWEEP_HOUR_UTC, minute=SWEEP_MINUTE_UTC, timezone="UTC"),
        id="turn_retention_sweep",
        name="Retention of stored conversation turns (#3091)",
        replace_existing=True,
    )
    logger.info("scheduled_turn_retention_tasks", cron_utc="03:30")
