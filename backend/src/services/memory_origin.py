"""Who wrote a memory and by which path, for the agent that reads it (#3288).

``recall`` rows (its ``user_facts`` rows and the recall component of the agent
bootstrap included) and the MCP ``reference`` carry one field, ``origin``, when
the memory is not the caller's own manual write. Without the field the row is
the caller's own (or a linked account's), written without an agent credential.

Every value is read from columns and logs only the server writes; nothing the
client sends (``details``, tags, ``source_type``, ``client``) decides it:

- ``connector``: ``source_type='connector'``, or ``source='resource_ingest'``
  (the resource indexer);
- ``turns``: a stored conversation turn (``source='conversation_turn'``);
- ``agent``: the last write came through an agent credential
  (``Memory.agent_id``);
- ``member``: another user created it;
- ``sleep``: Sleep changed the row after its last edit: it merged a duplicate
  into it, or changed its type. The text is still the author's.

One memory can match several. The first in the order above is returned: who
wrote the text says more than what maintenance did to the row afterwards, so
``sleep`` appears only on a row that would otherwise carry nothing.

A row names no user: ``member`` says "someone else", never who.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Any, Final
from uuid import UUID

from sqlalchemy import ColumnElement, Text, exists, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.memory import (
    REVISION_KIND_UPDATED,
    REVISION_WRITER_SLEEP,
    SOURCE_TYPE_CONNECTOR,
    TURN_SOURCE,
    Memory,
    MemoryRevision,
)
from models.sleep import SLEEP_ACTION_MERGE, SleepAction, SleepReport
from services.identity_link_service import linked_user_ids
from utils.logger import get_logger

logger = get_logger(__name__)

ORIGIN_CONNECTOR: Final = "connector"
ORIGIN_TURNS: Final = "turns"
ORIGIN_AGENT: Final = "agent"
ORIGIN_MEMBER: Final = "member"
ORIGIN_SLEEP: Final = "sleep"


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
    log is its only record. A shadow merge changes neither row, and a rolled
    back run put the winner's tags back: neither counts.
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
        SleepReport.id == SleepAction.report_id,
        SleepReport.status != "rolled_back",
        ~edited_since,
    )


def _origin(row: Any, own: Collection[str]) -> str | None:
    """The origin of one selected row, or ``None`` for the caller's own write."""
    from services.resource_indexer import INDEXER_SOURCE

    if row.source_type == SOURCE_TYPE_CONNECTOR or row.source == INDEXER_SOURCE:
        return ORIGIN_CONNECTOR
    if row.source == TURN_SOURCE:
        return ORIGIN_TURNS
    if row.agent_id is not None:
        return ORIGIN_AGENT
    if row.user_id not in own:
        return ORIGIN_MEMBER
    return ORIGIN_SLEEP if row.by_sleep else None


async def load_origins(
    db: AsyncSession, memory_ids: Iterable[UUID], *, user_id: str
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

    Returns:
        Memory id to origin. A memory without an entry is the caller's own.
    """
    ids = set(memory_ids)
    if not ids:
        return {}
    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    select(
                        Memory.id,
                        Memory.user_id,
                        Memory.agent_id,
                        Memory.source,
                        Memory.source_type,
                        or_(_retyped_by_sleep(), _merged_by_sleep()).label("by_sleep"),
                    ).where(Memory.id.in_(ids))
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
