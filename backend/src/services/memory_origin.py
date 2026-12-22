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

Who wrote the text is the newest revision that created it or changed one of its
text fields; after a session rollback, the writer of the text it put back. A retag, an importance change, a forget and restore, or a transfer
of the row to another account changes neither the text nor its writer. A row the
log says nothing about (older than the log, or a context merge's copy) is read
from ``Memory.user_id`` and ``Memory.agent_id``.

A row names no user: ``member`` says "someone else", never who.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Any, Final
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Text,
    and_,
    case,
    exists,
    false,
    func,
    literal,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from models.memory import (
    CONNECTOR_WRITE_SOURCE,
    REVISION_KIND_CREATED,
    REVISION_KIND_UPDATED,
    REVISION_WRITER_API,
    REVISION_WRITER_ERASURE,
    REVISION_WRITER_ROLLBACK,
    REVISION_WRITER_SLEEP,
    SOURCE_TYPE_CONNECTOR,
    TURN_SOURCE,
    Memory,
    MemoryRevision,
)
from models.sleep import SLEEP_ACTION_MERGE, SleepAction
from services.identity_link_service import linked_user_ids
from services.memory_versions import PRIOR_CONNECTOR_KEY, PRIOR_RESTORED_FROM_KEY
from utils.logger import get_logger

logger = get_logger(__name__)

ORIGIN_CONNECTOR: Final = "connector"
ORIGIN_TURNS: Final = "turns"
ORIGIN_AGENT: Final = "agent"
ORIGIN_MEMBER: Final = "member"
ORIGIN_SLEEP: Final = "sleep"

_TEXT_FIELDS: Final = ("summary", "context_summary", "content")


def _wrote_text(revision: Any) -> ColumnElement[bool]:
    """Whether a revision of the row created it or changed one of its text fields."""
    return and_(
        revision.memory_id == Memory.id,
        or_(
            revision.kind == REVISION_KIND_CREATED,
            and_(
                revision.kind == REVISION_KIND_UPDATED,
                revision.prior.has_any(array(_TEXT_FIELDS)),
            ),
        ),
    )


def _text_writer(version: int | None) -> tuple[Any, Any]:
    """The newest revision that wrote the row's text, up to ``version``.

    A session rollback puts back a text somebody else may have written, so its
    own revision only says how far back to look: below ``restored_from``.

    Returns:
        Two laterals to join in this order; the second is the writer.
    """
    newest = aliased(MemoryRevision)
    last = select(
        case(
            (
                newest.writer == REVISION_WRITER_ROLLBACK,
                func.coalesce(newest.prior[PRIOR_RESTORED_FROM_KEY].as_integer(), newest.version),
            ),
            else_=newest.version + 1,
        ).label("before")
    ).where(
        _wrote_text(newest), newest.writer.not_in((REVISION_WRITER_SLEEP, REVISION_WRITER_ERASURE))
    )
    if version is not None:
        last = last.where(newest.version <= version)
    text = last.order_by(newest.version.desc(), newest.id.desc()).limit(1).lateral("text")

    revision = aliased(MemoryRevision)
    writer = (
        select(
            revision.actor_user_id,
            revision.agent_id,
            revision.prior.has_key(PRIOR_CONNECTOR_KEY).label("connector"),
        )
        .where(
            _wrote_text(revision),
            revision.writer == REVISION_WRITER_API,
            revision.version < text.c.before,
        )
        .order_by(revision.version.desc(), revision.id.desc())
        .limit(1)
        .lateral("text_writer")
    )
    return text, writer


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


def _origin(row: Any, own: Collection[str]) -> str | None:
    """The origin of one selected row, or ``None`` for the caller's own write."""
    from services.resource_indexer import INDEXER_SOURCE

    if (
        row.connector
        or row.source_type == SOURCE_TYPE_CONNECTOR
        or row.source in (INDEXER_SOURCE, CONNECTOR_WRITE_SOURCE)
    ):
        return ORIGIN_CONNECTOR
    if row.source == TURN_SOURCE:
        return ORIGIN_TURNS
    if row.agent_id is not None:
        return ORIGIN_AGENT
    if row.user_id not in own:
        return ORIGIN_MEMBER
    return ORIGIN_SLEEP if row.by_sleep else None


async def load_origins(
    db: AsyncSession, memory_ids: Iterable[UUID], *, user_id: str, version: int | None = None
) -> dict[UUID, str]:
    """The origin of each memory that is not ``user_id``'s own manual write.

    One statement by primary key for the whole page, plus one read of the
    caller's linked accounts when a row has another author. The ids must be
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
    text, writer = _text_writer(version)
    logged = writer.c.actor_user_id.is_not(None)
    by_sleep = false() if version is not None else or_(_retyped_by_sleep(), _merged_by_sleep())
    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    select(
                        Memory.id,
                        func.coalesce(writer.c.actor_user_id, Memory.user_id).label("user_id"),
                        case((logged, writer.c.agent_id), else_=Memory.agent_id).label("agent_id"),
                        writer.c.connector,
                        Memory.source,
                        Memory.source_type,
                        by_sleep.label("by_sleep"),
                    )
                    .select_from(Memory)
                    .outerjoin(text, true())
                    .outerjoin(writer, true())
                    .where(Memory.id.in_(ids))
                )
            ).all()
            own: Collection[str] = {user_id}
            if any(row.user_id != user_id for row in rows):
                own = await linked_user_ids(db, user_id)
    except Exception as exc:  # noqa: BLE001 — an annotation never fails a read
        logger.warning("memory_origin_failed", error_class=type(exc).__name__)
        return {}
    return {row.id: origin for row in rows if (origin := _origin(row, own)) is not None}


async def attach_origins(db: AsyncSession, rows: Iterable[Any], *, user_id: str) -> None:
    """Set ``origin`` on each ``MemoryResponse`` of a reply that needs one."""
    rows = list(rows)
    origins = await load_origins(db, (row.memory_id for row in rows), user_id=user_id)
    for row in rows:
        if origin := origins.get(row.memory_id):
            row.origin = origin
