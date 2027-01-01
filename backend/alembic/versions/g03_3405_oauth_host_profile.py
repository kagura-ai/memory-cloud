"""#3405: the host profile and the grant id of OAuth clients, codes and tokens.

- ``host_profile_id`` VARCHAR(64) NULL on ``oauth_clients``,
  ``oauth_authorization_codes``, ``oauth_device_codes`` and ``oauth_tokens``: the
  host profile the row belongs to. NULL is the default profile; every existing
  row stays NULL.
- ``grant_id`` UUID NULL on the three row tables (not on ``oauth_clients``): the
  approval a code, a device code or a token descends from. NULL for one recorded
  before the column existed or by the previous release, and for a device code that
  is not approved.

No default, no backfill, no index and no constraint; nothing in this revision's
change reads or writes a value.

Locks: each ``ADD COLUMN`` of a nullable column without a default is a catalog
change (no rewrite, no scan) under a short ``ACCESS EXCLUSIVE`` on its table,
bounded by the migration lock timeout. The upgrade starts with a commit point, so
the locks of the revisions before it in the same ``alembic upgrade`` are released
first, and commits after each table, so it holds one of the four at a time. A lock
wait past the timeout fails the upgrade with the tables before it changed and this
revision not stamped; the rerun starts at this revision and skips what exists.

Order: run this migration BEFORE starting the new code, which names the new columns
of a table whenever it loads or inserts a row. The previous release names none of
them and keeps working on the migrated schema.

Re-runnable (``IF NOT EXISTS`` on every step).

Downgrade refuses, before changing anything, while a row of any of the four tables
has a ``host_profile_id``: without the column a client, a code or a token of an
additional host profile would read as one of the default profile. It is a
registered floor (``check_downgrade_floors``), so a command to a lower revision
refuses the same way; offline (``--sql``) a command that goes below it is refused,
because the floor reads the database. A ``grant_id`` does not hold the downgrade
and goes with its column. Otherwise it drops the seven columns in one transaction.

Downgrade locks: ``ACCESS EXCLUSIVE`` on the four tables, taken by one statement in
the order a grant takes them (the client, then the three row tables) and held until
the command ends or a lower revision commits. A request that reads a token and then
its client takes them the other way round and can close a cycle with the downgrade;
with a lower target the same transaction goes on to wait for the tables of the
revisions below while it holds these four. Run the downgrade in a quiet window or
with the API stopped: it can stop with "deadlock detected" or at the lock timeout
and is run again. Until a lower revision commits, a stop leaves this revision
unchanged; after that commit its columns are gone. There is no commit
point after the drops: if a lower revision then refused, the database would be
stamped at this revision without its columns.

Revision ID: g03_3405_oauth_host_profile
Revises: g02_3393_reranker_key_notice
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from db.migration_helpers import (
    OAUTH_HOST_PROFILE_DOWNGRADE_REFUSAL,
    check_downgrade_floors,
    commit_point,
    oauth_host_profile_rows_exist,
)

revision: str = "g03_3405_oauth_host_profile"
down_revision: str | None = "g02_3393_reranker_key_notice"
branch_labels: str | None = None
depends_on: str | None = None

# The order the grant code takes them in: the client first, then the row tables in
# the order of services/oauth_grant_revocation.py.
_TABLES = ("oauth_clients", "oauth_authorization_codes", "oauth_device_codes", "oauth_tokens")
_GRANT_TABLES = _TABLES[1:]


def upgrade() -> None:
    # Release the earlier revisions' locks before waiting for ACCESS EXCLUSIVE here.
    commit_point()
    for table in _TABLES:
        op.add_column(
            table,
            sa.Column("host_profile_id", sa.String(length=64), nullable=True),
            if_not_exists=True,
        )
        if table in _GRANT_TABLES:
            op.add_column(
                table,
                sa.Column("grant_id", postgresql.UUID(as_uuid=True), nullable=True),
                if_not_exists=True,
            )
        # Release this table's lock before the next statement waits for another.
        commit_point()


def downgrade() -> None:
    # This revision's own floor: refuses here while a row has a host profile.
    check_downgrade_floors()
    op.execute(
        "LOCK TABLE oauth_clients, oauth_authorization_codes, oauth_device_codes, oauth_tokens "
        "IN ACCESS EXCLUSIVE MODE"
    )
    # Again under the lock: no such row can appear between this probe and the drops.
    if oauth_host_profile_rows_exist():
        raise RuntimeError(OAUTH_HOST_PROFILE_DOWNGRADE_REFUSAL)
    for table in reversed(_TABLES):
        if table in _GRANT_TABLES:
            op.drop_column(table, "grant_id", if_exists=True)
        op.drop_column(table, "host_profile_id", if_exists=True)
    # No commit point after the drops: if a lower revision then refused, the database
    # would be stamped at this revision without its columns.
