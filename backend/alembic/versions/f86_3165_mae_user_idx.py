"""#3165: index ``idx_mae_user_occurred`` for access events of people.

``idx_mae_user_occurred`` on ``memory_access_events (user_id, occurred_at)``.
``MEMORY_ACCESS_EVENTS_PEOPLE=all`` grows the table with every operation of
every person; account erasure pseudonymizes an account's rows with
``UPDATE memory_access_events ... WHERE user_id = :u`` inside the transaction
that holds the account row, which would scan the table without it. The
readers' account filter uses it too. ``all`` must not be enabled on a database
without this index.

Locks: a commit point releases the locks of the revisions before it in the same
upgrade. The build is ``CREATE INDEX CONCURRENTLY``: ``SHARE UPDATE EXCLUSIVE``
on ``memory_access_events`` (inserts continue) for two scans of the table, with
no ``lock_timeout``. No other table is locked. The INVALID-index probe reads the
database, so the revision does not run offline (``--sql``).

Order: migration before the new code. The previous release never names the
index, so it keeps working on the migrated schema.

Re-runnable (``IF NOT EXISTS``; an INVALID leftover is dropped and built again).

Downgrade drops the index.

Revision ID: f86_3165_mae_user_idx
Revises: f83_3166_ophist_time_idx
"""

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point, index_is_invalid

revision: str = "f86_3165_mae_user_idx"
down_revision: str | None = "f83_3166_ophist_time_idx"
branch_labels: str | None = None
depends_on: str | None = None

_INDEX = "idx_mae_user_occurred"
_TABLE = "memory_access_events"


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
            ["user_id", "occurred_at"],
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    # Before the drop's commit: a refusal further down stops here.
    check_downgrade_floors()
    with op.get_context().autocommit_block():
        op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True, if_exists=True)
