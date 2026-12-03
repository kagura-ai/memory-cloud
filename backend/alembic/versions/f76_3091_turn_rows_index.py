"""#3091: partial index over live conversation-turn rows.

``idx_memories_turns_live`` on ``memories (workspace_id, context_id, created_at)`` where
``deleted_at IS NULL AND source = 'conversation_turn'``. It serves the workspace's turn count,
a context's turn count and the retention scan. No row matches today: no release before this one
writes that ``source`` value.

Locks: a commit point releases the locks of the revisions before it in the same upgrade. The
build is ``CREATE INDEX CONCURRENTLY``: ``SHARE UPDATE EXCLUSIVE`` on ``memories`` (reads and
writes continue) for two scans of the table, with no ``lock_timeout``. No lock is taken on
``users``, ``workspaces``, ``contexts`` or any other table. The INVALID-index probe reads the
database, so the revision does not run offline (``--sql``).

Order: migration before the new code. The previous release never names the index and never
writes the ``source`` value, so it keeps working on the migrated schema.

Re-runnable (``IF NOT EXISTS``; an INVALID leftover is dropped and built again).

Downgrade drops the index. Rows that carry the ``source`` value stay valid (the column has no
CHECK) and count as ordinary memories for a release that does not know the value.

Revision ID: f76_3091_turn_rows_index
Revises: f75_3095_context_mark_setting
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point, index_is_invalid

revision: str = "f76_3091_turn_rows_index"
down_revision: str | None = "f75_3095_context_mark_setting"
branch_labels: str | None = None
depends_on: str | None = None

_INDEX = "idx_memories_turns_live"
_TABLE = "memories"
# Byte-identical to models.memory.TURN_ROWS_LIVE_SQL (pinned by the model test).
_WHERE = "deleted_at IS NULL AND source = 'conversation_turn'"


def upgrade() -> None:
    # Release the earlier revisions' locks before the build.
    commit_point()
    invalid = index_is_invalid(_INDEX)
    with op.get_context().autocommit_block():
        if invalid:
            op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True, if_exists=True)
        op.create_index(
            _INDEX,
            _TABLE,
            ["workspace_id", "context_id", "created_at"],
            postgresql_where=sa.text(_WHERE),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    # Before the drop's commit: a refusal further down stops here.
    check_downgrade_floors()
    with op.get_context().autocommit_block():
        op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True, if_exists=True)
