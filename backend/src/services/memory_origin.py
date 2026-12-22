"""Who wrote a memory and by which path, for the agent that reads it (#3288).

``recall`` rows (its ``user_facts`` rows and the recall component of the agent
bootstrap included) and the MCP ``reference`` carry one field, ``origin``, when
the memory is not the caller's own manual write. Without the field the text was
last written under the caller's account (or a linked one) without an agent or a
connector credential: by hand, or by a client signed in as the caller.

Every value is read from columns and logs only the server writes; nothing the
client sends (``details``, tags, ``source_type``, ``client``) decides it:

- ``connector``: ``source_type='connector'``, ``source='resource_ingest'`` (the
  resource indexer), or ``source='connector_write'`` (stored with a connector's
  shared write key), or the text was last edited with such a key;
- ``turns``: a stored conversation turn (``source='conversation_turn'``);
- ``agent``: the text was last written through an agent credential;
- ``member``: the text was last written by another user;
- ``sleep``: Sleep changed the row after its last edit: it merged a duplicate
  into it, or changed its type. The text is still the author's.

One memory can match several. The first in the order above is returned: who
wrote the text says more than what maintenance did to the row afterwards, so
``sleep`` appears only on a row that would otherwise carry nothing.

Who wrote the text comes from the revision log: the newest row that created it or
changed one of its text fields, less the edits a session rollback reverted. A
retag, an importance change, a forget and restore, or a transfer of the row to
another account changes neither the text nor its writer; two accounts of one
person count as one when they are linked (``identity_link_service``). ``Memory.agent_id`` is
not read: it names the last agent to touch the row. When the log does not hold
the write (a text older than the log, a context merge's copy), the row's author
counts, with what the merge carried (``Memory.carried_text_origin``).

A row names no user: ``member`` says "someone else", never who.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Text,
    and_,
    column,
    exists,
    false,
    func,
    literal,
    or_,
    select,
    true,
    values,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from models.memory import (
    CONNECTOR_WRITE_SOURCE,
    REVISION_KIND_CREATED,
    REVISION_KIND_UPDATED,
    REVISION_WRITER_API,
    REVISION_WRITER_ROLLBACK,
    REVISION_WRITER_SLEEP,
    SOURCE_TYPE_CONNECTOR,
    TURN_SOURCE,
    Memory,
    MemoryRevision,
)
from models.sleep import SLEEP_ACTION_MERGE, SleepAction
from services.identity_link_service import linked_user_ids
from services.memory_versions import (
    PRIOR_CONNECTOR_KEY,
    PRIOR_RESTORED_FROM_KEY,
    TEXT_EDIT_READ_CHUNK,
    revision_changed_field,
)
from utils.logger import get_logger

logger = get_logger(__name__)

ORIGIN_CONNECTOR: Final = "connector"
ORIGIN_TURNS: Final = "turns"
ORIGIN_AGENT: Final = "agent"
ORIGIN_MEMBER: Final = "member"
ORIGIN_SLEEP: Final = "sleep"

_TEXT_FIELDS: Final = ("summary", "context_summary", "content")
_MAX_VERSION: Final = 2**31 - 1  # ``memory_revisions.version`` is an int4
_FIRST_EDIT: Final = 2  # a creation is version 1


@dataclass(frozen=True)
class _Writer:
    """The logged write a text comes from."""

    user_id: str
    agent: bool
    connector: bool


def _text_events(newest: Any) -> ColumnElement[bool]:
    """The revisions that decide whose text a memory holds: its creation, an
    edit of a text field, and a session rollback, which names the versions it
    reverted even when it changed no text itself."""
    return and_(
        newest.writer.in_((REVISION_WRITER_API, REVISION_WRITER_ROLLBACK)),
        or_(
            newest.kind == REVISION_KIND_CREATED,
            and_(
                newest.kind == REVISION_KIND_UPDATED,
                or_(
                    and_(
                        newest.writer == REVISION_WRITER_ROLLBACK,
                        newest.prior.has_key(PRIOR_RESTORED_FROM_KEY),
                    ),
                    *(revision_changed_field(newest, field) for field in _TEXT_FIELDS),
                ),
            ),
        ),
    )


async def _text_writers(
    db: AsyncSession, memory_ids: Iterable[UUID], version: int | None = None
) -> dict[UUID, _Writer]:
    """The writer of each memory's text, up to ``version``; absent when the log
    does not hold the write (a text older than the log, a merge's copy).

    Reads backwards and only as far as needed: the newest deciding revision of
    each memory (``idx_memory_revisions_memory``), since a revision holds the
    whole overwritten text. It is a write, and settles the memory, or a session
    rollback; then the next round looks below the versions that one reverted.
    A rollback that names no version reverted every edit (the rule of
    ``memory_versions.text_edit_times``), which leaves the creation.
    """
    below = dict.fromkeys(memory_ids, _MAX_VERSION if version is None else version + 1)
    writers: dict[UUID, _Writer] = {}
    while below:
        wanted = values(
            column("memory_id", MemoryRevision.memory_id.type),
            column("below", MemoryRevision.version.type),
            name="wanted",
        ).data(list(below.items()))
        revision = aliased(MemoryRevision)
        newest = (
            select(
                revision.version,
                revision.writer,
                revision.actor_user_id,
                revision.agent_id,
                revision.prior.has_key(PRIOR_CONNECTOR_KEY).label("connector"),
                revision.prior[PRIOR_RESTORED_FROM_KEY].astext.label("restored_from"),
            )
            .where(
                revision.memory_id == wanted.c.memory_id,
                revision.version < wanted.c.below,
                _text_events(revision),
            )
            .order_by(revision.version.desc(), revision.id.desc())
            .limit(1)
            .lateral("newest")
        )
        rows = await db.execute(select(wanted.c.memory_id, newest).join(newest, true()))
        below = {}
        for row in rows:
            if row.writer == REVISION_WRITER_API:
                writers[row.memory_id] = _Writer(
                    row.actor_user_id, row.agent_id is not None, bool(row.connector)
                )
                continue
            try:
                restored_from = int(row.restored_from)
            except (TypeError, ValueError):
                restored_from = _FIRST_EDIT
            # Never above the rollback itself, so every round moves down.
            below[row.memory_id] = min(restored_from, row.version)
    return writers


def _member_mark(user_id: str, salt: str | None = None) -> str:
    """``member`` with a salted digest of the writer, for ``carried_text_origin``:
    the writer's own accounts can be recognised, and no user id is stored."""
    salt = salt or secrets.token_hex(8)
    digest = hashlib.sha256(f"{salt}:{user_id}".encode()).hexdigest()[:32]
    return f"{ORIGIN_MEMBER}:{salt}:{digest}"


def _is_marked(mark: str, own: Collection[str]) -> bool:
    """Whether one of the accounts ``own`` is the writer ``_member_mark`` names."""
    salt = mark.split(":")[1]
    return any(_member_mark(user_id, salt) == mark for user_id in own)


async def carried_text_origins(db: AsyncSession, memories: Iterable[Any]) -> dict[UUID, str]:
    """What a context merge writes to each copy's ``carried_text_origin``.

    The copy has no revision log, so what the source's log says about its text's
    writer travels as a kind: ``connector``, ``agent``, or, when somebody other
    than the row's author wrote it, ``member`` with a digest (``_member_mark``). A source whose log does not
    hold the write passes on what it carries itself. Absent: the author's own.
    """
    memories = list(memories)
    writers: dict[UUID, _Writer] = {}
    for start in range(0, len(memories), TEXT_EDIT_READ_CHUNK):
        chunk = memories[start : start + TEXT_EDIT_READ_CHUNK]
        writers.update(await _text_writers(db, [mem.id for mem in chunk]))
    linked: dict[str, Collection[str]] = {}
    origins: dict[UUID, str] = {}
    for mem in memories:
        writer = writers.get(mem.id)
        if writer is None:
            if mem.carried_text_origin:
                origins[mem.id] = mem.carried_text_origin
        elif writer.connector:
            origins[mem.id] = ORIGIN_CONNECTOR
        elif writer.agent:
            origins[mem.id] = ORIGIN_AGENT
        elif writer.user_id != mem.user_id:
            if mem.user_id not in linked:
                linked[mem.user_id] = await linked_user_ids(db, mem.user_id)
            if writer.user_id not in linked[mem.user_id]:
                origins[mem.id] = _member_mark(writer.user_id)
    return origins


def _retyped_by_sleep() -> ColumnElement[bool]:
    """The row's current version was written by Sleep (a lane retype, #3245)."""
    return exists().where(
        MemoryRevision.memory_id == Memory.id,
        MemoryRevision.version == Memory.version,
        MemoryRevision.kind == REVISION_KIND_UPDATED,
        MemoryRevision.writer == REVISION_WRITER_SLEEP,
    )


def _merged_by_sleep() -> ColumnElement[bool]:
    """A merge folded a duplicate into the row, and nobody edited it since.

    A merge writes the winner's tags without a revision (#3019), so the audit
    log is its only record. A shadow merge changes neither row and does not
    count. A rolled back run does: it restores the duplicate, not the tags.
    """
    edited_since = exists().where(
        # Tied to the action, the query right around it: a nested EXISTS does
        # not reach the outermost ``memories`` row by itself.
        MemoryRevision.memory_id == SleepAction.memory_id,
        MemoryRevision.kind == REVISION_KIND_UPDATED,
        MemoryRevision.writer != REVISION_WRITER_SLEEP,
        MemoryRevision.at > SleepAction.created_at,
    )
    return exists().where(
        SleepAction.memory_id == Memory.id,
        # A literal: the planner matches the partial index by its predicate.
        SleepAction.action_type == literal(SLEEP_ACTION_MERGE, literal_execute=True),
        func.coalesce(SleepAction.details.op("->>", return_type=Text)("mode"), "remove")
        != "shadow",
        ~edited_since,
    )


def _origin(row: Any, writer: _Writer | None, own: Collection[str]) -> str | None:
    """One memory's origin for a caller who is ``own``; None: their own write."""
    from services.resource_indexer import INDEXER_SOURCE

    carried = row.carried_text_origin if writer is None else None
    if (
        (writer is not None and writer.connector)
        or carried == ORIGIN_CONNECTOR
        or row.source_type == SOURCE_TYPE_CONNECTOR
        or row.source in (INDEXER_SOURCE, CONNECTOR_WRITE_SOURCE)
    ):
        return ORIGIN_CONNECTOR
    if row.source == TURN_SOURCE:
        return ORIGIN_TURNS
    if (writer is not None and writer.agent) or carried == ORIGIN_AGENT:
        return ORIGIN_AGENT
    if carried is not None:
        others = not _is_marked(carried, own)
    else:
        others = (row.user_id if writer is None else writer.user_id) not in own
    if others:
        return ORIGIN_MEMBER
    return ORIGIN_SLEEP if row.by_sleep else None


async def load_origins(
    db: AsyncSession, memory_ids: Iterable[UUID], *, user_id: str, version: int | None = None
) -> dict[UUID, str]:
    """The origin of each memory that is not ``user_id``'s own manual write.

    Two statements for the whole page (the rows by primary key, the newest text
    revision of each), one more per session rollback in a row, plus one read of
    the caller's linked accounts when a row has another author. The ids must be
    memories the caller was already allowed to read.

    Fail-soft, in a savepoint: an error is logged and the reply goes out
    without the field, since a read must not fail for an annotation.

    Args:
        db: The request's session.
        memory_ids: The memories the reply ships.
        user_id: The caller.
        version: Read the text as of this version (a historical ``reference``);
            what Sleep did to the live row is then left out.

    Returns:
        Memory id to origin. A memory without an entry is the caller's own.
    """
    ids = set(memory_ids)
    if not ids:
        return {}
    by_sleep = false() if version is not None else or_(_retyped_by_sleep(), _merged_by_sleep())
    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    select(
                        Memory.id,
                        Memory.user_id,
                        Memory.source,
                        Memory.source_type,
                        Memory.carried_text_origin,
                        by_sleep.label("by_sleep"),
                    ).where(Memory.id.in_(ids))
                )
            ).all()
            writers = await _text_writers(db, ids, version)
            own: Collection[str] = {user_id}
            unlogged = [row for row in rows if row.id not in writers]
            authors = {row.user_id for row in unlogged}
            authors.update(writer.user_id for writer in writers.values())
            if authors - {user_id} or any(row.carried_text_origin for row in unlogged):
                own = await linked_user_ids(db, user_id)
    except Exception as exc:  # noqa: BLE001 — an annotation never fails a read
        logger.warning("memory_origin_failed", error_class=type(exc).__name__)
        return {}
    origins = {row.id: _origin(row, writers.get(row.id), own) for row in rows}
    return {memory_id: origin for memory_id, origin in origins.items() if origin is not None}


async def attach_origins(db: AsyncSession, rows: Iterable[Any], *, user_id: str) -> None:
    """Set ``origin`` on each ``MemoryResponse`` of a reply that needs one."""
    rows = list(rows)
    origins = await load_origins(db, (row.memory_id for row in rows), user_id=user_id)
    for row in rows:
        if origin := origins.get(row.memory_id):
            row.origin = origin
