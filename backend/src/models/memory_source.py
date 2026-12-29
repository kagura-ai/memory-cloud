"""Which client registration a memory came from (#3346).

One row per verified client registration and workspace. ``public_id`` is what
``memories.source_ref`` stores and readers see: a random id, so it neither names
nor confirms the credential behind it, and the same client has another one in
another workspace. ``services.memory_source`` writes the rows and reads them for
the connected apps list (#3365); no memory read joins them, so deleting one
changes no memory.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base
from utils.public_id import PUBLIC_ID_COLUMN_LENGTH

# ``subject`` per kind: ``oauth_clients.client_id``, ``api_keys.public_id`` (a
# rotation moves the row to the replacement key), ``agents.id``.
SOURCE_KIND_OAUTH_CLIENT = "oauth_client"
SOURCE_KIND_API_KEY = "api_key"
SOURCE_KIND_AGENT = "agent"
_ALL_SOURCE_KINDS = (SOURCE_KIND_OAUTH_CLIENT, SOURCE_KIND_API_KEY, SOURCE_KIND_AGENT)

SUBJECT_MAX_LEN = 64


class MemorySource(Base):
    """A client registration that wrote memories in a workspace."""

    __tablename__ = "memory_sources"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", name="fk_memory_sources_workspace", ondelete="CASCADE"),
        primary_key=True,
    )
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    subject: Mapped[str] = mapped_column(String(SUBJECT_MAX_LEN), primary_key=True)
    public_id: Mapped[str] = mapped_column(String(PUBLIC_ID_COLUMN_LENGTH), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("public_id", name="uq_memory_sources_public_id"),
        CheckConstraint(
            f"kind IN ({', '.join(repr(k) for k in _ALL_SOURCE_KINDS)})",
            name="valid_memory_source_kind",
        ),
        # A key rotation finds the key's rows in every workspace.
        Index("idx_memory_sources_kind_subject", "kind", "subject"),
    )
