"""#3165: partial index ``idx_mae_context_occurred`` for the access-event readers.

``idx_mae_context_occurred`` on ``memory_access_events (context_id,
occurred_at)`` where ``context_id IS NOT NULL``. It serves the readers'
``context_id`` filter ("who read context C"), on the workspace route and on
the system-admin route. Rows written without a context (refused requests,
list-all reads) are left out of the index.

Locks: a commit point releases the locks of the revisions before it in the same
upgrade. The build is ``CREATE INDEX CONCURRENTLY``: ``SHARE UPDATE EXCLUSIVE``
on ``memory_access_events`` (inserts continue) for two scans of the table, with
no ``lock_timeout``. No other table is locked. The INVALID-index probe reads the
database, so the revision does not run offline (``--sql``).

Order: migration before the new code. The previous release never names the
index, so it keeps working on the migrated schema.

Re-runnable (``IF NOT EXISTS``; an INVALID leftover is dropped and built again).

Downgrade drops the index.

Revision ID: f85_3165_mae_context_idx
Revises: f83_3166_ophist_time_idx
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point, index_is_invalid

revision: str = "f85_3165_mae_context_idx"
down_revision: str | None = "f83_3166_ophist_time_idx"
branch_labels: str | None = None
depends_on: str | None = None

_INDEX = "idx_mae_context_occurred"
_TABLE = "memory_access_events"
# Byte-identical to the model's Index (pinned by the create_all drift test).
_WHERE = "context_id IS NOT NULL"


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
            ["context_id", "occurred_at"],
            postgresql_where=sa.text(_WHERE),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    # Before the drop's commit: a refusal further down stops here.
    check_downgrade_floors()
    with op.get_context().autocommit_block():
        op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True, if_exists=True)
