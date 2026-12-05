"""#3114: the per-workspace permission ``workspaces.eligible_on_grant``.

Adds ``workspaces.eligible_on_grant`` (BOOLEAN NOT NULL DEFAULT false): whether
a Max plan that an administrator granted counts for
``eligible_for=kagura-public``. In the same statement, only in the run that
adds the column, it is set to true for every workspace on the Max plan
(``plan_name = 'promax'``) whose ``entitlement_source`` is not
``external_billing`` (the column is NOT NULL with a CHECK allowing
``admin_grant`` and ``external_billing`` only, so that is every
``admin_grant`` row), soft-deleted rows included, so no workspace granted
Max before the migration ran stops being eligible. A workspace granted Max
after it (also by the previous release while the new code rolls out) starts
at false.

Also adds ``plan_changes.old_eligible_on_grant`` and
``plan_changes.new_eligible_on_grant`` (BOOLEAN, nullable): an administrator's
change of the permission is written to the plan change audit log as a row
whose plan stays the same; plan change rows leave both NULL.

Locks: a commit point first releases the locks of the revisions before it in
the same upgrade. The two ``ADD COLUMN``s on ``plan_changes`` take a brief
``ACCESS EXCLUSIVE`` lock on it and commit on their own (a second commit
point), so no lock on ``plan_changes`` is held while the upgrade waits for
``workspaces``. Then the ``ADD COLUMN`` on ``workspaces`` (a constant
default: catalog only, no rewrite) takes a brief ``ACCESS EXCLUSIVE`` lock on
it and the backfill ``UPDATE`` row locks on the Max workspaces, in one
transaction with the version stamp. All under the migration ``lock_timeout``;
a wait past it fails the upgrade, to be run again (both steps are
re-runnable). No other table is locked.

Order: migration before the new code (the new code reads the column on every
workspace load). The previous release never names the columns: its inserts
take the defaults (false / NULL). Re-runnable: the workspaces column and its
backfill run inside one ``DO`` block that does nothing when the column exists,
so a rerun never sets a permission an administrator cleared.

Downgrade drops the three columns, and with them which workspaces were
permitted and the permission values of the audit rows (those rows stay, with
the plan unchanged). A later re-upgrade runs the backfill again on the state
at that time: every granted Max is permitted again, including one an
administrator had cleared.

Revision ID: f79_3114_eligible_on_grant
Revises: f78_3091_store_turns
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point

revision: str = "f79_3114_eligible_on_grant"
down_revision: str | None = "f78_3091_store_turns"
branch_labels: str | None = None
depends_on: str | None = None

_AUDIT_COLUMNS = ("old_eligible_on_grant", "new_eligible_on_grant")

# The column and its one-time backfill. ``'promax'`` / ``'external_billing'``
# are the stored values of config.plan_tiers.PlanName.PROMAX and
# models.auth.ENTITLEMENT_SOURCE_EXTERNAL_BILLING (pinned by the migration test).
_ADD_AND_BACKFILL = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'workspaces'
          AND column_name = 'eligible_on_grant'
    ) THEN
        ALTER TABLE workspaces
            ADD COLUMN eligible_on_grant BOOLEAN NOT NULL DEFAULT false;
        UPDATE workspaces SET eligible_on_grant = true
            WHERE plan_name = 'promax'
              AND entitlement_source <> 'external_billing';
    END IF;
END
$$;
"""


def upgrade() -> None:
    # Release the earlier revisions' locks before the first lock here.
    commit_point()
    for name in _AUDIT_COLUMNS:
        op.add_column(
            "plan_changes",
            sa.Column(name, sa.Boolean(), nullable=True),
            if_not_exists=True,
        )
    # Release plan_changes before waiting for the lock on workspaces.
    commit_point()
    op.execute(_ADD_AND_BACKFILL)


def downgrade() -> None:
    check_downgrade_floors()
    for name in _AUDIT_COLUMNS:
        op.drop_column("plan_changes", name, if_exists=True)
    op.drop_column("workspaces", "eligible_on_grant", if_exists=True)
