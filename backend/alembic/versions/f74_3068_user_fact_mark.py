"""#3068: the server's user-fact mark on ``memories``.

Adds ``memories.user_fact`` (BOOLEAN) and ``memories.user_fact_digest``
(VARCHAR(32)), both nullable with no default. No backfill: every existing
row reads NULL ("not judged"), and no index.

Locks: each ``ADD COLUMN`` (nullable, no default) is a catalog change only —
no table rewrite and no scan — but takes a brief ``ACCESS EXCLUSIVE`` lock on
``memories``. ``alembic/env.py`` sets a ``lock_timeout`` on the migration's
transaction, so behind a long transaction on ``memories`` (a Sleep run, a bulk
import) the upgrade fails fast instead of queueing reads behind it: retry it.
No other table is locked; the previous revision (``f73_3068_llm_log_user_fact``)
committed its own work on ``llm_call_log`` before this one starts.

Order: run this migration BEFORE starting the new code. The new code reads
the columns wherever it loads a memory row. The previous release never names
them (its statements list their columns), so it keeps working against the
migrated schema. Re-runnable (``IF NOT EXISTS`` / ``IF EXISTS``).

Downgrade drops both columns and the judgements they hold; when the command
goes below ``f72_3060_usage_epoch`` while a usage epoch above 0 is stored, it
refuses first, before changing anything (f72's downgrade would refuse after
``f73``'s had committed). Vector points
written meanwhile may still carry ``user_fact: true``; after a re-upgrade the
user facts lane ignores such a point until its row is judged again (the row
is the authority).

Revision ID: f74_3068_user_fact_mark
Revises: f73_3068_llm_log_user_fact
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import refuse_downgrade_below_usage_epoch

revision: str = "f74_3068_user_fact_mark"
down_revision: str | None = "f73_3068_llm_log_user_fact"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "memories"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("user_fact", sa.Boolean(), nullable=True), if_not_exists=True)
    op.add_column(
        _TABLE, sa.Column("user_fact_digest", sa.String(32), nullable=True), if_not_exists=True
    )


def downgrade() -> None:
    refuse_downgrade_below_usage_epoch()
    op.drop_column(_TABLE, "user_fact_digest", if_exists=True)
    op.drop_column(_TABLE, "user_fact", if_exists=True)
