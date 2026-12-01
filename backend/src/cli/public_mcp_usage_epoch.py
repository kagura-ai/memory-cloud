"""Raise the usage export epoch (#3060).

The usage export reads ``public_mcp_usage_events`` in ``(epoch, txid, id)``
order. After a restore the database's transaction counter can be below
positions a consumer already holds; raising the epoch puts every new event
after every position of the earlier epochs, so no consumer skips one.

The API raises the epoch by itself when a stored position of the current
epoch is not below the counter (it logs ``public_mcp_usage_epoch_raised``).
It cannot see a restore where every stored value is below the new counter
while a reader holds a cursor from the old server: after any restore (a
logical one, or an older volume snapshot or base backup), run this command
before the API starts. A raise that was not needed costs nothing for the
order, but once an epoch above 0 is stored no release before the one that
added the epoch may run against the database.

Runs where the API runs (same env: DATABASE_URL), e.g. inside the API
container, from ``backend/``::

    python -m src.cli.public_mcp_usage_epoch raise --dry-run   # show the epoch, change nothing
    python -m src.cli.public_mcp_usage_epoch raise             # raise it

Exit codes: 0 done (or a dry run) · 1 error · 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from cli._oneshot import add_log_level_argument, configure_logging  # noqa: E402
from services.public_mcp_usage_epoch import (  # noqa: E402
    EpochState,
    raise_usage_epoch,
    read_epoch_state,
)
from utils.datetime import to_utc_iso  # noqa: E402


def _print_state(state: EpochState) -> None:
    print(f"epoch: {state.epoch}")
    print(f"raised at: {to_utc_iso(state.raised_at) if state.raised_at else 'never'}")
    print(f"counter behind: {'yes' if state.counter_behind else 'no'}")
    mark = state.mark
    print(f"purge mark: ({mark.epoch}, {mark.txid}, {mark.id})")
    print("dry run — run without --dry-run to raise the epoch")


async def run(args: argparse.Namespace) -> int:
    """The command; returns the exit code."""
    from cli._env_guard import require_settings

    configure_logging(args.log_level)
    require_settings()

    from db.base import _get_engine, _get_session_factory

    engine = _get_engine()
    try:
        factory = _get_session_factory()
        if args.dry_run:
            async with factory() as session:
                state = await read_epoch_state(session)
            _print_state(state)
            return 0
        result = await raise_usage_epoch(factory, reason="operator")
    except Exception as exc:  # noqa: BLE001 - CLI boundary: report and exit non-zero
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    print(f"raised the usage export epoch from {result.old_epoch} to {result.new_epoch}")
    return 0


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    """The command line."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    raise_parser = commands.add_parser("raise", help="raise the usage export epoch")
    raise_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the epoch, when it was raised, the signal and the purge mark",
    )
    add_log_level_argument(raise_parser)
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(asyncio.run(run(parse())))
