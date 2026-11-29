"""Advance the transaction counter above the stored usage export order (#3059).

After a logical restore (``pg_dump`` / ``pg_restore``) the new cluster's
transaction counter is below the ``txid`` values stored in
``public_mcp_usage_events`` and in the purge mark: new usage events would
sort before rows already exported, and a consumer's cursor would never return
them. This command consumes transaction ids (one short committed transaction
each, in server-side batches) until the next transaction id is above the
largest stored one. It changes no row and no cursor; it is idempotent (nothing
to do once the counter is above). The API logs
``public_mcp_usage_txid_order_behind`` at startup while it is needed.

Run it right after the restore, before the API starts (events recorded while
the counter is still below are never delivered to an existing cursor). Runs
where the API runs (same env: DATABASE_URL), e.g. inside the API container,
from ``backend/``::

    python -m src.cli.public_mcp_usage_txid_catch_up --dry-run   # how many ids
    python -m src.cli.public_mcp_usage_txid_catch_up             # consume them

``--max-ids`` (default 50,000,000) is the run's hard bound: a larger need is
refused before anything is consumed, so a corrupt stored value cannot make the
run go on for days. ``--batch-size`` (default 10,000) ids per server-side
batch; one progress line per batch.

Exit codes: 0 done or nothing to do (or a dry run) · 1 error, refused, or the
bound was reached before the counter was above · 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from cli._oneshot import add_log_level_argument, configure_logging  # noqa: E402
from services.public_mcp_usage_txid import (  # noqa: E402
    CATCH_UP_DEFAULT_BATCH,
    CATCH_UP_DEFAULT_MAX_IDS,
    CATCH_UP_MAX_BATCH,
    CatchUpProgress,
    CatchUpRefusedError,
    CatchUpResult,
    catch_up_usage_txid_order,
    validate_catch_up_bounds,
)


def _print_progress(step: CatchUpProgress) -> None:
    print(f"consumed {step.consumed} transaction ids, {step.remaining} to go", flush=True)


def _print_result(result: CatchUpResult) -> None:
    before = result.before
    if not before.behind:
        print("nothing to do: the next transaction id is above every stored usage position")
        return
    if result.dry_run:
        print(f"would consume {before.ids_to_consume} transaction ids")
        print("dry run — run without --dry-run to consume them")
        return
    if result.done:
        print(f"done: consumed {result.consumed} transaction ids")
    else:
        print(
            f"stopped at the bound: consumed {result.consumed} transaction ids, "
            f"{result.after.ids_to_consume} still to go (run again, or raise --max-ids)"
        )


async def run(args: argparse.Namespace) -> int:
    """The command; returns the exit code."""
    from cli._env_guard import require_settings

    configure_logging(args.log_level)
    try:
        validate_catch_up_bounds(batch_size=args.batch_size, max_ids=args.max_ids)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    require_settings()

    from db.base import _get_engine

    engine = _get_engine()
    try:
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            result = await catch_up_usage_txid_order(
                conn,
                batch_size=args.batch_size,
                max_ids=args.max_ids,
                dry_run=args.dry_run,
                progress=_print_progress,
            )
    except CatchUpRefusedError as exc:
        print(f"refused: {exc}; nothing was consumed (check the stored values, or raise --max-ids)")
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI boundary: report and exit non-zero
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    _print_result(result)
    return 0 if result.done or result.dry_run else 1


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    """The command line."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print how many ids it would consume"
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=CATCH_UP_DEFAULT_BATCH,
        help=f"ids per server-side batch (1..{CATCH_UP_MAX_BATCH}, default "
        f"{CATCH_UP_DEFAULT_BATCH})",
    )
    parser.add_argument(
        "--max-ids",
        type=int,
        default=CATCH_UP_DEFAULT_MAX_IDS,
        help=f"hard bound of the run (default {CATCH_UP_DEFAULT_MAX_IDS})",
    )
    add_log_level_argument(parser)
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(asyncio.run(run(parse())))
