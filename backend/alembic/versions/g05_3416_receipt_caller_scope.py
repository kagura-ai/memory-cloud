"""#3416: write receipts are scoped to the calling client.

- ``memory_write_receipts.caller_scope`` VARCHAR(96) NOT NULL DEFAULT '': which client
  of the account wrote under the key, as an opaque value. Every existing receipt and
  every receipt of ``remember`` has ''.
- The primary key becomes ``(context_id, user_id, caller_scope, idempotency_key)``. It
  replaces the key without the scope: two clients of one account may use one
  idempotency key, and each keeps a receipt of its own.

Locks: a commit point releases the locks of the revisions before it in the same
upgrade. ``ADD COLUMN`` with a constant default is a catalog change (no rewrite, no
scan) under a brief ``ACCESS EXCLUSIVE``. The new unique index is built
``CONCURRENTLY``: ``SHARE UPDATE EXCLUSIVE`` (combined writes go on), with no
``lock_timeout``; it waits for open transactions. One ``ALTER TABLE`` then drops the
old key and makes the index the new one, under a second brief ``ACCESS EXCLUSIVE``;
there is no moment without a primary key. Both ``ACCESS EXCLUSIVE`` waits are bounded
by the migration lock timeout and wait for the combined writes that are open.

Order: run this migration BEFORE starting the new code, which names the column in
every statement on a receipt. The previous release names the three other columns and
keeps working on the migrated schema; its receipts get ''.

Re-runnable. After a timeout at the last step the column and the finished index are
there under the old key; the rerun skips both and only replaces the key. An INVALID
index is dropped and built again. The revision reads the database, so it does not run
offline (``--sql``).

Downgrade refuses, before changing anything, while a receipt has a non-empty
``caller_scope``: the previous release finds and updates a receipt by the three other
columns, so it could take the receipt of one client for that of another. It is a
registered floor (``check_downgrade_floors``), so a command to a lower revision
refuses the same way, and it is asked again under the table lock. Otherwise the key
is put back and the column dropped in one transaction; every receipt is kept. The key
is built under ``ACCESS EXCLUSIVE`` and not concurrently: a concurrent build would
leave, after a refusal, a unique index in which two scopes collide. The table has one
row per combined write. The lock is held until the command ends or a lower revision
commits.

Revision ID: g05_3416_receipt_caller_scope
Revises: g04_3410_oauth_grant_id_index
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import (
    RECEIPT_CALLER_SCOPE_DOWNGRADE_REFUSAL,
    check_downgrade_floors,
    commit_point,
    index_is_invalid,
    scoped_write_receipts_exist,
)

revision: str = "g05_3416_receipt_caller_scope"
down_revision: str | None = "g04_3410_oauth_grant_id_index"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "memory_write_receipts"
_COLUMN = "caller_scope"
_PKEY = "memory_write_receipts_pkey"
# PostgreSQL renames it to ``_PKEY`` when it becomes the key.
_INDEX = "ux_memory_write_receipts_scope"


def upgrade() -> None:
    # Release the earlier revisions' locks before waiting for ACCESS EXCLUSIVE here.
    commit_point()
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.String(length=96), server_default=sa.text("''"), nullable=False),
        if_not_exists=True,
    )
    # Release ACCESS EXCLUSIVE before the build.
    commit_point()
    invalid = index_is_invalid(_INDEX)
    with op.get_context().autocommit_block():
        if invalid:
            op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True, if_exists=True)
        op.create_index(
            _INDEX,
            _TABLE,
            ["context_id", "user_id", _COLUMN, "idempotency_key"],
            unique=True,
            postgresql_concurrently=True,
            if_not_exists=True,
        )
    op.execute(
        f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_PKEY}, "
        f"ADD CONSTRAINT {_PKEY} PRIMARY KEY USING INDEX {_INDEX}"
    )


def downgrade() -> None:
    # This revision's own floor: refuses here while a receipt has a scope.
    check_downgrade_floors()
    op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")
    # Again under the lock: no such row can appear between this probe and the swap.
    if scoped_write_receipts_exist():
        raise RuntimeError(RECEIPT_CALLER_SCOPE_DOWNGRADE_REFUSAL)
    op.execute(
        f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_PKEY}, "
        f"ADD CONSTRAINT {_PKEY} PRIMARY KEY (context_id, user_id, idempotency_key)"
    )
    op.drop_column(_TABLE, _COLUMN, if_exists=True)
