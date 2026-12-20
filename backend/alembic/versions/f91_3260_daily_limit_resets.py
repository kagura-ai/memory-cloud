"""#3260: daily creation limit resets, on ``users`` and ``workspaces``.

Adds three columns and two CHECKs, each CHECK added ``NOT VALID`` and
validated in a transaction of its own:

* ``users.daily_limit_resets_used`` INTEGER NOT NULL DEFAULT 0, CHECK
  ``daily_limit_resets_used_nonneg`` (>= 0): the resets the account has used
  across every workspace it owns or has owned.
* ``workspaces.daily_limit_reset_extra`` INTEGER NOT NULL DEFAULT 0, CHECK
  ``daily_limit_reset_extra_nonneg`` (>= 0): the creations the resets used on
  the UTC day of ``daily_limit_reset_last_used_at`` added to that day's
  allowance of the workspace.
* ``workspaces.daily_limit_reset_last_used_at`` TIMESTAMP NULL (naive UTC):
  the last use in the workspace.

No backfill: every existing account reads 0 and every existing workspace
0 / NULL, which is "no reset used". Whether a reset may be used is decided at
use time from the workspace owner's ``users.created_at``, the workspace's plan
and the deployment settings (default off).

Locks: ``ADD COLUMN ... NOT NULL DEFAULT 0`` with a constant default is
metadata-only on PostgreSQL 11 and later; it and ``ADD CONSTRAINT ... NOT
VALID`` take a brief ``ACCESS EXCLUSIVE`` lock on ``users``, then, after a
commit point (``validate_constraint`` commits before it validates), on
``workspaces``; the two are never held at once. Every request reads a users
row and every memory write locks a workspaces row, so they wait for the ALTER
only. Each VALIDATE takes ``SHARE UPDATE EXCLUSIVE`` on its table (reads and
writes go on). No other table is locked.

Order: run this migration BEFORE starting the new code, which loads the
columns with every users and workspaces row. The previous release never names
them (its INSERTs get the server defaults, which the CHECKs accept), so it
keeps working against the migrated schema. Re-runnable (``IF NOT EXISTS`` /
``DROP CONSTRAINT IF EXISTS``). Self-contained: it touches nothing another
pending revision adds, so its ``down_revision`` can be re-pointed.

Downgrade drops the CHECKs and the columns, and with them the record of the
resets used. When the command goes below a revision whose downgrade would
refuse, it refuses first, before changing anything
(``db.migration_helpers.check_downgrade_floors``).

Revision ID: f91_3260_daily_limit_resets
Revises: f89_3245_lane_decisions
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, validate_constraint

revision: str = "f91_3260_daily_limit_resets"
down_revision: str | None = "f89_3245_lane_decisions"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    # users first, committed and validated before workspaces is touched, so
    # the two tables are never held in ACCESS EXCLUSIVE at the same time.
    op.add_column(
        "users",
        sa.Column("daily_limit_resets_used", sa.Integer(), nullable=False, server_default="0"),
        if_not_exists=True,
    )
    op.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS daily_limit_resets_used_nonneg")
    op.execute(
        "ALTER TABLE users ADD CONSTRAINT daily_limit_resets_used_nonneg "
        "CHECK (daily_limit_resets_used >= 0) NOT VALID"
    )
    validate_constraint("users", "daily_limit_resets_used_nonneg")

    op.add_column(
        "workspaces",
        sa.Column("daily_limit_reset_extra", sa.Integer(), nullable=False, server_default="0"),
        if_not_exists=True,
    )
    op.add_column(
        "workspaces",
        sa.Column("daily_limit_reset_last_used_at", sa.DateTime(), nullable=True),
        if_not_exists=True,
    )
    op.execute("ALTER TABLE workspaces DROP CONSTRAINT IF EXISTS daily_limit_reset_extra_nonneg")
    op.execute(
        "ALTER TABLE workspaces ADD CONSTRAINT daily_limit_reset_extra_nonneg "
        "CHECK (daily_limit_reset_extra >= 0) NOT VALID"
    )
    validate_constraint("workspaces", "daily_limit_reset_extra_nonneg")


def downgrade() -> None:
    check_downgrade_floors()
    op.execute("ALTER TABLE workspaces DROP CONSTRAINT IF EXISTS daily_limit_reset_extra_nonneg")
    op.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS daily_limit_resets_used_nonneg")
    op.drop_column("workspaces", "daily_limit_reset_last_used_at", if_exists=True)
    op.drop_column("workspaces", "daily_limit_reset_extra", if_exists=True)
    op.drop_column("users", "daily_limit_resets_used", if_exists=True)
