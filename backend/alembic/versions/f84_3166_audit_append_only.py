"""#3166: append-only triggers on ``audit_logs`` and ``workspace_operation_history``.

``audit_logs`` (``audit_logs_append_only()``):

- ``audit_logs_no_mutate``, BEFORE UPDATE OR DELETE, per row. An UPDATE may not
  change ``id``, ``action``, ``created_at`` or the two value hashes
  (``AUDIT_LOGS_IMMUTABLE``), and may change ``ip_address`` / ``user_agent``
  only to NULL (``AUDIT_LOGS_NULL_ONLY``). ``user_id``, ``user_email``,
  ``resource`` and ``user_metadata`` (``AUDIT_LOGS_FREE``) stay writable:
  account erasure, its re-run and the pseudonym re-key rewrite them. A DELETE
  passes only for a row older than 89 days (``AUDIT_LOGS_FLOOR_DAYS``), the
  retention purge's and the sync prune's rows. The function names its columns
  and never reads ``user_metadata``: that column is ``json``, and legacy rows
  hold an escaped U+0000 that a conversion of the whole row to ``jsonb``
  rejects (#2348).
- ``audit_logs_no_truncate``, BEFORE TRUNCATE, per statement: refused.

``workspace_operation_history``:

- ``workspace_operation_history_no_update``, BEFORE UPDATE, per row
  (``workspace_operation_history_append_only()``): only the account-id columns
  account erasure and the re-key rewrite may change (``HISTORY_ERASURE_COLUMNS``,
  ``operation_history_erasure.ERASED_COLUMNS``), and ``target_id`` on membership
  rows only. The table has no ``json`` column, so the row is compared as
  ``jsonb``.
- ``workspace_operation_history_no_truncate``, BEFORE TRUNCATE: refused.
- ``workspace_operation_history_recent_delete``: a DEFERRABLE INITIALLY DEFERRED
  constraint trigger, AFTER DELETE, per row, for rows newer than 29 days
  (``HISTORY_FLOOR_DAYS``; older rows are not queued). At COMMIT
  (``workspace_operation_history_delete_guard()``) the delete is refused while
  the row's workspace still exists. Account erasure and user deletion delete a
  purged workspace's history before the workspace in one transaction; by
  commit the workspace is gone, so the statement order does not matter. The
  retention purge deletes only rows older than its minimum of 30 days. The
  lookup names ``workspaces`` in the history's own schema (``TG_TABLE_SCHEMA``):
  a session's temporary ``workspaces`` table, which an unqualified name would
  find first, does not answer it.

The three functions run with ``search_path = pg_catalog, pg_temp``, so no
session path decides which function, operator or table they use.

The floors are literals in the function bodies, never a setting: the
retention settings' minimums sit one day above them
(``config.retention``: ``AUDIT_LOG_MIN_RETENTION_DAYS``,
``OPERATION_HISTORY_MIN_RETENTION_DAYS``), pinned by a test. A refusal is
SQLSTATE 23001 (``restrict_violation``); for the deferred rule it surfaces at
COMMIT.

Not covered: a role that may drop or disable triggers, a session with
``session_replication_role = replica`` (the constraint trigger is skipped
too), and the free columns above (who acted and on what). A later data
migration that must change these rows drops and recreates the triggers in its
own transaction and says so.

Locks: no ``lock_timeout`` of its own (``alembic/env.py`` sets
``KAGURA_MIGRATION_LOCK_TIMEOUT`` on every migration transaction). One table per
transaction: a commit point releases the locks of the revisions before it,
another the lock on ``audit_logs`` before the history's, a third the history's
before any revision after this one. Creating a trigger takes SHARE ROW
EXCLUSIVE: reads go on, writers wait at most the lock timeout; a timeout fails
the step and the upgrade is run again. Each step is re-runnable without a
``DROP TRIGGER``, which would take ACCESS EXCLUSIVE on a trigger that exists
and stop the readers too: ``CREATE OR REPLACE FUNCTION``, ``CREATE OR REPLACE
TRIGGER`` (replaced in place), and the constraint trigger (which cannot be
replaced) created only when ``pg_trigger`` does not hold it. A rerun takes the
same locks as the first run. No backfill, no read of the data.

Blue/green: the previous release's writers fit the rules (its erasure and user
deletion delete history before the workspace in one transaction, its purges
delete older rows only), also after a rollback of the code with the triggers
left in place.

Downgrade checks the floors below it first
(``db.migration_helpers.check_downgrade_floors``), then drops the history's
triggers and functions, commits, and drops ``audit_logs``'s. Each drop takes
ACCESS EXCLUSIVE on its table: readers wait too, at most the lock timeout.

Order: f85 (#3165) reached ``main`` first with f83 as its parent, so this
revision follows f85 although its id is lower.

Revision ID: f84_3166_audit_append_only
Revises: f85_3165_mae_context_idx
"""

import sqlalchemy as sa

from alembic import op
from db.migration_helpers import check_downgrade_floors, commit_point

# revision identifiers, used by Alembic.
revision: str = "f84_3166_audit_append_only"
down_revision: str | None = "f85_3165_mae_context_idx"
branch_labels: str | None = None
depends_on: str | None = None

# Rows younger than these may not be deleted (hard-coded in the DDL below).
AUDIT_LOGS_FLOOR_DAYS = 89
HISTORY_FLOOR_DAYS = 29

# Every ``audit_logs`` column is in exactly one class (pinned against the model).
AUDIT_LOGS_IMMUTABLE = frozenset({"id", "action", "created_at", "old_value_hash", "new_value_hash"})
AUDIT_LOGS_NULL_ONLY = frozenset({"ip_address", "user_agent"})
AUDIT_LOGS_FREE = frozenset({"user_id", "user_email", "resource", "user_metadata"})

# ``workspace_operation_history`` columns an UPDATE may change: the account ids
# erasure and the re-key rewrite, and ``target_id`` on membership rows.
HISTORY_ERASURE_COLUMNS = ("actor_user_id", "subject_user_id", "context_owner_id")
HISTORY_MEMBER_COLUMN = "target_id"
HISTORY_MEMBER_TARGET_TYPE = "member"

_OLD_ROW = ", ".join(f"OLD.{c}" for c in sorted(AUDIT_LOGS_IMMUTABLE))
_NEW_ROW = ", ".join(f"NEW.{c}" for c in sorted(AUDIT_LOGS_IMMUTABLE))
_NULL_ONLY = "\n               OR ".join(
    f"(NEW.{c} IS NOT NULL AND NEW.{c} IS DISTINCT FROM OLD.{c})"
    for c in sorted(AUDIT_LOGS_NULL_ONLY)
)
_HISTORY_CARVE_OUT = ", ".join(f"'{c}'" for c in (*HISTORY_ERASURE_COLUMNS, HISTORY_MEMBER_COLUMN))
# No session path decides what the functions resolve; pg_temp named last.
_FUNCTION_OPTIONS = "LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp"

AUDIT_LOGS_GUARD_SQL = f"""
CREATE OR REPLACE FUNCTION audit_logs_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- named columns only: user_metadata (json) is never read
        IF ({_OLD_ROW}) IS DISTINCT FROM ({_NEW_ROW})
               -- request metadata may only be cleared (account erasure)
               OR {_NULL_ONLY} THEN
            RAISE EXCEPTION 'audit_logs is append-only; only the erasure columns may be updated'
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF TG_OP = 'DELETE' THEN
        -- retention: rows older than the floor (a literal, never a setting)
        IF OLD.created_at < timezone('UTC', now()) - interval '{AUDIT_LOGS_FLOOR_DAYS} days' THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'audit_logs is append-only; a row newer than {AUDIT_LOGS_FLOOR_DAYS} days may not be deleted'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RAISE EXCEPTION 'audit_logs is append-only; % is not permitted', TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$ {_FUNCTION_OPTIONS}
"""

HISTORY_GUARD_SQL = f"""
CREATE OR REPLACE FUNCTION workspace_operation_history_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF (to_jsonb(OLD) - ARRAY[{_HISTORY_CARVE_OUT}])
               IS DISTINCT FROM (to_jsonb(NEW) - ARRAY[{_HISTORY_CARVE_OUT}])
               -- target_id holds an account id on membership rows only
               OR (OLD.target_type <> '{HISTORY_MEMBER_TARGET_TYPE}'
                   AND NEW.{HISTORY_MEMBER_COLUMN} IS DISTINCT FROM OLD.{HISTORY_MEMBER_COLUMN}) THEN
            RAISE EXCEPTION 'workspace_operation_history is append-only; only the erasure columns may be updated'
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'workspace_operation_history is append-only; % is not permitted', TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$ {_FUNCTION_OPTIONS}
"""

HISTORY_DELETE_GUARD_SQL = f"""
CREATE OR REPLACE FUNCTION workspace_operation_history_delete_guard() RETURNS trigger AS $$
DECLARE
    live boolean;
BEGIN
    -- runs at COMMIT: a purge has deleted the workspace row by then. The
    -- history's own schema, never a session's temporary workspaces table.
    EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I.workspaces w WHERE w.id = $1)',
                   TG_TABLE_SCHEMA)
        INTO live USING OLD.workspace_id;
    IF live THEN
        RAISE EXCEPTION 'workspace_operation_history is append-only; a row newer than {HISTORY_FLOOR_DAYS} days may only be deleted with its workspace'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NULL;
END;
$$ {_FUNCTION_OPTIONS}
"""  # noqa: S608 - DDL from the module constants

# CREATE OR REPLACE does not take a constraint trigger: created when missing.
HISTORY_RECENT_DELETE_SQL = f"""
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_trigger
                   WHERE tgrelid = 'workspace_operation_history'::regclass
                     AND tgname = 'workspace_operation_history_recent_delete') THEN
        CREATE CONSTRAINT TRIGGER workspace_operation_history_recent_delete
            AFTER DELETE ON workspace_operation_history
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            WHEN (OLD.occurred_at >= now() - interval '{HISTORY_FLOOR_DAYS} days')
            EXECUTE FUNCTION workspace_operation_history_delete_guard();
    END IF;
END
$$
"""  # noqa: S608 - DDL from the module constants

# (table, trigger) of every trigger this revision installs.
TRIGGERS = (
    ("audit_logs", "audit_logs_no_mutate"),
    ("audit_logs", "audit_logs_no_truncate"),
    ("workspace_operation_history", "workspace_operation_history_no_update"),
    ("workspace_operation_history", "workspace_operation_history_no_truncate"),
    ("workspace_operation_history", "workspace_operation_history_recent_delete"),
)
FUNCTIONS = (
    "audit_logs_append_only",
    "workspace_operation_history_append_only",
    "workspace_operation_history_delete_guard",
)

# Re-runnable without DROP TRIGGER (ACCESS EXCLUSIVE on a trigger that exists):
# the plain triggers are replaced in place, the constraint trigger (which
# CREATE OR REPLACE does not take) is created only when it is missing.
AUDIT_LOGS_STEP = (
    AUDIT_LOGS_GUARD_SQL,
    "CREATE OR REPLACE TRIGGER audit_logs_no_mutate BEFORE UPDATE OR DELETE ON audit_logs "
    "FOR EACH ROW EXECUTE FUNCTION audit_logs_append_only()",
    "CREATE OR REPLACE TRIGGER audit_logs_no_truncate BEFORE TRUNCATE ON audit_logs "
    "FOR EACH STATEMENT EXECUTE FUNCTION audit_logs_append_only()",
)
HISTORY_STEP = (
    HISTORY_GUARD_SQL,
    HISTORY_DELETE_GUARD_SQL,
    "CREATE OR REPLACE TRIGGER workspace_operation_history_no_update "
    "BEFORE UPDATE ON workspace_operation_history "
    "FOR EACH ROW EXECUTE FUNCTION workspace_operation_history_append_only()",
    "CREATE OR REPLACE TRIGGER workspace_operation_history_no_truncate "
    "BEFORE TRUNCATE ON workspace_operation_history "
    "FOR EACH STATEMENT EXECUTE FUNCTION workspace_operation_history_append_only()",
    HISTORY_RECENT_DELETE_SQL,
)
HISTORY_DROP = (
    *(
        f"DROP TRIGGER IF EXISTS {trigger} ON {table}"
        for table, trigger in TRIGGERS
        if table == "workspace_operation_history"
    ),
    "DROP FUNCTION IF EXISTS workspace_operation_history_delete_guard()",
    "DROP FUNCTION IF EXISTS workspace_operation_history_append_only()",
)
AUDIT_LOGS_DROP = (
    *(
        f"DROP TRIGGER IF EXISTS {trigger} ON {table}"
        for table, trigger in TRIGGERS
        if table == "audit_logs"
    ),
    "DROP FUNCTION IF EXISTS audit_logs_append_only()",
)


def _run(statements: tuple[str, ...]) -> None:
    for statement in statements:
        op.execute(sa.text(statement))


def upgrade() -> None:
    # Release the earlier revisions' locks before the lock on audit_logs.
    commit_point()
    _run(AUDIT_LOGS_STEP)
    # Release audit_logs before waiting for the history (on the memory write path).
    commit_point()
    _run(HISTORY_STEP)
    # Release the history before any later revision of the same upgrade.
    commit_point()


def downgrade() -> None:
    check_downgrade_floors()
    _run(HISTORY_DROP)
    commit_point()
    _run(AUDIT_LOGS_DROP)
