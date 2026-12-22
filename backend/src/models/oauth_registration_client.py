"""Operator-managed entries of the dynamic client registration allowlist (#3298).

- ``oauth_registration_clients``: one entry: its name, whether registration
  reads it, and who created and last changed it.
- ``oauth_registration_client_uris``: the entry's exact redirect URIs, in the
  order given. The URI is the primary key, so one URI belongs to one entry
  whatever two writes run at once.

``created_by`` / ``updated_by`` hold the acting admin's user id, or
``operator:<address>`` (``SYSTEM_ADMIN_MODE=service``), which has no ``users``
row: no foreign key. Account erasure and user deletion clear them
(``services.user_deletion_service.clear_registration_client_actor``).

No row here refers to ``oauth_clients``: a registered client is independent of
the entry that admitted it. See ``services/oauth_registration_client_service.py``.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base
from db.constraint_names import (
    OAUTH_REGISTRATION_CLIENT_NAME_UNIQUE,
    OAUTH_REGISTRATION_CLIENT_URI_UNIQUE,
)


class OAuthRegistrationClient(Base):
    """One entry.

    Attributes:
        id: Server-generated UUIDv4.
        name: The name as given, trimmed.
        name_key: ``registration_client_name_key(name)``; unique.
        enabled: Whether registration reads the entry's redirect URIs.
        created_by: The admin who created it; ``None`` once that account is gone.
        updated_by: The admin who wrote it last; ``None`` once that account is gone.
        created_at: When it was created (naive UTC).
        updated_at: When a request last changed it (naive UTC).
    """

    __tablename__ = "oauth_registration_clients"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    name_key: Mapped[str] = mapped_column(String(100), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    __table_args__ = (UniqueConstraint("name_key", name=OAUTH_REGISTRATION_CLIENT_NAME_UNIQUE),)


class OAuthRegistrationClientUri(Base):
    """One exact redirect URI of an entry.

    Attributes:
        redirect_uri: The whole URI as written; in at most one entry.
        client_id: The entry (``oauth_registration_clients.id``).
        position: Its place in the entry's list, from 0.
    """

    __tablename__ = "oauth_registration_client_uris"

    redirect_uri: Mapped[str] = mapped_column(String(512), nullable=False)
    client_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "oauth_registration_clients.id",
            name="fk_oauth_registration_client_uris_client_id",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        PrimaryKeyConstraint("redirect_uri", name=OAUTH_REGISTRATION_CLIENT_URI_UNIQUE),
        Index("ix_oauth_registration_client_uris_client_id", "client_id"),
    )
