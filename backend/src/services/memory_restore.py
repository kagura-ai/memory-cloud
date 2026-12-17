"""Restoring one forgotten memory (#3216): which tombstones may come back, and why not.

``MemoryService.restore_forgotten`` brings back the tombstone a caller's
``forget`` left, by ``memory_id``, until the cleanup purge removes the row.
Every other tombstone is refused with a reason (``ConflictError`` with
``reason``; REST 409, MCP ``not_restorable``). The un-forget itself is
``rollback_session``'s (``session_rollback.unforget_row``), written as an API
event (``writer='api'``).

A tombstone is a caller's forget when the newest ``forgotten`` revision of the
row was written by the API at the row's ``deleted_at`` by the row's
``deleted_by``, and no connector retirement proof names the row. Both forget
paths stamp one value into ``deleted_at`` and the event's ``at``. The capacity
purge, member removal, context deletion and stored-turn retention write no
such event; account erasure and member cleanup clear ``deleted_by``; a
connector's retirement of a manual row writes one and leaves a proof.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import ERASED_AUTHOR_EMBEDDING_ERROR
from models.memory import (
    REVISION_KIND_FORGOTTEN,
    REVISION_WRITER_API,
    REVISION_WRITER_ROLLBACK,
    SLEEP_TOMBSTONE_DELETED_BY,
    TURN_SOURCE,
    Memory,
    MemoryRevision,
    resource_owned_predicate,
)

REASON_MERGED_BY_SLEEP = "merged_by_sleep"
REASON_RESOURCE_ROW = "resource_row"
REASON_AUTHOR_ERASED = "author_erased"
REASON_ROLLED_BACK = "rolled_back"
REASON_REPLACED = "replaced"
REASON_TURN_NOT_PRIVATE = "turn_not_private"
REASON_NOT_FORGOTTEN = "not_forgotten"

#: Every refusal reason, in the order they are judged.
RESTORE_REFUSAL_REASONS: tuple[str, ...] = (
    REASON_MERGED_BY_SLEEP,
    REASON_RESOURCE_ROW,
    REASON_AUTHOR_ERASED,
    REASON_ROLLED_BACK,
    REASON_REPLACED,
    REASON_TURN_NOT_PRIVATE,
    REASON_NOT_FORGOTTEN,
)

# Written for the caller of either surface; no tool name, so the REST answer
# and the google view read the same.
_REFUSAL_MESSAGES: dict[str, str] = {
    REASON_MERGED_BY_SLEEP: (
        "This memory was merged into another one by Sleep maintenance, not deleted by forget; "
        "undo that Sleep run to bring it back."
    ),
    REASON_RESOURCE_ROW: (
        "This memory belongs to a connected resource; it comes back when the source "
        "indexes the document again."
    ),
    REASON_AUTHOR_ERASED: "This memory's author was erased; it cannot come back.",
    REASON_ROLLED_BACK: (
        "This memory was removed by a session rollback, not by forget; it cannot be restored "
        "on its own."
    ),
    REASON_REPLACED: (
        "A newer memory with the same external_id replaced this one; restoring it would leave two."
    ),
    REASON_TURN_NOT_PRIVATE: (
        "This stored conversation turn can only come back into a private context without a "
        "share key."
    ),
    REASON_NOT_FORGOTTEN: (
        "This memory was not deleted by forget (it was removed by a cleanup, a context or "
        "account deletion, or a connector), so it cannot be restored here."
    ),
}

#: ``note`` of a restore that brought the memory back.
RESTORED_NOTE = (
    "Searchable once re-embedded. The graph edges the delete removed are not restored. "
    "An older memory this one superseded may be visible in search results beside it again; "
    "if a newer memory superseded this one, that link may be gone too and both are visible."
)
#: ``note`` of a call on a memory that is not deleted.
LIVE_NOTE = "This memory is not deleted; nothing changed."


def refusal_message(reason: str) -> str:
    """The caller's text for a refusal ``reason``."""
    return _REFUSAL_MESSAGES[reason]


def is_turn_row(memory: Any) -> bool:
    """Whether ``memory`` is a stored conversation turn (#3091)."""
    return memory.source == TURN_SOURCE


async def refusal_reason(db: AsyncSession, memory: Memory, *, private_context: bool) -> str | None:
    """Why the tombstone ``memory`` may not be restored, or ``None`` when it may.

    Call under the row lock, on a row whose ``deleted_at`` is set. The stored
    turn's private-target rule is the caller's (it needs the workspace lock).

    Args:
        db: The session that holds the row lock.
        memory: The locked tombstone.
        private_context: Whether its context is private (an ``external_id``
            there names a row of the owner's linked accounts too, #1803).
    """
    from models.sync_management import SyncManualRetirement

    if memory.deleted_by in SLEEP_TOMBSTONE_DELETED_BY:
        return REASON_MERGED_BY_SLEEP
    if await db.scalar(select(exists().where(Memory.id == memory.id, resource_owned_predicate()))):
        return REASON_RESOURCE_ROW
    if (
        memory.embedding_suppressed_at is not None
        or memory.embedding_error == ERASED_AUTHOR_EMBEDDING_ERROR
    ):
        return REASON_AUTHOR_ERASED
    newest = (
        await db.execute(
            select(MemoryRevision.writer, MemoryRevision.at, MemoryRevision.actor_user_id)
            .where(
                MemoryRevision.memory_id == memory.id,
                MemoryRevision.kind == REVISION_KIND_FORGOTTEN,
            )
            .order_by(MemoryRevision.id.desc())
            .limit(1)
        )
    ).one_or_none()
    this_tombstone = (
        newest is not None
        and memory.deleted_by is not None
        and newest.at == memory.deleted_at
        and newest.actor_user_id == memory.deleted_by
    )
    if not this_tombstone:
        return REASON_NOT_FORGOTTEN
    assert newest is not None
    if newest.writer == REVISION_WRITER_ROLLBACK:
        return REASON_ROLLED_BACK
    if newest.writer != REVISION_WRITER_API:
        return REASON_NOT_FORGOTTEN
    if await db.scalar(select(exists().where(SyncManualRetirement.memory_id == memory.id))):
        return REASON_NOT_FORGOTTEN
    if memory.resource_id is not None and memory.context_id is not None:
        from repositories.memory import MemoryRepository

        successors = await MemoryRepository(db).list_by_resource_id(
            memory.resource_id,
            memory.context_id,
            memory.user_id,
            include_linked=private_context,
            limit=1,
        )
        if successors:
            return REASON_REPLACED
    return None
