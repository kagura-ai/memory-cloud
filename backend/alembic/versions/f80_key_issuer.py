"""The issuer of an API key when it is not the key's holder (``api_keys.issued_by_user_id``).

Adds ``issued_by_user_id`` (VARCHAR(255), nullable, no default, no foreign key:
the issuer may leave or be erased and the marker must stay). A key with a value
acts as its holder everywhere except the holder's private contexts.

Backfill (``db.key_issuer_backfill``): keys a workspace owner provisioned for a
member (``audit_logs``), keys whose latest recorded issue was by another account
(operation history, from v0.154.0 on) and a connector's first key held by
someone other than the connector's provisioner with no recorded issue. Only
``NULL`` values are filled; a key with no record keeps ``NULL``. A marked
connector key no longer writes into a private context (connectors create
their write target private): the upgrade notes tell the operator to rotate
it.

Locks: a commit point first releases the locks of the revisions before it in
the same upgrade. ``ADD COLUMN`` without a default is a catalog change and takes
a brief ``ACCESS EXCLUSIVE`` lock on ``api_keys`` under the migration
``lock_timeout``; a second commit point releases it right after, so the
backfill never runs under it. The backfill UPDATEs then lock only the rows
they change in ``api_keys`` and read ``audit_logs``,
``workspace_operation_history`` and ``workspace_connectors`` without locking
them; a key verification waits at most for those row locks. No other table is
locked.

Order: migration before the new code (the model maps the column). The previous
release never names the column. A key an owner provisions, or an administrator
regenerates, between this migration and the new code is not marked: run
``python -m src.cli.delegated_credentials --mark --before <cut-off>`` once
after the new code is up, the cut-off being the time the last instance of the
previous release stopped serving (repeat it after a rollback of the code only
and a re-upgrade). A re-upgrade after a downgrade of this revision runs the
backfill again over every recorded issue.

Re-runnable (``IF NOT EXISTS``, the backfill fills ``NULL`` values only).

Downgrade checks the floors below it first
(``db.migration_helpers.check_downgrade_floors``), then drops the column and
with it which keys were issued by someone else: the previous release lets those
keys reach their holder's private contexts again.

Revision ID: f80_key_issuer
Revises: f79_3114_eligible_on_grant
"""

import sqlalchemy as sa

from alembic import op
from db.key_issuer_backfill import MIGRATION_STATEMENTS
from db.migration_helpers import check_downgrade_floors, commit_point

revision: str = "f80_key_issuer"
down_revision: str | None = "f79_3114_eligible_on_grant"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    # Release the earlier revisions' locks before the lock on api_keys.
    commit_point()
    op.add_column(
        "api_keys",
        sa.Column("issued_by_user_id", sa.String(255), nullable=True),
        if_not_exists=True,
    )
    # Release the ACCESS EXCLUSIVE lock of the ADD COLUMN before the backfill
    # scans the history (both parts are re-runnable).
    commit_point()
    every_row = sa.bindparam("before", None, type_=sa.DateTime(timezone=True))
    for statement in MIGRATION_STATEMENTS:
        clause = sa.text(statement)
        if ":before" in statement:
            clause = clause.bindparams(every_row)
        op.execute(clause)


def downgrade() -> None:
    check_downgrade_floors()
    op.execute("ALTER TABLE api_keys DROP COLUMN IF EXISTS issued_by_user_id")
