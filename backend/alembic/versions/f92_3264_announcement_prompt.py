"""#3264: the one-time announcement-email prompt.

Two changes:

* ``users.announcement_prompt_seen_at`` TIMESTAMP NULL (naive UTC): when the
  account closed the one-time prompt that asks about announcement emails (with
  an answer or without one). NULL: not closed yet.
* ``announcement_email_consents``: the CHECK ``valid_announcement_consent_source``
  gains the source ``prompt`` (an answer given in that prompt). Re-added
  ``NOT VALID`` and validated in a transaction of its own.

No backfill: every existing account reads NULL, which is "not closed yet";
whether the prompt is shown is decided at request time (the deployment
setting, the stamp, and whether the account has any consent row).

Locks: ``ADD COLUMN`` of a nullable column without a default is
metadata-only; it takes a brief ``ACCESS EXCLUSIVE`` lock on ``users``. A
commit point follows, then ``DROP CONSTRAINT`` + ``ADD CONSTRAINT ... NOT
VALID`` take a brief ``ACCESS EXCLUSIVE`` lock on
``announcement_email_consents``; the two tables are never held at once. The
VALIDATE runs in a transaction of its own (``validate_constraint`` commits
before it) and takes ``SHARE UPDATE EXCLUSIVE`` on the consents table (reads
and writes go on). No other table is locked.

Order: run this migration BEFORE starting the new code, which loads the
column with every users row. The previous release never names the column and
never writes the source ``prompt``, so it keeps working against the migrated
schema. Re-runnable (``IF NOT EXISTS`` / ``DROP CONSTRAINT IF EXISTS``).
Self-contained: it touches nothing another pending revision adds, so its
``down_revision`` can be re-pointed.

Downgrade: consent rows with the source ``prompt`` are kept and recoded to
``settings`` (value, wording version and time stay), the CHECK goes back to
the three earlier sources, and the column is dropped. Lost: which answers
came from the prompt, and which accounts had closed it (they would be asked
again after a later upgrade). When the command goes below a revision whose
downgrade would refuse, it refuses first, before changing anything
(``db.migration_helpers.check_downgrade_floors``).

Revision ID: f92_3264_announcement_prompt
Revises: f91_3260_daily_limit_resets
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point, validate_constraint

revision: str = "f92_3264_announcement_prompt"
down_revision: str | None = "f91_3260_daily_limit_resets"
branch_labels: str | None = None
depends_on: str | None = None

_ADD_CHECK_WITH_PROMPT = (
    "ALTER TABLE announcement_email_consents ADD CONSTRAINT "
    "valid_announcement_consent_source "
    "CHECK (source IN ('signup', 'settings', 'unsubscribe_link', 'prompt')) NOT VALID"
)
_ADD_CHECK_BEFORE = (
    "ALTER TABLE announcement_email_consents ADD CONSTRAINT "
    "valid_announcement_consent_source "
    "CHECK (source IN ('signup', 'settings', 'unsubscribe_link')) NOT VALID"
)
_DROP_CHECK = (
    "ALTER TABLE announcement_email_consents "
    "DROP CONSTRAINT IF EXISTS valid_announcement_consent_source"
)


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("announcement_prompt_seen_at", sa.DateTime(), nullable=True),
        if_not_exists=True,
    )
    # users is committed before the consents table is touched, so the two are
    # never held in ACCESS EXCLUSIVE at the same time.
    commit_point()
    op.execute(_DROP_CHECK)
    op.execute(_ADD_CHECK_WITH_PROMPT)
    validate_constraint("announcement_email_consents", "valid_announcement_consent_source")


def downgrade() -> None:
    check_downgrade_floors()
    op.execute("UPDATE announcement_email_consents SET source = 'settings' WHERE source = 'prompt'")
    op.execute(_DROP_CHECK)
    op.execute(_ADD_CHECK_BEFORE)
    validate_constraint("announcement_email_consents", "valid_announcement_consent_source")
    op.drop_column("users", "announcement_prompt_seen_at", if_exists=True)
