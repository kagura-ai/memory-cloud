"""Count or run the retention purge of an audit trail now (#3166).

Runs where the API runs (same env: DATABASE_URL and the retention settings),
e.g. inside the API container, from ``backend/``::

    python -m src.cli.audit_log_purge --dry-run                 # audit_logs: rows the purge would delete, per action
    python -m src.cli.audit_log_purge --dry-run --days 365      # what AUDIT_LOG_RETENTION_DAYS=365 would delete
    python -m src.cli.audit_log_purge                           # run the audit_logs purge once now
    python -m src.cli.audit_log_purge --trail operation_history --dry-run --days 30

``--dry-run`` counts the rows older than the retention (``--days``, else the
setting: ``AUDIT_LOG_RETENTION_DAYS`` or ``OPERATION_HISTORY_RETENTION_DAYS``)
per action or operation and deletes nothing; it prints action and operation
names and counts only. The ``audit_logs`` keep-list (rows code reads back as
state, and the rows of erased accounts) is counted apart and never deleted. Before lowering a retention, export
the rows below the new cut-off, then lower the setting: the next daily run
deletes them.

Without ``--dry-run`` the command runs one purge now, with the configured
retention and the job's code (``tasks.audit_log_tasks`` /
``tasks.operation_history_tasks``): nothing while
``AUDIT_RETENTION_PURGES_SUSPENDED`` is on, or for ``audit_logs`` while
``AUDIT_LOG_RETENTION_DAYS`` is 0. It may run beside the daily job: a row is
deleted once (the ``audit_logs`` purge skips rows the other run holds, the
operation history purge waits for them).

Exit codes: 0 done (or a dry run, or nothing to do) · 1 error · 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).parent.parent))

from cli._oneshot import add_log_level_argument, configure_logging  # noqa: E402
from config.retention import (  # noqa: E402
    AUDIT_LOG_MIN_RETENTION_DAYS,
    AUDIT_TRAIL_MAX_RETENTION_DAYS,
    OPERATION_HISTORY_MIN_RETENTION_DAYS,
)
from db.base import get_db  # noqa: E402
from utils.datetime import to_utc_iso  # noqa: E402

AUDIT_LOGS = "audit_logs"
OPERATION_HISTORY = "operation_history"
_MINIMUM = {
    AUDIT_LOGS: AUDIT_LOG_MIN_RETENTION_DAYS,
    OPERATION_HISTORY: OPERATION_HISTORY_MIN_RETENTION_DAYS,
}


def _now() -> datetime:
    return datetime.now(UTC)


def _print_counts(title: str, counts: dict[str, int], *, suffix: str = "") -> None:
    print(title)
    for name, count in sorted(counts.items()):
        print(f"  {name}  {count}{suffix}")


async def _dry_run(db: AsyncSession, args: argparse.Namespace, days: int) -> None:
    if args.trail == AUDIT_LOGS:
        from tasks.audit_log_tasks import audit_log_purge_plan

        plan = await audit_log_purge_plan(db, _now(), days=days)
        _print_counts(
            f"audit_logs rows older than {days} days (before {to_utc_iso(plan.cutoff)}):",
            plan.purgeable,
        )
        if plan.kept:
            _print_counts(
                "kept whatever their age (keep-list actions, rows of erased accounts):",
                plan.kept,
                suffix="  (kept)",
            )
        print(f"would delete {sum(plan.purgeable.values())} row(s)")
    else:
        from tasks.operation_history_tasks import count_expired_operation_history

        counts = await count_expired_operation_history(db, _now(), base_days=days)
        _print_counts(
            f"operation history rows older than {days} days plus their workspace's add-on:",
            counts,
        )
        print(f"would delete {sum(counts.values())} row(s)")
    print("dry run — nothing was deleted")


async def _purge(db: AsyncSession, args: argparse.Namespace, days: int) -> dict[str, int]:
    if args.trail == AUDIT_LOGS:
        from tasks.audit_log_tasks import purge_audit_logs

        return await purge_audit_logs(db, _now(), days=days)
    from tasks.operation_history_tasks import purge_operation_history

    return await purge_operation_history(db, _now(), base_days=days)


def _usage(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 2


async def run(args: argparse.Namespace) -> int:
    """The command; returns the exit code."""
    from cli._env_guard import require_settings

    configure_logging(args.log_level)
    if args.days is not None and not args.dry_run:
        return _usage("--days only describes a dry run; the purge uses the setting")
    if args.days is not None and not (
        _MINIMUM[args.trail] <= args.days <= AUDIT_TRAIL_MAX_RETENTION_DAYS
    ):
        return _usage(
            f"--days for {args.trail} must be {_MINIMUM[args.trail]} to "
            f"{AUDIT_TRAIL_MAX_RETENTION_DAYS}"
        )
    settings = require_settings()
    configured = (
        settings.audit_log_retention_days
        if args.trail == AUDIT_LOGS
        else settings.operation_history_retention_days
    )
    days = args.days if args.days is not None else configured
    if days == 0:
        print(
            "AUDIT_LOG_RETENTION_DAYS is 0: audit_logs rows are kept and nothing is purged."
            + (" Pass --days N to count what a setting of N would delete." if args.dry_run else "")
        )
        return 0
    if not args.dry_run and settings.audit_retention_purges_suspended:
        print("AUDIT_RETENTION_PURGES_SUSPENDED is on: purges are held, nothing was deleted")
        return 0
    try:
        async for db in get_db():
            if args.dry_run:
                await _dry_run(db, args, days)
            else:
                counts = await _purge(db, args, days)
                print(" ".join(f"{name}={count}" for name, count in counts.items()))
    except Exception as exc:  # noqa: BLE001 - CLI boundary: report and exit non-zero
        print(f"error: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    """The command line."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--trail",
        choices=(AUDIT_LOGS, OPERATION_HISTORY),
        default=AUDIT_LOGS,
        help="the trail to count or purge (default audit_logs)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="count the rows older than the retention per action or operation; delete nothing",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="with --dry-run: count against this retention instead of the setting",
    )
    add_log_level_argument(parser)
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(asyncio.run(run(parse())))
