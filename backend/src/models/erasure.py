"""SQLAlchemy model for GDPR right-to-erasure workflow (Issue #360).

`erasure_requests` row is the single source of truth for an account-deletion
request lifecycle: ``pending → cooling_off → in_progress → complete`` (happy
path) with ``cancelled`` and ``failed`` as terminal off-ramps. Admin force-
erase skips ``cooling_off`` and goes directly to ``in_progress``.

The row outlives the user being erased — it stays for 5 years as
pseudonymized accountability evidence (GDPR Art.5(1)(b) / Art.30). After
``complete``, the foreign user_id no longer exists in ``users`` because the
service deletes the user row itself; readers must therefore not assume
``erasure_requests.user_id`` joins to a live ``users.user_id``.

Once an account is erased, every request row of it stores the pseudonym:
the one that ran, and (#3222) the account's earlier requests that were
cancelled or failed before their Postgres step. Until then a ``cancelled`` or
``failed`` row keeps the raw ids (the account still exists). An account
erased before #3222 keeps the raw ids on those earlier rows until
``reprocess_erasures --all --apply`` rewrites them. A self-service
filing that raced the erasure (inserted after it finalized) stays ``pending``
with the raw ids until the sweep cancels it once its token expires, and the
sweep pseudonymizes it then (``pseudonymize_reclaimed_requests``).
"""

import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base
from models.json_types import NullableJSONB

# Status values — kept in sync with the CHECK constraint in
# alembic/versions/c01_360_erasure_requests.py and the AccountErasureService
# state machine. Do not add values here without updating both.
STATUS_PENDING = "pending"
STATUS_COOLING_OFF = "cooling_off"
STATUS_IN_PROGRESS = "in_progress"
STATUS_COMPLETE = "complete"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

# The open (not yet terminal) statuses: the ones the partial unique index
# ``uq_erasure_one_active_per_user`` allows one of per user. An admin with an
# open request does not count as a remaining admin (#2855).
ACTIVE_STATUSES = (STATUS_PENDING, STATUS_COOLING_OFF, STATUS_IN_PROGRESS)

VALID_STATUSES = frozenset(
    {
        STATUS_PENDING,
        STATUS_COOLING_OFF,
        STATUS_IN_PROGRESS,
        STATUS_COMPLETE,
        STATUS_FAILED,
        STATUS_CANCELLED,
    }
)

# #2268: ``failure_reason`` prefix of a request that failed AFTER its Postgres
# step committed (payload patch, Redis, audit row or finalize — and, before
# v0.125.0, the audit-log pseudonymize, which #2287 moved into the Postgres
# step; the step's name follows the prefix, then the exception class): the
# subject is erased in Postgres, its user row is gone, and the row stores the
# pseudonym like a ``complete`` one. ``reprocess_erasures`` and the live
# erasure's erased-members set treat such a row as an erasure that ran.
FAILURE_AFTER_POSTGRES_COMMIT = "after_postgres_commit: "

# #2286: what the sweep writes on a stale ``in_progress`` request whose user
# row is gone and whose summary carries ``postgres`` (written inside the
# Postgres transaction since v0.125.0): the run was interrupted after that
# commit (SIGTERM, OOM, a cancelled task) before any later step recorded it.
# The ``<step>: <class>`` slots of the marker: step ``interrupted``, found by
# the ``sweep``.
INTERRUPTED_AFTER_POSTGRES_COMMIT = f"{FAILURE_AFTER_POSTGRES_COMMIT}interrupted: sweep"

# #2834: the other fixed ``failure_reason`` prefixes. ``AccountErasureService``
# writes each reason through its constant and ``failure_kind_of`` reads the
# same constant, so the stored text and its classification stay together.
FAILURE_PREFIX_BILLING_CONTRACT = "billing_contract_active: "
FAILURE_PREFIX_WORKSPACE_TRANSFER = "workspace_transfer_required: "
FAILURE_PREFIX_VECTOR_STORE = "vector_store_unavailable after "
FAILURE_PREFIX_LOCK_CONFLICT = "lock_conflict after "

# #3222 review: what replaces a free-text ``failure_reason`` (an exception
# text, which can name the account) when the subject's earlier request is
# pseudonymized at its erasure. No known prefix: ``failure_kind`` stays
# ``other``.
FAILURE_REASON_REMOVED = "reason removed at the account's erasure"

FailureKind = Literal[
    "after_postgres_commit",
    "billing_contract_active",
    "workspace_transfer_required",
    "vector_store_unavailable",
    "lock_conflict",
    "other",
]

# In the order ``failure_kind_of`` tries them.
_FAILURE_KIND_BY_PREFIX: tuple[tuple[str, FailureKind], ...] = (
    (FAILURE_AFTER_POSTGRES_COMMIT, "after_postgres_commit"),
    (FAILURE_PREFIX_BILLING_CONTRACT, "billing_contract_active"),
    (FAILURE_PREFIX_WORKSPACE_TRANSFER, "workspace_transfer_required"),
    (FAILURE_PREFIX_VECTOR_STORE, "vector_store_unavailable"),
    (FAILURE_PREFIX_LOCK_CONFLICT, "lock_conflict"),
)


def failure_kind_of(status: str, failure_reason: str | None) -> FailureKind | None:
    """Classify a request's ``failure_reason`` as one fixed token (#2834).

    Args:
        status: The request's status.
        failure_reason: The stored reason, or None.

    Returns:
        None unless the request is ``failed``; else the kind of the first
        prefix the reason starts with, or ``other`` (a reason with no known
        prefix, or no reason). Only the literals of ``FailureKind``: no part
        of the reason itself.
    """
    if status != STATUS_FAILED:
        return None
    if failure_reason is not None:
        for prefix, kind in _FAILURE_KIND_BY_PREFIX:
            if failure_reason.startswith(prefix):
                return kind
    return "other"


# The sweep's ``deleted_data_summary`` on a request whose user row was gone
# and whose run never reached the Postgres commit: ``{"note": ...}``. Since
# v0.125.0 (#2286) the row is pseudonymized too and says so with
# ``NOTE_PSEUDONYMIZED_KEY: true``; a note row without it stores the raw sub.
NOTE_USER_ROW_ABSENT = "user_row_already_absent"
NOTE_PSEUDONYMIZED_KEY = "pseudonymized"

# #2598: in ``deleted_data_summary`` of a pseudonymized request row, the
# fingerprint of the ``AUDIT_PSEUDO_SALT`` its pseudonyms were derived with
# (``erasure_details.pseudonym_salt_fingerprint``). Every writer that
# pseudonymizes a request row stamps it (``pseudonym_salt_note``); on a
# cancelled or failed-before-commit row it is also the mark that the
# subject's erasure pseudonymized it (#3222, ``stores_pseudonym``);
# ``cli.rekey_erasure_pseudonyms`` re-keys the rows whose fingerprint is not
# the current salt's, or that have none (written before v0.141.0), and stamps
# them, so a second run re-keys nothing.
NOTE_PSEUDONYM_SALT_KEY = "pseudonym_salt"
# #2598: set by the re-key on a request whose subject has surviving memories,
# removed once their vector payloads carry the re-keyed author.
NOTE_PSEUDONYM_REKEY_PAYLOADS_KEY = "pseudonym_rekey_payloads"

# Reason codes — admin paths use the non-self_service values; the
# self-service path is locked to ``self_service`` by the CHECK constraint.
REASON_SELF_SERVICE = "self_service"
REASON_USER_REQUEST_VIA_SUPPORT = "user_request_via_support"
REASON_LEGAL_ORDER = "legal_order"
REASON_INACTIVITY_POLICY = "inactivity_policy"
REASON_ABUSE_VIOLATION = "abuse_violation"
REASON_OTHER = "other"

VALID_REASON_CODES = frozenset(
    {
        REASON_SELF_SERVICE,
        REASON_USER_REQUEST_VIA_SUPPORT,
        REASON_LEGAL_ORDER,
        REASON_INACTIVITY_POLICY,
        REASON_ABUSE_VIOLATION,
        REASON_OTHER,
    }
)

# App-layer cap on reason_detail. Kept in sync with API request schema.
REASON_DETAIL_MAX_CHARS = 1000


class ErasureRequest(Base):
    """Account-erasure workflow row (Issue #360, GDPR Art.17 / APPI 第22条).

    See module docstring for lifecycle. The ``user_id`` is the OAuth2 sub
    string used everywhere as the universal cross-table key, NOT a FK.
    """

    __tablename__ = "erasure_requests"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )

    # Subject of the erasure (OAuth2 sub), its pseudonym once the account is
    # erased — on every request of the account (#3222; for an account erased
    # before that, once ``reprocess_erasures --all --apply`` has run). Not a
    # FK — repo convention.
    # Indexed via the explicit Index() entry in __table_args__ below so the
    # index has a deterministic name and matches the migration shape.
    user_id: Mapped[str] = mapped_column(String(255), nullable=False)

    # SHA256 of the user's email at request time. Plaintext email never on disk.
    user_email_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    # Self user_id (self-service) or admin user_id (admin force-erase). The
    # pseudonym once that account is erased (#3214: the admin's erasure
    # rewrites the requests the admin started for other subjects too).
    initiated_by: Mapped[str] = mapped_column(String(255), nullable=False)

    is_self_service: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )

    reason_code: Mapped[str] = mapped_column(String(50), nullable=False)
    reason_detail: Mapped[str | None] = mapped_column(Text, nullable=True)

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=STATUS_PENDING,
        server_default=text(f"'{STATUS_PENDING}'"),
    )

    # SHA256 of the one-time token; raw token in Redis only. Size is
    # exact (SHA256 hex = 64 chars) so the column does not imply a
    # different hash encoding.
    confirm_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    deleted_data_summary: Mapped[dict[str, Any] | None] = mapped_column(
        NullableJSONB, nullable=True
    )

    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Source the CHECK constraints from VALID_STATUSES / VALID_REASON_CODES
    # so adding a new state value never requires editing two places. The
    # migration file at c01_360_erasure_requests.py is a frozen snapshot
    # and intentionally hardcodes these literals — that's the alembic
    # convention. The runtime model stays in sync with the constants.
    _STATUS_LITERALS = ", ".join(f"'{s}'" for s in sorted(VALID_STATUSES))
    _REASON_LITERALS = ", ".join(f"'{r}'" for r in sorted(VALID_REASON_CODES))

    __table_args__ = (
        CheckConstraint(
            f"status IN ({_STATUS_LITERALS})",
            name="valid_erasure_status",
        ),
        CheckConstraint(
            f"reason_code IN ({_REASON_LITERALS})",
            name="valid_erasure_reason_code",
        ),
        CheckConstraint(
            f"(is_self_service = true AND reason_code = '{REASON_SELF_SERVICE}') OR "
            f"(is_self_service = false AND reason_code <> '{REASON_SELF_SERVICE}')",
            name="erasure_self_service_reason_consistency",
        ),
        Index("ix_erasure_requests_user_id", "user_id"),
        Index(
            "ix_erasure_requests_pending_sweep",
            "scheduled_for",
            postgresql_where=text(f"status = '{STATUS_COOLING_OFF}'"),
        ),
        Index("ix_erasure_requests_status", "status"),
        Index(
            "uq_erasure_one_active_per_user",
            "user_id",
            unique=True,
            postgresql_where=text(
                f"status IN ('{STATUS_PENDING}', '{STATUS_COOLING_OFF}', '{STATUS_IN_PROGRESS}')"
            ),
        ),
    )

    def __repr__(self) -> str:
        return f"<ErasureRequest(id={self.id}, user_id='{self.user_id}', status='{self.status}')>"
