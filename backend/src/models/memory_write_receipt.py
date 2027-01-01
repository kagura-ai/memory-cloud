"""Receipts of writes under an idempotency key: one memory plus its observations (#3345).

``remember`` with ``observations`` takes an ``idempotency_key``, and an append
(``append_memory``, #3416) always has one. The key is scoped to the caller, the
context and the caller scope: which client of the account wrote, as an opaque
value, or '' for ``remember``. The receipt row is inserted at the start of the
write's own transaction and carries the ids it made, so it exists only if the
memory was committed, and a second request with the same key waits for the first
one on the primary key. A key is honoured as long as its memory row exists, in the
trash included: the receipt goes with it. A context merge copies the memory and
its observations, not the receipt: the key means nothing in the target.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base


class MemoryWriteReceipt(Base):
    """What a write stored under one idempotency key: ids and a digest.

    ``context_id`` has no foreign key: the write inserts its receipt
    before it locks the workspace row, and a foreign key would lock the context
    row there, in the opposite order to a workspace delete. A deleted context
    takes the receipt with it through the memory.
    """

    __tablename__ = "memory_write_receipts"

    context_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    # The caller's user id. Erasure and user deletion delete the subject's rows.
    user_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    # #3416: which client of the account wrote it, as an opaque value; '' for ``remember``.
    caller_scope: Mapped[str] = mapped_column(
        String(96), primary_key=True, default="", server_default=text("''")
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    # models.management_schemas.digest of the normalized request.
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # NULL only inside the transaction that inserted the row.
    memory_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("memories.id", name="fk_memory_write_receipts_memory", ondelete="CASCADE"),
        nullable=True,
    )
    # In request order.
    measurement_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=False, server_default=text("'{}'::uuid[]")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    # The memory's delete cascades here.
    __table_args__ = (Index("idx_memory_write_receipts_memory", "memory_id"),)
