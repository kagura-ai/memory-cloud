"""#3091: the ``store_turns`` setting on ``contexts``.

Adds ``store_turns`` (BOOLEAN NOT NULL DEFAULT false), ``store_turns_changed_at``
(TIMESTAMPTZ), ``store_turns_changed_by`` (VARCHAR(255)) and ``turn_retention_days``
(INTEGER), the last three nullable with no default, and two CHECK constraints:
``ck_contexts_turn_retention_days`` (NULL or 1..365) and ``ck_contexts_store_turns_private``
(a context with the setting on is private, not public, has no ``resource_id`` and is trusted).
No backfill: every existing row reads false / NULL and satisfies both.

Locks: a commit point first releases the locks of the revisions before it in the same upgrade
(f77 holds ``ACCESS EXCLUSIVE`` on ``context_search_configs``; a request that read ``contexts``
and then reads ``context_search_configs`` would otherwise deadlock with this revision). Then the
``ADD COLUMN``s (a constant default: catalog only, no rewrite, no scan) and the
``NOT VALID`` constraints take a brief ``ACCESS EXCLUSIVE`` lock on ``contexts`` under the
migration ``lock_timeout``; a lock wait past it fails the upgrade, to be run again. Each
``VALIDATE`` runs in a transaction of its own under ``SHARE UPDATE EXCLUSIVE``
(``db.migration_helpers.validate_constraint``); ``contexts`` is small. No other table is
locked.

Order: migration before the new code. The previous release never names the columns: its
inserts take the default, and no row it writes can have the setting on, so both constraints
hold for everything it does. Re-runnable (``IF NOT EXISTS``, ``DROP CONSTRAINT IF EXISTS``).

Downgrade drops the constraints and the columns, and with them which contexts had the setting
on and who turned it on. Memories stamped as stored turns keep their ``source`` value.

Revision ID: f78_3091_store_turns
Revises: f77_3077_drop_selector_columns
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point, validate_constraint

revision: str = "f78_3091_store_turns"
down_revision: str | None = "f77_3077_drop_selector_columns"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "contexts"
# Byte-identical to the CheckConstraints of models.auth.Context (pinned by the model test).
_RETENTION_CHECK = (
    "turn_retention_days IS NULL OR (turn_retention_days >= 1 AND turn_retention_days <= 365)"
)
_PRIVATE_CHECK = (
    "NOT store_turns OR (is_private AND NOT is_public AND resource_id IS NULL "
    "AND trust_tier = 'trusted')"
)
_CHECKS = {
    "ck_contexts_turn_retention_days": _RETENTION_CHECK,
    "ck_contexts_store_turns_private": _PRIVATE_CHECK,
}


def upgrade() -> None:
    # Release the earlier revisions' locks before the lock on contexts.
    commit_point()
    op.add_column(
        _TABLE,
        sa.Column("store_turns", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        if_not_exists=True,
    )
    op.add_column(
        _TABLE,
        sa.Column("store_turns_changed_at", sa.DateTime(timezone=True), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        _TABLE,
        sa.Column("store_turns_changed_by", sa.String(255), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        _TABLE, sa.Column("turn_retention_days", sa.Integer(), nullable=True), if_not_exists=True
    )
    op.execute("ALTER TABLE contexts DROP CONSTRAINT IF EXISTS ck_contexts_turn_retention_days")
    op.execute(
        "ALTER TABLE contexts ADD CONSTRAINT ck_contexts_turn_retention_days "
        f"CHECK ({_RETENTION_CHECK}) NOT VALID"
    )
    op.execute("ALTER TABLE contexts DROP CONSTRAINT IF EXISTS ck_contexts_store_turns_private")
    op.execute(
        "ALTER TABLE contexts ADD CONSTRAINT ck_contexts_store_turns_private "
        f"CHECK ({_PRIVATE_CHECK}) NOT VALID"
    )
    validate_constraint(_TABLE, "ck_contexts_turn_retention_days")
    validate_constraint(_TABLE, "ck_contexts_store_turns_private")


def downgrade() -> None:
    check_downgrade_floors()
    op.execute("ALTER TABLE contexts DROP CONSTRAINT IF EXISTS ck_contexts_turn_retention_days")
    op.execute("ALTER TABLE contexts DROP CONSTRAINT IF EXISTS ck_contexts_store_turns_private")
    for column in (
        "turn_retention_days",
        "store_turns_changed_by",
        "store_turns_changed_at",
        "store_turns",
    ):
        op.drop_column(_TABLE, column, if_exists=True)
