"""#3245: the lane picker's ledger, and the 'sleep' revision writer.

Creates ``sleep_lane_decisions``: one row per memory Sleep's ``lane_select``
phase judged (the model's probability ``p``, a closed reason code, the state
of the decision and, for a pick, the type it replaced). No memory text and no
author column: every read joins ``memories``. Foreign keys: ``memories`` and
``contexts`` ON DELETE CASCADE, ``sleep_reports`` ON DELETE SET NULL.
``workspace_id`` has none on purpose: a ledger insert would hold ``FOR KEY
SHARE`` on the workspace row until the Sleep run commits, and every memory
create locks that row ``FOR UPDATE`` (the quota check); a workspace's
deletion removes the rows through its memories and contexts. Indexes: unique ``memory_id``, ``(context_id, state)``,
``judged_report_id`` and a partial one on ``last_asked_at``.

Widens ``valid_revision_writer`` on ``memory_revisions`` with ``'sleep'``: a
pick retypes a row to ``fact`` (version + 1 and one ``updated`` revision
written by Sleep), and putting the old type back is written the same way.
The literal is byte-identical to ``models.memory.REVISION_WRITERS``.

Locks: the new table has no rows. ``memory_revisions`` gets the house
zero-downtime pattern of ``f12_2244_rev_writer_erasure``: one
``DROP ..., ADD ... NOT VALID`` (a brief ``ACCESS EXCLUSIVE``, no scan), then
the VALIDATE in a transaction of its own under ``SHARE UPDATE EXCLUSIVE``.
The new table's foreign keys take a ``SHARE ROW EXCLUSIVE`` lock on
``memories``, ``contexts`` and ``sleep_reports`` for the CREATE only.

Order: run this migration BEFORE starting the new code. The previous release
never reads the table and never writes the ``sleep`` writer, so it keeps
working against the migrated schema. Re-runnable (``IF NOT EXISTS`` /
``DROP CONSTRAINT IF EXISTS``).

Downgrade refuses while a revision with writer ``'sleep'`` exists (the
previous CHECK does not allow it, and a later erasure rewrites revision
rows): put the picks back first (``POST /api/v1/contexts/{id}/lane-decisions/revert``
or ``rollback_sleep_run``) and decide what those revision rows become. The
refusal is a registered floor (``db.migration_helpers.check_downgrade_floors``),
so a command that goes below this revision refuses before any revision above
it changes anything. Otherwise the table is dropped and the three-value
CHECK restored.

Revision ID: f89_3245_lane_decisions
Revises: f88_3245_sleep_job_switches
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from db.migration_helpers import (
    SLEEP_WRITER_DOWNGRADE_REFUSAL,
    check_downgrade_floors,
    sleep_revisions_exist,
    validate_constraint,
)

revision: str = "f89_3245_lane_decisions"
down_revision: str | None = "f88_3245_sleep_job_switches"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "sleep_lane_decisions"
_REVISIONS = "memory_revisions"
_WRITER_CHECK = "valid_revision_writer"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("memory_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("context_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("text_digest", sa.String(32), nullable=False),
        sa.Column("p", sa.Float(), nullable=False),
        sa.Column("reason", sa.String(20), nullable=False),
        sa.Column("judged_at", sa.DateTime(), nullable=False),
        sa.Column("judged_report_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("judge_model", sa.String(100), nullable=True),
        sa.Column("prompt_version", sa.SmallInteger(), nullable=True),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("prior_type", sa.String(50), nullable=True),
        sa.Column("applied_at", sa.DateTime(), nullable=True),
        sa.Column("applied_report_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("asked_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("asked_count", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.Column("last_asked_at", sa.DateTime(), nullable=True),
        sa.Column("answer", sa.String(3), nullable=True),
        sa.Column("answered_at", sa.DateTime(), nullable=True),
        sa.Column("answered_by", sa.String(255), nullable=True),
        sa.Column("answered_via", sa.String(10), nullable=True),
        sa.Column("answered_client", sa.String(100), nullable=True),
        sa.Column("answered_agent_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("answered_session_id", sa.String(128), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id", name="sleep_lane_decisions_pkey"),
        sa.ForeignKeyConstraint(
            ["memory_id"],
            ["memories.id"],
            name="fk_sleep_lane_decisions_memory_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["context_id"],
            ["contexts.id"],
            name="fk_sleep_lane_decisions_context_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["judged_report_id"],
            ["sleep_reports.id"],
            name="fk_sleep_lane_decisions_judged_report_id",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "reason IN ('constraint', 'risk', 'preference', 'circumstance', "
            "'event_or_task', 'temporary', 'not_about_user', 'unclear')",
            name="valid_lane_decision_reason",
        ),
        sa.CheckConstraint(
            "state IN ('judged', 'picked', 'asked', 'confirmed', 'declined', "
            "'expired', 'withdrawn')",
            name="valid_lane_decision_state",
        ),
        sa.CheckConstraint(
            "answer IS NULL OR answer IN ('yes', 'no')",
            name="valid_lane_decision_answer",
        ),
        sa.CheckConstraint(
            "answered_via IS NULL OR answered_via IN ('mcp', 'rest', 'web', 'edit')",
            name="valid_lane_decision_channel",
        ),
        if_not_exists=True,
    )
    op.create_index(
        "uq_sleep_lane_decisions_memory", _TABLE, ["memory_id"], unique=True, if_not_exists=True
    )
    op.create_index(
        "ix_sleep_lane_decisions_context_state",
        _TABLE,
        ["context_id", "state"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_sleep_lane_decisions_judged_report",
        _TABLE,
        ["judged_report_id"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_sleep_lane_decisions_last_asked",
        _TABLE,
        ["last_asked_at"],
        postgresql_where=sa.text("last_asked_at IS NOT NULL"),
        if_not_exists=True,
    )
    op.execute(
        "ALTER TABLE memory_revisions "
        "DROP CONSTRAINT IF EXISTS valid_revision_writer, "
        "ADD CONSTRAINT valid_revision_writer "
        "CHECK (writer IN ('api', 'rollback', 'erasure', 'sleep')) NOT VALID"
    )
    validate_constraint(_REVISIONS, _WRITER_CHECK)


def downgrade() -> None:
    # The f89 floor itself: refuses here while a 'sleep' revision exists.
    check_downgrade_floors()
    op.execute(
        "ALTER TABLE memory_revisions "
        "DROP CONSTRAINT IF EXISTS valid_revision_writer, "
        "ADD CONSTRAINT valid_revision_writer "
        "CHECK (writer IN ('api', 'rollback', 'erasure')) NOT VALID"
    )
    # Again under the ALTER's lock: no 'sleep' row can be written between
    # this probe and the VALIDATE (the NOT VALID CHECK refuses new ones).
    if sleep_revisions_exist():
        raise RuntimeError(SLEEP_WRITER_DOWNGRADE_REFUSAL)
    op.drop_index("ix_sleep_lane_decisions_last_asked", table_name=_TABLE, if_exists=True)
    op.drop_index("ix_sleep_lane_decisions_judged_report", table_name=_TABLE, if_exists=True)
    op.drop_index("ix_sleep_lane_decisions_context_state", table_name=_TABLE, if_exists=True)
    op.drop_index("uq_sleep_lane_decisions_memory", table_name=_TABLE, if_exists=True)
    op.drop_table(_TABLE, if_exists=True)
    validate_constraint(_REVISIONS, _WRITER_CHECK)
