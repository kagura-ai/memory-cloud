"""#3393: ``reranker_key_notices``: who confirmed the notice of a reranker key.

One row each time a workspace owner stores or enables a Voyage AI or Cohere
key: the account, the workspace, the context of a scoped key, the provider, the
version of the notice text and the time. The rows go with the account and with
the workspace (``ON DELETE CASCADE``); ``context_id`` has no foreign key. A new,
empty table: nothing is backfilled, and a key stored before it keeps working
without a row.

Locks: the upgrade starts with a commit point, so the locks of the revisions
before it in the same ``alembic upgrade`` are released first. ``CREATE TABLE``
then takes a brief ``SHARE ROW EXCLUSIVE`` on ``users`` and ``workspaces`` for
the two foreign keys, one after the other, with no scan. It waits at most the
migration lock timeout; a timeout leaves the revisions before it applied and
stamped, and the rerun starts at this revision. The indexes are built on the
empty table.

Order: run this migration BEFORE starting the new code, which writes the table
when a reranker key is stored or enabled. The previous release never names it.

Re-runnable (``IF NOT EXISTS``). Runs offline (``--sql``).

Downgrade drops the table. Lost: the recorded acknowledgements (copy the table
first if they are needed as evidence); the keys stay stored and in use. It takes
``ACCESS EXCLUSIVE`` on ``users``, ``workspaces`` and the table, in this order
by one statement, and holds them until the command ends: run it in a quiet
window. A command to a lower revision checks the registered floors first
(``check_downgrade_floors``) and refuses before anything is dropped.

Revision ID: g02_3393_reranker_key_notice
Revises: g01_3401_terms_source_start
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point

revision: str = "g02_3393_reranker_key_notice"
down_revision: str | None = "g01_3401_terms_source_start"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "reranker_key_notices"
_UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    # Release the earlier revisions' locks before waiting for users and workspaces.
    commit_point()
    op.create_table(
        _TABLE,
        sa.Column("id", _UUID, server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.String(length=255), nullable=False),
        sa.Column("workspace_id", _UUID, nullable=False),
        sa.Column("context_id", _UUID, nullable=True),
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("notice_version", sa.String(length=64), nullable=False),
        sa.Column(
            "acknowledged_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "provider IN ('voyage', 'cohere')", name="valid_reranker_key_notice_provider"
        ),
        # users before workspaces: the order an insert then checks them in.
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.user_id"], name="fk_reranker_key_notices_user", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_reranker_key_notices_workspace",
            ondelete="CASCADE",
        ),
        if_not_exists=True,
    )
    op.create_index("ix_reranker_key_notices_user", _TABLE, ["user_id"], if_not_exists=True)
    op.create_index(
        "ix_reranker_key_notices_workspace",
        _TABLE,
        ["workspace_id", "acknowledged_at"],
        if_not_exists=True,
    )


def downgrade() -> None:
    # Before the drop: a refusal further down stops here.
    check_downgrade_floors()
    # One lock after the other: users first, as requests take them.
    op.execute(f"LOCK TABLE users, workspaces, {_TABLE} IN ACCESS EXCLUSIVE MODE")
    op.drop_table(_TABLE)
