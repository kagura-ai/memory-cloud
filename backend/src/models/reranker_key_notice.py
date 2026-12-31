"""Acknowledged notices of the reranker key providers (#3393).

``reranker_key_notices`` is append-only: one row each time a workspace owner
stores or enables a reranker key and confirms the notice about what recalls
then send to the provider (the search query and the text of the candidate
memories). It answers who was told what, for which key, and when.

A row outlives the key it was written for. It goes with the account
(``ON DELETE CASCADE``, and the account erasure deletes it) and with the
workspace (its deletion removes the rows; the foreign key covers a workspace
that is removed as a row). Keys stored before the table existed have no row.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base


class RerankerKeyNotice(Base):
    """One acknowledgement of one provider's notice by one account.

    Attributes:
        id: Primary key (UUID).
        user_id: The account that confirmed.
        workspace_id: The workspace of the key.
        context_id: The context the key is scoped to; NULL for a key of the
            whole workspace. No foreign key: the row keeps saying which context
            it was, also after the context is gone.
        provider: ``voyage`` or ``cohere``.
        notice_version: The version of the provider's notice that was shown
            (``services.reranker_key_notice.RERANKER_NOTICE_VERSIONS``).
        acknowledged_at: When the row was written (timezone-aware).
    """

    __tablename__ = "reranker_key_notices"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    # The account first: the insert checks (and locks) the users row before the
    # workspaces row, the order an account erasure takes them in.
    user_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("users.user_id", ondelete="CASCADE", name="fk_reranker_key_notices_user"),
        nullable=False,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE", name="fk_reranker_key_notices_workspace"),
        nullable=False,
    )
    context_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    notice_version: Mapped[str] = mapped_column(String(64), nullable=False)
    acknowledged_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "provider IN ('voyage', 'cohere')", name="valid_reranker_key_notice_provider"
        ),
        # Each serves the cascade of its foreign key and the read by it.
        Index("ix_reranker_key_notices_user", "user_id"),
        Index("ix_reranker_key_notices_workspace", "workspace_id", "acknowledged_at"),
    )

    def __repr__(self) -> str:
        return f"<RerankerKeyNotice(provider='{self.provider}', version='{self.notice_version}')>"
