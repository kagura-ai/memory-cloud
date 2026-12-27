"""#3344: index ``idx_measurements_context_measured_at_id``.

``measurements (context_id, measured_at, id)``. ``list_measurements`` pages a
context's observations by ``(measured_at, id)`` descending; without a metric
filter the existing ``(context_id, metric, measured_at)`` index gives no such
order and every page would sort the context's rows.

Locks: a commit point releases the locks of the revisions before it in the same
upgrade. The build is ``CREATE INDEX CONCURRENTLY``: ``SHARE UPDATE EXCLUSIVE``
on ``measurements`` (inserts continue) for two scans of the table, with no
``lock_timeout``. No other table is locked. The INVALID-index probe reads the
database, so the revision does not run offline (``--sql``).

Order: either. The previous release never names the index, and the new code
works without it, only slower.

Re-runnable (``IF NOT EXISTS``; an INVALID leftover is dropped and built again).

Downgrade drops the index.

Revision ID: f96_3344_measurements_time_idx
Revises: f95_3324_mcp_notice_prompt
"""

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point, index_is_invalid

revision: str = "f96_3344_measurements_time_idx"
down_revision: str | None = "f95_3324_mcp_notice_prompt"
branch_labels: str | None = None
depends_on: str | None = None

_INDEX = "idx_measurements_context_measured_at_id"
_TABLE = "measurements"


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
            ["context_id", "measured_at", "id"],
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    # Before the drop's commit: a refusal further down stops here.
    check_downgrade_floors()
    with op.get_context().autocommit_block():
        op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True, if_exists=True)
