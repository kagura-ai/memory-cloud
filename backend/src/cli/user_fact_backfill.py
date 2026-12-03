"""Judge the memories of one context that have no user-fact mark yet (#3068).

The server-side user-fact mark judges a memory after it is embedded. Memories
embedded before ``USER_FACT_MARK_MODE=llm`` was set, past the daily cap, or
whose judge call got no answer have no verdict for their text until their next
embed. This command hands them to the same judgement, in process, one at a
time, newest first. Runs where the API runs (same env), e.g. inside the API
container, from ``backend/``::

    python -m src.cli.user_fact_backfill --context <uuid>                          # plan
    python -m src.cli.user_fact_backfill --context <uuid> --apply --yes            # judge
    python -m src.cli.user_fact_backfill --context <uuid> --apply --yes --reassert

Memories: embedded (``success``), live, without the erased-author marker, not
typed ``fact`` or ``time``, not a tool guardrail, not written by a connector,
not a resource-indexer row, and without a verdict for their current text. The
write-time rules hold: the mark must be on, the context's ``user_facts_lane``
on and its ``user_fact_mark`` setting not ``off`` (#3095) and, where the mark
is a plan feature (``USER_FACT_MARK_REQUIRE_PLAN``), the workspace's plan must
have it; otherwise the command says why and judges nothing.

At most ``--limit`` (200) memories are handed over per run. Calls count on the
workspace's bulk daily cap (``USER_FACT_MARK_MAX_BULK_CALLS_PER_DAY``), apart
from the write-time cap; the run stops when it is reached (``stopped cap``).
It also stops after 5 calls in a row without an answer (``judge_failing``) or
3 vector payload writes that failed (``vector_store``). An ``--apply`` that
is not finished prints a ``resume`` line (``--resume <created_at>,<id>`` of the
last memory it finished with, or the ``--resume`` it was given when it finished
none): pass it to go on with the next older memory. A run without ``--resume``
that finished no memory prints none; run it again as it was.

``--reassert`` judges nothing: it writes the vector payload again for the
memories that hold a valid mark (no model call, no cap).

Exit codes: 0 ok (go on with the resume line, or come back later) · 1 error,
or an ``--apply`` that judged nothing because it is blocked, or that stopped
for any reason but the cap (fix the cause first) · 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path
from uuid import UUID

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from cli._oneshot import add_log_level_argument, configure_logging, run_plan_apply  # noqa: E402
from cli.supersede_catch_up import _positive, _utc_instant  # noqa: E402
from tasks.user_fact_backfill import (  # noqa: E402
    BLOCKED_TEXT,
    STOPPED_TEXT,
    UserFactBackfill,
    run_user_fact_backfill,
)
from utils.datetime import to_utc_iso  # noqa: E402


def _print_plan(result: UserFactBackfill) -> None:
    # Totals only for a walk that read to the end: the planning pass of an
    # --apply stops at --limit.
    if result.complete:
        print(f"memories read: {result.examined}")
        print(f"not yet judged: {result.due}")
        if result.reassert:
            print(f"valid marks: {result.marked_before}")
    what = "re-asserts" if result.reassert else "judges"
    print(f"this run {what}: {result.planned}")
    if result.blocked is not None:
        print(f"blocked: {BLOCKED_TEXT[result.blocked]}")


def _print_applied(result: UserFactBackfill) -> None:
    for name in (
        "marked",
        "unmarked",
        "unusable",
        "reasserted",
        "failed",
        "payload_failed",
        "skipped",
    ):
        print(f"{name:<16}{getattr(result, name)}")
    print(f"{'stopped':<16}{result.stopped or '-'}")
    print(f"{'finished':<16}{'yes' if result.complete else 'no'}")
    if not result.complete and result.last_created_at is not None and result.last_id is not None:
        print(f"{'resume':<16}--resume {to_utc_iso(result.last_created_at)},{result.last_id}")
    if result.blocked is not None:
        print(f"blocked: {BLOCKED_TEXT[result.blocked]}")


def _changes(result: UserFactBackfill) -> int:
    if result.dry_run:
        return 0 if result.blocked is not None else result.planned
    return result.processed


def _refusal(result: UserFactBackfill) -> str | None:
    """The stderr line of a run that needs a fix first, or ``None``."""
    if result.blocked is not None:
        return f"error: nothing was judged: {BLOCKED_TEXT[result.blocked]}"
    if result.stopped in STOPPED_TEXT:
        return f"error: the run stopped early ({result.stopped}): {STOPPED_TEXT[result.stopped]}"
    return None


def _cursor(value: str) -> tuple[datetime, UUID]:
    """``--resume``: ``<ISO-8601>,<memory id>``, the resume line of a run."""
    instant, _, memory_id = value.partition(",")
    if not memory_id:
        raise argparse.ArgumentTypeError(
            f"expected <ISO-8601>,<memory id> (the resume line of a run): {value!r}"
        )
    try:
        parsed_id = UUID(memory_id)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a memory id: {memory_id!r}") from exc
    return _utc_instant(instant), parsed_id


async def _main(args: argparse.Namespace) -> int:
    configure_logging(args.log_level)
    results: list[UserFactBackfill] = []

    async def run(db: AsyncSession, dry_run: bool) -> UserFactBackfill:
        result = await run_user_fact_backfill(
            db,
            args.context,
            dry_run=dry_run,
            limit=args.limit,
            resume=args.resume,
            reassert=args.reassert,
            # The planning pass of an --apply stops at --limit.
            whole_range=not args.apply,
        )
        results.append(result)
        return result

    code = await run_plan_apply(
        run=run,
        print_plan=_print_plan,
        changes=_changes,
        noun="memory",
        verb="re-assert the mark of" if args.reassert else "judge",
        past_tense="processed",
        print_applied=_print_applied,
        apply=args.apply,
        assume_yes=args.yes,
    )
    if code != 0 or not args.apply or not results:
        return code
    refusal = _refusal(results[-1])
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return 1
    return code


def _parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--context", type=UUID, required=True, help="the context to walk")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="count the memories (default)")
    mode.add_argument("--apply", action="store_true", help="judge them")
    parser.add_argument("--yes", action="store_true", help="no confirmation prompt")
    parser.add_argument(
        "--limit",
        type=_positive,
        default=200,
        help="at most this many memories handed over (default 200)",
    )
    parser.add_argument(
        "--resume",
        type=_cursor,
        default=None,
        help="continue after <ISO-8601>,<memory id> (the resume line of a run)",
    )
    parser.add_argument(
        "--reassert",
        action="store_true",
        help="write the vector payload of memories that hold a valid mark again; judge nothing",
    )
    add_log_level_argument(parser)
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(_parse())))
