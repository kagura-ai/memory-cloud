"""f70 commits the earlier revisions of an upgrade before it locks ``sync_feeds``.

An upgrade from v0.187.0 (``f67``) runs f68 to f71 in one ``alembic upgrade``.
f68 takes ACCESS EXCLUSIVE on ``memories``; f70 needs ACCESS EXCLUSIVE on
``sync_feeds``. f70 starts with a commit point, so:

1. while another transaction holds a lock on ``sync_feeds`` that conflicts with
   ACCESS EXCLUSIVE, the upgrade waits in f70 with f68 and f69 committed and
   nothing held on ``memories`` (another connection takes ACCESS EXCLUSIVE on
   it); when the holder ends, the upgrade completes to head;
2. when that wait passes the migration ``lock_timeout``, the upgrade fails with
   f68 and f69 applied and stamped, and a rerun completes.

Not executed in the local unit run: needs the DB container.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from alembic import command
from alembic.script import ScriptDirectory
from db.migration_helpers import MIGRATION_LOCK_TIMEOUT_ENV
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _get_alembic_config,
    _reset_and_upgrade_to,
    _sync_engine,
)

FROM = "f67_3035_public_visitors"
BEFORE_F70 = "f69_3053_usage_rollup"
# The single head the upgrade ends at (later revisions move it).
HEAD = ScriptDirectory.from_config(_get_alembic_config()).get_current_head()

_WAITING_ON_SYNC_FEEDS = (
    "SELECT count(*) FROM pg_locks WHERE NOT granted AND locktype = 'relation' "
    "AND relation = 'sync_feeds'::regclass AND mode = 'AccessExclusiveLock'"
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


def _has_f68_column(conn: Connection) -> bool:
    return (
        conn.execute(
            text(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'memories' AND column_name = 'carried_text_edited_at'"
            )
        ).scalar_one()
        == 1
    )


def _hold_sync_feeds(blocker: Connection) -> None:
    """ACCESS SHARE on ``sync_feeds`` until ``blocker`` ends its transaction.

    The idle timeout ends the holder if the test stops early, so a failure
    cannot leave a lock behind for the teardown's upgrade.
    """
    blocker.execute(text("SET idle_in_transaction_session_timeout = '30s'"))
    blocker.execute(text("SELECT count(*) FROM sync_feeds")).scalar_one()


def _memories_lockable(engine) -> bool:
    """Whether another connection gets ACCESS EXCLUSIVE on ``memories`` within 1 s."""
    with engine.connect() as probe:
        try:
            probe.execute(text("SET LOCAL lock_timeout = '1s'"))
            probe.execute(text("LOCK TABLE memories IN ACCESS EXCLUSIVE MODE"))
            return True
        except DBAPIError:
            return False
        finally:
            probe.rollback()


def _wait_for(predicate, seconds: float) -> bool:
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
        _reset_and_upgrade_to(FROM)
        yield eng
    finally:
        try:
            with _alembic_at_test_db():
                command.upgrade(_get_alembic_config(), "head")
        finally:
            eng.dispose()


def test_f68_is_committed_while_f70_waits_for_sync_feeds(engine) -> None:
    errors: list[BaseException] = []

    def _upgrade() -> None:
        try:
            with _alembic_at_test_db(), _lock_timeout("20s"):
                command.upgrade(_get_alembic_config(), "head")
        except BaseException as exc:  # reported by the main thread
            errors.append(exc)

    with engine.connect() as blocker:
        _hold_sync_feeds(blocker)
        worker = threading.Thread(target=_upgrade, daemon=True)
        worker.start()
        try:
            with engine.connect() as watch:

                def _waiting() -> bool:
                    watch.rollback()
                    return watch.execute(text(_WAITING_ON_SYNC_FEEDS)).scalar_one() == 1

                assert _wait_for(_waiting, 15), errors
                watch.rollback()
                # f68 and f69 are committed and stamped while f70 waits ...
                assert _version(watch) == BEFORE_F70
                assert _has_f68_column(watch)
                watch.rollback()
            # ... and the upgrade holds nothing on memories.
            assert _memories_lockable(engine)
        finally:
            blocker.rollback()
        worker.join(30)

    assert not worker.is_alive()
    assert errors == []
    with engine.connect() as conn:
        assert _version(conn) == HEAD


def test_a_lock_timeout_in_f70_keeps_f68_and_reruns(engine) -> None:
    with engine.connect() as blocker:
        _hold_sync_feeds(blocker)
        try:
            started = time.monotonic()
            with pytest.raises(DBAPIError) as excinfo:
                with _alembic_at_test_db(), _lock_timeout("300ms"):
                    command.upgrade(_get_alembic_config(), "head")
            elapsed = time.monotonic() - started
        finally:
            blocker.rollback()

    assert getattr(excinfo.value.orig, "sqlstate", None) == "55P03"
    assert elapsed < 10
    with engine.connect() as conn:
        assert _version(conn) == BEFORE_F70
        assert _has_f68_column(conn)

    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), "head")
    with engine.connect() as conn:
        assert _version(conn) == HEAD
        validated = conn.execute(
            text(
                "SELECT convalidated FROM pg_constraint "
                "WHERE conname = 'ck_sync_feed_kind' AND conrelid = 'sync_feeds'::regclass"
            )
        ).scalar_one()
    assert validated
