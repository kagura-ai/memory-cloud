"""The append-only triggers of ``audit_logs`` and the operation history in tests (#3166).

Revision ``f84_3166_audit_append_only`` installs five triggers that refuse most
UPDATEs, every TRUNCATE and the DELETE of recent rows on ``audit_logs`` and
``workspace_operation_history``. ``create_all`` (the ``async_engine`` fixture)
installs none, but a test database can hold them: one built with ``alembic
upgrade head``, or one a migration test left at head earlier in the same
session (``test_alembic_migrations`` and the ``test_<rev>_*`` files upgrade the
shared database, and every later file goes on using it). The cleanups that
delete the rows a test wrote would then fail, so ``tests/conftest.py`` calls
``drop_if_present()`` before every test that uses the database, the
``_wipe_audit`` pattern of ``test_secret_store_integration``.

Tests of the rules install the shipped DDL themselves (``install`` /
``install_with``, the statements of the revision module, loaded by path:
``alembic/versions`` is not a package) and drop it before their cleanup
(``drop`` / ``drop_with``).
"""

from __future__ import annotations

import importlib.util
import os
import warnings
from pathlib import Path
from types import ModuleType
from typing import Any

from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

_REVISION_PATH = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "f84_3166_audit_append_only.py"
)
_DEFAULT_TEST_URL = "postgresql+asyncpg://kagura:kagura_dev_password@localhost:5432/kagura_test"


def _load_revision() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_f84_3166_audit_append_only", _REVISION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MIGRATION = _load_revision()
# (table, trigger) of the five triggers.
TRIGGERS: tuple[tuple[str, str], ...] = MIGRATION.TRIGGERS


def install_statements() -> tuple[str, ...]:
    """The revision's upgrade statements, both tables (re-runnable)."""
    return (*MIGRATION.AUDIT_LOGS_STEP, *MIGRATION.HISTORY_STEP)


def drop_statements() -> tuple[str, ...]:
    """``DROP TRIGGER IF EXISTS`` for each of the five (the functions stay)."""
    return tuple(f"DROP TRIGGER IF EXISTS {trigger} ON {table}" for table, trigger in TRIGGERS)


_PRESENT = text(
    "SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
    "WHERE NOT t.tgisinternal AND pg_catalog.pg_table_is_visible(c.oid) "
    "AND t.tgname = ANY(:names)"
)


def present(conn: Connection) -> set[tuple[str, str]]:
    """The (table, trigger) pairs of the five that exist."""
    rows = conn.execute(_PRESENT, {"names": [trigger for _, trigger in TRIGGERS]}).tuples()
    return {(table, trigger) for table, trigger in rows} & set(TRIGGERS)


def install(conn: Connection) -> None:
    """Install the shipped triggers (sync connection; the caller commits)."""
    for statement in install_statements():
        conn.execute(text(statement))


def drop(conn: Connection) -> None:
    """Drop the five triggers if present (sync connection; the caller commits)."""
    for statement in drop_statements():
        conn.execute(text(statement))


async def install_with(db: Any) -> None:
    """``install`` through an ``AsyncSession`` or ``AsyncConnection``, committed."""
    for statement in install_statements():
        await db.execute(text(statement))
    await db.commit()


async def drop_with(db: Any) -> None:
    """``drop`` through an ``AsyncSession`` or ``AsyncConnection``, committed."""
    await db.rollback()
    for statement in drop_statements():
        await db.execute(text(statement))
    await db.commit()


class _Dropper:
    """One pooled connection to the test database for the per-test check."""

    def __init__(self) -> None:
        self.engine: Engine | None = None
        self.unavailable = False

    def _engine(self) -> Engine:
        if self.engine is None:
            from config.database import to_sync_database_url

            url = os.environ.get("TEST_DATABASE_URL", _DEFAULT_TEST_URL)
            # The drop is committed: never on a database that is not a test
            # one (the guard of ``test_alembic_migrations._reset_alembic_state``),
            # checked before any engine or connection exists.
            database = make_url(url).database or ""
            if not database.endswith("_test"):
                raise RuntimeError(
                    "Refusing to drop the #3166 audit triggers on a non-test database: "
                    f"{database!r} (TEST_DATABASE_URL must name a database ending in '_test')"
                )
            self.engine = create_engine(
                to_sync_database_url(url),
                pool_size=1,
                max_overflow=0,
                pool_pre_ping=True,
                isolation_level="AUTOCOMMIT",
                # DROP TRIGGER waits for every open transaction on the table:
                # give up rather than hang on one the test process holds.
                connect_args={"connect_timeout": 5, "options": "-c lock_timeout=5s"},
            )
        return self.engine

    def drop_if_present(self) -> None:
        if self.unavailable:
            return
        try:
            conn = self._engine().connect()
        except DBAPIError:
            # No test database: nothing to protect for the rest of the run.
            self.unavailable = True
            return
        with conn:
            try:
                for table, trigger in sorted(present(conn)):
                    conn.execute(text(f"DROP TRIGGER IF EXISTS {trigger} ON {table}"))
            except DBAPIError as error:  # lock_timeout: the test goes on, warned
                warnings.warn(f"could not drop the #3166 audit triggers: {error}", stacklevel=3)

    def dispose(self) -> None:
        if self.engine is not None:
            self.engine.dispose()
            self.engine = None


_DROPPER = _Dropper()


def drop_if_present() -> None:
    """Drop the five triggers from the test database where they exist.

    A catalog read when none exists (no lock taken). A database that cannot be
    reached turns the check off for the rest of the run; a drop that fails
    (``lock_timeout``) warns and goes on. A ``TEST_DATABASE_URL`` whose
    database name does not end in ``_test`` raises ``RuntimeError`` before
    connecting, on every call.
    """
    _DROPPER.drop_if_present()


def dispose() -> None:
    """Close the pooled connection (session end)."""
    _DROPPER.dispose()
