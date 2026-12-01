"""The usage export epoch (#3060).

The usage export reads ``public_mcp_usage_events`` in ``(epoch, txid, id)``
order (``services/public_mcp_usage_events.py``). ``txid`` is the inserting
transaction's ``pg_current_xact_id()``. A logical restore (``pg_dump`` /
``pg_restore``) starts a cluster whose transaction counter is below the stored
values, and a physical restore of an older snapshot rewinds it: in both cases
new events would sort before positions already handed out. Raising the epoch
puts every new event after every position of the earlier epochs.

* **Epoch.** The current epoch is stored in the singleton
  ``public_mcp_usage_retention`` (``epoch``; 0 when there is no row). A new
  row gets it from the column default ``public_mcp_usage_epoch()``, which
  first takes the epoch advisory lock shared. A raise takes the same lock
  exclusively, so it waits for every insert in progress and every insert
  after it reads the new epoch: once a raise is visible, the rows of the
  older epochs have all committed and are final.

* **Raise.** ``GREATEST(epoch + 1, <UTC microseconds now>)``: a raise after a
  restore from an older backup lands above any raise the old server made
  (given sane clocks), and ``epoch + 1`` covers a clock that went back.

* **Automatic raise.** ``ensure_usage_epoch`` raises when the counter is
  behind: the largest stored ``txid`` of the current epoch (the events and
  the purge mark) is at or above the server's next transaction id. A
  committed row's ``txid`` is always below it, so this is never true on a
  database that was not restored. It runs at API start, before a usage write
  and before a usage page, at most once a minute per process after a
  success; while it fails the writer writes nothing and the page answers 503.

* **A raise is never cancelled by its caller.** Each check has an outer time
  bound (``EPOCH_CHECK_TIMEOUT_SECONDS``), and a raise waits up to its lock
  timeout for the inserts in flight. Cancelling it there would roll it back
  (the lock is released at once, nothing is left behind), the inserts queued
  behind its lock request would have waited for nothing, and the next check
  would start over, so a caller with a short budget could abandon every
  raise. A raise therefore runs as a task of its own that only its
  server-side bounds end (lock, statement and idle-in-transaction timeouts);
  a caller that times out stops waiting, not the raise, and one raise is in
  flight per process at a time. A raise that fails logs its own error
  (``public_mcp_usage_epoch_raise_failed``, at most once a minute), since
  its callers may only have seen their own timeout.

* **What it cannot see.** A restore where every stored value is below the new
  counter (few or no events, or an older volume snapshot consistent with its
  counter) while a reader holds a cursor at the old horizon. The page refuses
  such a cursor (``CursorAheadError``) while the counter is below it;
  ``python -m src.cli.public_mcp_usage_epoch raise`` before the API starts
  after a restore covers it completely.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from services.public_mcp_usage_events import UsageCursor
from utils.datetime import to_naive_utc, utcnow
from utils.logger import get_logger

logger = get_logger(__name__)

RaiseReason = Literal["counter_behind", "operator"]

# A process re-checks at most this often after a success (a restore under a
# running API is seen at the next check; the pool hides the reconnect).
EPOCH_CHECK_INTERVAL_SECONDS = 60.0
# The outer bound of one check, raise included.
EPOCH_CHECK_TIMEOUT_SECONDS = 5.0
# The raise transaction's server-side bounds: the lock wait ends before the
# outer bound, and a client that stops between statements while holding the
# exclusive lock is disconnected by the server.
RAISE_LOCK_TIMEOUT = "3s"
RAISE_STATEMENT_TIMEOUT = "4s"
RAISE_IDLE_TIMEOUT = "5s"
# One failure line per this many seconds (the writer and the reader retry).
_FAILURE_LOG_EVERY_SECONDS = 60.0

RAISE_COMMAND = "python -m src.cli.public_mcp_usage_epoch raise"

# The current epoch, the retention row, the largest txid of the current
# epoch (one backward read of ix_pmue_epoch_txid_id) and the next
# transaction id, from one snapshot. Takes no lock, assigns no transaction id.
_STATE_SQL = text(
    "WITH cur AS (SELECT COALESCE("
    "  (SELECT epoch FROM public_mcp_usage_retention WHERE id = 1), 0) AS e) "
    "SELECT cur.e AS epoch, "
    "  (SELECT epoch_raised_at FROM public_mcp_usage_retention WHERE id = 1) AS raised_at, "
    "  (SELECT max(txid) FROM public_mcp_usage_events WHERE epoch = cur.e) AS events_max, "
    "  (SELECT purged_through_epoch FROM public_mcp_usage_retention WHERE id = 1) AS mark_epoch, "
    "  (SELECT purged_through_txid FROM public_mcp_usage_retention WHERE id = 1) AS mark_txid, "
    "  (SELECT purged_through_id FROM public_mcp_usage_retention WHERE id = 1) AS mark_id, "
    "  pg_snapshot_xmax(pg_current_snapshot())::text::bigint AS next_txid "
    "FROM cur"
)
_SET_LOCAL = text("SELECT set_config(:name, :value, true)")
# The key is PMU_EPOCH_LOCK_KEY_SQL (tests pin that the two agree).
_EXCLUSIVE_LOCK = text(
    "SELECT pg_advisory_xact_lock(hashtextextended('public_mcp_usage:epoch', 0))"
)
_ENSURE_ROW = text(
    "INSERT INTO public_mcp_usage_retention (id) VALUES (1) ON CONFLICT (id) DO NOTHING"
)
_LOCK_ROW = text("SELECT epoch FROM public_mcp_usage_retention WHERE id = 1 FOR UPDATE")
_SET_EPOCH = text(
    "UPDATE public_mcp_usage_retention SET epoch = :epoch, epoch_raised_at = :now WHERE id = 1"
)

# Monotonic time of this process's last successful check (shared by the
# startup check, the writer and the reader).
_last_success: float | None = None
_last_failure_log: float | None = None
# The raise's own failure line has a limit of its own: its callers usually
# logged their timeout moments before it ends.
_last_raise_failure_log: float | None = None
# The process's automatic raise in flight (``_raise_to_its_end``).
_raise_in_flight: asyncio.Task[RaiseResult] | None = None


@dataclass(frozen=True)
class EpochState:
    """The current epoch against the server's transaction counter."""

    epoch: int
    raised_at: datetime | None
    # The largest stored txid of the current epoch: its events and the purge
    # mark when the mark is of the current epoch; 0 when none.
    stored_max_txid: int
    # The server's next transaction id (snapshot xmax).
    next_txid: int
    mark: UsageCursor

    @property
    def counter_behind(self) -> bool:
        """A stored position of the current epoch is not below the counter."""
        return self.stored_max_txid >= self.next_txid


@dataclass(frozen=True)
class RaiseResult:
    """What one raise attempt did."""

    raised: bool
    old_epoch: int
    new_epoch: int
    reason: RaiseReason


def epoch_microseconds(now: datetime) -> int:
    """``now`` as UTC microseconds since 1970 (naive values are UTC)."""
    aware = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    delta = aware - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def next_epoch(current: int, now: datetime) -> int:
    """The epoch a raise stores: above ``current`` and at least ``now`` in microseconds."""
    return max(current + 1, epoch_microseconds(now))


async def read_epoch_state(db: AsyncSession | AsyncConnection) -> EpochState:
    """Read the epoch, the stored positions of the current epoch and the counter.

    One statement; nothing is written, no lock is taken.
    """
    row = (await db.execute(_STATE_SQL)).one()
    epoch = int(row.epoch)
    mark = UsageCursor(int(row.mark_epoch or 0), int(row.mark_txid or 0), int(row.mark_id or 0))
    stored = int(row.events_max or 0)
    if mark.epoch == epoch:
        stored = max(stored, mark.txid)
    return EpochState(
        epoch=epoch,
        raised_at=row.raised_at,
        stored_max_txid=stored,
        next_txid=int(row.next_txid),
        mark=mark,
    )


def _app_session_factory() -> Callable[[], Any]:
    from db.base import _get_session_factory

    return _get_session_factory()


async def raise_usage_epoch(
    session_factory: Callable[[], Any] | None = None,
    *,
    reason: RaiseReason,
    clock: Callable[[], datetime] = utcnow,
    lock_timeout: str = RAISE_LOCK_TIMEOUT,
) -> RaiseResult:
    """Raise the epoch under the exclusive epoch lock, in a transaction of its own.

    ``counter_behind`` raises only when the signal is still true under the
    lock (another process may have raised meanwhile); ``operator`` always
    raises. The transaction is bounded on the server (lock, statement and
    idle-in-transaction timeouts).

    Raises:
        sqlalchemy.exc.DBAPIError: a timeout or a connection error; nothing
            was changed.
    """
    factory = session_factory or _app_session_factory()
    async with factory() as session:
        for name, value in (
            ("lock_timeout", lock_timeout),
            ("statement_timeout", RAISE_STATEMENT_TIMEOUT),
            ("idle_in_transaction_session_timeout", RAISE_IDLE_TIMEOUT),
        ):
            await session.execute(_SET_LOCAL, {"name": name, "value": value})
        await session.execute(_EXCLUSIVE_LOCK)
        await session.execute(_ENSURE_ROW)
        old = int((await session.execute(_LOCK_ROW)).scalar_one())
        # A statement of its own: a fresh snapshot, taken after the lock wait.
        state = await read_epoch_state(session)
        if reason != "operator" and not state.counter_behind:
            await session.rollback()
            return RaiseResult(raised=False, old_epoch=old, new_epoch=old, reason=reason)
        now = clock()
        new = next_epoch(old, now)
        await session.execute(_SET_EPOCH, {"epoch": new, "now": to_naive_utc(now)})
        await session.commit()
    logger.warning("public_mcp_usage_epoch_raised", reason=reason, old_epoch=old, new_epoch=new)
    return RaiseResult(raised=True, old_epoch=old, new_epoch=new, reason=reason)


def _record_success() -> None:
    global _last_success
    _last_success = time.monotonic()


def reset_epoch_check_state() -> None:
    """Forget the last successful check and the raise in flight (tests)."""
    global _last_success, _last_failure_log, _last_raise_failure_log, _raise_in_flight
    _last_success = None
    _last_failure_log = None
    _last_raise_failure_log = None
    _raise_in_flight = None


def _sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


def _retrieve_outcome(task: asyncio.Task[RaiseResult]) -> None:
    """Log a failed raise with its own error, at most once a minute.

    Its callers may all have given up (their time bound) and logged only
    their timeout; this line says what ended the raise (a lock or statement
    timeout, a lost connection). Retrieving the exception also keeps asyncio
    from reporting it again.
    """
    global _last_raise_failure_log
    if task.cancelled():
        return
    exc = task.exception()
    if exc is None:
        return
    now = time.monotonic()
    if (
        _last_raise_failure_log is None
        or now - _last_raise_failure_log >= _FAILURE_LOG_EVERY_SECONDS
    ):
        _last_raise_failure_log = now
        logger.warning(
            "public_mcp_usage_epoch_raise_failed",
            error_type=type(exc).__name__,
            sqlstate=_sqlstate(exc),
        )


async def _raise_to_its_end(factory: Callable[[], Any]) -> RaiseResult:
    """The automatic raise, run to its own end whatever happens to the caller.

    A caller that is cancelled (its time bound) stops waiting; the raise goes
    on until it commits or a server-side bound ends it, and logs itself. A
    caller that comes while a raise is in flight waits for that raise.
    """
    global _raise_in_flight
    task = _raise_in_flight
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = asyncio.ensure_future(raise_usage_epoch(factory, reason="counter_behind"))
        task.add_done_callback(_retrieve_outcome)
        _raise_in_flight = task
    return await asyncio.shield(task)


async def ensure_usage_epoch(
    session_factory: Callable[[], Any] | None = None,
) -> RaiseResult | None:
    """Raise the epoch when the counter is behind; record the success.

    Returns:
        The raise attempt when the signal was true, else None.

    Raises:
        Exception: the check failed (a timeout, a connection error); the
            success time is not recorded.
    """
    factory = session_factory or _app_session_factory()
    async with factory() as session:
        state = await read_epoch_state(session)
        await session.rollback()
    result = None
    if state.counter_behind:
        result = await _raise_to_its_end(factory)
    _record_success()
    return result


async def ensure_usage_epoch_recent(
    session_factory: Callable[[], Any] | None = None,
    *,
    interval: float = EPOCH_CHECK_INTERVAL_SECONDS,
    timeout: float = EPOCH_CHECK_TIMEOUT_SECONDS,
) -> None:
    """``ensure_usage_epoch`` unless this process succeeded within ``interval``.

    The writer calls it before a batch and the reader before a page.

    Raises:
        Exception: the check failed; the caller writes or serves nothing.
    """
    global _last_failure_log
    last = _last_success
    if last is not None and time.monotonic() - last < interval:
        return
    try:
        await asyncio.wait_for(ensure_usage_epoch(session_factory), timeout)
    except Exception as exc:
        now = time.monotonic()
        if _last_failure_log is None or now - _last_failure_log >= _FAILURE_LOG_EVERY_SECONDS:
            _last_failure_log = now
            logger.warning("public_mcp_usage_epoch_check_failed", error_type=type(exc).__name__)
        raise


async def check_usage_epoch_at_startup(timeout: float = EPOCH_CHECK_TIMEOUT_SECONDS) -> bool:
    """The API start's check: raise when needed, log a failure, never raise.

    Returns:
        Whether the check succeeded.
    """
    try:
        await asyncio.wait_for(ensure_usage_epoch(), timeout)
    except Exception as exc:  # noqa: BLE001 — a failed check never stops the API start
        logger.warning("public_mcp_usage_epoch_check_failed", error_type=type(exc).__name__)
        return False
    return True
