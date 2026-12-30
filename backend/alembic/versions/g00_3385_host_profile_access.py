"""#3385: which host profiles an account may use.

- ``account_host_profiles``: one row per account and host profile with a state
  (``active``, ``ended``), how it started (``signup``, ``start``, ``implicit``,
  ``operator``) and a start and an end timestamp. The rows go with the account
  (``ON DELETE CASCADE``). An account without a row may use the default profile
  only; nothing is backfilled and nothing in this release writes a row.
- ``terms_acceptances.host_profile`` and ``email_signup_requests.host_profile``,
  VARCHAR(64) NULL. NULL is the default profile; every existing row stays NULL.
  No index or CHECK of the two tables changes.

Locks: each ``ADD COLUMN`` of a nullable column without a default is
metadata-only, a brief ``ACCESS EXCLUSIVE`` on its table. ``CREATE TABLE`` takes
a brief ``SHARE ROW EXCLUSIVE`` on ``users`` for the foreign key. All are bounded
by the migration lock timeout; the commit points keep one table's lock from
being held while the next one is waited for.

Order: run this migration BEFORE starting the new code, which names the columns
in its reads of the two tables. The previous release never names the new objects
and keeps working on the migrated schema.

Re-runnable (``IF NOT EXISTS`` on every step).

Downgrade refuses, before changing anything, while ``account_host_profiles`` has
a row or a terms acceptance has a ``host_profile``: without them the account
would read as one that may use the default profile, and the acceptance as one of
the default terms document. It is a registered floor (``check_downgrade_floors``),
so a command to a lower revision refuses the same way. Otherwise it drops the
table and the two columns in one transaction. A value in
``email_signup_requests.host_profile`` goes with its column: those requests are
short-lived and can be made again.

Downgrade locks: ``ACCESS EXCLUSIVE`` on ``users`` (dropping the foreign key
needs it), ``account_host_profiles``, ``terms_acceptances`` and
``email_signup_requests``, taken in this order by one statement and held until
the command ends. ``users`` comes first because requests lock it before the
others: the downgrade waits for such a request while it holds nothing the
request still needs (the probes before it hold ``ACCESS SHARE`` only). With a
target below ``f99_3378_workspace_kind`` the same transaction then waits for
``workspaces`` while it holds ``users``, and a request that read ``workspaces``
and next reads ``users`` closes a cycle. Run such a downgrade in a quiet window
or with the API stopped: it can stop with "deadlock detected", has changed
nothing of this revision then, and is run again (a downgrade that started above
this revision has already committed the steps above it). There is no commit
point after the drops: if a lower revision then refused, the database would be
stamped g00 without g00's objects.

Revision ID: g00_3385_host_profile_access
Revises: f99_3378_workspace_kind
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from db.migration_helpers import (
    HOST_PROFILE_ACCESS_DOWNGRADE_REFUSAL,
    check_downgrade_floors,
    commit_point,
    host_profile_access_rows_exist,
)

revision: str = "g00_3385_host_profile_access"
down_revision: str | None = "f99_3378_workspace_kind"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "account_host_profiles"
_COLUMN = "host_profile"


def upgrade() -> None:
    for table in ("terms_acceptances", "email_signup_requests"):
        op.add_column(
            table, sa.Column(_COLUMN, sa.String(length=64), nullable=True), if_not_exists=True
        )
        # Release this table's lock before the next statement waits for another.
        commit_point()
    op.create_table(
        _TABLE,
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", sa.String(length=255), nullable=False),
        sa.Column(_COLUMN, sa.String(length=64), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("started_via", sa.String(length=16), nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", _COLUMN, name="uq_account_host_profiles_user_profile"),
        sa.CheckConstraint("state IN ('active', 'ended')", name="valid_account_host_profile_state"),
        sa.CheckConstraint(
            "started_via IN ('signup', 'start', 'implicit', 'operator')",
            name="valid_account_host_profile_started_via",
        ),
        sa.CheckConstraint(
            "host_profile ~ '^[a-z0-9][a-z0-9._-]{0,63}$'", name="valid_account_host_profile_id"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.user_id"],
            name="fk_account_host_profiles_user",
            ondelete="CASCADE",
        ),
        if_not_exists=True,
    )


def downgrade() -> None:
    # This revision's own floor: refuses here while a row would be misread.
    check_downgrade_floors()
    # One lock after the other, in this order: users first, as requests take them.
    op.execute(
        "LOCK TABLE users, account_host_profiles, terms_acceptances, "
        "email_signup_requests IN ACCESS EXCLUSIVE MODE"
    )
    # Again under the lock: no such row can appear between this probe and the
    # drops. Nothing of this revision has been committed.
    if host_profile_access_rows_exist():
        raise RuntimeError(HOST_PROFILE_ACCESS_DOWNGRADE_REFUSAL)
    op.drop_table(_TABLE, if_exists=True)
    op.drop_column("email_signup_requests", _COLUMN, if_exists=True)
    op.drop_column("terms_acceptances", _COLUMN, if_exists=True)
