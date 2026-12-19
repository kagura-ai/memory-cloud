"""#3245: Sleep topic bundles (experimental job 3) and their similarity setting.

Creates two tables, ids, numbers and digests only (no memory text):

* ``sleep_topic_bundles``: one row per bundle, built around a seed memory
  (``seed_memory_id`` UNIQUE, FK ``memories`` ON DELETE CASCADE), with its
  workspace and context (FKs CASCADE), ``member_count``,
  ``similarity_threshold``, the Sleep report that wrote it (FK
  ``sleep_reports`` ON DELETE SET NULL) and ``built_at``; index
  ``ix_sleep_topic_bundles_context``. No author column: the author is the
  seed memory's.
* ``sleep_topic_bundle_members``: primary key ``(bundle_id, memory_id)``,
  ``memory_id`` UNIQUE (a memory is in at most one bundle), both FKs ON
  DELETE CASCADE; each member's text digest, superseded flag and similarity
  when the bundle was written, and an optional ``question`` (200).

Inserts the ``neural_config`` row ``sleep_topic_bundle_similarity`` = 0.60
(float, 0.30-0.95, category ``sleep``). ``ON CONFLICT DO NOTHING``: a row an
operator already created keeps its value.

Nothing is written into the new tables here: a bundle is built only by a
Sleep run of a context whose ``sleep_topic_bundles`` switch is on, in a
deployment with SLEEP_EXPERIMENTAL_JOBS_ENABLED.

Locks: ``CREATE TABLE`` with foreign keys takes a brief ``SHARE ROW
EXCLUSIVE`` lock on each referenced table (``workspaces``, ``contexts``,
``memories``, ``sleep_reports``): writes to them wait for the creation only,
reads go on. The config row is a single-row INSERT into ``neural_config``.

Order: run this migration BEFORE starting the new code, which reads the
tables on a recall of a context with the switch on and in the topic bundle
phase. The previous release never names them, so it keeps working against
the migrated schema. Re-runnable (``IF NOT EXISTS`` / ``ON CONFLICT``).

Downgrade drops both tables (derived data: the next run rebuilds them) and
deletes the config row. When the command goes below a revision whose
downgrade would refuse, it refuses first, before changing anything
(``db.migration_helpers.check_downgrade_floors``).

Revision ID: f90_3245_topic_bundles
Revises: f88_3245_sleep_job_switches
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from db.migration_helpers import check_downgrade_floors

revision: str = "f90_3245_topic_bundles"
down_revision: str | None = "f88_3245_sleep_job_switches"
branch_labels: str | None = None
depends_on: str | None = None

_BUNDLES = "sleep_topic_bundles"
_MEMBERS = "sleep_topic_bundle_members"


def upgrade() -> None:
    op.create_table(
        _BUNDLES,
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("context_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("seed_memory_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("member_count", sa.SmallInteger(), nullable=False),
        sa.Column("similarity_threshold", sa.Float(), nullable=False),
        sa.Column("report_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("built_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="sleep_topic_bundles_pkey"),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_sleep_topic_bundles_workspace_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["context_id"],
            ["contexts.id"],
            name="fk_sleep_topic_bundles_context_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["seed_memory_id"],
            ["memories.id"],
            name="fk_sleep_topic_bundles_seed_memory_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["report_id"],
            ["sleep_reports.id"],
            name="fk_sleep_topic_bundles_report_id",
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint("seed_memory_id", name="sleep_topic_bundles_seed_memory_id_key"),
        if_not_exists=True,
    )
    op.create_index("ix_sleep_topic_bundles_context", _BUNDLES, ["context_id"], if_not_exists=True)
    op.create_table(
        _MEMBERS,
        sa.Column("bundle_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("memory_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("text_digest", sa.String(32), nullable=False),
        sa.Column("was_superseded", sa.Boolean(), nullable=False),
        sa.Column("similarity", sa.Float(), nullable=False),
        sa.Column("question", sa.String(200), nullable=True),
        sa.PrimaryKeyConstraint("bundle_id", "memory_id", name="sleep_topic_bundle_members_pkey"),
        sa.ForeignKeyConstraint(
            ["bundle_id"],
            ["sleep_topic_bundles.id"],
            name="fk_sleep_topic_bundle_members_bundle_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["memory_id"],
            ["memories.id"],
            name="fk_sleep_topic_bundle_members_memory_id",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("memory_id", name="sleep_topic_bundle_members_memory_id_key"),
        if_not_exists=True,
    )
    op.execute("""
        INSERT INTO neural_config (key, value, value_type, category, description, min_value, max_value) VALUES
            ('sleep_topic_bundle_similarity', '0.60', 'float', 'sleep', 'Cosine similarity a memory needs to the seed of a Sleep topic bundle (#3245, experimental; used only where a context turns topic bundles on)', 0.30, 0.95)
        ON CONFLICT (key) DO NOTHING;
    """)


def downgrade() -> None:
    check_downgrade_floors()
    op.drop_table(_MEMBERS, if_exists=True)
    op.drop_index("ix_sleep_topic_bundles_context", table_name=_BUNDLES, if_exists=True)
    op.drop_table(_BUNDLES, if_exists=True)
    op.execute("DELETE FROM neural_config WHERE key = 'sleep_topic_bundle_similarity';")
