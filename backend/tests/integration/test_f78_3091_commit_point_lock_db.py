"""f78 and f77 commit before they lock a second table in one command (#3091).

An upgrade from f76 runs f77 (ACCESS EXCLUSIVE on ``context_search_configs``)
and f78 (ACCESS EXCLUSIVE on ``contexts``) in one ``alembic upgrade``. A
request that read ``contexts`` and then reads ``context_search_configs``
would deadlock with an upgrade that held both: f78 starts with a commit
point, so

1. while another transaction holds ACCESS SHARE on ``contexts``, the upgrade
   waits in f78 with f77 committed and stamped and nothing held on
   ``context_search_configs`` (another connection takes ACCESS EXCLUSIVE on
   it); when the holder ends, the upgrade completes;
2. the mirror on downgrade: f77's downgrade commits after its floor check, so
   while ``context_search_configs`` is held, the downgrade waits in f77 with
   f78's downgrade committed and nothing held on ``contexts``.

Not executed in the local unit run: needs the DB container.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from alembic import command
from db.migration_helpers import MIGRATION_LOCK_TIMEOUT_ENV
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _get_alembic_config,
    _reset_and_upgrade_to,
    _sync_engine,
)

F76 = "f76_3091_turn_rows_index"
F77 = "f77_3077_drop_selector_columns"
F78 = "f78_3091_store_turns"

_LOCK = {
    "contexts": "LOCK TABLE contexts IN ACCESS EXCLUSIVE MODE",
    "context_search_configs": "LOCK TABLE context_search_configs IN ACCESS EXCLUSIVE MODE",
}
_READ = {
    "contexts": "SELECT count(*) FROM contexts",
    "context_search_configs": "SELECT count(*) FROM context_search_configs",
}
_WAITING_ON = (
    "SELECT count(*) FROM pg_locks WHERE NOT granted AND locktype = 'relation' "
    "AND relation = CAST(:table AS regclass) AND mode = 'AccessExclusiveLock'"
)


@contextmanager
def _lock_timeout(value: str) -> Iterator[None]:
    prev = os.environ.get(MIGRATION_LOCK_TIMEOUT_ENV)
    os.environ[MIGRATION_LOCK_TIMEOUT_ENV] = value
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop(MIGRATION_LOCK_TIMEOUT_ENV, None)
        else:
            os.environ[MIGRATION_LOCK_TIMEOUT_ENV] = prev


def _version(conn: Connection) -> str:
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _lockable(engine, table: str) -> bool:
    """Whether another connection gets ACCESS EXCLUSIVE on ``table`` within 1 s."""
    with engine.connect() as probe:
        try:
            probe.execute(text("SET LOCAL lock_timeout = '1s'"))
            probe.execute(text(_LOCK[table]))
            return True
        except DBAPIError:
            return False
        finally:
            probe.rollback()


def _wait_for(predicate: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


@pytest.fixture
def engine():
    eng = _sync_engine()
    try:
        _reset_and_upgrade_to(F76)
        yield eng
    finally:
        try:
            with _alembic_at_test_db():
                command.upgrade(_get_alembic_config(), "head")
        finally:
            eng.dispose()


def _run_while_held(
    engine, *, held: str, waits_on: str, free: str, stamped: str, step: Callable[[], None]
) -> None:
    errors: list[BaseException] = []

    def _work() -> None:
        try:
            with _alembic_at_test_db(), _lock_timeout("20s"):
                step()
        except BaseException as exc:  # reported by the main thread
            errors.append(exc)

    with engine.connect() as blocker:
        blocker.execute(text("SET idle_in_transaction_session_timeout = '30s'"))
        blocker.execute(text(_READ[held])).scalar_one()
        worker = threading.Thread(target=_work, daemon=True)
        worker.start()
        try:
            with engine.connect() as watch:

                def _waiting() -> bool:
                    watch.rollback()
                    return watch.execute(text(_WAITING_ON), {"table": waits_on}).scalar_one() == 1

                assert _wait_for(_waiting, 15), errors
                watch.rollback()
                assert _version(watch) == stamped
                watch.rollback()
            assert _lockable(engine, free)
        finally:
            blocker.rollback()
        worker.join(30)

    assert not worker.is_alive()
    assert errors == []


def test_f77_is_committed_while_f78_waits_for_contexts(engine) -> None:
    _run_while_held(
        engine,
        held="contexts",
        waits_on="contexts",
        free="context_search_configs",
        stamped=F77,
        step=lambda: command.upgrade(_get_alembic_config(), F78),
    )
    with engine.connect() as conn:
        assert _version(conn) == F78


def test_f78_downgrade_is_committed_while_f77_waits_for_search_configs(engine) -> None:
    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), F78)
    _run_while_held(
        engine,
        held="context_search_configs",
        waits_on="context_search_configs",
        free="contexts",
        stamped=F77,
        step=lambda: command.downgrade(_get_alembic_config(), F76),
    )
    with engine.connect() as conn:
        assert _version(conn) == F76
