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
  shared write key), or a part of the text was last edited with such a key;
- ``turns``: a stored conversation turn (``source='conversation_turn'``);
- ``agent``: a part of the text was last written through an agent credential;
- ``member``: a part of the text was last written by another user;
- ``sleep``: Sleep changed the row after its last edit: it merged a duplicate
  into it, or changed its type. The text is still the author's;
- ``unknown``: nothing tells who wrote a part of the text (``_author_unsure``,
  and an old session rollback that does not say what it reverted), or the lookup
  failed. It comes before ``sleep``.

One memory can match several. The first in the order above is returned: who
wrote the text says more than what maintenance did to the row afterwards, so
``sleep`` appears only on a row that would otherwise carry nothing.

Who wrote the text comes from the revision log, for each text field on its own (so
a corrected summary does not hide whose content it is): the newest row that created
it or changed it, less the edits a session rollback reverted. A
retag, an importance change, a forget and restore, or a transfer of the row to
another account changes neither the text nor its writer; two accounts of one
person count as one when they are linked (``identity_link_service``). ``Memory.agent_id`` is
not read: it names the last agent to touch the row. When the log does not hold
the write (a text older than the log, a context merge's copy), the row's author
counts, with what the merge carried (``Memory.carried_text_origin``), unless
that is unsure too (``_author_unsure``).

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
    String,
    Text,
    and_,
    any_,
    case,
    column,
    exists,
    false,
    func,
    literal,
    or_,
    select,
    true,
    type_coerce,
    update,
    values,
)
from sqlalchemy.dialects.postgresql import JSONB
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
    ORIGIN_TEXT_FIELDS,
    PRIOR_CONNECTOR_KEY,
    PRIOR_ERASED_KEY,
    PRIOR_RESTORED_FROM_KEY,
    TEXT_EDIT_READ_CHUNK,
    revision_log_began_query,
)
from utils.logger import get_logger

logger = get_logger(__name__)

ORIGIN_CONNECTOR: Final = "connector"
ORIGIN_TURNS: Final = "turns"
ORIGIN_AGENT: Final = "agent"
ORIGIN_MEMBER: Final = "member"
ORIGIN_SLEEP: Final = "sleep"
ORIGIN_UNKNOWN: Final = "unknown"

# ``Memory.source`` of a row an admin's context recovery rebuilt.
ADMIN_RECOVERY_SOURCE: Final = "admin_recovery"

_MAX_VERSION: Final = 2**31 - 1  # ``memory_revisions.version`` is an int4
# Each statement of the lookup, waiting for a lock included.
LOOKUP_STATEMENT_TIMEOUT_MS: Final = 2000
_FIRST_EDIT: Final = 2  # a creation is version 1


@dataclass(frozen=True)
class _Writer:
    """Who wrote a part of a memory's text: a logged write, or what a context
    merge carried (``mark``: a member known only by ``_member_mark``)."""

    user_id: str | None = None
    agent: bool = False
    connector: bool = False
    mark: str | None = None
    unknown: bool = False

    def is_one_of(self, own: Collection[str]) -> bool:
        if self.mark is not None:
            return _is_marked(self.mark, own)
        return self.user_id in own


def _changed_field(revision: Any, field: ColumnElement[str]) -> ColumnElement[bool]:
    """Whether an ``updated`` revision changed ``field``. From ``text_fields``;
    a row older than that column answers from ``prior``, which has to be loaded
    whole (the CASE keeps that away from the other rows)."""
    return case(
        (revision.text_fields.is_not(None), field == any_(revision.text_fields)),
        else_=or_(revision.prior.has_key(field), revision.prior[PRIOR_ERASED_KEY].has_key(field)),
    )


async def _logged_writers(
    db: AsyncSession, memory_ids: Iterable[UUID], version: int | None = None
) -> dict[tuple[UUID, str], _Writer]:
    """The writer of each text field of each memory, up to ``version``; absent
    when the log does not hold the write (older than the log, a merge's copy).

    Reads backwards by ``idx_memory_revisions_memory``: the newest revision that
    wrote the field, or a session rollback. A rollback names the lowest version
    it reverted, also when it changed no text itself, and the next round looks
    below that. One that names none (they predate #2266) and changed the field
    put back the creation when it reverted the only edit; after more edits
    nothing tells whose text it put back.
    """
    bound = _MAX_VERSION if version is None else version + 1
    below = {(memory_id, field): bound for memory_id in memory_ids for field in ORIGIN_TEXT_FIELDS}
    writers: dict[tuple[UUID, str], _Writer] = {}
    while below:
        wanted = values(
            column("memory_id", MemoryRevision.memory_id.type),
            column("field", String),
            column("below", MemoryRevision.version.type),
            name="wanted",
        ).data([(memory_id, field, limit) for (memory_id, field), limit in below.items()])
        revision = aliased(MemoryRevision)
        changed = _changed_field(revision, wanted.c.field)
        newest = (
            select(
                revision.version,
                revision.writer,
                revision.actor_user_id,
                revision.agent_id,
                changed.label("changed"),
                revision.prior.has_key(PRIOR_CONNECTOR_KEY).label("connector"),
                revision.prior[PRIOR_RESTORED_FROM_KEY].astext.label("restored_from"),
            )
            .where(
                revision.memory_id == wanted.c.memory_id,
                revision.version < wanted.c.below,
                or_(
                    and_(
                        revision.kind == REVISION_KIND_CREATED,
                        revision.writer == REVISION_WRITER_API,
                    ),
                    and_(
                        revision.kind == REVISION_KIND_UPDATED,
                        or_(
                            revision.writer == REVISION_WRITER_ROLLBACK,
                            and_(revision.writer == REVISION_WRITER_API, changed),
                        ),
                    ),
                ),
            )
            .order_by(revision.version.desc(), revision.id.desc())
            .limit(1)
            .lateral("newest")
        )
        rows = await db.execute(
            select(wanted.c.memory_id, wanted.c.field, newest).join(newest, true())
        )
        below = {}
        for row in rows:
            key = (row.memory_id, row.field)
            if row.writer == REVISION_WRITER_API:
                writers[key] = _Writer(
                    row.actor_user_id, row.agent_id is not None, bool(row.connector)
                )
                continue
            try:
                restored_from = int(row.restored_from)
            except (TypeError, ValueError):
                if row.changed and row.version > _FIRST_EDIT + 1:
                    writers[key] = _Writer(unknown=True)
                    continue
                restored_from = _FIRST_EDIT if row.changed else row.version
            # Never above the rollback itself, so every round moves down.
            below[key] = min(restored_from, row.version)
    return writers


async def _text_writers(
    db: AsyncSession,
    rows: Collection[Any],
    *,
    version: int | None = None,
    written: Collection[str] | None = None,
) -> dict[UUID, set[_Writer]]:
    """Everyone who wrote a part of the text each of ``rows`` holds.

    ``rows`` carry ``id``, ``user_id``, ``carried_text_origin``,
    ``author_unsure`` and ``has_<field>`` flags; an empty field has no writer. ``written``
    names the fields that hold text at ``version``. A field the log does not
    know is ``_unlogged_writer``'s.
    """
    logged = await _logged_writers(db, [row.id for row in rows], version)
    writers: dict[UUID, set[_Writer]] = {}
    for row in rows:
        fields = written if written is not None else [f for f in ORIGIN_TEXT_FIELDS if _has(row, f)]
        writers[row.id] = {
            logged.get((row.id, field)) or _unlogged_writer(row, field, unsure=row.author_unsure)
            for field in fields
        }
    return writers


def _author_unsure() -> ColumnElement[bool]:
    """Whether ``user_id`` may not be the writer of the texts the row's log does
    not hold.

    An admin's context recovery rebuilds a row from its search point, which does
    not say who wrote it. A merge before ``carried_text_origin`` existed left no
    trace of the writer either: such a copy carries an edit time, or keeps a
    creation time at which every new memory was already logged (f93 marked those
    it found; this holds for the ones the previous release still made during the
    upgrade). A row older than
    the log is its author's, as far as anything tells.
    """
    return and_(
        Memory.carried_text_origin.is_(None),
        or_(
            func.coalesce(Memory.source, "") == ADMIN_RECOVERY_SOURCE,
            Memory.carried_text_edited_at.is_not(None),
            func.coalesce(
                Memory.created_at >= revision_log_began_query().scalar_subquery(), false()
            ),
        ),
    )


def _unlogged_writer(row: Any, field: str, *, unsure: bool) -> _Writer:
    """Who wrote a field the log does not know: whom ``carried_text_origin``
    names, else the row's author unless that is ``unsure``."""
    if unsure:
        return _Writer(unknown=True)
    carried = (row.carried_text_origin or {}).get(field)
    if carried is None:
        return _Writer(row.user_id)
    if carried == ORIGIN_UNKNOWN:
        return _Writer(unknown=True)
    if carried in (ORIGIN_AGENT, ORIGIN_CONNECTOR):
        return _Writer(agent=carried == ORIGIN_AGENT, connector=carried == ORIGIN_CONNECTOR)
    return _Writer(mark=carried)


def _has(row: Any, field: str) -> bool:
    return bool(
        getattr(row, f"has_{field}") if hasattr(row, f"has_{field}") else getattr(row, field)
    )


def _kind(writers: Collection[_Writer], own: Collection[str]) -> str | None:
    """The first origin in the documented order that a part of the text has."""
    if any(writer.connector for writer in writers):
        return ORIGIN_CONNECTOR
    if any(writer.agent for writer in writers):
        return ORIGIN_AGENT
    if not all(writer.unknown or writer.is_one_of(own) for writer in writers):
        return ORIGIN_MEMBER
    if any(writer.unknown for writer in writers):
        return ORIGIN_UNKNOWN
    return None


def _member_mark(user_id: str) -> str:
    """``member`` with a salted digest of the writer, for ``carried_text_origin``:
    the writer's own accounts can be recognised, and no user id is stored.
    Account erasure replaces it with the bare word (``clear_member_marks``)."""
    salt = secrets.token_hex(8)
    return f"{ORIGIN_MEMBER}:{salt}:{_digest(salt, user_id)}"


def _digest(salt: str, user_id: str) -> str:
    return hashlib.sha256(f"{salt}:{user_id}".encode()).hexdigest()[:32]


def _is_marked(mark: str, own: Collection[str]) -> bool:
    """Whether one of the accounts ``own`` is the writer ``_member_mark`` names.
    A bare ``member`` (an erased writer) is nobody's."""
    _, _, rest = mark.partition(":")
    salt, _, digest = rest.partition(":")
    return bool(digest) and any(_digest(salt, user_id) == digest for user_id in own)


def _field_marked_as(memory: Any, field: str, user_id: str) -> ColumnElement[bool]:
    mark = memory.carried_text_origin[field].astext
    salt = func.split_part(mark, ":", 2)
    digest = func.encode(func.sha256(func.convert_to(salt + ":" + user_id, "UTF8")), "hex")
    return and_(
        mark.like(f"{ORIGIN_MEMBER}:%"), func.split_part(mark, ":", 3) == func.left(digest, 32)
    )


def marked_as(memory: Any, user_id: str) -> ColumnElement[bool]:
    """``_is_marked`` in SQL, for any text field. A sequential scan: account
    erasure only."""
    return or_(*(_field_marked_as(memory, field, user_id) for field in ORIGIN_TEXT_FIELDS))


async def clear_member_marks(db: AsyncSession, user_id: str) -> None:
    """Account erasure: no mark can be matched to ``user_id`` any more. The
    rows still say another member wrote the text. The caller holds their locks
    (``lock_subject_memories``)."""
    for field in ORIGIN_TEXT_FIELDS:
        await db.execute(
            update(Memory)
            .where(_field_marked_as(Memory, field, user_id))
            .values(
                carried_text_origin=Memory.carried_text_origin.op("||")(
                    type_coerce({field: ORIGIN_MEMBER}, JSONB)
                )
            )
            .execution_options(synchronize_session=False)
        )


async def keep_writer_on_transfer(
    db: AsyncSession, from_user_id: str, *where: ColumnElement[bool]
) -> None:
    """Before ``memories.user_id`` moves to another account: mark ``from_user_id``
    as the writer of the texts only that column attributes to them, which are
    those of a row whose log holds no creation. An unsure author stays unsure.
    The caller commits."""
    mark = _member_mark(from_user_id)
    kept = case(
        (_author_unsure(), type_coerce(dict.fromkeys(ORIGIN_TEXT_FIELDS, ORIGIN_UNKNOWN), JSONB)),
        else_=type_coerce(dict.fromkeys(ORIGIN_TEXT_FIELDS, mark), JSONB),
    )
    await db.execute(
        update(Memory)
        .where(
            Memory.user_id == from_user_id,
            *where,
            ~exists().where(
                MemoryRevision.memory_id == Memory.id, MemoryRevision.kind == REVISION_KIND_CREATED
            ),
        )
        .values(
            carried_text_origin=kept.op("||")(
                func.coalesce(Memory.carried_text_origin, type_coerce({}, JSONB))
            )
        )
        .execution_options(synchronize_session=False)
    )


async def carried_text_origins(
    db: AsyncSession, memories: Iterable[Any]
) -> dict[UUID, dict[str, str]]:
    """What a context merge writes to each copy's ``carried_text_origin``.

    The copy has no revision log, so what the source's log says about the writer
    of each text field travels as a kind: ``connector``, ``agent``, ``unknown``,
    or a ``_member_mark`` when somebody other than the row's author wrote it. The
    author's own fields are absent; a row that is all theirs carries ``{}``.
    """
    memories = list(memories)
    linked: dict[str, Collection[str]] = {}
    origins: dict[UUID, dict[str, str]] = {}
    for start in range(0, len(memories), TEXT_EDIT_READ_CHUNK):
        chunk = memories[start : start + TEXT_EDIT_READ_CHUNK]
        ids = [mem.id for mem in chunk]
        logged = await _logged_writers(db, ids)
        unsure = set(
            await db.scalars(select(Memory.id).where(Memory.id.in_(ids), _author_unsure()))
        )
        for mem in chunk:
            carried: dict[str, str] = {}
            for field in ORIGIN_TEXT_FIELDS:
                writer = logged.get((mem.id, field)) or _unlogged_writer(
                    mem, field, unsure=mem.id in unsure
                )
                if writer == _Writer(mem.user_id):
                    continue
                if mem.user_id not in linked:
                    linked[mem.user_id] = await linked_user_ids(db, mem.user_id)
                kind = _kind([writer], linked[mem.user_id])
                if kind == ORIGIN_MEMBER:
                    kind = writer.mark or _member_mark(str(writer.user_id))
                if kind is not None:
                    carried[field] = kind
            origins[mem.id] = carried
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


def _origin(row: Any, writers: Collection[_Writer], own: Collection[str]) -> str | None:
    """One memory's origin for a caller who is ``own``; None: their own write."""
    from services.resource_indexer import INDEXER_SOURCE

    kind = _kind(writers, own)
    if (
        kind == ORIGIN_CONNECTOR
        or row.source_type == SOURCE_TYPE_CONNECTOR
        or row.source in (INDEXER_SOURCE, CONNECTOR_WRITE_SOURCE)
    ):
        return ORIGIN_CONNECTOR
    if row.source == TURN_SOURCE:
        return ORIGIN_TURNS
    return kind or (ORIGIN_SLEEP if row.by_sleep else None)


async def _set_statement_timeout(db: AsyncSession, value: str | None) -> None:
    await db.execute(select(func.set_config("statement_timeout", value or "0", True)))


async def load_origins(
    db: AsyncSession,
    memory_ids: Iterable[UUID],
    *,
    user_id: str,
    version: int | None = None,
    written: Collection[str] | None = None,
) -> dict[UUID, str]:
    """The origin of each memory that is not ``user_id``'s own manual write.

    Two statements for the whole page (the rows by primary key, the newest
    write of each text field), one more per session rollback in a row, plus one read of
    the caller's linked accounts when a row has another author. The ids must be
    memories the caller was already allowed to read.

    Fail-soft, in a savepoint: a read must not fail for an annotation, so an
    error is logged and every row says ``unknown``. No field would claim that
    they are the caller's own. Each statement is bounded by
    ``LOOKUP_STATEMENT_TIMEOUT_MS``, so a slow or blocked one ends the same way.

    Args:
        db: The request's session.
        memory_ids: The memories the reply ships.
        user_id: The caller.
        version: Read the text as of this version (a historical ``reference``);
            what Sleep did to the live row is then left out.
        written: The text fields that hold text at ``version``.

    Returns:
        Memory id to origin. A memory without an entry is the caller's own.
    """
    ids = set(memory_ids)
    if not ids:
        return {}
    by_sleep = false() if version is not None else or_(_retyped_by_sleep(), _merged_by_sleep())
    try:
        async with db.begin_nested():
            previous = await db.scalar(select(func.current_setting("statement_timeout")))
            await _set_statement_timeout(db, str(LOOKUP_STATEMENT_TIMEOUT_MS))
            rows = (
                await db.execute(
                    select(
                        Memory.id,
                        Memory.user_id,
                        Memory.source,
                        Memory.source_type,
                        Memory.carried_text_origin,
                        _author_unsure().label("author_unsure"),
                        # ``octet_length`` reads no stored text.
                        *(
                            (func.coalesce(func.octet_length(getattr(Memory, field)), 0) > 0).label(
                                f"has_{field}"
                            )
                            for field in ORIGIN_TEXT_FIELDS
                        ),
                        by_sleep.label("by_sleep"),
                    ).where(Memory.id.in_(ids))
                )
            ).all()
            writers = await _text_writers(db, rows, version=version, written=written)
            own: Collection[str] = {user_id}
            if any(_kind(wrote, own) == ORIGIN_MEMBER for wrote in writers.values()):
                own = await linked_user_ids(db, user_id)
            # The request goes on under its own timeout; on an error the
            # savepoint's rollback restores it.
            await _set_statement_timeout(db, previous)
    except Exception as exc:  # noqa: BLE001 — an annotation never fails a read
        logger.warning("memory_origin_failed", error_class=type(exc).__name__)
        return dict.fromkeys(ids, ORIGIN_UNKNOWN)
    origins = {row.id: _origin(row, writers[row.id], own) for row in rows}
    return {memory_id: origin for memory_id, origin in origins.items() if origin is not None}


async def attach_origins(db: AsyncSession, rows: Iterable[Any], *, user_id: str) -> None:
    """Set ``origin`` on each ``MemoryResponse`` of a reply that needs one."""
    rows = list(rows)
    origins = await load_origins(db, (row.memory_id for row in rows), user_id=user_id)
    for row in rows:
        if origin := origins.get(row.memory_id):
            row.origin = origin
