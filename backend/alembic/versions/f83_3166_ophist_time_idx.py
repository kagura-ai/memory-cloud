"""#3166: index ``workspace_operation_history`` on ``(occurred_at, id)``.

``idx_operation_history_time``: a btree on ``(occurred_at, id)``. The audit
export (``cli.audit_export``) pages the operation history of every workspace
in ``(occurred_at, id)`` order; with only ``(workspace_id, occurred_at, id)``
to go on, each 1,000-row page read the table. The daily retention purge
(``tasks.operation_history_tasks``) selects by ``occurred_at`` too and gets an
index range scan instead of a sequential scan.

Built CONCURRENTLY in an autocommit block (the f41 form): SHARE UPDATE
EXCLUSIVE, writes continue during the build, which waits for older
transactions by design (the migration ``lock_timeout`` does not apply to
that wait). Only the read-only INVALID probe runs before the block, so the
upgrade can simply be run again after an interrupted build; an INVALID
leftover is dropped before the ``IF NOT EXISTS`` create. It does not run
offline (``--sql``): the probe needs a live connection.

Blue/green: additive; the previous release ignores the index.

Revision ID: f83_3166_ophist_time_idx
Revises: f81_3118_resource_rows
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, index_is_invalid

# revision identifiers, used by Alembic.
revision: str = "f83_3166_ophist_time_idx"
down_revision: str | None = "f81_3118_resource_rows"
branch_labels: str | None = None
depends_on: str | None = None

_INDEX_NAME = "idx_operation_history_time"
# Literal DDL (identifiers cannot be bound parameters).
_INDEX_DDL = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_operation_history_time "
    "ON workspace_operation_history (occurred_at, id)"
)
_DROP_DDL = "DROP INDEX CONCURRENTLY IF EXISTS idx_operation_history_time"


def upgrade() -> None:
    """Build the time index without a write lock on the history."""
    # CONCURRENTLY cannot run inside a transaction → the autocommit block.
    invalid = index_is_invalid(_INDEX_NAME)
    with op.get_context().autocommit_block():
        if invalid:
            op.execute(sa.text(_DROP_DDL))
        op.execute(sa.text(_INDEX_DDL))


def downgrade() -> None:
    """Drop the time index, again without a write lock."""
    check_downgrade_floors()
    with op.get_context().autocommit_block():
        op.execute(sa.text(_DROP_DDL))
