"""The usage export order after a logical restore (#3059).

The usage export reads ``public_mcp_usage_events`` in ``(txid, id)`` order,
where ``txid`` is the inserting transaction's ``pg_current_xact_id()``, and
the retention purge mark in ``public_mcp_usage_retention`` is a position in
the same order (``services/public_mcp_usage_events.py``). A physical copy of
the cluster (``pg_upgrade``, a base backup) keeps the server's transaction
counter. A logical restore (``pg_dump`` / ``pg_restore``) starts a new cluster
whose counter is below the stored values: new events then sort before rows
already exported, a cursor held by a consumer never returns them, and the
restored rows (above the counter) stay unsealed until the counter passes them.

* **Detection.** ``read_txid_order`` compares the largest stored position
  (the events' ``MAX(txid)`` over ``ix_pmue_txid_id``, and the purge mark)
  with the next transaction id of the server (the snapshot's ``xmax``: every
  committed transaction is below it, and no new transaction gets a lower id).
  ``check_usage_txid_order_at_startup`` runs it once per API process and logs
  ``public_mcp_usage_txid_order_behind`` (a WARNING with the size class of
  the difference only) when the stored position is not below it; a failure
  of the check itself is logged and ignored.

* **Repair.** ``catch_up_usage_txid_order`` advances the counter above the
  stored position by consuming transaction ids (one short committed
  transaction each, in batches run by the server), so the stored rows, the
  purge mark and every cursor stay as they are and new events sort after
  them. Operator command: ``python -m src.cli.public_mcp_usage_txid_catch_up``.

* **Readers' cursors are not stored.** A reader whose last page was empty
  holds a cursor at the old server's horizon (``read_usage_events_page``
  moves ``next_cursor`` up to it), which is above the largest stored
  ``txid`` by every transaction id the rest of the application used since
  the last usage event. No stored value shows it, so the detection cannot
  see it and the stored values are only a lower bound of the target. The
  operator passes the old server's next transaction id (``at_least``,
  recorded after the writers are fenced): the counter is then advanced to at
  least that value, above every cursor the old server issued.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import func, literal_column, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from models.public_mcp_usage import PublicMcpUsageEvent, PublicMcpUsageRetention
from utils.logger import get_logger

logger = get_logger(__name__)

# The first transaction id not yet completed as of the statement's snapshot.
# Every committed row's txid is below it, and every transaction that starts
# later gets an id at or above it. Reading it assigns no transaction id.
_NEXT_TXID_SQL = "pg_snapshot_xmax(pg_current_snapshot())::text::bigint"

# Transaction ids one server-side batch consumes at most.
CATCH_UP_MAX_BATCH = 1_000_000
CATCH_UP_DEFAULT_BATCH = 10_000
# The default hard bound of one run: a larger difference is refused unless
# the operator raises the bound on purpose.
CATCH_UP_DEFAULT_MAX_IDS = 50_000_000
# The largest transaction id an ``at_least`` target may name.
TXID_MAX = 2**63 - 1

# Startup check: never hold the API start longer than this.
STARTUP_CHECK_TIMEOUT_SECONDS = 5.0

CATCH_UP_COMMAND = "python -m src.cli.public_mcp_usage_txid_catch_up"


@dataclass(frozen=True)
class TxidOrder:
    """The largest stored export position against the server's counter."""

    # The largest stored txid of the events and the purge mark; 0 when none.
    stored_max: int
    # The next transaction id of the server (snapshot xmax).
    next_txid: int
    # The next transaction id the server must reach at least: the old
    # server's counter, given by the operator (no stored row holds it);
    # 0 when not given.
    at_least: int = 0

    @property
    def target(self) -> int:
        """The lowest next transaction id that sorts after every stored row and ``at_least``."""
        return max(self.stored_max + 1, self.at_least)

    @property
    def ids_to_consume(self) -> int:
        """Transaction ids to consume until the next transaction id reaches ``target``."""
        return max(0, self.target - self.next_txid)

    @property
    def behind(self) -> bool:
        """The server's counter is not above the stored position."""
        return self.ids_to_consume > 0


def difference_class(ids: int) -> str:
    """The power-of-ten size class of a difference (``"0"``, ``"1e0"``, ``"1e3"``, ...)."""
    if ids <= 0:
        return "0"
    return f"1e{int(math.log10(ids))}" if ids < 10**15 else "1e15+"


async def read_txid_order(db: AsyncSession | AsyncConnection, *, at_least: int = 0) -> TxidOrder:
    """Read the largest stored position and the next transaction id in one statement.

    Two index lookups (``MAX(txid)`` over ``ix_pmue_txid_id`` and the purge
    mark's primary key); nothing is written and no transaction id is assigned.
    ``at_least`` is carried into the result as the operator's target.
    """
    e = PublicMcpUsageEvent
    r = PublicMcpUsageRetention
    row = (
        await db.execute(
            select(
                select(func.max(e.txid)).scalar_subquery().label("events_max"),
                select(r.purged_through_txid).where(r.id == 1).scalar_subquery().label("mark"),
                literal_column(_NEXT_TXID_SQL).label("next_txid"),
            )
        )
    ).one()
    stored_max = max(int(row.events_max or 0), int(row.mark or 0))
    return TxidOrder(stored_max=stored_max, next_txid=int(row.next_txid), at_least=at_least)


def log_txid_order(order: TxidOrder) -> None:
    """One WARNING when the export order is broken; nothing otherwise.

    The line carries the size class of the difference and the repair
    command, never a stored value.
    """
    if not order.behind:
        return
    logger.warning(
        "public_mcp_usage_txid_order_behind",
        ids_behind_class=difference_class(order.ids_to_consume),
        repair=CATCH_UP_COMMAND,
    )


async def check_usage_txid_order_at_startup(
    timeout: float = STARTUP_CHECK_TIMEOUT_SECONDS,
) -> TxidOrder | None:
    """The startup check: read, log when behind, never raise.

    Returns:
        The order read, or None when the check itself failed (logged).
    """
    from db.base import get_db

    async def check() -> TxidOrder:
        async for db in get_db():
            order = await read_txid_order(db)
            log_txid_order(order)
            return order
        raise RuntimeError("no database session")

    try:
        return await asyncio.wait_for(check(), timeout)
    except Exception as exc:  # noqa: BLE001 — a failed check never stops the API start
        logger.warning("public_mcp_usage_txid_check_failed", error_type=type(exc).__name__)
        return None


# ============================================================================
# Catch-up
# ============================================================================


class CatchUpRefusedError(Exception):
    """The difference exceeds the run's bound; nothing was consumed."""


@dataclass(frozen=True)
class CatchUpProgress:
    """One progress step of a catch-up run."""

    consumed: int
    remaining: int


@dataclass(frozen=True)
class CatchUpResult:
    """What a catch-up run found and did."""

    before: TxidOrder
    after: TxidOrder
    consumed: int
    dry_run: bool

    @property
    def done(self) -> bool:
        """The counter is above every stored position (or a dry run found nothing to do)."""
        return not self.after.behind


def next_batch(*, remaining: int, consumed: int, batch_size: int, max_ids: int) -> int:
    """How many ids the next batch consumes: never past the need or the run's bound."""
    if remaining <= 0 or consumed >= max_ids:
        return 0
    return min(batch_size, remaining, max_ids - consumed)


def validate_catch_up_bounds(*, batch_size: int, max_ids: int, at_least: int = 0) -> None:
    """``ValueError`` for a batch size, a bound or a target out of range."""
    if not 1 <= batch_size <= CATCH_UP_MAX_BATCH:
        raise ValueError(f"batch size must be between 1 and {CATCH_UP_MAX_BATCH}")
    if max_ids < 1:
        raise ValueError("the bound must be at least 1")
    if not 0 <= at_least <= TXID_MAX:
        raise ValueError(f"the target transaction id must be between 0 and {TXID_MAX}")


async def consume_transaction_ids(conn: AsyncConnection, count: int) -> None:
    """Consume ``count`` transaction ids: one committed transaction each.

    ``conn`` is in autocommit (the server-side loop commits each id itself;
    inside a transaction block it is refused). The transactions write
    nothing but their commit record.
    """
    if type(count) is not int or not 1 <= count <= CATCH_UP_MAX_BATCH:
        raise ValueError(f"count must be an int between 1 and {CATCH_UP_MAX_BATCH}")
    # A DO block takes no parameters; ``count`` is a validated int.
    await conn.execute(
        text(
            "DO $$ BEGIN FOR i IN 1.." + str(count) + " LOOP "
            "PERFORM pg_current_xact_id(); COMMIT; END LOOP; END $$"
        )
    )


async def catch_up_usage_txid_order(
    conn: AsyncConnection,
    *,
    batch_size: int = CATCH_UP_DEFAULT_BATCH,
    max_ids: int = CATCH_UP_DEFAULT_MAX_IDS,
    at_least: int = 0,
    dry_run: bool = False,
    progress: Callable[[CatchUpProgress], None] | None = None,
) -> CatchUpResult:
    """Advance the server's counter above the largest stored export position.

    Idempotent: when the counter is already above, nothing is consumed.
    Changes no row. Ids other sessions consume meanwhile count: the need is
    read again before every batch.

    Args:
        conn: A connection in autocommit.
        at_least: The next transaction id to reach at least, whatever the
            stored values say: the old server's next transaction id, so that
            new events also sort after every cursor it issued (a reader's
            cursor can be above every stored row). 0 = the stored values only.
        batch_size: Ids per server-side batch (1..``CATCH_UP_MAX_BATCH``).
        max_ids: The run's hard bound: a larger need is refused before
            anything is consumed, and the run never consumes more.
        dry_run: Only read and report the need.
        progress: Called after every batch.

    Raises:
        CatchUpRefusedError: the need exceeds ``max_ids``.
        ValueError: a bound out of range.
    """
    validate_catch_up_bounds(batch_size=batch_size, max_ids=max_ids, at_least=at_least)
    before = await read_txid_order(conn, at_least=at_least)
    if not before.behind or dry_run:
        return CatchUpResult(before=before, after=before, consumed=0, dry_run=dry_run)
    if before.ids_to_consume > max_ids:
        raise CatchUpRefusedError(
            f"{before.ids_to_consume} transaction ids to consume, above the bound {max_ids}"
        )
    # Each batch's commits need no flush to disk: a crash only means the
    # catch-up is run again.
    await conn.execute(text("SET synchronous_commit TO off"))
    consumed = 0
    order = before
    while n := next_batch(
        remaining=order.ids_to_consume,
        consumed=consumed,
        batch_size=batch_size,
        max_ids=max_ids,
    ):
        await consume_transaction_ids(conn, n)
        consumed += n
        order = await read_txid_order(conn, at_least=at_least)
        if progress is not None:
            progress(CatchUpProgress(consumed=consumed, remaining=order.ids_to_consume))
    await conn.execute(text("RESET synchronous_commit"))
    logger.info(
        "public_mcp_usage_txid_caught_up" if not order.behind else "public_mcp_usage_txid_bound",
        consumed=consumed,
        ids_behind_class=difference_class(order.ids_to_consume),
    )
    return CatchUpResult(before=before, after=order, consumed=consumed, dry_run=False)
