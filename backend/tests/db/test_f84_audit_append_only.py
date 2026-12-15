"""The #3166 append-only revision against the code that writes the two tables.

No database: the column classes of ``audit_logs`` against the model, the
history carve-out against the erasure and the re-key, the hard-coded floors
against the retention minimums, and the upgrade's transactions (offline). The
rules themselves run on Postgres in
``tests/integration/test_audit_append_only_triggers_db.py``.
"""

from __future__ import annotations

import io

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import JSON
from sqlalchemy.dialects import postgresql

from config.retention import AUDIT_LOG_MIN_RETENTION_DAYS, OPERATION_HISTORY_MIN_RETENTION_DAYS
from models.auth import AuditLog
from models.operation_history import OperationHistory
from tests.audit_triggers import MIGRATION as f84


def test_revision_ids() -> None:
    assert f84.revision == "f84_3166_audit_append_only"
    assert len(f84.revision) <= 32
    # f85 (#3165) took f83 as its parent first; f84 follows it
    assert f84.down_revision == "f85_3165_mae_context_idx"


def test_every_audit_logs_column_is_in_exactly_one_class() -> None:
    """A new column cannot be left unclassified: adding one means a revision
    that replaces ``audit_logs_append_only()``."""
    classes = (f84.AUDIT_LOGS_IMMUTABLE, f84.AUDIT_LOGS_NULL_ONLY, f84.AUDIT_LOGS_FREE)
    assert set(AuditLog.__table__.c.keys()) == set().union(*classes)
    assert sum(len(c) for c in classes) == len(AuditLog.__table__.c)


def test_the_audit_logs_guard_never_reads_the_json_column() -> None:
    """``user_metadata`` is ``json``; legacy rows hold an escaped U+0000 that a
    whole-row ``to_jsonb`` rejects (#2348)."""
    assert isinstance(AuditLog.__table__.c.user_metadata.type, JSON)
    assert not isinstance(AuditLog.__table__.c.user_metadata.type, postgresql.JSONB)
    guard = f84.AUDIT_LOGS_GUARD_SQL
    for whole_row in ("to_jsonb", "to_json(", "row_to_json", "(OLD)", "OLD IS", "OLD::"):
        assert whole_row not in guard
    assert "OLD.user_metadata" not in guard and "NEW.user_metadata" not in guard
    for column in f84.AUDIT_LOGS_IMMUTABLE:
        assert f"OLD.{column}" in f84.AUDIT_LOGS_GUARD_SQL
        assert f"NEW.{column}" in f84.AUDIT_LOGS_GUARD_SQL
    for column in f84.AUDIT_LOGS_NULL_ONLY:
        assert f"NEW.{column} IS NOT NULL" in f84.AUDIT_LOGS_GUARD_SQL


def test_the_history_has_no_json_column() -> None:
    """``to_jsonb(OLD)`` is safe on the history only while no column is ``json``."""
    dialect = postgresql.dialect()
    for column in OperationHistory.__table__.c:
        assert column.type.compile(dialect=dialect) != "JSON", column.name


def test_the_rewriters_write_only_the_carve_outs() -> None:
    """Account erasure, its re-run and the re-key write nothing else."""
    from cli import rekey_erasure_pseudonyms as rekey
    from services import operation_history_erasure as history_erasure

    assert set(rekey.AUDIT_COLUMNS) == f84.AUDIT_LOGS_FREE
    assert tuple(f84.HISTORY_ERASURE_COLUMNS) == history_erasure.ERASED_COLUMNS
    assert f84.HISTORY_MEMBER_TARGET_TYPE == history_erasure.MEMBER_TARGET_TYPE
    history_subs = {
        c.key
        for c in rekey.SUB_COLUMNS
        if c.class_ is OperationHistory  # type: ignore[attr-defined]
    }
    assert history_subs == set(f84.HISTORY_ERASURE_COLUMNS)
    conditional = [
        (column.key, discriminator.key, value)
        for entries in rekey.CONDITIONAL_SUB_COLUMNS.values()
        for column, discriminator, value in entries
        if column.class_ is OperationHistory  # type: ignore[attr-defined]
    ]
    assert conditional == [
        (f84.HISTORY_MEMBER_COLUMN, "target_type", f84.HISTORY_MEMBER_TARGET_TYPE)
    ]


def test_each_retention_minimum_is_one_day_above_its_trigger_floor() -> None:
    """No configured purge reaches a row the database refuses to delete."""
    from services import sync_audit

    assert f84.AUDIT_LOGS_FLOOR_DAYS + 1 == AUDIT_LOG_MIN_RETENTION_DAYS
    assert f84.HISTORY_FLOOR_DAYS + 1 == OPERATION_HISTORY_MIN_RETENTION_DAYS
    assert sync_audit.RETENTION_DAYS > f84.AUDIT_LOGS_FLOOR_DAYS
    assert f"interval '{f84.AUDIT_LOGS_FLOOR_DAYS} days'" in f84.AUDIT_LOGS_GUARD_SQL
    (when,) = (s for s in f84.HISTORY_STEP if "CREATE CONSTRAINT TRIGGER" in s)
    assert f"WHEN (OLD.occurred_at >= now() - interval '{f84.HISTORY_FLOOR_DAYS} days')" in when
    assert "DEFERRABLE INITIALLY DEFERRED" in when


def test_the_revision_installs_the_five_triggers_and_drops_them() -> None:
    created = [
        " ".join(s.split())
        for s in (*f84.AUDIT_LOGS_STEP, *f84.HISTORY_STEP)
        if "CREATE" in s and "TRIGGER" in s
    ]
    assert len(created) == len(f84.TRIGGERS) == 5
    for table, trigger in f84.TRIGGERS:
        assert any(f"TRIGGER {trigger} " in s and f" ON {table} " in s for s in created)
        assert f"DROP TRIGGER IF EXISTS {trigger} ON {table}" in (
            *f84.AUDIT_LOGS_DROP,
            *f84.HISTORY_DROP,
        )
    for function in f84.FUNCTIONS:
        assert f"DROP FUNCTION IF EXISTS {function}()" in (*f84.AUDIT_LOGS_DROP, *f84.HISTORY_DROP)


def test_a_rerun_drops_no_trigger() -> None:
    """Dropping a trigger that exists takes ACCESS EXCLUSIVE, which stops the
    table's readers too. The upgrade replaces the plain triggers in place
    (``CREATE OR REPLACE TRIGGER``) and creates the constraint trigger only
    when it is missing, so a rerun takes no stronger lock than the first run."""
    steps = (*f84.AUDIT_LOGS_STEP, *f84.HISTORY_STEP)
    assert not [s for s in steps if "DROP TRIGGER" in s]
    plain = [
        name for _, name in f84.TRIGGERS if name != "workspace_operation_history_recent_delete"
    ]
    for trigger in plain:
        assert any(f"CREATE OR REPLACE TRIGGER {trigger} " in s for s in steps)
    (constraint,) = (s for s in steps if "CREATE CONSTRAINT TRIGGER" in s)
    assert "IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_trigger" in constraint


def test_the_functions_pin_their_search_path() -> None:
    """A session's temporary ``workspaces`` table (``pg_temp`` is searched first
    for relations) must not answer the delete rule's lookup: the functions run
    with a fixed path and the rule names the history's own schema."""
    for sql in (f84.AUDIT_LOGS_GUARD_SQL, f84.HISTORY_GUARD_SQL, f84.HISTORY_DELETE_GUARD_SQL):
        assert "SET search_path = pg_catalog, pg_temp" in sql
    guard = f84.HISTORY_DELETE_GUARD_SQL
    assert "FROM workspaces" not in guard
    assert "%I.workspaces" in guard and "TG_TABLE_SCHEMA" in guard


def test_upgrade_runs_offline_one_table_per_transaction() -> None:
    """Commit points before, between and after the two tables, and no read of
    the database (``alembic upgrade --sql`` works)."""
    buffer = io.StringIO()
    ctx = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": buffer, "transactional_ddl": True},
    )
    with Operations.context(ctx):
        f84.upgrade()
    sql = buffer.getvalue()
    audit = sql.index("CREATE OR REPLACE TRIGGER audit_logs_no_mutate")
    history = sql.index("CREATE OR REPLACE TRIGGER workspace_operation_history_no_update")
    commits = [i for i in range(len(sql)) if sql.startswith("COMMIT;", i)]
    assert any(i < audit for i in commits)
    assert any(audit < i < history for i in commits)
    assert any(i > history for i in commits)
    assert "lock_timeout" not in sql


# --- the per-test drop refuses a database that is not a test database -------


def _dropper_with_url(monkeypatch, url: str):
    """A fresh ``_Dropper`` reading ``url``, whose ``create_engine`` records calls."""
    from tests import audit_triggers

    calls: list[str] = []

    def _create_engine(sync_url, **_kwargs):
        calls.append(str(sync_url))
        raise AssertionError("connected")

    monkeypatch.setenv("TEST_DATABASE_URL", url)
    monkeypatch.setattr(audit_triggers, "create_engine", _create_engine)
    return audit_triggers._Dropper(), calls


def test_the_trigger_drop_refuses_a_database_not_named_test(monkeypatch) -> None:
    """A misconfigured run must not commit a DROP TRIGGER on a live database:
    the name is checked before any engine or connection exists."""
    import pytest

    for url in (
        "postgresql+asyncpg://kagura:pw@db.example:5432/kagura",
        "postgresql+asyncpg://kagura:pw@db.example:5432/kagura?ssl=require",
        "postgresql+asyncpg://kagura:pw@db.example:5432/kagura_test_copy",
        "postgresql+asyncpg://kagura:pw@db.example:5432/",
    ):
        dropper, calls = _dropper_with_url(monkeypatch, url)
        with pytest.raises(RuntimeError, match="non-test database"):
            dropper.drop_if_present()
        assert calls == []
        # refused every time, never turned into "no database, carry on"
        with pytest.raises(RuntimeError, match="non-test database"):
            dropper.drop_if_present()
        assert calls == []


def test_the_trigger_drop_goes_on_for_a_test_database(monkeypatch) -> None:
    import pytest

    for url in (
        "postgresql+asyncpg://kagura:pw@127.0.0.1:55446/kagura_test",
        "postgresql+asyncpg://kagura:pw@127.0.0.1:55446/kagura_test?ssl=disable",
    ):
        dropper, calls = _dropper_with_url(monkeypatch, url)
        with pytest.raises(AssertionError, match="connected"):
            dropper.drop_if_present()
        assert len(calls) == 1
