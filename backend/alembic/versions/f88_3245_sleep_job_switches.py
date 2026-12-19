"""#3245: the experimental Sleep job switches, and two Sleep usage phases.

On ``context_search_configs``, three switches, each off by default:

* ``sleep_lane_picker`` BOOLEAN NOT NULL DEFAULT false (job 1);
* ``sleep_lane_questions`` BOOLEAN NOT NULL DEFAULT false (job 2);
* ``sleep_topic_bundles`` VARCHAR(10) NOT NULL DEFAULT 'off' (job 3), with the
  CHECK ``sleep_topic_bundles_check`` (``'off'``, ``'timeline'``, ``'qa'``).

On ``sleep_report_llm_usage``, the CHECK ``valid_sleep_report_llm_usage_phase``
also accepts ``'lane_select'`` and ``'topic_bundle'``, the two phases of the
jobs. Without it the usage row of such a phase would fail the run's insert.

No backfill: every existing row reads off through the constant defaults
(metadata-only on PostgreSQL), which is Sleep as before. A job runs only where
its switch is on and the deployment sets SLEEP_EXPERIMENTAL_JOBS_ENABLED.

Locks: ``ADD COLUMN`` and ``ADD CONSTRAINT ... NOT VALID`` take a brief
``ACCESS EXCLUSIVE`` lock on ``context_search_configs``; the phase CHECK's
``DROP ..., ADD ... NOT VALID`` (one statement, so the table always has a
phase CHECK) takes one on ``sleep_report_llm_usage``. Each VALIDATE runs in a
transaction of its own under ``SHARE UPDATE EXCLUSIVE`` (reads and writes go
on). No other table is locked.

Order: run this migration BEFORE starting the new code, which selects the
three columns on every search-config read. The previous release never names
them (its INSERTs get the server defaults, which the CHECK accepts, and its
SELECTs list their columns), and never writes the two usage phases, so it
keeps working against the migrated schema. Re-runnable (``IF NOT EXISTS`` /
``DROP CONSTRAINT IF EXISTS``).

Downgrade drops the switch CHECK and the three columns, and restores the
previous phase CHECK. ``sleep_report_llm_usage`` is a cost ledger, so rows of
the two phases are kept (the d07_495 form): the restored CHECK is added
``NOT VALID`` and is validated only when no such row exists. When the command
goes below a revision whose downgrade would refuse, it refuses first, before
changing anything (``db.migration_helpers.check_downgrade_floors``).

Revision ID: f88_3245_sleep_job_switches
Revises: f87_3245_lane_caps
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, validate_constraint

revision: str = "f88_3245_sleep_job_switches"
down_revision: str | None = "f87_3245_lane_caps"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "context_search_configs"
_USAGE = "sleep_report_llm_usage"
_PHASE_CHECK = "valid_sleep_report_llm_usage_phase"

# One statement each, so the table is never without a phase CHECK.
_NEW_PHASE_CHECK = (
    "ALTER TABLE sleep_report_llm_usage "
    "DROP CONSTRAINT IF EXISTS valid_sleep_report_llm_usage_phase, "
    "ADD CONSTRAINT valid_sleep_report_llm_usage_phase "
    "CHECK (phase IN ('edge_discovery', 'dedup_merge', 'importance_reeval', "
    "'consolidation', 'reindex', 'cluster_labeling', 'lane_select', "
    "'topic_bundle')) NOT VALID"
)
_OLD_PHASE_CHECK = (
    "ALTER TABLE sleep_report_llm_usage "
    "DROP CONSTRAINT IF EXISTS valid_sleep_report_llm_usage_phase, "
    "ADD CONSTRAINT valid_sleep_report_llm_usage_phase "
    "CHECK (phase IN ('edge_discovery', 'dedup_merge', 'importance_reeval', "
    "'consolidation', 'reindex', 'cluster_labeling')) NOT VALID"
)


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("sleep_lane_picker", sa.Boolean(), nullable=False, server_default="false"),
        if_not_exists=True,
    )
    op.add_column(
        _TABLE,
        sa.Column("sleep_lane_questions", sa.Boolean(), nullable=False, server_default="false"),
        if_not_exists=True,
    )
    op.add_column(
        _TABLE,
        sa.Column("sleep_topic_bundles", sa.String(10), nullable=False, server_default="off"),
        if_not_exists=True,
    )
    op.execute(
        "ALTER TABLE context_search_configs DROP CONSTRAINT IF EXISTS sleep_topic_bundles_check"
    )
    op.execute(
        "ALTER TABLE context_search_configs ADD CONSTRAINT sleep_topic_bundles_check "
        "CHECK (sleep_topic_bundles IN ('off', 'timeline', 'qa')) NOT VALID"
    )
    op.execute(_NEW_PHASE_CHECK)
    validate_constraint(_TABLE, "sleep_topic_bundles_check")
    validate_constraint(_USAGE, _PHASE_CHECK)


def downgrade() -> None:
    check_downgrade_floors()
    op.execute(_OLD_PHASE_CHECK)
    op.execute(
        "ALTER TABLE context_search_configs DROP CONSTRAINT IF EXISTS sleep_topic_bundles_check"
    )
    op.drop_column(_TABLE, "sleep_topic_bundles", if_exists=True)
    op.drop_column(_TABLE, "sleep_lane_questions", if_exists=True)
    op.drop_column(_TABLE, "sleep_lane_picker", if_exists=True)
    # The ALTER above holds the table, so no such row can be written between
    # this probe and the VALIDATE's commit point; after it, the NOT VALID
    # CHECK refuses them.
    leftover = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM sleep_report_llm_usage "
                "WHERE phase IN ('lane_select', 'topic_bundle') LIMIT 1"
            )
        )
        .first()
    )
    if leftover is None:
        validate_constraint(_USAGE, _PHASE_CHECK)
