"""#3245: the caps of a context's user facts lane on ``context_search_configs``.

Adds two nullable columns and their CHECKs, each added ``NOT VALID`` and
validated in a transaction of its own:

* ``user_facts_lane_rows`` SMALLINT NULL, CHECK ``user_facts_lane_rows_range``
  (NULL or 1..20): the rows the lane returns; NULL is the released 2.
* ``user_facts_lane_chars`` INTEGER NULL, CHECK ``user_facts_lane_chars_range``
  (NULL or 500..20000): the characters of memory text (summary plus shipped
  content) the lane returns; NULL is no lane cap.

No backfill: every existing row reads NULL, which is the lane as released, so
nothing changes until an owner sets a cap.

Locks: ``ADD COLUMN`` (nullable, no default: metadata-only) and ``ADD
CONSTRAINT ... NOT VALID`` take a brief ``ACCESS EXCLUSIVE`` lock on
``context_search_configs`` only; each VALIDATE takes ``SHARE UPDATE
EXCLUSIVE`` on it (reads and writes go on). No other table is locked.

Order: run this migration BEFORE starting the new code, which selects the
columns on every search-config read. The previous release never names them
(its INSERTs leave them NULL, which the CHECKs accept, and its SELECTs list
their columns), so it keeps working against the migrated schema.
Re-runnable (``IF NOT EXISTS`` / ``DROP CONSTRAINT IF EXISTS``).

Downgrade drops the CHECKs and the columns; a context with a cap then gets
the released lane again. When the command goes below a revision whose
downgrade would refuse, it refuses first, before changing anything
(``db.migration_helpers.check_downgrade_floors``).

Revision ID: f87_3245_lane_caps
Revises: f84_3166_audit_append_only
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, validate_constraint

revision: str = "f87_3245_lane_caps"
down_revision: str | None = "f84_3166_audit_append_only"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "context_search_configs"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("user_facts_lane_rows", sa.SmallInteger(), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        _TABLE,
        sa.Column("user_facts_lane_chars", sa.Integer(), nullable=True),
        if_not_exists=True,
    )
    op.execute(
        "ALTER TABLE context_search_configs DROP CONSTRAINT IF EXISTS user_facts_lane_rows_range"
    )
    op.execute(
        "ALTER TABLE context_search_configs ADD CONSTRAINT user_facts_lane_rows_range "
        "CHECK (user_facts_lane_rows IS NULL OR "
        "(user_facts_lane_rows >= 1 AND user_facts_lane_rows <= 20)) NOT VALID"
    )
    op.execute(
        "ALTER TABLE context_search_configs DROP CONSTRAINT IF EXISTS user_facts_lane_chars_range"
    )
    op.execute(
        "ALTER TABLE context_search_configs ADD CONSTRAINT user_facts_lane_chars_range "
        "CHECK (user_facts_lane_chars IS NULL OR "
        "(user_facts_lane_chars >= 500 AND user_facts_lane_chars <= 20000)) NOT VALID"
    )
    validate_constraint(_TABLE, "user_facts_lane_rows_range")
    validate_constraint(_TABLE, "user_facts_lane_chars_range")


def downgrade() -> None:
    check_downgrade_floors()
    op.execute(
        "ALTER TABLE context_search_configs DROP CONSTRAINT IF EXISTS user_facts_lane_chars_range"
    )
    op.execute(
        "ALTER TABLE context_search_configs DROP CONSTRAINT IF EXISTS user_facts_lane_rows_range"
    )
    op.drop_column(_TABLE, "user_facts_lane_chars", if_exists=True)
    op.drop_column(_TABLE, "user_facts_lane_rows", if_exists=True)
