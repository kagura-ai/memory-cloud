"""Rebuild the keyword (BM25) sparse vectors of one context or of every context (#2984).

Each point's ``bm25`` vector is weighted like Okapi BM25 with its context's
average field lengths. This command stores every live row's field lengths and
rewrites every point's ``bm25`` vector with the context's current averages.
It changes nothing else: no embedding call, no dense vector, no other payload
key (a summary point's four token fields are rewritten when they differ from
the row's tokenization), no row column but the five keyword lengths. Run it
after the upgrade that introduced the weighting (keyword ranking mixes old and
new weights until it finished), and for a context whose averages moved a lot.
Runs where the API runs (same env), e.g. inside the API container, from
``backend/``::

    python -m src.cli.rebuild_keyword_vectors --all                  # plan
    python -m src.cli.rebuild_keyword_vectors --all --apply --yes
    python -m src.cli.rebuild_keyword_vectors --context <uuid> --apply --yes

Contexts are taken by id. ``--limit N`` stops after N contexts; the report ends
with a ``resume`` line (``--after <context id>``, the last context finished) to
go on from. Stopping a run mid-context (Ctrl-C) is safe: a rerun of that
context redoes it, and points already rebuilt are reported ``unchanged``.

Rows another writer holds (locked, or changed between the two passes) are
skipped and counted (``skipped``); live rows that are not embedded (pending,
being embedded, failed) are counted as ``not_embedded``; their writers weight
them. A row whose point is gone is counted as ``missing_point``: this command
does not repair it; ``python -m src.cli.requeue_missing_points`` lists such rows
and queues them for embedding again (#3317). Each row is counted once. A
feed-managed context (a sync feed, or one stopping) is left and counted
(``managed_contexts``).

With the LanceDB vector store (no sparse vectors: its own full-text index
scores with BM25) it rewrites a summary point's token fields from the row when
they differ from the stored ones, which rebuilds the point's full-text column,
and stores the lengths: run it there too after an upgrade that changes the
tokenization (#2986).

Other API processes keep their cached averages for up to 5 minutes after a
run, so the weighting of new writes settles within 5 minutes of it.

Exit codes: 0 ok · 1 error · 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from cli._oneshot import (  # noqa: E402
    add_context_walk_arguments,
    add_log_level_argument,
    configure_logging,
    parse_context_walk,
    print_progress,
    run_plan_apply,
)
from tasks.keyword_rebuild import KeywordRebuild, run_keyword_rebuild  # noqa: E402


def _print_plan(result: KeywordRebuild) -> None:
    if result.store == "lance":
        print("vector store: LanceDB (token fields and full-text column only, no vectors)")
    print(f"contexts                      {result.contexts}")
    print(f"embedded rows                 {result.rows}")
    print(f"rows without keyword lengths  {result.rows_without_lengths}")
    _print_resume(result)


def _print_applied(result: KeywordRebuild) -> None:
    print(f"contexts          {result.contexts}")
    print(f"lengths_written   {result.lengths_written}")
    print(f"tokens_rewritten  {result.tokens_rewritten}")
    print(f"vectors_written   {result.vectors_written}")
    print(f"unchanged         {result.unchanged}")
    print(f"skipped           {result.skipped}")
    print(f"not_embedded      {result.not_embedded}")
    print(f"missing_point     {result.missing_point}")
    print(f"managed_contexts  {result.managed_contexts}")
    if result.missing_point:
        print(
            "missing_point rows are not repaired here: "
            "python -m src.cli.requeue_missing_points lists them and queues them again"
        )
    print(f"seconds           {result.seconds:.1f}")
    _print_resume(result)


def _print_resume(result: KeywordRebuild) -> None:
    if result.stopped and result.last_context is not None:
        print(f"resume            --after {result.last_context}")


def _changes(result: KeywordRebuild) -> int:
    return result.rows if result.dry_run else result.written


async def _main(args: argparse.Namespace) -> int:
    configure_logging(args.log_level)

    async def run(db: AsyncSession, dry_run: bool) -> KeywordRebuild:
        return await run_keyword_rebuild(
            db,
            context_id=args.context,
            after=args.after,
            limit=args.limit,
            dry_run=dry_run,
            progress=None if dry_run else print_progress,
        )

    return await run_plan_apply(
        run=run,
        print_plan=_print_plan,
        changes=_changes,
        noun="row",
        verb="rebuild",
        past_tense="rebuilt",
        print_applied=_print_applied,
        summary=lambda r: f"the keyword vectors of {r.contexts} context(s)",
        apply=args.apply,
        assume_yes=args.yes,
    )


def _parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_context_walk_arguments(
        parser, plan_help="count the rows (default)", apply_help="rebuild the vectors"
    )
    add_log_level_argument(parser)
    return parse_context_walk(parser, argv)


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(_parse())))
