"""The post-commit vector payload step, shared by its callers (#2283).

A write that changes a memory's payload fields commits in Postgres first and
patches the vector payload after: no vector-store round trip happens while
the rows are locked by the write. Session rollback (``session_rollback.
finish``) and the erasure's details restore (``erasure_details.
sync_restored_payloads``) both run that step the same way, and this module is
that way:

- the rows are worked in groups of ``PAYLOAD_SYNC_GROUP``, one transaction
  each, in the order the caller gives them;
- a group's rows are read ``FOR SHARE`` in id order and held until the group
  commits, so an edit that lands meanwhile waits and then syncs its own
  payload over this one, and no row waits on more than one group's round
  trips;
- the caller plans each row from what was read (``plan``: skip it, or a
  ``PlannedPatch``) and applies it (``apply``: the vector-store call);
- a read that fails is rolled back, and nothing is patched from it: what
  the caller queued may be older than an edit committed since (#2346). The
  policy may have a failed group's rows read again one at a time, each in
  a transaction of its own, so that only a row whose own read fails is left
  unpatched (#2433);
- what happens when a read, a patch or the group's commit fails is the
  caller's ``PayloadFailurePolicy``: ``SwallowFailures`` (log and go on; the
  payload keeps its old values until the row's next edit or re-embed) or
  ``RequeueEmbeddingOnFailure`` (the row goes back to the embedding queue,
  whose upsert rewrites the whole payload from the row).

Nothing here imports the callers, so both import it at module load.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Generic, Protocol, TypeVar, cast
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, InterfaceError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from models.memory import Memory
from utils.exceptions import QdrantError
from utils.logger import get_logger

logger = get_logger(__name__)

#: Rows one payload-sync transaction holds ``FOR SHARE`` while it patches them.
PAYLOAD_SYNC_GROUP = 50
# ``SET LOCAL lock_timeout`` for one group's transaction (``lock_timeout``).
_SET_LOCK_TIMEOUT_SQL = text("SELECT set_config('lock_timeout', :value, true)")

ItemT = TypeVar("ItemT")
DataT = TypeVar("DataT")


@dataclass(frozen=True)
class PlannedPatch(Generic[DataT]):
    """One row's payload patch, as the caller's ``plan`` built it.

    Attributes:
        memory_id: The memory.
        data: What the caller's ``apply`` needs (the row, the patch, ...).
        embedded: Whether the row's embedding had succeeded when planned —
            read before the patch, since a failed SAVEPOINT expires the row.
        log_fields: Extra fields for the policy's failure log lines (ids
            only, never values); a key the policy sets itself is dropped.
    """

    memory_id: UUID
    data: DataT
    embedded: bool = False
    log_fields: Mapping[str, Any] = field(default_factory=dict)


class PayloadFailurePolicy(Protocol):
    """What the payload step does when a read, a patch or a commit fails.

    No method may fail the caller, for the vector store's sake or for a
    session that cannot roll back: the Postgres work is committed already.
    """

    async def read_failed(self, db: AsyncSession, ids: list[UUID], exc: Exception) -> bool:
        """The group's ``FOR SHARE`` read failed; nothing is planned from it.

        The policy rolls the read's transaction back so the next read runs in
        a fresh one.

        Returns:
            True to read the group's rows again one at a time, each in a
            transaction of its own (#2433): a row whose own read fails too
            goes to ``row_read_failed``, the others are planned and applied
            as a group of one. False: the group is not patched.
        """
        ...

    async def row_read_failed(self, db: AsyncSession, ids: list[UUID], exc: Exception) -> bool:
        """A row's own read, after ``read_failed`` asked for it, failed too.

        ``ids`` is that row, then the rows of its group not read yet. The
        policy rolls the read's transaction back so the next read runs in a
        fresh one.

        Returns:
            True: only the first of ``ids`` is not patched, and the next row
            is read. False: none of ``ids`` is read (the next group goes on).
        """
        ...

    async def patch_failed(
        self, db: AsyncSession | None, patch: PlannedPatch[Any], exc: Exception
    ) -> None:
        """``apply`` raised for ``patch``."""
        ...

    async def commit_failed(self, db: AsyncSession, ids: list[UUID], exc: Exception) -> None:
        """The group's commit (which releases its share locks) failed.

        The policy rolls the transaction back so the next group's read runs
        in a fresh one.
        """
        ...


class SwallowFailures:
    """Log and go on: the payload keeps its old values until the row's next
    edit or re-embed (session rollback's policy).

    A read that fails is rolled back, and a row it could not read is not
    patched (#2346): what the caller queued may be older than an edit
    committed since. One row can fail its group's read (a lock timeout), so
    a group of more than one row whose read fails has its rows read again
    one at a time, each in a transaction of its own (#2433): the rows that
    can be read are patched from that read, and only a row whose own read
    fails too is left as it is (``<prefix>_reread_failed`` with its id; a
    one-row group's read is that row's own). A read that fails on the
    connection (the database cannot be reached, the pool has no connection
    to give, the connection broke) or whose rollback fails stops that: each
    row's own read would fail, and wait, the same way, so the group's rows
    not read yet are left as they are too. A group whose commit fails
    is rolled back, so the next group's read runs in a fresh transaction. A
    rollback that fails too is logged (``<prefix>_tx_end_failed``), never
    raised. Events are ``<prefix>_reread_failed``, ``<prefix>_sync_failed``,
    ``<prefix>_commit_failed`` and ``<prefix>_tx_end_failed``; logs carry ids
    only, never values.

    Attributes:
        failed: Patches that failed.
        unread: Rows not patched because their read failed and was not, or
            could not be, retried on its own.
        recovered: Rows of a group whose read failed that their own read
            then read (planned and applied like any group's rows: a patch
            that fails there counts in ``failed`` too).
    """

    def __init__(self, event_prefix: str) -> None:
        self.event_prefix = event_prefix
        self.failed = 0
        self.unread = 0
        self.recovered = 0

    async def read_failed(self, db: AsyncSession, ids: list[UUID], exc: Exception) -> bool:
        # a one-row group's read was that row's own already
        retry = await self._rows_readable(db, exc) and len(ids) > 1
        if retry:
            self.recovered += len(ids)  # less each row whose own read fails too
        else:
            self._unread(ids, exc)
        return retry

    async def row_read_failed(self, db: AsyncSession, ids: list[UUID], exc: Exception) -> bool:
        go_on = await self._rows_readable(db, exc)
        lost = ids[:1] if go_on else ids
        self.recovered -= len(lost)
        self._unread(lost, exc)
        return go_on

    async def _rows_readable(self, db: AsyncSession, exc: Exception) -> bool:
        """Roll the failed read back; whether a row's own read can still
        work: not after a failed rollback or on a connection-level error."""
        return await _rollback_or_log(db, self.event_prefix) and not _connection_lost(exc)

    def _unread(self, ids: list[UUID], exc: Exception) -> None:
        self.unread += len(ids)
        logger.warning(
            f"{self.event_prefix}_reread_failed",
            memory_ids=[str(i) for i in ids],
            error_class=type(exc).__name__,
        )

    async def patch_failed(
        self, db: AsyncSession | None, patch: PlannedPatch[Any], exc: Exception
    ) -> None:
        self.failed += 1
        logger.warning(
            f"{self.event_prefix}_sync_failed",
            memory_id=str(patch.memory_id),
            **_extra(patch, "error_class"),
            error_class=type(exc).__name__,
        )

    async def commit_failed(self, db: AsyncSession, ids: list[UUID], exc: Exception) -> None:
        await _group_failed(db, f"{self.event_prefix}_commit_failed", self.event_prefix, ids, exc)


class RequeueEmbeddingOnFailure:
    """Degrade a failed patch to an embedding re-queue (the erasure's policy).

    A row whose patch fails — for any reason, the vector store or a read in
    between — is re-queued for embedding (``requeue_embedding``: the sweep's
    upsert rewrites the whole payload from the row); a row not ``success`` is
    queued already. A re-queue that fails too is counted and logged, and the
    next row goes on. A group whose read fails is skipped and its rows
    counted as ``requeue_failed``. A group whose commit fails is rolled back:
    its patches reached the vector store, but the re-queues made inside its
    transaction are lost — the ``<prefix>_commit_failed`` line's ids are the
    operator's list. A rollback that fails too is logged
    (``<prefix>_tx_end_failed``), never raised. Events are
    ``<prefix>_failed``, ``<prefix>_requeue_failed``, ``<prefix>_read_failed``,
    ``<prefix>_commit_failed`` and ``<prefix>_tx_end_failed``; logs carry ids
    only, never values.

    Attributes:
        requeued_after_error: Failed patches on embedded rows, re-queued.
        skipped_requeued: Failed patches on rows queued already.
        requeue_failed: Rows whose re-queue failed too, or whose group could
            not be read.
    """

    def __init__(self, event_prefix: str, *, reason: str) -> None:
        self.event_prefix = event_prefix
        self.reason = reason
        self.requeued_after_error = 0
        self.skipped_requeued = 0
        self.requeue_failed = 0

    async def read_failed(self, db: AsyncSession, ids: list[UUID], exc: Exception) -> bool:
        self.requeue_failed += len(ids)
        await _group_failed(db, f"{self.event_prefix}_read_failed", self.event_prefix, ids, exc)
        return False  # its rows are not read again one at a time

    async def row_read_failed(self, db: AsyncSession, ids: list[UUID], exc: Exception) -> bool:
        # Not reached (``read_failed`` never asks for a row's own read); were
        # it, the rows would count as a group whose read failed.
        return await self.read_failed(db, ids, exc)

    async def patch_failed(
        self, db: AsyncSession | None, patch: PlannedPatch[Any], exc: Exception
    ) -> None:
        from services.content_chunk_writer import requeue_embedding

        try:
            if patch.embedded and db is None:
                raise RuntimeError("no session to re-queue the embedding")
            requeued = patch.embedded and await requeue_embedding(
                cast(AsyncSession, db), patch.memory_id, reason=self.reason
            )
        except Exception as requeue_exc:
            self.requeue_failed += 1
            logger.warning(
                f"{self.event_prefix}_requeue_failed",
                memory_id=str(patch.memory_id),
                **_extra(patch, "error_class", "requeue_error_class"),
                error_class=type(exc).__name__,
                requeue_error_class=type(requeue_exc).__name__,
            )
            return
        if requeued:
            self.requeued_after_error += 1
        else:
            self.skipped_requeued += 1
        # a row queued already may have no point yet: not a fault
        (logger.warning if requeued or not isinstance(exc, QdrantError) else logger.info)(
            f"{self.event_prefix}_failed",
            memory_id=str(patch.memory_id),
            **_extra(patch, "error_class", "requeued"),
            error_class=type(exc).__name__,
            requeued=requeued,
        )

    async def commit_failed(self, db: AsyncSession, ids: list[UUID], exc: Exception) -> None:
        await _group_failed(db, f"{self.event_prefix}_commit_failed", self.event_prefix, ids, exc)


async def _group_failed(
    db: AsyncSession, event: str, event_prefix: str, ids: list[UUID], exc: Exception
) -> None:
    """A group's read or commit failed: roll it back, then log ``event`` with
    the group's ids (a failed rollback is ``<prefix>_tx_end_failed``)."""
    await _rollback_or_log(db, event_prefix)
    logger.warning(event, memory_ids=[str(i) for i in ids], error_class=type(exc).__name__)


def _log_tx_end_failed(event_prefix: str, exc: Exception) -> None:
    logger.warning(f"{event_prefix}_tx_end_failed", error_class=type(exc).__name__)


async def _rollback_or_log(db: AsyncSession, event_prefix: str) -> bool:
    """Roll the group's transaction back; a failed rollback is logged, not
    raised. Returns whether the rollback worked."""
    try:
        await db.rollback()
    except Exception as exc:
        _log_tx_end_failed(event_prefix, exc)
        return False
    return True


def _connection_lost(exc: Exception) -> bool:
    """Whether a read failed on the connection rather than on a row: the
    database could not be reached (``OSError``: refused, timed out), the
    pool had no connection to give (SQLAlchemy's ``TimeoutError``), or the
    connection broke (an ``InterfaceError`` or an invalidated connection).
    Every row's own read would then fail, and wait, the same way (#2433)."""
    if isinstance(exc, DBAPIError):
        return exc.connection_invalidated or isinstance(exc, InterfaceError)
    return isinstance(exc, (OSError, PoolTimeoutError))


def _extra(patch: PlannedPatch[Any], *own: str) -> dict[str, Any]:
    """``patch.log_fields`` without the keys a failure log line sets itself."""
    return {k: v for k, v in patch.log_fields.items() if k not in {"memory_id", *own}}


async def share_lock_rows(
    db: AsyncSession,
    ids: Sequence[UUID],
    *,
    columns: Sequence[Any] | None = None,
    live_only: bool = False,
) -> dict[UUID, Any]:
    """``ids``' rows, locked ``FOR SHARE`` in id order.

    Args:
        db: The session (its transaction holds the locks).
        ids: The memories.
        columns: The columns to read; None reads the ``Memory`` rows, with
            ``populate_existing`` so a row the session already holds is
            refreshed from the locked read.
        live_only: Leave out tombstones.
    """
    stmt = select(Memory) if columns is None else select(*columns)
    stmt = stmt.where(Memory.id.in_(ids))
    if live_only:
        stmt = stmt.where(Memory.deleted_at.is_(None))
    stmt = stmt.order_by(Memory.id).with_for_update(read=True)
    if columns is None:
        stmt = stmt.execution_options(populate_existing=True)
        return {memory.id: memory for memory in (await db.execute(stmt)).scalars()}
    return {row.id: row for row in await db.execute(stmt)}


async def sync_payloads_after_commit(
    db: AsyncSession | None,
    items: Sequence[ItemT],
    *,
    memory_id: Callable[[ItemT], UUID],
    plan: Callable[[ItemT, Mapping[UUID, Any] | None], PlannedPatch[DataT] | None],
    apply: Callable[[PlannedPatch[DataT]], Awaitable[None]],
    on_failure: PayloadFailurePolicy,
    columns: Sequence[Any] | None = None,
    live_only: bool = False,
    lock_timeout: str | None = None,
) -> None:
    """Patch ``items``' vector payloads after the caller's commit, in groups.

    Called AFTER the caller's transaction committed, in the same session (each
    group is a fresh transaction). Per group of ``PAYLOAD_SYNC_GROUP`` items,
    in the order given: the rows are read ``FOR SHARE`` in id order
    (``share_lock_rows``), each item is planned (``plan(item, rows)``; None
    skips it) and applied (``apply``), and the group commits, releasing the
    locks. A failure goes to ``on_failure``; nothing here raises for the
    vector store's sake. When a group's read fails and the policy asks for
    it, the group's rows are then worked one at a time, each the same way
    in a transaction of its own, until a row's failed read makes the policy
    stop (#2433).

    Args:
        db: The session, its write committed; None applies what ``plan``
            builds without reading (and without a transaction).
        items: What to patch, in group order.
        memory_id: An item's memory id.
        plan: Builds an item's patch from the rows its read locked (None
            only when there is no session: a read that fails plans
            nothing); returns None to skip the item. Counters for skips are
            the caller's.
        apply: Applies a planned patch; an exception goes to
            ``on_failure.patch_failed``.
        on_failure: The failure policy.
        columns: ``share_lock_rows``' columns (None: the ``Memory`` rows).
        live_only: ``share_lock_rows``' tombstone filter.
        lock_timeout: When given, each group's transaction sets it
            (``SET LOCAL``) before its read, so the read waits at most that
            long on a row another transaction holds; a read past it fails
            like any other (``on_failure.read_failed``). None: no statement.
    """

    async def sync(group: Sequence[ItemT], ids: list[UUID]) -> Exception | None:
        """One transaction: read ``group``'s rows, plan and apply each item,
        commit. Returns the read's error (nothing planned, the transaction
        left to the policy), else None."""
        rows: dict[UUID, Any] | None = None
        if db is not None:
            try:
                if lock_timeout is not None:
                    await db.execute(_SET_LOCK_TIMEOUT_SQL, {"value": lock_timeout})
                rows = await share_lock_rows(db, ids, columns=columns, live_only=live_only)
            except Exception as exc:
                return exc
        for item in group:
            patch = plan(item, rows)
            if patch is None:
                continue
            try:
                await apply(patch)
            except Exception as exc:
                await on_failure.patch_failed(db, patch, exc)
        if rows is not None and db is not None:
            try:
                await db.commit()  # releases the share locks
            except Exception as exc:
                await on_failure.commit_failed(db, ids, exc)
        return None

    for start in range(0, len(items), PAYLOAD_SYNC_GROUP):
        group = items[start : start + PAYLOAD_SYNC_GROUP]
        ids = [memory_id(item) for item in group]
        exc = await sync(group, ids)
        if exc is None or db is None or not await on_failure.read_failed(db, ids, exc):
            continue
        for n, (item, item_id) in enumerate(zip(group, ids, strict=True)):
            row_exc = await sync([item], [item_id])
            if row_exc is not None and not await on_failure.row_read_failed(db, ids[n:], row_exc):
                break  # the rest of the group is not read either


__all__ = [
    "PAYLOAD_SYNC_GROUP",
    "PayloadFailurePolicy",
    "PlannedPatch",
    "RequeueEmbeddingOnFailure",
    "SwallowFailures",
    "share_lock_rows",
    "sync_payloads_after_commit",
]
