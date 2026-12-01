"""#3060: the usage export epoch.

The usage export reads ``public_mcp_usage_events`` in ``(epoch, txid, id)``
order. ``epoch`` is filled by the column default ``public_mcp_usage_epoch()``,
which takes a shared transaction advisory lock and reads the epoch stored in
the singleton ``public_mcp_usage_retention``; raising the epoch takes the same
lock exclusively (``services/public_mcp_usage_epoch.py``), so every row of an
older epoch has committed once a raise is visible. The retention row gains
``epoch`` (the current one), ``purged_through_epoch`` (the purge mark becomes
a triple) and ``epoch_raised_at``.

Steps: a commit point; the function; ``epoch`` added with the constant
default 0 (a catalog change on PostgreSQL 11 and later: no rewrite, no scan,
existing rows read 0) and then given the function as its default (catalog
only: a volatile default in the ``ADD COLUMN`` itself would rewrite the
table); the three retention columns and the retention row 1; a commit point;
the index ``ix_pmue_epoch_txid_id`` built concurrently. The function comes
first because PL/pgSQL does not resolve the body's table and column at
creation.

Locks: the commit point at the start releases the locks of the revisions
before it in the same ``alembic upgrade``. The two column changes take a brief
``ACCESS EXCLUSIVE`` lock on ``public_mcp_usage_events``, and then the
retention columns one on ``public_mcp_usage_retention`` (one row), both under
the migration ``lock_timeout``; the commit point after them releases both
before the index build. Events before retention is the order in which the
previous release's export reader (page, then purge mark) and purge (delete,
then mark) take the two tables in one transaction, so the upgrade waits
behind them instead of deadlocking with them. The build holds
``SHARE UPDATE EXCLUSIVE`` on the events table (reads and writes continue) for
a time linear in the table, which the retention bounds; it has no
``lock_timeout``. No lock is taken on ``users``, ``workspaces``, ``contexts``
or any other table. The INVALID-index probe reads the database, so the
revision does not run offline (``--sql``).

Order: migration before the new code. The previous release never names
``epoch``, so its inserts take the default (and the lock) too, and it keeps
working on the migrated schema while the epoch is 0: same order, same cursor
strings. Once an epoch above 0 is stored, no previous-release instance may run
against the database.

``ix_pmue_txid_id`` stays: the previous release reads it.

Re-runnable (``IF NOT EXISTS``, ``CREATE OR REPLACE``, ``ON CONFLICT DO
NOTHING``; an INVALID leftover of the index is dropped and built again).

Downgrade refuses, before changing anything, while the stored epoch or any
event's epoch is above 0: the previous release would order those rows by
``(txid, id)`` alone. The downgrades of the revisions after this one refuse
first when the command goes below this revision, and this one refuses first
when it goes below ``f70_3055_sync_schema_v2`` and f70's downgrade would
refuse (``db.migration_helpers.check_downgrade_floors``): its index drop
commits. So such a command stops before any of them changes anything.
Otherwise it drops the index, the column default, the column, the function
and the three retention columns.

Revision ID: f72_3060_usage_epoch
Revises: f71_3020_supersede_apply_switch
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import (
    USAGE_EPOCH_DOWNGRADE_REFUSAL,
    check_downgrade_floors,
    commit_point,
    index_is_invalid,
    usage_epoch_above_zero,
)

revision: str = "f72_3060_usage_epoch"
down_revision: str | None = "f71_3020_supersede_apply_switch"
branch_labels: str | None = None
depends_on: str | None = None

_INDEX = "ix_pmue_epoch_txid_id"
_TABLE = "public_mcp_usage_events"

# Byte-identical to models.public_mcp_usage.PMU_EPOCH_FUNCTION_DDL
# (tests/test_public_mcp_usage_constants.py pins both).
_EPOCH_FUNCTION = """CREATE OR REPLACE FUNCTION public_mcp_usage_epoch() RETURNS bigint
LANGUAGE plpgsql VOLATILE
SET search_path FROM CURRENT
AS $$
BEGIN
  PERFORM pg_advisory_xact_lock_shared(hashtextextended('public_mcp_usage:epoch', 0));
  RETURN COALESCE((SELECT epoch FROM public_mcp_usage_retention WHERE id = 1), 0);
END $$"""

# Defaults written as the f28 retention columns and the model write them
# (``'0'``), so create_all() and ``alembic upgrade head`` store the same text.
_RETENTION_COLUMNS = (
    "ALTER TABLE public_mcp_usage_retention "
    "ADD COLUMN IF NOT EXISTS epoch BIGINT NOT NULL DEFAULT '0', "
    "ADD COLUMN IF NOT EXISTS purged_through_epoch BIGINT NOT NULL DEFAULT '0', "
    "ADD COLUMN IF NOT EXISTS epoch_raised_at TIMESTAMP WITHOUT TIME ZONE"
)
_DROP_EPOCH_CHECK = (
    "ALTER TABLE public_mcp_usage_retention DROP CONSTRAINT IF EXISTS pmur_epoch_nonnegative"
)
_ADD_EPOCH_CHECK = (
    "ALTER TABLE public_mcp_usage_retention "
    "ADD CONSTRAINT pmur_epoch_nonnegative CHECK (epoch >= 0)"
)
_RETENTION_ROW = "INSERT INTO public_mcp_usage_retention (id) VALUES (1) ON CONFLICT DO NOTHING"
# A constant default: catalog only, existing rows read 0.
_ADD_EVENT_EPOCH = (
    "ALTER TABLE public_mcp_usage_events ADD COLUMN IF NOT EXISTS epoch BIGINT NOT NULL DEFAULT 0"
)
# Catalog only; never part of the ADD COLUMN above (a volatile default there
# rewrites the table under ACCESS EXCLUSIVE).
_SET_EVENT_DEFAULT = (
    "ALTER TABLE public_mcp_usage_events ALTER COLUMN epoch SET DEFAULT public_mcp_usage_epoch()"
)


def upgrade() -> None:
    # Release the earlier revisions' locks before waiting for our own.
    commit_point()
    # No table lock; the body is resolved at the first call, not here.
    op.execute(sa.text(_EPOCH_FUNCTION))
    # Events before retention: the order the previous release's reader and
    # purge take the two tables in one transaction (no deadlock with them).
    op.execute(sa.text(_ADD_EVENT_EPOCH))
    op.execute(sa.text(_SET_EVENT_DEFAULT))
    op.execute(sa.text(_RETENTION_COLUMNS))
    op.execute(sa.text(_DROP_EPOCH_CHECK))
    op.execute(sa.text(_ADD_EPOCH_CHECK))
    op.execute(sa.text(_RETENTION_ROW))
    # Release ACCESS EXCLUSIVE on the events table before the index build.
    commit_point()
    invalid = index_is_invalid(_INDEX)
    with op.get_context().autocommit_block():
        if invalid:
            op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True, if_exists=True)
        op.create_index(
            _INDEX,
            _TABLE,
            ["epoch", "txid", "id"],
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    if usage_epoch_above_zero():
        raise RuntimeError(USAGE_EPOCH_DOWNGRADE_REFUSAL)
    # Before the index drop's commit: a refusal further down (f70) stops here.
    check_downgrade_floors()
    with op.get_context().autocommit_block():
        op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True, if_exists=True)
    op.execute(sa.text("ALTER TABLE public_mcp_usage_events ALTER COLUMN epoch DROP DEFAULT"))
    op.execute(sa.text("ALTER TABLE public_mcp_usage_events DROP COLUMN IF EXISTS epoch"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS public_mcp_usage_epoch()"))
    op.execute(
        sa.text(
            "ALTER TABLE public_mcp_usage_retention "
            "DROP CONSTRAINT IF EXISTS pmur_epoch_nonnegative, "
            "DROP COLUMN IF EXISTS epoch, "
            "DROP COLUMN IF EXISTS purged_through_epoch, "
            "DROP COLUMN IF EXISTS epoch_raised_at"
        )
    )
