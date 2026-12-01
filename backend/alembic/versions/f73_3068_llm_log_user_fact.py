"""Add the user_fact_mark caller to the llm_call_log ledger (#3068).

The user-fact mark (``services/user_fact_mark.py``) asks the Sleep judge
model, once per eligible write, whether a memory states something about the
user themself. Each billed call writes one ``completion`` row under
``caller='user_fact_mark'``, so the ``valid_llm_call_log_caller`` vocabulary
gains that value.

The CHECK literal is kept byte-identical to the ordered ``LLM_CALL_LOG_CALLERS``
tuple in ``models/llm_call_log.py`` (pinned by
``tests/test_llm_call_log_constants.py`` and ``tests/test_schema_drift.py``).
New values are APPENDED, never reordered.

Locks: ``llm_call_log`` is written on the recall path, so this uses the house
zero-downtime pattern: one ``ALTER TABLE ... DROP CONSTRAINT ..., ADD
CONSTRAINT ... NOT VALID`` (a brief ACCESS EXCLUSIVE lock on ``llm_call_log``,
no scan), then ``validate_constraint`` in a transaction of its own (SHARE
UPDATE EXCLUSIVE: reads and writes continue). The new CHECK only widens the
vocabulary, so every existing row satisfies it. No other table is locked. It
is a revision of its own so that the next one (``f74_3068_user_fact_mark``,
which locks ``memories``) never holds its lock while waiting for
``llm_call_log``.

Order: run this migration BEFORE starting the new code. The previous release
never writes the new caller. Re-runnable (``DROP CONSTRAINT IF EXISTS``).

Downgrade restores the previous CHECK ``NOT VALID`` and keeps the ledger rows
(an append-only cost ledger); it is validated only when no ``user_fact_mark``
row exists. When the command goes below a revision whose downgrade would
refuse (``f72_3060_usage_epoch`` with a usage epoch above 0,
``f70_3055_sync_schema_v2`` with schema version 2 data), it refuses first,
before its commit point commits anything
(``db.migration_helpers.check_downgrade_floors``).

Revision ID: f73_3068_llm_log_user_fact
Revises: f72_3060_usage_epoch
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import (
    check_downgrade_floors,
    commit_point,
    validate_constraint,
)

revision: str = "f73_3068_llm_log_user_fact"
down_revision: str | None = "f72_3060_usage_epoch"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "llm_call_log"
_CONSTRAINT = "valid_llm_call_log_caller"
_OLD_CHECK = "caller IN ('sleep', 'recall', 'rerank', 'ask', 'admin', 'supersede_verify')"
_NEW_CHECK = (
    "caller IN ('sleep', 'recall', 'rerank', 'ask', 'admin', 'supersede_verify', 'user_fact_mark')"
)


def upgrade() -> None:
    """DROP + ADD as one ALTER TABLE: no window without a caller CHECK."""
    op.execute(
        sa.text(
            "ALTER TABLE llm_call_log "
            "DROP CONSTRAINT IF EXISTS valid_llm_call_log_caller, "
            f"ADD CONSTRAINT valid_llm_call_log_caller CHECK ({_NEW_CHECK}) NOT VALID"
        )
    )
    validate_constraint(_TABLE, _CONSTRAINT)


def downgrade() -> None:
    """Restore the previous CHECK, keeping the ledger rows.

    The commit point first ends the transaction of the downgrade of
    ``f74_3068_user_fact_mark`` (its lock on ``memories``) before this one
    waits for ``llm_call_log``. The previous CHECK is restored ``NOT VALID``
    and VALIDATEd only when no ``user_fact_mark`` row exists: the probe runs
    while the ALTER's lock is held, and from then on the NOT VALID CHECK
    rejects new such rows. With rows present it stays ``convalidated =
    false``; re-running the upgrade validates it again.

    A command that would stop at the refusal of f72 or f70 is refused
    before the commit point, so the downgrade of f74 run before it in the
    same command rolls back with it.
    """
    check_downgrade_floors()
    commit_point()
    op.execute(
        sa.text(
            "ALTER TABLE llm_call_log "
            "DROP CONSTRAINT IF EXISTS valid_llm_call_log_caller, "
            f"ADD CONSTRAINT valid_llm_call_log_caller CHECK ({_OLD_CHECK}) NOT VALID"
        )
    )
    leftover = (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM llm_call_log WHERE caller = 'user_fact_mark' LIMIT 1"))
        .first()
    )
    if leftover is None:
        validate_constraint(_TABLE, _CONSTRAINT)
