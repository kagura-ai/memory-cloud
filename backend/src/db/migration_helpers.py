"""Shared helpers for Alembic migrations (#2300).

Lock timeout for migration DDL
------------------------------
An ``ALTER TABLE`` needs ACCESS EXCLUSIVE. While it waits for that lock behind
a long transaction, every later query on the table queues behind the waiting
ALTER, so one slow reader can stall the whole API on a hot table
(``memories``, ``api_keys``, ``audit_logs``, ``memory_revisions``).
``alembic/env.py`` therefore starts every migration transaction with
``SET LOCAL lock_timeout``: a lock wait past it fails the migration with
SQLSTATE 55P03 (``lock_not_available``), the transaction rolls back, and the
operator runs the upgrade again (docs/deployment.md, "Migration lock
timeout").

- ``KAGURA_MIGRATION_LOCK_TIMEOUT`` sets the value (default ``5s``, a
  PostgreSQL duration such as ``500ms``, ``30s``, ``2min``; a bare number is
  milliseconds). ``0`` turns it off: no ``SET`` is sent at all.
- ``install_migration_lock_timeout`` applies it at every transaction begin of
  the migration connection: the first one and each one Alembic opens again
  after an ``autocommit_block()``.
- ``reapply_migration_lock_timeout`` (env.py's ``on_version_apply``) applies it
  again after each revision. An upgrade runs in one transaction, so without
  it a revision's own ``SET LOCAL lock_timeout`` / ``RESET lock_timeout``
  would carry over to the revisions after it.

A revision may still ``SET LOCAL lock_timeout`` to its own value; that wins
until the revision ends.

``SET LOCAL`` ends with its transaction, so it does not reach the statements
inside an ``autocommit_block()``. That is deliberate for ``CREATE INDEX
CONCURRENTLY``: its wait for older transactions does not block readers or
writers, and a timeout there would only leave an INVALID index behind.

Helpers for a revision (#2240)
------------------------------
New revisions call these instead of writing their own copies;
``tests/test_check_migration_helpers.py`` holds every revision after f17 to
that (the older ones keep their copies, allow-listed by revision id).

- ``validate_constraint(table, name)``: ``VALIDATE CONSTRAINT`` in a
  transaction of its own. The preceding ``NOT VALID`` add commits first (and
  releases its ACCESS EXCLUSIVE lock), and the VALIDATE commits right after
  its scan. Its transaction starts with the migration ``SET LOCAL
  lock_timeout`` like every other one, so no session state is set and it
  works through a transaction-pooling pgbouncer. Call it outside any
  autocommit block.
- ``session_lock_timeout(value)``: for statements that must run inside an
  ``autocommit_block()`` (a batched backfill that commits per batch): a
  session-level ``SET lock_timeout`` on entry and ``RESET lock_timeout`` on
  exit, the e99 / f14 / f15 form. A session-level setting needs a
  session-pinned connection (a direct connection or the Cloud SQL proxy, not
  a transaction-pooling pgbouncer).
- ``commit_point()``: commit the migration transaction and begin the next
  one, so a revision releases the locks the revisions before it took in the
  same upgrade (an ``ACCESS EXCLUSIVE`` on a hot table) before it waits for
  a lock of its own. Call it outside any autocommit block.
- ``index_is_invalid(name)``: whether an interrupted ``CREATE INDEX
  CONCURRENTLY`` left ``name`` behind INVALID. A rerun's ``IF NOT EXISTS``
  would keep such an index, so the revision drops it (``DROP INDEX
  CONCURRENTLY IF EXISTS``) before it builds again. It reads the database,
  so a revision that calls it does not run offline (``--sql``).

Downgrades that depend on the target (#3060)
--------------------------------------------
A revision's ``downgrade()`` is not told where the command ends, and a
revision after a commit point cannot take its work back when a later step of
the same ``alembic downgrade`` refuses.

- ``downgrade_runs(revision)``: whether the running downgrade command runs
  ``revision``'s downgrade, resolved from the command's target (an id, a
  prefix, ``base``, a relative ``-N``) and the heads it started from
  (``alembic/env.py`` keeps them in ``config.attributes``), as alembic
  resolves its own steps.
- ``check_downgrade_floors()``: some downgrades refuse on what the database
  holds (``f72_3060_usage_epoch``: a usage epoch above 0;
  ``f70_3055_sync_schema_v2``: a ``page`` / ``review`` feed or an
  installation on record schema version 2; ``f89_3245_lane_decisions``: a
  revision with writer ``sleep``; ``f97_3345_measurement_memory_link``: an
  observation with a ``memory_id``; ``f99_3378_workspace_kind``: a workspace
  with a ``host_profile_id``; ``g00_3385_host_profile_access``: a row in
  ``account_host_profiles``, or a terms acceptance with a ``host_profile``;
  ``g01_3401_terms_source_start``: a terms acceptance with the source
  ``start``; ``g03_3405_oauth_host_profile``: a row of the four OAuth tables
  with a ``host_profile_id``, checked after g05's;
  ``g05_3416_receipt_caller_scope``: a write receipt with a ``caller_scope``,
  checked first).
  The downgrade of every revision after f70 that
  commits or changes anything calls it first, so a command that would reach
  one of those refusals refuses with that revision's message before any
  revision above it changes anything. It asks the database, so a command that
  goes below one of them does not run offline (``--sql``).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.engine import Connection

from alembic import op

MIGRATION_LOCK_TIMEOUT_ENV = "KAGURA_MIGRATION_LOCK_TIMEOUT"
DEFAULT_MIGRATION_LOCK_TIMEOUT = "5s"

# A PostgreSQL duration: an integer with an optional time unit (none means
# milliseconds). The value is interpolated into ``SET`` (``SET`` takes no bind
# parameters), so only this shape is accepted: ASCII digits, no sign, no space.
_DURATION = re.compile(r"([0-9]+)(ms|s|min|h|d)?")
_UNIT_MS = {None: 1, "ms": 1, "s": 1_000, "min": 60_000, "h": 3_600_000, "d": 86_400_000}
# ``lock_timeout`` is an int of milliseconds; PostgreSQL refuses anything larger.
_MAX_MS = 2_147_483_647


def _duration_ms(value: str) -> int | None:
    """``value`` in milliseconds, or ``None`` if PostgreSQL would refuse it."""
    match = _DURATION.fullmatch(value)
    if match is None:
        return None
    ms = int(match.group(1)) * _UNIT_MS[match.group(2)]
    return ms if ms <= _MAX_MS else None


def migration_lock_timeout(environ: Mapping[str, str] | None = None) -> str | None:
    """The migration ``lock_timeout``, or ``None`` when it is turned off.

    Reads ``KAGURA_MIGRATION_LOCK_TIMEOUT`` (default ``5s``). ``0`` (in any
    unit) turns it off. Anything that is not an integer with an optional
    ``ms`` / ``s`` / ``min`` / ``h`` / ``d`` unit, or is past PostgreSQL's
    limit (2147483647 ms), raises ``ValueError`` before any schema change.
    """
    env = os.environ if environ is None else environ
    raw = env.get(MIGRATION_LOCK_TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_MIGRATION_LOCK_TIMEOUT
    ms = _duration_ms(raw)
    if ms is None:
        raise ValueError(
            f"{MIGRATION_LOCK_TIMEOUT_ENV}={raw!r} is not a PostgreSQL lock_timeout "
            "(an integer with an optional unit ms, s, min, h, d, at most 2147483647 ms; "
            "0 turns it off)"
        )
    return None if ms == 0 else raw


def lock_timeout_statement(value: str, *, local: bool = True) -> str:
    """``SET [LOCAL] lock_timeout = '<value>'`` for a validated duration.

    ``local=True`` lasts until the transaction ends; ``local=False`` lasts for
    the session (needed inside an ``autocommit_block()``; pair it with
    ``RESET lock_timeout``).
    """
    if _duration_ms(value) is None:
        raise ValueError(f"not a PostgreSQL lock_timeout: {value!r}")
    scope = "LOCAL " if local else ""
    return f"SET {scope}lock_timeout = '{value}'"


def _is_autocommit(connection: Connection) -> bool:
    """Whether ``connection`` runs in AUTOCOMMIT (per connection or engine-wide)."""
    level = connection.get_execution_options().get(
        "isolation_level", getattr(connection.dialect, "isolation_level", None)
    )
    return level == "AUTOCOMMIT"


def install_migration_lock_timeout(connection: Connection, value: str | None) -> None:
    """Start every transaction on ``connection`` with ``SET LOCAL lock_timeout``.

    ``value`` comes from ``migration_lock_timeout()``; ``None`` installs
    nothing. Call it once per ``Connection`` object (env.py opens one per
    run). Transactions begun in AUTOCOMMIT mode (``autocommit_block()``)
    are skipped: there is no transaction for ``SET LOCAL`` to last in. A
    transaction that is already open gets the setting now.
    """
    if value is None:
        return
    statement = lock_timeout_statement(value)

    def _on_begin(conn: Connection) -> None:
        if _is_autocommit(conn):
            return
        # Called from inside ``Connection.begin()``, before SQLAlchemy has
        # registered the transaction, so ``conn.execute`` would begin again.
        # The DBAPI cursor runs it in the transaction the driver opens.
        cursor = conn.connection.dbapi_connection.cursor()  # type: ignore[union-attr]
        try:
            cursor.execute(statement)
        finally:
            cursor.close()

    event.listen(connection, "begin", _on_begin)
    if connection.in_transaction() and not _is_autocommit(connection):
        connection.exec_driver_sql(statement)


def reapply_migration_lock_timeout(value: str | None):
    """An ``on_version_apply`` callback that applies ``value`` after each revision."""

    def _callback(*, ctx: Any, **_: Any) -> None:
        if value is None:
            return
        conn = ctx.connection
        if conn is None or not conn.in_transaction() or _is_autocommit(conn):
            return
        conn.exec_driver_sql(lock_timeout_statement(value))

    return _callback


# A table, constraint or index name interpolated into DDL (identifiers cannot
# be bound parameters): lowercase ASCII, unquoted, at most 63 bytes.
_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}")

# Only an index the search path finds: the one an unqualified ``DROP INDEX``
# that follows the probe would drop, not a same-named one in another schema.
_INVALID_INDEX_SQL = (
    "SELECT 1 FROM pg_class c JOIN pg_index i ON c.oid = i.indexrelid "
    "WHERE c.relname = :name AND pg_catalog.pg_table_is_visible(c.oid) "
    "AND i.indisvalid IS FALSE"
)


def _identifier(name: str) -> str:
    if _IDENTIFIER.fullmatch(name) is None:
        raise ValueError(f"not a plain lowercase SQL identifier: {name!r}")
    return name


@contextmanager
def session_lock_timeout(value: str | None) -> Iterator[None]:
    """Cap each lock wait of the statements inside an ``autocommit_block()``.

    ``SET lock_timeout`` (session-level, as ``SET LOCAL`` would end with each
    autocommitted statement) on entry, ``RESET lock_timeout`` on exit, also
    when the body raises. ``value`` is a duration (``migration_lock_timeout()``
    or a revision's own); ``None`` sets nothing. Enter it inside the block
    (``tests/test_check_migration_helpers.py`` checks that). It does not
    nest: ``RESET`` goes back to the server default, not to an outer value.
    """
    if value is None:
        yield
        return
    op.execute(sa.text(lock_timeout_statement(value, local=False)))
    try:
        yield
    finally:
        op.execute(sa.text("RESET lock_timeout"))


def commit_point() -> None:
    """Commit the migration transaction here and begin the next one.

    An empty ``autocommit_block()``: alembic commits on entry and begins again
    on exit, and ``install_migration_lock_timeout`` starts that transaction
    with ``SET LOCAL lock_timeout``. Offline it emits ``COMMIT;`` /
    ``BEGIN;``. Everything before it stays applied (with the version stamp of
    each revision that finished), so a revision that calls it must be
    re-runnable, as must every revision of the same upgrade before it. Call it
    outside any ``autocommit_block()``: inside one there is no transaction to
    commit, and a live run raises ``RuntimeError``.
    """
    ctx = op.get_context()
    if not ctx.as_sql and ctx.connection is not None and _is_autocommit(ctx.connection):
        raise RuntimeError(
            "commit_point() commits the migration transaction; call it outside autocommit_block()"
        )
    with ctx.autocommit_block():
        pass


def validate_constraint(table: str, name: str) -> None:
    """``ALTER TABLE <table> VALIDATE CONSTRAINT <name>`` in a transaction of
    its own (#2073, #2079, #2240).

    A commit point before it releases the ``NOT VALID`` add's ACCESS
    EXCLUSIVE lock, so the scan holds only SHARE UPDATE EXCLUSIVE (and SHARE
    ROW EXCLUSIVE on a foreign key's referenced table). A commit point after
    it releases those as soon as the scan ends, not at the end of the
    upgrade. The VALIDATE's transaction begins with the migration ``SET LOCAL
    lock_timeout`` (``KAGURA_MIGRATION_LOCK_TIMEOUT``, through
    ``install_migration_lock_timeout``), so a lock wait past it fails the
    upgrade with SQLSTATE 55P03, to be run again. Everything before the call
    has committed, so it must be re-runnable (``DROP CONSTRAINT IF EXISTS
    ..., ADD ... NOT VALID``).

    Call it outside any ``autocommit_block()``: inside one there is no
    transaction to commit, and a live run raises ``RuntimeError``.
    """
    statement = f"ALTER TABLE {_identifier(table)} VALIDATE CONSTRAINT {_identifier(name)}"
    ctx = op.get_context()
    if not ctx.as_sql and ctx.connection is not None and _is_autocommit(ctx.connection):
        raise RuntimeError(
            "validate_constraint() commits around the VALIDATE itself; "
            "call it outside autocommit_block()"
        )
    commit_point()
    op.execute(sa.text(statement))
    commit_point()


def index_is_invalid(name: str) -> bool:
    """Whether index ``name`` exists in an INVALID state (the e62 probe).

    A ``CREATE INDEX CONCURRENTLY`` that fails mid-build leaves its index with
    ``indisvalid = false``. A rerun's ``IF NOT EXISTS`` would skip it without
    building it, so the revision drops the leftover first. Run the probe
    before the ``autocommit_block()`` that builds the index. It reads the
    database, so a revision that calls it does not run offline (``--sql``).
    """
    row = op.get_bind().execute(sa.text(_INVALID_INDEX_SQL), {"name": name}).first()
    return row is not None


# ``config.attributes`` key under which ``alembic/env.py`` keeps the heads the
# running command started from.
STARTING_HEADS_ATTRIBUTE = "kagura_migration_starting_heads"


def downgrade_runs(revision: str) -> bool:
    """Whether the ``alembic downgrade`` running now runs ``revision``'s downgrade.

    Resolves the command's target (``get_revision_argument()``) from the heads
    the command started from, the way ``alembic downgrade`` computes its own
    steps; without them (a command not started through ``alembic/env.py``),
    from the current heads. A target that cannot be resolved answers ``True``,
    so a caller that refuses on it refuses rather than goes on.
    """
    ctx = op.get_context()
    env = ctx.environment_context
    if env is None:
        return True
    heads = env.config.attributes.get(STARTING_HEADS_ATTRIBUTE)
    if heads is None:
        heads = ctx.get_current_heads()
    try:
        steps = env.script.iterate_revisions(
            heads, env.get_revision_argument(), select_for_downgrade=True
        )
        return any(step.revision == revision for step in steps)
    except Exception:  # noqa: BLE001 — unresolvable: answer the safe side
        return True


# #3060: the usage export epoch. Below ``f72_3060_usage_epoch`` the previous
# release orders usage events by ``(txid, id)`` alone.
USAGE_EPOCH_REVISION = "f72_3060_usage_epoch"
_USAGE_EPOCH_ABOVE_0 = (
    "SELECT 1 WHERE EXISTS (SELECT 1 FROM public_mcp_usage_retention WHERE epoch > 0) "
    "OR EXISTS (SELECT 1 FROM public_mcp_usage_events WHERE epoch > 0)"
)
USAGE_EPOCH_DOWNGRADE_REFUSAL = (
    "a usage export epoch above 0 is stored; the previous release orders usage "
    "events by (txid, id) alone, so this database cannot go below "
    f"{USAGE_EPOCH_REVISION}: this downgrade stops before changing anything "
    f"(a downgrade to {USAGE_EPOCH_REVISION} or above is allowed)"
)

# #3055: the probes and messages of ``f70_3055_sync_schema_v2``'s downgrade,
# byte-identical to that revision's (tests/db/test_migration_helpers.py pins
# them), so a command stopped early reads as one stopped at f70.
SYNC_SCHEMA_V2_REVISION = "f70_3055_sync_schema_v2"
_SYNC_V2_FEED = "SELECT 1 FROM sync_feeds WHERE kind IN ('page', 'review') LIMIT 1"
_SYNC_V2_FEED_REFUSAL = (
    "sync_feeds holds page or review feeds (schema version 2); "
    "the previous release cannot serve them, so this downgrade stops"
)
_SYNC_V2_INSTALLATION = (
    "SELECT 1 FROM sync_installations i "
    "JOIN LATERAL (SELECT s.schema_version FROM resource_schemas s "
    "WHERE s.resource_pk = i.resource_pk ORDER BY s.schema_version DESC LIMIT 1) latest "
    "ON true WHERE latest.schema_version > :version_1 LIMIT 1"
)
_SYNC_V2_INSTALLATION_REFUSAL = (
    "a sync installation stores record schema version 2; "
    "the previous release answers 409 on its feed routes, so this downgrade stops"
)


# #3245: ``f89_3245_lane_decisions`` adds the ``sleep`` revision writer. Its
# downgrade refuses while such a revision exists; the probe and the message
# live here, so the floor below and f89 itself say the same.
SLEEP_WRITER_REVISION = "f89_3245_lane_decisions"
_SLEEP_REVISION_EXISTS = "SELECT 1 FROM memory_revisions WHERE writer = 'sleep' LIMIT 1"
SLEEP_WRITER_DOWNGRADE_REFUSAL = (
    "a memory_revisions row has writer 'sleep' (Sleep's lane picker retyped a "
    "memory or put its old type back); the previous valid_revision_writer CHECK "
    f"does not allow it, so this database cannot go below {SLEEP_WRITER_REVISION}: "
    "revert the picks (POST /api/v1/contexts/{context_id}/lane-decisions/revert "
    "or rollback_sleep_run) and decide what those revision rows become first; "
    "this downgrade stops before changing anything"
)


# #3386: ``f97_3345_measurement_memory_link`` adds ``measurements.memory_id``.
# An observation with a value is read only while the caller can read that
# memory; without the column it reads as a standalone one, which every reader of
# the context sees, so no downgrade goes below f97 while such a row exists.
MEASUREMENT_MEMORY_REVISION = "f97_3345_measurement_memory_link"
_MEASUREMENT_MEMORY_COLUMN_EXISTS = (
    "SELECT 1 FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
    "WHERE c.relname = 'measurements' AND pg_catalog.pg_table_is_visible(c.oid) "
    "AND a.attname = 'memory_id' AND NOT a.attisdropped"
)
_ATTACHED_OBSERVATION_EXISTS = "SELECT 1 FROM measurements WHERE memory_id IS NOT NULL LIMIT 1"
_DETACH_OBSERVATIONS = "UPDATE measurements SET memory_id = NULL WHERE memory_id IS NOT NULL"
MEASUREMENT_MEMORY_DOWNGRADE_REFUSAL = (
    "a measurements row has a memory_id (an observation stored with a memory); "
    "without the column the observations of a memory in the trash, or of a memory "
    "a reader may not read, would be returned to every reader of the context, so "
    f"this database cannot go below {MEASUREMENT_MEMORY_REVISION}: delete those "
    f"observations, or detach them on purpose ({_DETACH_OBSERVATIONS}) first, "
    "with the API and the workers stopped; this downgrade stops before changing "
    "anything or, for a row written while it ran, at "
    f"{MEASUREMENT_MEMORY_REVISION} with the revisions above it downgraded"
)


# #3385: ``g00_3385_host_profile_access`` adds ``account_host_profiles`` and
# ``terms_acceptances.host_profile``. Without the table an account that may use
# only some host profiles reads as one that may use the default profile, and
# without the column an acceptance of another profile's terms document reads
# as one of the default document, so its downgrade refuses while such a row
# exists.
HOST_PROFILE_ACCESS_REVISION = "g00_3385_host_profile_access"
_ACCOUNT_HOST_PROFILES_EXISTS = "SELECT 1 WHERE to_regclass('account_host_profiles') IS NOT NULL"
_HOST_PROFILE_ACCESS_ROW_EXISTS = (
    "SELECT 1 WHERE EXISTS (SELECT 1 FROM account_host_profiles) "
    "OR EXISTS (SELECT 1 FROM terms_acceptances WHERE host_profile IS NOT NULL)"
)
HOST_PROFILE_ACCESS_DOWNGRADE_REFUSAL = (
    "account_host_profiles has a row, or a terms_acceptances row has a "
    "host_profile; without them the account would read as one that may use the "
    "default profile, or the acceptance as one of the default terms document, "
    f"so this database cannot go below {HOST_PROFILE_ACCESS_REVISION}: decide "
    "what those rows become and remove them first; this downgrade stops before "
    "changing anything"
)


# #3401: ``g01_3401_terms_source_start`` adds the terms acceptance source
# ``start``. The previous CHECK does not accept it, so its downgrade refuses
# while such a row exists.
TERMS_SOURCE_START_REVISION = "g01_3401_terms_source_start"
_TERMS_SOURCE_START_ROW_EXISTS = "SELECT 1 FROM terms_acceptances WHERE source = 'start' LIMIT 1"
TERMS_SOURCE_START_DOWNGRADE_REFUSAL = (
    "a terms_acceptances row has the source 'start' (an account that started using a host "
    "profile); the previous CHECK does not accept it, so this database cannot go below "
    f"{TERMS_SOURCE_START_REVISION}: decide what those rows become and remove them first; "
    "this downgrade stops before changing anything"
)


# #3416: ``g05_3416_receipt_caller_scope`` adds ``memory_write_receipts.caller_scope`` to
# the key of a receipt. The previous release finds and updates a receipt by the other
# three columns, so its downgrade refuses while a receipt has a scope.
RECEIPT_CALLER_SCOPE_REVISION = "g05_3416_receipt_caller_scope"
_RECEIPT_CALLER_SCOPE_COLUMN_EXISTS = (
    "SELECT 1 FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
    "WHERE c.relname = 'memory_write_receipts' AND pg_catalog.pg_table_is_visible(c.oid) "
    "AND a.attname = 'caller_scope' AND NOT a.attisdropped"
)
_SCOPED_WRITE_RECEIPT_EXISTS = (
    "SELECT 1 FROM memory_write_receipts WHERE caller_scope <> '' LIMIT 1"
)
_DELETE_SCOPED_WRITE_RECEIPTS = "DELETE FROM memory_write_receipts WHERE caller_scope <> ''"
RECEIPT_CALLER_SCOPE_DOWNGRADE_REFUSAL = (
    "a memory_write_receipts row has a caller_scope (the receipt of a write that is scoped to "
    "one client of the account); the previous release finds and updates a receipt without it "
    "and could take the receipt of one client for that of another, so this database cannot go "
    f"below {RECEIPT_CALLER_SCOPE_REVISION}: delete those receipts on purpose "
    f"({_DELETE_SCOPED_WRITE_RECEIPTS}) first, with the API and the workers stopped (the "
    "memories stay; a later retry of such a write stores a second memory); this downgrade "
    "stops before changing anything"
)


# #3405: ``g03_3405_oauth_host_profile`` adds ``host_profile_id`` to the four OAuth
# tables. Without the column a client, code or token of an additional host profile
# reads as one of the default profile, so its downgrade refuses while such a row exists.
OAUTH_HOST_PROFILE_REVISION = "g03_3405_oauth_host_profile"
_OAUTH_HOST_PROFILE_COLUMN_EXISTS = (
    "SELECT 1 FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
    "WHERE c.relname = 'oauth_clients' AND pg_catalog.pg_table_is_visible(c.oid) "
    "AND a.attname = 'host_profile_id' AND NOT a.attisdropped"
)
_OAUTH_HOST_PROFILE_ROW_EXISTS = (
    "SELECT 1 WHERE EXISTS (SELECT 1 FROM oauth_clients WHERE host_profile_id IS NOT NULL) "
    "OR EXISTS (SELECT 1 FROM oauth_authorization_codes WHERE host_profile_id IS NOT NULL) "
    "OR EXISTS (SELECT 1 FROM oauth_device_codes WHERE host_profile_id IS NOT NULL) "
    "OR EXISTS (SELECT 1 FROM oauth_tokens WHERE host_profile_id IS NOT NULL)"
)
OAUTH_HOST_PROFILE_DOWNGRADE_REFUSAL = (
    "an oauth_clients, oauth_authorization_codes, oauth_device_codes or oauth_tokens row has a "
    "host_profile_id (a client, code or token of an additional host profile); without the column "
    "it would read as one of the default profile, so this database cannot go below "
    f"{OAUTH_HOST_PROFILE_REVISION}: decide what those rows become and remove them first; this "
    "downgrade stops before changing anything"
)


# #3378: ``f99_3378_workspace_kind`` adds ``workspaces.host_profile_id``.
# Without the column a workspace of a host profile reads as a standard one,
# so its downgrade refuses while such a row exists (soft-deleted ones too).
WORKSPACE_KIND_REVISION = "f99_3378_workspace_kind"
_HOST_PROFILE_COLUMN_EXISTS = (
    "SELECT 1 FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
    "WHERE c.relname = 'workspaces' AND pg_catalog.pg_table_is_visible(c.oid) "
    "AND a.attname = 'host_profile_id' AND NOT a.attisdropped"
)
_PROFILE_WORKSPACE_EXISTS = "SELECT 1 FROM workspaces WHERE host_profile_id IS NOT NULL LIMIT 1"
WORKSPACE_KIND_DOWNGRADE_REFUSAL = (
    "a workspaces row has a host_profile_id (a workspace that belongs to a host "
    "profile); without the column it would read as a standard workspace, so this "
    f"database cannot go below {WORKSPACE_KIND_REVISION}: delete those workspaces "
    "or decide what they become first; this downgrade stops before changing anything"
)


def scoped_write_receipts_exist() -> bool:
    """Whether a ``memory_write_receipts`` row has a caller scope (#3416).

    False when the column is not there: a lower revision of the same command
    asks after this revision's downgrade dropped it.
    """
    bind = op.get_bind()
    if bind.execute(sa.text(_RECEIPT_CALLER_SCOPE_COLUMN_EXISTS)).first() is None:
        return False
    return bind.execute(sa.text(_SCOPED_WRITE_RECEIPT_EXISTS)).first() is not None


def oauth_host_profile_rows_exist() -> bool:
    """Whether a row needs what ``g03_3405_oauth_host_profile`` added (#3405).

    False when the column is not there: a lower revision of the same command asks after this
    revision's downgrade dropped it. The four columns are dropped in one transaction, so one
    column answers for all.
    """
    bind = op.get_bind()
    if bind.execute(sa.text(_OAUTH_HOST_PROFILE_COLUMN_EXISTS)).first() is None:
        return False
    return bind.execute(sa.text(_OAUTH_HOST_PROFILE_ROW_EXISTS)).first() is not None


def terms_source_start_rows_exist() -> bool:
    """Whether a terms acceptance has the source ``start`` (#3401).

    No guard for a missing table: every caller runs above the revision that
    creates ``terms_acceptances``.
    """
    return op.get_bind().execute(sa.text(_TERMS_SOURCE_START_ROW_EXISTS)).first() is not None


def host_profile_access_rows_exist() -> bool:
    """Whether a row needs what ``g00_3385_host_profile_access`` added (#3385).

    False when the table is not there: a lower revision of the same command
    asks after this revision's downgrade dropped it. The table is created
    after the column and dropped with it, so the second statement can name both.
    """
    bind = op.get_bind()
    if bind.execute(sa.text(_ACCOUNT_HOST_PROFILES_EXISTS)).first() is None:
        return False
    return bind.execute(sa.text(_HOST_PROFILE_ACCESS_ROW_EXISTS)).first() is not None


def profile_workspaces_exist() -> bool:
    """Whether a ``workspaces`` row has a ``host_profile_id`` (#3378).

    False when the column is not there: a lower revision of the same command
    asks after this revision's downgrade dropped it.
    """
    bind = op.get_bind()
    if bind.execute(sa.text(_HOST_PROFILE_COLUMN_EXISTS)).first() is None:
        return False
    return bind.execute(sa.text(_PROFILE_WORKSPACE_EXISTS)).first() is not None


def attached_observations_exist() -> bool:
    """Whether a ``measurements`` row has a ``memory_id`` (#3386).

    False when the column is not there: a lower revision of the same command
    asks after this revision's downgrade dropped it.
    """
    bind = op.get_bind()
    if bind.execute(sa.text(_MEASUREMENT_MEMORY_COLUMN_EXISTS)).first() is None:
        return False
    return bind.execute(sa.text(_ATTACHED_OBSERVATION_EXISTS)).first() is not None


def sleep_revisions_exist() -> bool:
    """Whether a ``memory_revisions`` row has writer ``'sleep'`` (#3245)."""
    return op.get_bind().execute(sa.text(_SLEEP_REVISION_EXISTS)).first() is not None


def usage_epoch_above_zero() -> bool:
    """Whether the stored usage epoch or any usage event's epoch is above 0."""
    return op.get_bind().execute(sa.text(_USAGE_EPOCH_ABOVE_0)).first() is not None


def _sync_schema_v2_refusal() -> str | None:
    """f70's refusal message for this database, or ``None``."""
    bind = op.get_bind()
    if bind.execute(sa.text(_SYNC_V2_FEED)).first() is not None:
        return _SYNC_V2_FEED_REFUSAL
    if bind.execute(sa.text(_SYNC_V2_INSTALLATION), {"version_1": 1}).first() is not None:
        return _SYNC_V2_INSTALLATION_REFUSAL
    return None


# Every revision ``check_downgrade_floors()`` asks the database about.
DOWNGRADE_FLOOR_REVISIONS = (
    RECEIPT_CALLER_SCOPE_REVISION,
    OAUTH_HOST_PROFILE_REVISION,
    TERMS_SOURCE_START_REVISION,
    HOST_PROFILE_ACCESS_REVISION,
    WORKSPACE_KIND_REVISION,
    MEASUREMENT_MEMORY_REVISION,
    SLEEP_WRITER_REVISION,
    USAGE_EPOCH_REVISION,
    SYNC_SCHEMA_V2_REVISION,
)


def check_downgrade_floors() -> None:
    """Refuse a downgrade that would stop at a lower revision, before any change.

    The downgrades of ``f72_3060_usage_epoch`` (a usage epoch above 0) and
    ``f70_3055_sync_schema_v2`` (a ``page`` / ``review`` feed, or an
    installation on record schema version 2) refuse on what the database
    holds. A revision above them whose downgrade commits (a commit point, a
    VALIDATE, an ``autocommit_block()``) would already have committed its
    work by then, under a version stamp that the refusal rolls back. So the
    downgrade of every revision after f70 that changes anything calls this
    first: when the running command goes below one of them and its refusal
    applies, it raises that refusal while nothing is committed. A target at
    or above the refusing revision is not refused. It reads the database only
    for a floor the command goes below. #3245: ``f89_3245_lane_decisions``
    (a revision with writer ``sleep``) is a floor too, checked before those
    two. #3378: ``f99_3378_workspace_kind`` (a workspace with a
    ``host_profile_id``) is a floor, checked before those. #3385:
    ``g00_3385_host_profile_access`` (a row in ``account_host_profiles``, or
    a terms acceptance with a ``host_profile``) is a floor, checked before
    those. #3401: ``g01_3401_terms_source_start`` (a terms acceptance with
    the source ``start``) is a floor, checked before those. #3405:
    ``g03_3405_oauth_host_profile`` (a client, code or token with a
    ``host_profile_id``) is a floor, checked before those. #3416:
    ``g05_3416_receipt_caller_scope`` (a write receipt with a
    ``caller_scope``) is a floor, checked first.
    #3386: ``f97_3345_measurement_memory_link`` (an observation with a
    ``memory_id``) is a floor, checked after f99's and before f89's.

    Offline (``--sql``) there is no database to ask, and the script would skip
    the refusal: a command that goes below a floor raises instead.
    """
    if op.get_context().as_sql:
        for revision in DOWNGRADE_FLOOR_REVISIONS:
            if downgrade_runs(revision):
                raise RuntimeError(
                    f"the downgrade of {revision} reads the database to decide whether "
                    "it may run, so a downgrade below it does not run offline (--sql)"
                )
        return
    if downgrade_runs(RECEIPT_CALLER_SCOPE_REVISION) and scoped_write_receipts_exist():
        raise RuntimeError(RECEIPT_CALLER_SCOPE_DOWNGRADE_REFUSAL)
    if downgrade_runs(OAUTH_HOST_PROFILE_REVISION) and oauth_host_profile_rows_exist():
        raise RuntimeError(OAUTH_HOST_PROFILE_DOWNGRADE_REFUSAL)
    if downgrade_runs(TERMS_SOURCE_START_REVISION) and terms_source_start_rows_exist():
        raise RuntimeError(TERMS_SOURCE_START_DOWNGRADE_REFUSAL)
    if downgrade_runs(HOST_PROFILE_ACCESS_REVISION) and host_profile_access_rows_exist():
        raise RuntimeError(HOST_PROFILE_ACCESS_DOWNGRADE_REFUSAL)
    if downgrade_runs(WORKSPACE_KIND_REVISION) and profile_workspaces_exist():
        raise RuntimeError(WORKSPACE_KIND_DOWNGRADE_REFUSAL)
    if downgrade_runs(MEASUREMENT_MEMORY_REVISION) and attached_observations_exist():
        raise RuntimeError(MEASUREMENT_MEMORY_DOWNGRADE_REFUSAL)
    if downgrade_runs(SLEEP_WRITER_REVISION) and sleep_revisions_exist():
        raise RuntimeError(SLEEP_WRITER_DOWNGRADE_REFUSAL)
    if downgrade_runs(USAGE_EPOCH_REVISION) and usage_epoch_above_zero():
        raise RuntimeError(USAGE_EPOCH_DOWNGRADE_REFUSAL)
    if downgrade_runs(SYNC_SCHEMA_V2_REVISION):
        refusal = _sync_schema_v2_refusal()
        if refusal is not None:
            raise RuntimeError(refusal)
