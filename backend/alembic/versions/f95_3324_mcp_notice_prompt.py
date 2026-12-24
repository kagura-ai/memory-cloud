"""#3324: the one-time question about service notices in AI tools.

Two changes:

* ``users.mcp_notice_prompt_seen_version`` VARCHAR(64) NULL: the version of
  the consent wording the account was last asked about in that question,
  answered or closed without an answer. NULL: not asked yet.
* ``mcp_notice_consents``: the CHECK ``valid_mcp_notice_consent_source`` gains
  the source ``prompt`` (an answer given in that question). Re-added ``NOT
  VALID`` and validated in a transaction of its own.

No backfill: every existing account reads NULL; whether it is asked is
decided at request time (the deployment setting, this version and the
account's newest answer).

Locks: ``ADD COLUMN`` of a nullable column without a default is
metadata-only; it takes a brief ``ACCESS EXCLUSIVE`` lock on ``users``. A
commit point follows, then ``DROP CONSTRAINT`` + ``ADD CONSTRAINT ... NOT
VALID`` take a brief ``ACCESS EXCLUSIVE`` lock on ``mcp_notice_consents``; the
two tables are never held at once. The VALIDATE runs in a transaction of its
own (``validate_constraint`` commits before it) and takes ``SHARE UPDATE
EXCLUSIVE`` on the consents table (reads and writes go on). No other table is
locked.

Order: run this migration BEFORE starting the new code, which loads the
column with every users row. The previous release never names the column and
never writes the source ``prompt``, so it keeps working against the migrated
schema. Re-runnable (``IF NOT EXISTS`` / ``DROP CONSTRAINT IF EXISTS``).
Self-contained: it touches nothing another pending revision adds, so its
``down_revision`` can be re-pointed.

Downgrade: consent rows with the source ``prompt`` are kept and recoded to
``settings`` (value, wording version and time stay), the CHECK goes back to
the one earlier source, and the column is dropped. Lost: which answers came
from the question, and which accounts were asked (an account that closed it
without an answer would be asked again after a later upgrade). When the
command goes below a revision whose downgrade would refuse, it refuses first,
before changing anything (``db.migration_helpers.check_downgrade_floors``).

Revision ID: f95_3324_mcp_notice_prompt
Revises: f94_3298_oauth_reg_clients
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point, validate_constraint

revision: str = "f95_3324_mcp_notice_prompt"
down_revision: str | None = "f94_3298_oauth_reg_clients"
branch_labels: str | None = None
depends_on: str | None = None

_ADD_CHECK_WITH_PROMPT = (
    "ALTER TABLE mcp_notice_consents ADD CONSTRAINT valid_mcp_notice_consent_source "
    "CHECK (source IN ('settings', 'prompt')) NOT VALID"
)
_ADD_CHECK_BEFORE = (
    "ALTER TABLE mcp_notice_consents ADD CONSTRAINT valid_mcp_notice_consent_source "
    "CHECK (source IN ('settings')) NOT VALID"
)
_DROP_CHECK = (
    "ALTER TABLE mcp_notice_consents DROP CONSTRAINT IF EXISTS valid_mcp_notice_consent_source"
)


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("mcp_notice_prompt_seen_version", sa.String(length=64), nullable=True),
        if_not_exists=True,
    )
    # users is committed before the consents table is touched, so the two are
    # never held in ACCESS EXCLUSIVE at the same time.
    commit_point()
    op.execute(_DROP_CHECK)
    op.execute(_ADD_CHECK_WITH_PROMPT)
    validate_constraint("mcp_notice_consents", "valid_mcp_notice_consent_source")


def downgrade() -> None:
    check_downgrade_floors()
    op.execute("UPDATE mcp_notice_consents SET source = 'settings' WHERE source = 'prompt'")
    op.execute(_DROP_CHECK)
    op.execute(_ADD_CHECK_BEFORE)
    validate_constraint("mcp_notice_consents", "valid_mcp_notice_consent_source")
    op.drop_column("users", "mcp_notice_prompt_seen_version", if_exists=True)
