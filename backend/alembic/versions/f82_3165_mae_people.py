"""#3165: memory_access_events columns for people, the ``export`` operation.

Access events are written for agent-bound keys today. #3165 extends them to
people (session, OAuth and plain-key principals) behind a setting that a later
release adds; this revision only prepares the table, so nothing new is written
until that setting exists.

Upgrade, in order:

1. A commit point releases the locks of the revisions before it in the same
   upgrade.
2. One ``ALTER TABLE`` adds four nullable columns with no default
   (metadata-only on PostgreSQL; a brief ACCESS EXCLUSIVE lock under the
   migration ``lock_timeout``): ``credential_id`` (``api_keys.public_id``),
   ``client_id`` (the registered OAuth client, at most 48 characters as
   ``history_client_id`` stores it), ``auth_session_ref`` (a keyed hash of the
   browser session, never the cookie) and ``context_private`` (the context's
   privacy flag when the row was written).
3. ``valid_mae_operation`` gains ``'export'``, appended (the e98 form: an
   atomic ``DROP ..., ADD ... NOT VALID``, then VALIDATE in a transaction of
   its own, ``db.migration_helpers.validate_constraint``). The literal is
   byte-identical to ``MAE_OPERATIONS`` (pinned by
   ``tests/test_memory_access_event_constants.py``).
4. The append-only trigger function's erasure carve-out gains
   ``auth_session_ref``: erasure sets it to NULL. Every other new column stays
   immutable. The function body is otherwise the e66 one.

Order: run this migration BEFORE starting the new code. The previous release
names only the columns it knows in its INSERTs (the new ones stay NULL), never
writes ``export``, and its erasure UPDATE touches only the four older
carve-out columns, which the new function still allows.

Re-runnable: ``ADD COLUMN IF NOT EXISTS``, ``DROP CONSTRAINT IF EXISTS`` and
``CREATE OR REPLACE FUNCTION``.

Downgrade checks the floors below it first
(``db.migration_helpers.check_downgrade_floors``) and restores the
four-column function. The previous operation CHECK is restored (``NOT VALID``,
then VALIDATE) only when no ``export`` row exists. With one, the wider CHECK
stays: the table is append-only, so the row is kept, and a narrower CHECK even
``NOT VALID`` is enforced on every UPDATE, which would refuse the previous
release's erasure UPDATE on that row. The previous release never writes
``export``, so the wider CHECK costs it nothing. **The four columns and their
data are kept**: rows are never
rewritten, and the previous release ignores extra nullable columns. This is
the one exception to the retention plan's symmetric-downgrade rule
(``docs/ops/memory-access-events-retention.md``, "Migration reality notes").
A row written by the new code keeps its ``auth_session_ref`` when an erasure
runs on the downgraded function (the documented residual: the value is a
keyed hash, and ``user_id`` is still pseudonymized).

Revision ID: f82_3165_mae_people
Revises: f81_3118_resource_rows
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point, validate_constraint

revision: str = "f82_3165_mae_people"
down_revision: str | None = "f81_3118_resource_rows"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE = "memory_access_events"

_OLD_CHECK = (
    "operation IN ('recall', 'reference', 'remember', 'update', 'forget', "
    "'load_pinned', 'bootstrap', 'feedback', 'explore', 'load_guardrails', 'list', "
    "'changes_since', 'recall_upcoming', 'recall_nearby')"
)
_NEW_CHECK = (
    "operation IN ('recall', 'reference', 'remember', 'update', 'forget', "
    "'load_pinned', 'bootstrap', 'feedback', 'explore', 'load_guardrails', 'list', "
    "'changes_since', 'recall_upcoming', 'recall_nearby', 'export')"
)

_OLD_CARVE_OUT = "'user_id','session_id','run_id','event_metadata'"
_NEW_CARVE_OUT = "'user_id','session_id','run_id','event_metadata','auth_session_ref'"


def _function(carve_out: str, columns: str) -> str:
    """The e66 trigger function with ``carve_out`` as the mutable columns."""
    return f"""
        CREATE OR REPLACE FUNCTION memory_access_events_append_only()
        RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF (to_jsonb(OLD) - ARRAY[{carve_out}])
                   IS DISTINCT FROM
                   (to_jsonb(NEW) - ARRAY[{carve_out}]) THEN
                    RAISE EXCEPTION
                        'memory_access_events is append-only; only '
                        '({columns}) may be '
                        'updated (erasure carve-out)'
                        USING ERRCODE = 'restrict_violation';
                END IF;
                RETURN NEW;
            END IF;
            RAISE EXCEPTION
                'memory_access_events is append-only; % is not permitted', TG_OP
                USING ERRCODE = 'restrict_violation';
        END;
        $$ LANGUAGE plpgsql;
        """


def _set_check(check: str) -> None:
    # Downgrade only. upgrade() spells its statement out: the CHECK drift test
    # (tests/test_schema_drift.py) reads op.execute calls in upgrade() itself.
    op.execute(
        sa.text(
            f"ALTER TABLE {_TABLE} "
            "DROP CONSTRAINT IF EXISTS valid_mae_operation, "
            f"ADD CONSTRAINT valid_mae_operation CHECK ({check}) NOT VALID"
        )
    )


def upgrade() -> None:
    # Release the earlier revisions' locks before this one waits for its own.
    commit_point()
    op.execute(
        sa.text(
            f"ALTER TABLE {_TABLE} "
            "ADD COLUMN IF NOT EXISTS credential_id VARCHAR(64), "
            "ADD COLUMN IF NOT EXISTS client_id VARCHAR(48), "
            "ADD COLUMN IF NOT EXISTS auth_session_ref VARCHAR(32), "
            "ADD COLUMN IF NOT EXISTS context_private BOOLEAN"
        )
    )
    op.execute(
        sa.text(
            f"ALTER TABLE {_TABLE} "
            "DROP CONSTRAINT IF EXISTS valid_mae_operation, "
            f"ADD CONSTRAINT valid_mae_operation CHECK ({_NEW_CHECK}) NOT VALID"
        )
    )
    op.execute(
        sa.text(
            _function(
                _NEW_CARVE_OUT, "user_id, session_id, run_id, event_metadata, auth_session_ref"
            )
        )
    )
    # Commits the ALTERs first, so the scan holds SHARE UPDATE EXCLUSIVE only.
    validate_constraint(_TABLE, "valid_mae_operation")


def downgrade() -> None:
    check_downgrade_floors()
    op.execute(sa.text(_function(_OLD_CARVE_OUT, "user_id, session_id, run_id, event_metadata")))
    leftover = (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM memory_access_events WHERE operation = 'export' LIMIT 1"))
        .first()
    )
    if leftover is None:
        _set_check(_OLD_CHECK)
        validate_constraint(_TABLE, "valid_mae_operation")
    # Else the wider CHECK stays, so erasure can still UPDATE an export row.
    # The four columns and their data are kept (see the module docstring).
