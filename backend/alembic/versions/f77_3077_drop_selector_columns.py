"""#3077: drop the recall LLM selector's two columns from ``context_search_configs``.

``llm_selector_enabled`` and ``llm_selector_enabled_at`` (added by
``f06_2144_llm_selector``) have not been mapped, read or written since
v0.192.0. Each is dropped with ``DROP COLUMN IF EXISTS``: a database built by
``create_all`` at v0.192.0 or later never had them.

Locks: ``DROP COLUMN`` is a catalog change (no table rewrite) and takes a brief
``ACCESS EXCLUSIVE`` lock on ``context_search_configs`` only, under the
migration ``lock_timeout``. No other table is locked (the foreign key to
``contexts`` is not touched). The downgrade commits after its floor check, so
f78's downgrade no longer holds ``contexts`` while this one waits on
``context_search_configs``.

Order: migration before the new code. v0.192.0 never names either column, so
it keeps working against the migrated schema. A release older than v0.192.0
maps them and fails on this schema: upgrade to v0.192.0 first.

Re-runnable (``IF EXISTS`` / ``IF NOT EXISTS``).

Downgrade adds both back as f06 created them (``BOOLEAN NOT NULL DEFAULT
false``, a nullable ``TIMESTAMPTZ``); every row then reads off, the values
stored before the upgrade are not restored. When the command goes below a
revision whose downgrade would refuse, it refuses first, before changing
anything (``db.migration_helpers.check_downgrade_floors``).

Revision ID: f77_3077_drop_selector_columns
Revises: f76_3091_turn_rows_index
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point

revision: str = "f77_3077_drop_selector_columns"
down_revision: str | None = "f76_3091_turn_rows_index"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "context_search_configs"


def upgrade() -> None:
    op.drop_column(_TABLE, "llm_selector_enabled_at", if_exists=True)
    op.drop_column(_TABLE, "llm_selector_enabled", if_exists=True)


def downgrade() -> None:
    check_downgrade_floors()
    # Release the later revisions' locks (f78 holds contexts) first.
    commit_point()
    op.add_column(
        _TABLE,
        sa.Column(
            "llm_selector_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        if_not_exists=True,
    )
    op.add_column(
        _TABLE,
        sa.Column("llm_selector_enabled_at", sa.TIMESTAMP(timezone=True), nullable=True),
        if_not_exists=True,
    )
