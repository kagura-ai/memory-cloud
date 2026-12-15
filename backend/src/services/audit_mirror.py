"""Stdout mirror of the audit trails (#3166).

With ``AUDIT_STDOUT_MIRROR`` naming one or more trails (``audit_logs``,
``operation_history``, ``access_events``), every stored row of those trails is
also written to the process's standard output as one JSON line: the
``kagura-audit-event/1`` envelope of ``services.audit_envelope`` (the same
object the export writes, without ``query_hash``) under
``{"logger": "kagura.audit", "level": "info", "event": "audit_event"}``. A log
agent that keeps the lines whose ``logger`` is ``kagura.audit`` ships a copy of
the trails out of the database as they are written.

**Off by default, installed by the API process only.** ``install_audit_mirror``
registers the session listeners at start-up (``api.main.lifespan``) when the
setting names a trail; with the default nothing is registered and no write
path changes. CLIs never install it: the export CLI's stdout is the export,
and the rows CLIs write reach the copy through the export.

**When a line is written.** Only for a row that was stored, after its
transaction committed:

- ``audit_logs``: ``after_flush`` builds the envelope of every ``AuditLog`` the
  flush inserted (``id`` and ``created_at`` come back from the INSERT) and
  queues it on the session; the root transaction's ``after_commit`` writes it.
  This is the one choke point of the trail: every writer, request handlers and
  background tasks (the sign-in rows of #3164) alike, inserts through the ORM.
- ``operation_history``: the writer's INSERT (``operation_history_writer``)
  returns the stored row when the trail is mirrored (a row that came back was
  stored: entitled, not a duplicate) and queues its envelope the same way.
- ``access_events``: ``record_memory_access_event`` hands its rows over right
  after its own commit (``schedule_access_events``); a task of their own reads
  back ``context_private`` (one SELECT for all of them, only for the rows whose
  INSERT computed it) and writes the lines. The writer's 0.5 s deadline covers
  its checkout, insert and commit only, so a slow read back or log pipe
  neither holds the caller nor turns a stored row into a dropped one.

Queued lines are keyed by the transaction they were recorded in (the savepoint
when one is open, else the root): a rolled-back savepoint drops its own lines
only, a rolled-back or closed root transaction drops all of its lines, so a
session used again after a rollback never prints rows that were not stored.

**Fail-open.** Building or writing a line never raises: an exception in
``after_commit`` would surface from ``commit()`` after the database commit
succeeded. A failure logs ``audit_mirror_emit_failed`` with the trail and the
error class. So a line is written at most once; a crash between the commit and
the write, a failed write or a process without the mirror loses it, and the
export (``(trail, id)`` is unique) is the reconciliation path.

**Blocking write.** ``sys.stdout.write`` and ``flush`` under the lock structlog's
``PrintLogger`` holds for the same stream (it writes a message and its newline
as two writes, so a line written under another lock could land between them
and join two JSON objects on one line), in the event loop: a stalled log pipe stalls the process. The operator sizes the
log pipeline (``docs/ops/audit-trails.md``, "Forwarding to a log platform").
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from collections.abc import Callable, Iterable, Sequence
from contextlib import aclosing
from typing import Any

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session, SessionTransaction
from sqlalchemy.orm.attributes import set_committed_value

from config.settings import AUDIT_STDOUT_MIRROR_TRAILS as MIRROR_TRAILS
from utils.logger import get_logger

logger = get_logger(__name__)

LOGGER_NAME = "kagura.audit"
EVENT_NAME = "audit_event"
# Lines queued in a session and not written yet: ``(transaction, trail, envelope)``.
_INFO_KEY = "audit_mirror"

# Used only when structlog's per-stream lock cannot be had (see _lock_for).
_write_lock = threading.Lock()
_trails: frozenset[str] = frozenset()
# Access-event lines still being written (``schedule_access_events``), held so
# a task is not garbage-collected before it ran.
_pending: set[asyncio.Task[None]] = set()


def mirrored(trail: str) -> bool:
    """Whether this process mirrors ``trail``."""
    return trail in _trails


def mirrored_trails() -> frozenset[str]:
    """The trails this process mirrors (empty when the mirror is not installed)."""
    return _trails


def install_audit_mirror(trails: Iterable[str]) -> frozenset[str]:
    """Mirror ``trails`` in this process from now on; returns the set installed.

    An empty set installs nothing (the default). Idempotent: a second call
    replaces the set and registers the listeners once.
    """
    global _trails
    wanted = frozenset(trails)
    unknown = wanted.difference(MIRROR_TRAILS)
    if unknown:
        raise ValueError(f"unknown audit trail(s): {', '.join(sorted(unknown))}")
    if not wanted:
        return _trails
    _trails = wanted
    for name, listener in _LISTENERS:
        if not event.contains(Session, name, listener):
            event.listen(Session, name, listener)
    logger.info("audit_mirror_installed", trails=sorted(wanted))
    return wanted


def uninstall_audit_mirror() -> None:
    """Remove the listeners and forget the trails (tests, shutdown)."""
    global _trails
    _trails = frozenset()
    for name, listener in _LISTENERS:
        if event.contains(Session, name, listener):
            event.remove(Session, name, listener)


# --- writing a line --------------------------------------------------------------------


def _failed(trail: str, exc: BaseException) -> None:
    """Log a lost line. Never raises, even when the log stream itself is gone."""
    try:
        logger.error("audit_mirror_emit_failed", trail=trail, error_type=type(exc).__name__)
    except Exception:  # noqa: BLE001, S110 — stdout closed: nothing left to tell
        pass


def _lock_for(stream: Any) -> Any:
    """The lock structlog's ``PrintLogger`` takes for *stream*, else the module lock.

    Application logs reach stdout through ``structlog.PrintLoggerFactory``
    (``utils/logger.py``), whose ``print`` writes the message and the newline
    separately under a lock shared per stream. Taking that lock keeps a mirror
    line from landing between the two. The helper is private to structlog, so a
    version without it falls back to the module lock.
    """
    try:
        from structlog._output import _get_lock_for_file

        return _get_lock_for_file(stream)
    except Exception:  # noqa: BLE001 — fall back rather than lose the line
        return _write_lock


def write_line(trail: str, envelope: dict[str, Any]) -> None:
    """Write one envelope as one JSON line to stdout and flush. Never raises."""
    try:
        line = json.dumps(
            {"logger": LOGGER_NAME, "level": "info", "event": EVENT_NAME, **envelope},
            separators=(",", ":"),
            ensure_ascii=True,
        )
        stream = sys.stdout
        with _lock_for(stream):
            stream.write(line + "\n")
            stream.flush()
    except Exception as exc:  # noqa: BLE001 — fail-open: the row is stored
        _failed(trail, exc)


# --- queueing until the commit -----------------------------------------------------------


def _root(transaction: SessionTransaction) -> SessionTransaction:
    while transaction.parent is not None:
        transaction = transaction.parent
    return transaction


def _within(transaction: SessionTransaction, ancestor: SessionTransaction) -> bool:
    """Whether ``transaction`` is ``ancestor`` or nested in it."""
    current: SessionTransaction | None = transaction
    while current is not None:
        if current is ancestor:
            return True
        current = current.parent
    return False


def queue_line(session: Session, trail: str, build: Callable[[], dict[str, Any]]) -> None:
    """Queue the envelope ``build()`` returns until the root transaction commits.

    Never raises: a failure to build loses the line, not the write.
    """
    try:
        transaction = session.get_nested_transaction() or session.get_transaction()
        if transaction is None:
            return
        envelope = build()
        session.info.setdefault(_INFO_KEY, []).append((transaction, trail, envelope))
    except Exception as exc:  # noqa: BLE001 — fail-open
        _failed(trail, exc)


def _queue_audit_logs(session: Session, flush_context: Any) -> None:
    """``after_flush``: queue the envelope of every ``AuditLog`` just inserted.

    ``session.new`` still lists the objects pending before the flush; a flush
    of named objects (``flush([obj])``) leaves the others pending, so only the
    states this flush handled (``flush_context.states``) are queued: a row is
    queued once, by the flush that inserted it.
    """
    if "audit_logs" not in _trails:
        return
    from models.auth import AuditLog

    try:
        handled = flush_context.states
        inserted = [
            obj for obj in session.new if isinstance(obj, AuditLog) and inspect(obj) in handled
        ]
    except Exception as exc:  # noqa: BLE001 — fail-open
        _failed("audit_logs", exc)
        return
    if not inserted:
        return
    from services.audit_envelope import audit_log_event

    for row in inserted:
        queue_line(session, "audit_logs", lambda row=row: audit_log_event(row))


def _write_committed(session: Session) -> None:
    """``after_commit``: write the lines of the root transaction that committed.

    The event also fires when a savepoint is released; those lines wait for
    their root.
    """
    try:
        entries = session.info.get(_INFO_KEY)
        if not entries or session.in_nested_transaction():
            return
        root = session.get_transaction()
        if root is None:
            return
        due = [entry for entry in entries if _root(entry[0]) is root]
        session.info[_INFO_KEY] = [entry for entry in entries if _root(entry[0]) is not root]
    except Exception as exc:  # noqa: BLE001 — never fail a commit that happened
        _failed("unknown", exc)
        return
    for _transaction, trail, envelope in due:
        write_line(trail, envelope)


def _drop_rolled_back(session: Session, previous_transaction: SessionTransaction) -> None:
    """``after_soft_rollback``: drop the lines of the rolled-back transaction
    (a savepoint's own, or a root's all)."""
    try:
        entries = session.info.get(_INFO_KEY)
        if entries:
            session.info[_INFO_KEY] = [
                entry for entry in entries if not _within(entry[0], previous_transaction)
            ]
    except Exception as exc:  # noqa: BLE001 — fail-open
        _failed("unknown", exc)


def _drop_ended(session: Session, transaction: SessionTransaction) -> None:
    """``after_transaction_end`` of a root: nothing of it is written any more.

    After a commit its lines are already out; after a rollback or a close
    without a commit they must never be (the session may be used again).
    """
    try:
        if transaction.parent is not None:
            return
        entries = session.info.get(_INFO_KEY)
        if entries:
            session.info[_INFO_KEY] = [
                entry for entry in entries if _root(entry[0]) is not transaction
            ]
    except Exception as exc:  # noqa: BLE001 — fail-open
        _failed("unknown", exc)


_LISTENERS: tuple[tuple[str, Callable[..., None]], ...] = (
    ("after_flush", _queue_audit_logs),
    ("after_commit", _write_committed),
    ("after_soft_rollback", _drop_rolled_back),
    ("after_transaction_end", _drop_ended),
)


# --- the two writers that do not go through ``after_flush`` ------------------------------


def queue_operation_history_rows(session: Session, rows: Iterable[Any]) -> None:
    """Queue the envelopes of operation history rows an INSERT returned."""
    from services.audit_envelope import operation_history_event

    for row in rows:
        queue_line(session, "operation_history", lambda row=row: operation_history_event(row))


def schedule_access_events(rows: Sequence[Any]) -> None:
    """Write the lines of access events their writer has just committed.

    Called inside the writer's deadline-bound task, right after its commit: the
    work runs on a task of its own, so neither the read back nor the stdout
    write counts against that deadline. Never raises.
    """
    if "access_events" not in _trails or not rows:
        return
    try:
        rows = list(rows)
        # ``context_private`` given to the INSERT as a subquery is not returned
        # by it; the other attributes stay loaded (``expire_on_commit=False``).
        unread = [row.id for row in rows if "context_private" in inspect(row).unloaded]
        task = asyncio.get_running_loop().create_task(_emit_access_events(rows, unread))
    except Exception as exc:  # noqa: BLE001 — fail-open: the rows are stored
        _failed("access_events", exc)
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _read_context_privacy(ids: list[int]) -> dict[int, bool | None]:
    """``context_private`` of stored access events: one SELECT, own session."""
    from db.base import get_db
    from models.memory_access_event import MemoryAccessEvent

    async with aclosing(get_db()) as gen:
        async for db in gen:
            result = await db.execute(
                select(MemoryAccessEvent.id, MemoryAccessEvent.context_private).where(
                    MemoryAccessEvent.id.in_(ids)
                )
            )
            return dict(result.tuples().all())
    return {}


async def _emit_access_events(rows: list[Any], unread: list[int]) -> None:
    from services.audit_envelope import access_event_event

    try:
        if unread:
            privacy = await _read_context_privacy(unread)
            for row in rows:
                if row.id in privacy:
                    set_committed_value(row, "context_private", privacy[row.id])
    except Exception as exc:  # noqa: BLE001 — fail-open: the rows are stored
        _failed("access_events", exc)
        return
    for row in rows:
        try:
            envelope = access_event_event(row, include_query_hash=False)
        except Exception as exc:  # noqa: BLE001 — fail-open
            _failed("access_events", exc)
            continue
        write_line("access_events", envelope)


async def wait_for_pending_lines(timeout: float | None = None) -> None:
    """Wait until the access-event lines handed over so far are written
    (tests; the API's shutdown, bounded)."""
    if _pending:
        await asyncio.wait(set(_pending), timeout=timeout)
