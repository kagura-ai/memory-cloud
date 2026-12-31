"""#3410: index ``ix_oauth_tokens_grant_id``, the tokens of one grant.

Partial, ``oauth_tokens (grant_id) WHERE grant_id IS NOT NULL``. Ending one grant
updates the tokens that carry its id; without the index the update reads every token
of the account. A row made before the column existed has no id and is left out.

Locks: a commit point releases the locks of the revisions before it in the same
upgrade. The build is ``CREATE INDEX CONCURRENTLY``: ``SHARE UPDATE EXCLUSIVE``
on ``oauth_tokens`` (tokens are issued, refreshed and revoked meanwhile) for two scans
of the table, with no ``lock_timeout``; it waits for the transactions that are open on
the table. No other table is locked. The INVALID-index probe reads the database, so
the revision does not run offline (``--sql``).

Order: either. The previous release never names the index, and the new code
works without it, only slower.

Re-runnable (``IF NOT EXISTS``; an INVALID leftover is dropped and built again).

Downgrade drops the index, also concurrently. An index loses no data, so the revision
is no floor of its own; it asks the floors of the revisions below before the drop, which
commits. When a revision below then stops for another reason, the database is still
stamped at this revision without the index: the queries are only slower, and running
the command again goes on.

Revision ID: g04_3410_oauth_grant_id_index
Revises: g03_3405_oauth_host_profile
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point, index_is_invalid

revision: str = "g04_3410_oauth_grant_id_index"
down_revision: str | None = "g03_3405_oauth_host_profile"
branch_labels: str | None = None
depends_on: str | None = None

_INDEX = "ix_oauth_tokens_grant_id"
_TABLE = "oauth_tokens"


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
            ["grant_id"],
            postgresql_where=sa.text("grant_id IS NOT NULL"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    # Before the drop's commit: a refusal further down stops here.
    check_downgrade_floors()
    with op.get_context().autocommit_block():
        op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True, if_exists=True)
