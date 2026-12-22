"""#3288: two columns that tell who wrote a text, and an index on Sleep's merges.

``memories.carried_text_origin`` (a context merge writes it on the copies it
makes) and ``memory_revisions.text_fields`` (the text fields a revision changed):
nullable, no default, no rewrite. Each ALTER takes ACCESS EXCLUSIVE on its table
for an instant and commits before the next statement, so neither table is held
while the other is waited for.

``text_fields`` is then filled in for the existing ``updated`` revisions, in id
order, BATCH_SIZE per committed statement. Each batch reads the stored values of
its rows once, so the readers never have to. Rows written meanwhile by the
previous release stay NULL; the code reads their stored values instead.

Memories made after the revision log began but absent from it (the copies of
earlier context merges) are then marked ``unknown`` in ``carried_text_origin``,
BATCH_SIZE per committed statement. The start of the log is its oldest row still
stored, which moves later when old memories are purged, so it is read once here.
Rows of the resource indexer never had a log and need no mark.

``idx_sleep_actions_merge_winner``: a partial btree on ``(memory_id)`` for
``action_type = 'merge'``. ``recall`` and ``reference`` ask whether Sleep merged
a duplicate into a memory they return (``services.memory_origin``); the log had
no index by memory, so each call would have read the whole table.

Built CONCURRENTLY in an autocommit block (the f41 form): SHARE UPDATE
EXCLUSIVE, writes continue during the build, which waits for older
transactions by design (the migration ``lock_timeout`` does not apply to
that wait). Only the read-only INVALID probe runs before the block, so the
upgrade can simply be run again after an interrupted build; an INVALID
leftover is dropped before the ``IF NOT EXISTS`` create, and the columns are
added ``IF NOT EXISTS``. It does not run
offline (``--sql``): the probe needs a live connection.

Blue/green: additive; the previous release ignores both. The new code reads the
columns, so it needs this revision.

Revision ID: f93_3288_sleep_merge_winner_idx
Revises: f92_3264_announcement_prompt
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from db.migration_helpers import (
    check_downgrade_floors,
    commit_point,
    index_is_invalid,
    migration_lock_timeout,
    session_lock_timeout,
)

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


BATCH_SIZE = 500
_NEXT_BATCH = (
    "SELECT max(id) FROM (SELECT id FROM memory_revisions WHERE id > :after"
    " ORDER BY id LIMIT :size) AS batch"
)
_FILL = """
UPDATE memory_revisions SET text_fields = ARRAY(
    SELECT f FROM unnest(ARRAY['summary', 'context_summary', 'content']) AS f
    WHERE jsonb_exists(prior, f) OR jsonb_exists(prior -> 'erased', f)
)
WHERE id > :after AND id <= :last AND kind = 'updated' AND text_fields IS NULL
"""


def _fill_text_fields() -> None:
    """Fill ``text_fields`` of the existing revisions, one commit per batch."""
    with op.get_context().autocommit_block():
        with session_lock_timeout(migration_lock_timeout()):
            conn = op.get_bind()
            after = 0
            while last := conn.execute(
                sa.text(_NEXT_BATCH), {"after": after, "size": BATCH_SIZE}
            ).scalar():
                conn.execute(sa.text(_FILL), {"after": after, "last": last})
                after = last


_UNLOGGED = """
SELECT m.id FROM memories m
WHERE m.carried_text_origin IS NULL
  AND m.created_at >= (SELECT at FROM memory_revisions ORDER BY id LIMIT 1)
  AND m.source IS DISTINCT FROM 'resource_ingest'
  AND m.source_type IS DISTINCT FROM 'connector'
  AND NOT EXISTS (
    SELECT 1 FROM memory_revisions r WHERE r.memory_id = m.id AND r.kind = 'created'
  )
ORDER BY m.id
"""
_MARK_UNKNOWN = """
UPDATE memories SET carried_text_origin =
    '{"summary": "unknown", "context_summary": "unknown", "content": "unknown"}'
WHERE id = ANY(:ids) AND carried_text_origin IS NULL
"""


def _mark_unlogged_copies() -> None:
    """Mark the memories whose writer the log should name and does not."""
    with op.get_context().autocommit_block():
        with session_lock_timeout(migration_lock_timeout()):
            conn = op.get_bind()
            ids = list(conn.execute(sa.text(_UNLOGGED)).scalars())
            for start in range(0, len(ids), BATCH_SIZE):
                conn.execute(sa.text(_MARK_UNKNOWN), {"ids": ids[start : start + BATCH_SIZE]})


def upgrade() -> None:
    """Add and fill the columns, then build the index without a write lock on the log."""
    op.add_column(
        "memories",
        sa.Column("carried_text_origin", postgresql.JSONB(), nullable=True),
        if_not_exists=True,
    )
    # Release ``memories`` before waiting for the log.
    commit_point()
    op.add_column(
        "memory_revisions",
        sa.Column("text_fields", sa.ARRAY(sa.String(16)), nullable=True),
        if_not_exists=True,
    )
    _fill_text_fields()
    _mark_unlogged_copies()
    # CONCURRENTLY cannot run inside a transaction → the autocommit block.
    invalid = index_is_invalid(_INDEX_NAME)
    with op.get_context().autocommit_block():
        if invalid:
            op.execute(sa.text(_DROP_DDL))
        op.execute(sa.text(_INDEX_DDL))


def downgrade() -> None:
    """Drop the index, again without a write lock, and the columns."""
    check_downgrade_floors()
    with op.get_context().autocommit_block():
        op.execute(sa.text(_DROP_DDL))
    op.drop_column("memory_revisions", "text_fields", if_exists=True)
    commit_point()
    op.drop_column("memories", "carried_text_origin", if_exists=True)
