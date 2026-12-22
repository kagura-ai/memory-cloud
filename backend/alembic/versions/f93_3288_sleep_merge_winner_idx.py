"""#3288: index the merge rows of ``sleep_actions`` on ``memory_id``.

``idx_sleep_actions_merge_winner``: a partial btree on ``(memory_id)`` for
``action_type = 'merge'``. ``recall`` and ``reference`` ask whether Sleep merged
a duplicate into a memory they return (``services.memory_origin``); the log had
no index by memory, so each call would have read the whole table.

Built CONCURRENTLY in an autocommit block (the f41 form): SHARE UPDATE
EXCLUSIVE, writes continue during the build, which waits for older
transactions by design (the migration ``lock_timeout`` does not apply to
that wait). Only the read-only INVALID probe runs before the block, so the
upgrade can simply be run again after an interrupted build; an INVALID
leftover is dropped before the ``IF NOT EXISTS`` create. It does not run
offline (``--sql``): the probe needs a live connection.

Blue/green: additive; the previous release ignores the index. The new code
works without it, reading the whole log on each recall.

Revision ID: f93_3288_sleep_merge_winner_idx
Revises: f92_3264_announcement_prompt
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, index_is_invalid

# revision identifiers, used by Alembic.
revision: str = "f93_3288_sleep_merge_winner_idx"
down_revision: str | None = "f92_3264_announcement_prompt"
branch_labels: str | None = None
depends_on: str | None = None

_INDEX_NAME = "idx_sleep_actions_merge_winner"
# Literal DDL (identifiers cannot be bound parameters).
_INDEX_DDL = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_sleep_actions_merge_winner "
    "ON sleep_actions (memory_id) WHERE action_type = 'merge'"
)
_DROP_DDL = "DROP INDEX CONCURRENTLY IF EXISTS idx_sleep_actions_merge_winner"


def upgrade() -> None:
    """Build the merge-winner index without a write lock on the log."""
    # CONCURRENTLY cannot run inside a transaction → the autocommit block.
    invalid = index_is_invalid(_INDEX_NAME)
    with op.get_context().autocommit_block():
        if invalid:
            op.execute(sa.text(_DROP_DDL))
        op.execute(sa.text(_INDEX_DDL))


def downgrade() -> None:
    """Drop the merge-winner index, again without a write lock."""
    check_downgrade_floors()
    with op.get_context().autocommit_block():
        op.execute(sa.text(_DROP_DDL))
