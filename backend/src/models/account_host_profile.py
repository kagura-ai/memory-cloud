"""The host profiles an account may use (Issue #3385).

One row of ``account_host_profiles`` says that an account may use, or no longer
uses, one host profile. An account without any row may use the default profile
only. The default profile is spelled ``default`` in this table; the
``host_profile`` columns of other tables store NULL for it.

Rows are written only by ``auth.host_profile_access.add_account_host_profile``;
the application reads them only through the reader of that module.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base

# Byte-identical to the CHECKs below and to the g00 migration (schema drift test).
ProfileAccessState = Literal["active", "ended"]
PROFILE_ACCESS_STATES: tuple[ProfileAccessState, ...] = ("active", "ended")
PROFILE_ACCESS_ACTIVE: ProfileAccessState = "active"
StartedVia = Literal["signup", "start", "implicit", "operator"]
STARTED_VIA_VALUES: tuple[StartedVia, ...] = ("signup", "start", "implicit", "operator")


class AccountHostProfile(Base):
    """One host profile of one account.

    Attributes:
        id: Primary key (UUID).
        user_id: The account. ``ON DELETE CASCADE``: the rows go with it.
        host_profile: The profile id, ``default`` for the default profile.
            Unique per account.
        state: ``active`` (the account may use the profile) or ``ended``.
        started_via: How the row began: ``signup`` (the account was created on
            the profile), ``start`` (the account started the profile itself),
            ``implicit`` (the default profile, written with the first other row
            of an account that had none) or ``operator`` (written by an
            operator).
        started_at: When the row was written (timezone-aware).
        ended_at: Set with ``state = 'ended'``; nothing sets it in this release.
    """

    __tablename__ = "account_host_profiles"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    user_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("users.user_id", name="fk_account_host_profiles_user", ondelete="CASCADE"),
        nullable=False,
    )
    host_profile: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    started_via: Mapped[str] = mapped_column(String(16), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("user_id", "host_profile", name="uq_account_host_profiles_user_profile"),
        CheckConstraint("state IN ('active', 'ended')", name="valid_account_host_profile_state"),
        CheckConstraint(
            "started_via IN ('signup', 'start', 'implicit', 'operator')",
            name="valid_account_host_profile_started_via",
        ),
        # PostgreSQL only: a few tests build tables on SQLite, which has no ``~``.
        CheckConstraint(
            "host_profile ~ '^[a-z0-9][a-z0-9._-]{0,63}$'", name="valid_account_host_profile_id"
        ).ddl_if(dialect="postgresql"),
    )

    def __repr__(self) -> str:
        return f"<AccountHostProfile(id='{self.id}')>"
