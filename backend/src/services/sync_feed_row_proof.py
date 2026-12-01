"""A feed's completion proof, kept per record between reads (#3069).

``canonical_index_complete`` compares every record of a feed with its memory
row, content included, so its cost grows with the feed. A page that polls one
run's search state would pay it on every request although nothing changed.
This module answers the same question for the two read routes and keeps the
answer per record, keyed on the row versions it was computed on.

Row versions. PostgreSQL writes a new tuple for every ``UPDATE`` and an
inserted or deleted row joins or leaves the set, so ``(id, xmin, ctid)`` of
the record's ``sync_records`` row and of each live ``memories`` row joined to
it (``feed_memory``) names exactly the inputs of the record's verdict, for any
writer, raw SQL included. Reading them touches no ``content`` or ``payload``.
The other inputs are the scope: the installation's id, context and slug, the
context creator (the author every indexed row carries) and the server's start
time.

One snapshot. Every read is one statement, so the versions, the scope and the
verdicts it returns describe one snapshot (no row can come and go between a
version read and a proof). A held verdict is reused only for a record whose
version and scope read the same now; a record that moved, or is new, is
proved again, and a restricted proof is accepted only when every record
outside its list still has its held version.

Bounds. A row version could name a different tuple only after the 32-bit
transaction counter came round, or after the database went back in time
under a running process (a restore, a promoted standby that lost
transactions). So an entry is dropped when the server's start time changed or
its transaction horizon went backwards, and a full proof runs again when the
last one is ``MAX_AGE_SECONDS`` old or ``XID_HORIZON`` transactions back,
restricted proofs in between included.

The entries are process-local and checked against the database on every read,
so nothing has to invalidate them. ``finish_stopping`` and every caller that
gates a transition use ``canonical_index_complete`` (``index_status`` without
``memo``), never these entries.
"""

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from uuid import UUID

from cachetools import TTLCache
from sqlalchemy import (
    BigInteger,
    Text,
    case,
    cast,
    func,
    literal,
    literal_column,
    null,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from models.auth import Context
from models.memory import Memory
from models.sync_feed import SyncFeed, SyncRecord
from models.sync_installation import SyncInstallation
from services import sync_management

MAX_HELD_RECORDS = 100_000
"""Records held per process, over all feeds; a larger feed is proved per read."""
RESTRICTED_PROOF_MAX = 1_000
"""More moved records than this are proved with the whole feed."""
MAX_AGE_SECONDS = 3600
"""A full proof at least this often per held feed."""
XID_HORIZON = 2**31
"""A full proof before the transaction counter moved this far since the last."""


@dataclass(frozen=True)
class Read:
    """What one statement saw: scope, transaction horizon, versions, failures."""

    scope: tuple
    creator: str | None
    xmax: int
    versions: Mapping[UUID, str]
    failing: frozenset[UUID]


@dataclass(frozen=True)
class Held:
    """A feed's verdicts per record, and the full proof they descend from."""

    scope: tuple
    xmax: int
    versions: Mapping[UUID, str]
    failing: frozenset[UUID]
    proved_at: float
    proved_xmax: int


def _size(held: Held) -> int:
    return max(1, len(held.versions))


_held: TTLCache[UUID, Held] = TTLCache[UUID, Held](
    maxsize=MAX_HELD_RECORDS, ttl=MAX_AGE_SECONDS, getsizeof=_size
)


def _clock() -> float:
    return time.monotonic()


def forget() -> None:
    """Drop every held entry of this process."""
    _held.clear()


# System columns of the two tables, qualified: neither is aliased below.
_RECORD_XMIN = literal_column("sync_records.xmin")
_RECORD_CTID = literal_column("sync_records.ctid")
_MEMORY_XMIN = literal_column("memories.xmin")
_MEMORY_CTID = literal_column("memories.ctid")


async def _read(
    db: AsyncSession,
    installation: SyncInstallation,
    feed_id: UUID,
    prove: Sequence[UUID] | None,
    *,
    prove_all: bool = False,
) -> Read:
    """One statement: the scope, the versions of every record and, for the
    records in ``prove`` (every record with ``prove_all``), their verdicts.

    A record fails exactly when ``canonical_index_complete`` would name it:
    a live record without exactly one current row, a deleted record with a
    live row. The content comparison runs only for the proved records.
    """
    creator = (
        select(Context.created_by).where(Context.id == installation.context_id).scalar_subquery()
    )
    proved = None if prove_all else SyncRecord.id.in_(list(prove or ()))
    stale = func.bool_or(sync_management.memory_not_current(creator))
    if proved is not None:
        stale = stale.filter(proved)
    failing = case(
        (SyncRecord.payload.is_(None), func.count(Memory.id) > 0),
        else_=func.coalesce((func.count(Memory.id) != 1) | stale, False),
    )
    if proved is not None:
        failing = case((proved, failing), else_=None)
    memory_version = (
        cast(Memory.id, Text) + "/" + cast(_MEMORY_XMIN, Text) + "/" + cast(_MEMORY_CTID, Text)
    )
    records = (
        select(
            SyncRecord.id.label("record_id"),
            (
                func.min(cast(_RECORD_XMIN, Text))
                + "/"
                + func.min(cast(_RECORD_CTID, Text))
                + "|"
                + func.coalesce(
                    func.string_agg(memory_version, aggregate_order_by(literal(","), Memory.id)), ""
                )
            ).label("version"),
            (failing if prove_all or prove else null()).label("failing"),
        )
        .join(SyncFeed)
        .outerjoin(Memory, sync_management.feed_memory(installation))
        .where(SyncFeed.installation_id == installation.id, SyncRecord.feed_id == feed_id)
        .group_by(SyncRecord.id)
        .subquery()
    )
    scalars = select(
        creator.label("creator"),
        func.pg_postmaster_start_time().label("started"),
        cast(cast(func.pg_snapshot_xmax(func.pg_current_snapshot()), Text), BigInteger).label(
            "xmax"
        ),
    ).subquery()
    rows = (
        await db.execute(
            select(
                scalars.c.creator,
                scalars.c.started,
                scalars.c.xmax,
                records.c.record_id,
                records.c.version,
                records.c.failing,
            ).select_from(scalars.outerjoin(records, true()))
        )
    ).all()
    first = rows[0]
    started: datetime = first.started
    scope = (
        installation.id,
        installation.context_id,
        installation.resource_id,
        first.creator,
        started,
    )
    versions = {row.record_id: row.version for row in rows if row.record_id is not None}
    return Read(
        scope=scope,
        creator=first.creator,
        xmax=int(first.xmax),
        versions=MappingProxyType(versions),
        failing=frozenset(row.record_id for row in rows if row.failing is True),
    )


def _usable(held: Held, read: Read) -> bool:
    """Same scope and server history, and the last full proof recent enough."""
    return (
        read.scope == held.scope
        and read.xmax >= held.xmax
        and read.xmax - held.proved_xmax < XID_HORIZON
        and _clock() - held.proved_at < MAX_AGE_SECONDS
    )


def _hold(feed_id: UUID, held: Held) -> None:
    try:
        _held[feed_id] = held
    except ValueError:  # a feed larger than the whole cache is not held
        _held.pop(feed_id, None)


async def feed_rows_current(
    db: AsyncSession, installation: SyncInstallation, feed_id: UUID
) -> bool:
    """``canonical_index_complete(db, installation, feed_id=feed_id)``, reusing
    the verdicts of records whose rows did not change since they were proved.
    """
    seen = await _read(db, installation, feed_id, None)
    if seen.creator is None:  # no context, or no creator: the proof's own answer
        _held.pop(feed_id, None)
        return await sync_management.canonical_index_complete(db, installation, feed_id=feed_id)
    held = _held.get(feed_id)
    if held is not None and _usable(held, seen):
        moved = [rid for rid, version in seen.versions.items() if held.versions.get(rid) != version]
        if not moved:  # unchanged, or only records that left the feed
            failing = held.failing & seen.versions.keys()
            if seen.versions != held.versions:
                _hold(feed_id, _carried(held, seen, failing))
            return not failing
        if len(moved) <= RESTRICTED_PROOF_MAX:
            proved = await _read(db, installation, feed_id, moved)
            moved_ids = set(moved)
            if _usable(held, proved) and all(
                held.versions.get(rid) == version
                for rid, version in proved.versions.items()
                if rid not in moved_ids
            ):
                failing = ((held.failing - moved_ids) & proved.versions.keys()) | proved.failing
                _hold(feed_id, _carried(held, proved, failing))
                return not failing
    proved = await _read(db, installation, feed_id, None, prove_all=True)
    if proved.creator is None:
        _held.pop(feed_id, None)
        return await sync_management.canonical_index_complete(db, installation, feed_id=feed_id)
    _hold(
        feed_id,
        Held(
            scope=proved.scope,
            xmax=proved.xmax,
            versions=proved.versions,
            failing=proved.failing,
            proved_at=_clock(),
            proved_xmax=proved.xmax,
        ),
    )
    return not proved.failing


def _carried(held: Held, read: Read, failing: frozenset[UUID]) -> Held:
    """A restricted result: the read's state, the last full proof's age."""
    return Held(
        scope=read.scope,
        xmax=read.xmax,
        versions=read.versions,
        failing=failing,
        proved_at=held.proved_at,
        proved_xmax=held.proved_xmax,
    )
