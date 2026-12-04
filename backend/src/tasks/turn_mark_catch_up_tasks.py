"""Daily catch-up of the user-fact mark for stored conversation turns (#3098).

Runs ``tasks.user_fact_backfill.run_turn_mark_catch_up`` once a day at 02:30
UTC: after the UTC day's mark counters reset and an hour before the 03:30
retention of stored turns, which keeps a turn the mark has not judged yet up
to ``TURN_UNJUDGED_HOLD_DAYS`` past its period so that this job gets to it
first. It judges on the bulk cap (``USER_FACT_MARK_MAX_BULK_CALLS_PER_DAY``,
shared with the backfill command). Off with ``TURN_MARK_CATCH_UP_ENABLED=false``,
and it does nothing while the deployment does not run the mark
(``USER_FACT_MARK_MODE`` not ``llm``, or a vector store other than Qdrant).
Leader-only like every scheduled job and single-flight across processes; a
contended tick skips.
"""

from __future__ import annotations

from dataclasses import asdict

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from config.settings import get_settings
from db.base import get_db
from tasks.job_runs import JobResult, job_failed
from tasks.single_flight import single_flight
from tasks.user_fact_backfill import run_turn_mark_catch_up
from utils.datetime import utcnow
from utils.logger import get_logger

logger = get_logger(__name__)

_LOCK_KEY = "turn_mark_catch_up"
CATCH_UP_HOUR_UTC = 2
CATCH_UP_MINUTE_UTC = 30


async def turn_mark_catch_up() -> JobResult:
    """The scheduled job. Returns the run's integer counts."""
    from services import user_fact_mark

    try:
        if not get_settings().turn_mark_catch_up_enabled:
            logger.info("turn_mark_catch_up_skipped", reason="disabled")
            return {"skipped": 1}
        if not user_fact_mark.mark_enabled():
            logger.info("turn_mark_catch_up_skipped", reason="mark_off")
            return {"skipped": 1}
        async with single_flight(_LOCK_KEY) as acquired:
            if not acquired:
                logger.info("turn_mark_catch_up_skipped", reason="single_flight")
                return {"skipped": 1}
            async for db in get_db():
                result = await run_turn_mark_catch_up(db, now=utcnow())
                return asdict(result)
    except Exception as exc:
        logger.exception("turn_mark_catch_up_failed")
        return job_failed(exc)
    return None


def schedule_turn_mark_catch_up_tasks(scheduler: AsyncIOScheduler) -> None:
    """Register the daily catch-up of the mark for stored turns (02:30 UTC).

    Args:
        scheduler: The shared APScheduler instance.
    """
    scheduler.add_job(
        turn_mark_catch_up,
        trigger=CronTrigger(hour=CATCH_UP_HOUR_UTC, minute=CATCH_UP_MINUTE_UTC, timezone="UTC"),
        id="turn_mark_catch_up",
        name="Catch-up of the user-fact mark for stored turns (#3098)",
        replace_existing=True,
    )
    logger.info("scheduled_turn_mark_catch_up_tasks", cron_utc="02:30")
