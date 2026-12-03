"""#3095: a context's user-fact mark setting on ``context_search_configs``.

Adds ``user_fact_mark`` (VARCHAR(20) NOT NULL DEFAULT 'auto') and the CHECK
``user_fact_mark_check`` (``'auto'``, ``'off'``), added ``NOT VALID`` and
validated in a transaction of its own.

No backfill UPDATE: every existing row reads ``auto`` through the constant
default (metadata-only on PostgreSQL), and ``auto`` is the behaviour before
this column, so nothing changes until an owner sets ``off``.

Locks: ``ADD COLUMN`` and ``ADD CONSTRAINT ... NOT VALID`` take a brief
``ACCESS EXCLUSIVE`` lock on ``context_search_configs`` only; the VALIDATE
takes ``SHARE UPDATE EXCLUSIVE`` on it (reads and writes go on). No other
table is locked (the foreign key to ``contexts`` is not touched).

Order: run this migration BEFORE starting the new code. The new code
selects and inserts the column on every search-config read and context
creation. The previous release never names the column (its INSERTs get
``auto`` from the server default, which the CHECK accepts, and its SELECTs
list their columns), so it keeps working against the migrated schema.
Re-runnable (``IF NOT EXISTS`` / ``DROP CONSTRAINT IF EXISTS``).

Downgrade drops the CHECK and the column; a context that had ``off`` is then
judged again like every other context. When the command goes below a revision
whose downgrade would refuse, it refuses first, before changing anything
(``db.migration_helpers.check_downgrade_floors``).

Revision ID: f75_3095_context_mark_setting
Revises: f74_3068_user_fact_mark
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, validate_constraint

revision: str = "f75_3095_context_mark_setting"
down_revision: str | None = "f74_3068_user_fact_mark"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "context_search_configs"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("user_fact_mark", sa.String(20), nullable=False, server_default="auto"),
        if_not_exists=True,
    )
    op.execute("ALTER TABLE context_search_configs DROP CONSTRAINT IF EXISTS user_fact_mark_check")
    op.execute(
        "ALTER TABLE context_search_configs ADD CONSTRAINT user_fact_mark_check "
        "CHECK (user_fact_mark IN ('auto', 'off')) NOT VALID"
    )
    validate_constraint(_TABLE, "user_fact_mark_check")


def downgrade() -> None:
    check_downgrade_floors()
    op.execute("ALTER TABLE context_search_configs DROP CONSTRAINT IF EXISTS user_fact_mark_check")
    op.drop_column(_TABLE, "user_fact_mark", if_exists=True)
