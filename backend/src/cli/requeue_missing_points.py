"""Find memories whose vector point is missing and queue them for embedding again (#3317).

A memory can be recorded as embedded while its point is not in the vector
store (a store restored from an older backup, a write lost after the row was
marked). ``list`` shows it, recall never returns it, and the embedding sweep
passes it over. This command compares the embedded rows of one context or of
every context with the points that exist, and with ``--apply`` puts the rows
without one back in the embedding queue. The API's embedding sweep then writes
the whole point again (dense and keyword vector) and the content chunks: one
embedding call per memory, plus its chunks, on the workspace's embedding spend
cap. Where the user-fact mark or the supersede judge is on, a memory never
judged for its current text can also cost judge calls on the daily live caps;
take a large re-queue context by context (``--limit`` counts contexts, not
rows). Runs where the API runs (same env), e.g. inside the API container, from
``backend/``::

    python -m src.cli.requeue_missing_points --all                  # plan
    python -m src.cli.requeue_missing_points --all --show-ids
    python -m src.cli.requeue_missing_points --all --apply --yes
    python -m src.cli.requeue_missing_points --context <uuid> --apply --yes

The plan writes nothing. The report has a line per context with missing rows
(``--show-ids`` adds the row ids) or that was left, then the totals:

* ``embedded_rows``       rows compared with the vector store
* ``missing``             rows without a point (with --apply: ``requeued``)
* ``changed``             no point when listed, but another writer changed or
                          holds the row, or wrote the point since: left
* ``not_embedded``        pending, being embedded or failed: never touched
* ``resource_rows_left``  resource memories that are not supposed to own the
                          point they name (``repair_resource_point_holders``
                          has them), and every resource memory with LanceDB
* ``managed_contexts``    feed-managed contexts, left
* ``erasure_contexts``    contexts an account erasure is working on, left
* ``migrating_contexts``  contexts with points in a second collection, left:
                          an embedding migration that has not switched, or
                          whose source was not purged. ``--include-migrating``
                          takes them too, for a switch that is done and whose
                          source is kept on purpose

``--apply`` refuses (exit 1, nothing written or created) when the store does not
look like the deployment's own: a collection (LanceDB: table) that does not
exist, or no point of any row in the whole run and more than 20 rows missing.
Check the vector store settings. If the store really was lost, pass
``--store-was-lost``; with Qdrant the command then creates the collection.

Contexts are taken by id. ``--limit N`` stops after N contexts and the report
ends with a ``resume`` line (``--after <context id>``). A run can be stopped
and started again: a re-queued row is ``pending``, no longer counted here. A
row whose embedding then fails becomes ``failed`` with the reason (a resource
document that can no longer be rebuilt, for instance).

Exit codes: 0 ok · 1 error or refused · 2 usage.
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
from tasks.missing_points import MissingPoints, run_missing_points, store_refusal  # noqa: E402

_LEFT = {
    "managed": "left: feed-managed",
    "erasure": "left: an account erasure is working on it",
    "migrating": (
        "left: a second collection holds points of it (embedding migration not switched, "
        "or its source not purged)"
    ),
}


def _print_contexts(result: MissingPoints) -> None:
    label = "missing" if result.dry_run else "requeued"
    for report in result.reports:
        if report.missing:
            print(f"context {report.context_id}  {label} {report.missing} of {report.rows}")
            if report.absent_collection:
                verb = "does" if result.dry_run else "did"
                print(f"  the collection {report.absent_collection} {verb} not exist")
            for memory_id in report.missing_ids:
                print(f"  {memory_id}")
        if report.left:
            print(f"context {report.context_id}  {_LEFT[report.left]}")


def _print_report(result: MissingPoints) -> None:
    _print_contexts(result)
    found = "missing" if result.dry_run else "requeued"
    for name, value in (
        ("contexts", result.contexts),
        ("embedded_rows", result.rows),
        (found, result.missing),
        ("changed", result.changed),
        ("not_embedded", result.not_embedded),
        ("resource_rows_left", result.resource_rows_left),
        ("managed_contexts", result.managed_contexts),
        ("erasure_contexts", result.erasure_contexts),
        ("migrating_contexts", result.migrating_contexts),
    ):
        print(f"{name:<20}{value}")
    if not result.dry_run:
        print(f"{'seconds':<20}{result.seconds:.1f}")
    if result.stopped and result.last_context is not None:
        print(f"{'resume':<20}--after {result.last_context}")


async def _main(args: argparse.Namespace) -> int:
    configure_logging(args.log_level)

    async def run(db: AsyncSession, dry_run: bool) -> MissingPoints:
        return await run_missing_points(
            db,
            context_id=args.context,
            after=args.after,
            limit=args.limit,
            dry_run=dry_run,
            include_migrating=args.include_migrating,
            store_was_lost=args.store_was_lost,
            with_ids=args.show_ids,
            progress=None if dry_run else print_progress,
        )

    return await run_plan_apply(
        run=run,
        print_plan=_print_report,
        changes=lambda result: result.missing,
        noun="memory row",
        verb="re-queue",
        past_tense="re-queued",
        print_applied=_print_report,
        refuse=None if args.store_was_lost else store_refusal,
        apply=args.apply,
        assume_yes=args.yes,
    )


def _parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_context_walk_arguments(
        parser,
        plan_help="report the rows without a point (default)",
        apply_help="queue them for embedding again",
    )
    parser.add_argument(
        "--show-ids", action="store_true", help="list the ids of the rows under each context"
    )
    parser.add_argument(
        "--include-migrating",
        action="store_true",
        help="also take contexts that have points in a second collection",
    )
    parser.add_argument(
        "--store-was-lost",
        action="store_true",
        help="apply although the collection does not exist or holds none of the points",
    )
    add_log_level_argument(parser)
    return parse_context_walk(parser, argv)


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(_parse())))
