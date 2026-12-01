"""#3060 (f72): the usage export epoch.

1. The upgrade adds ``public_mcp_usage_events.epoch`` without rewriting the
   table (its ``relfilenode`` is unchanged): rows written before it read 0,
   and a row inserted afterwards without naming the column gets the epoch
   stored in ``public_mcp_usage_retention``, also from a session whose
   ``search_path`` is empty. The retention row gains ``epoch``,
   ``purged_through_epoch`` and ``epoch_raised_at``; the index
   ``ix_pmue_epoch_txid_id`` is valid.
2. A rerun with the version stamped back at f71 succeeds; an INVALID
   leftover of the index (an interrupted concurrent build) is rebuilt.
3. The downgrade refuses while the stored epoch or any event's epoch is
   above 0, and otherwise removes everything the upgrade added.
4. The upgrade locks the events table before the retention table, the order
   the previous release's reader and purge take them in one transaction: a
   reader that has read the events table and then reads the retention row
   while the upgrade waits does not deadlock with it, and the upgrade
   completes once the reader commits.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import threading
import time

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection

from alembic import command
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _downgrade_to,
    _get_alembic_config,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

REVISION = "f72_3060_usage_epoch"
BEFORE = "f71_3020_supersede_apply_switch"
INDEX = "ix_pmue_epoch_txid_id"

_GAP_INSERT = (
    "INSERT INTO {table} (occurred_at, kind, dropped_count, gap_started_at, "
    "gap_ended_at, gap_reason) VALUES (now(), 'gap', 1, now(), now(), 'queue_full') "
    "RETURNING id"
)


def _insert_gap(conn: Connection, table: str = "public_mcp_usage_events") -> int:
    return int(conn.execute(text(_GAP_INSERT.format(table=table))).scalar_one())


def _filenode(conn: Connection) -> int:
    return int(conn.scalar(text("SELECT pg_relation_filenode('public_mcp_usage_events')")))


def _columns(conn: Connection, table: str) -> dict[str, tuple[str, str, str | None]]:
    rows = conn.execute(
        text(
            "SELECT column_name, is_nullable, data_type, column_default "
            "FROM information_schema.columns WHERE table_name = :t"
        ),
        {"t": table},
    ).all()
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


def _index_valid(conn: Connection) -> bool | None:
    return conn.scalar(
        text(
            "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = :n"
        ),
        {"n": INDEX},
    )


def _index_columns(conn: Connection) -> str | None:
    return conn.scalar(text("SELECT indexdef FROM pg_indexes WHERE indexname = :n"), {"n": INDEX})


def _function_exists(conn: Connection) -> bool:
    return bool(
        conn.scalar(text("SELECT count(*) FROM pg_proc WHERE proname = 'public_mcp_usage_epoch'"))
    )


def _assert_upgraded(conn: Connection) -> None:
    events = _columns(conn, "public_mcp_usage_events")
    assert events["epoch"][:2] == ("NO", "bigint")
    assert events["epoch"][2] == "public_mcp_usage_epoch()"
    retention = _columns(conn, "public_mcp_usage_retention")
    # Written as the f28 retention columns are, so create_all() matches.
    assert retention["epoch"] == ("NO", "bigint", "'0'::bigint")
    assert retention["purged_through_epoch"] == ("NO", "bigint", "'0'::bigint")
    assert retention["epoch_raised_at"][:2] == ("YES", "timestamp without time zone")
    assert _index_valid(conn) is True
    assert "(epoch, txid, id)" in (_index_columns(conn) or "")
    # The previous release's index stays for the release that still reads it.
    assert conn.scalar(text("SELECT to_regclass('public.ix_pmue_txid_id')")) is not None
    assert _function_exists(conn)
    assert conn.scalar(text("SELECT count(*) FROM public_mcp_usage_retention WHERE id = 1")) == 1


def _assert_downgraded(conn: Connection) -> None:
    assert "epoch" not in _columns(conn, "public_mcp_usage_events")
    retention = _columns(conn, "public_mcp_usage_retention")
    assert {"epoch", "purged_through_epoch", "epoch_raised_at"}.isdisjoint(retention)
    assert _index_valid(conn) is None
    assert not _function_exists(conn)


def test_f72_upgrade_rerun_and_downgrade() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    try:
        _upgrade_to(BEFORE)
        with engine.begin() as conn:
            old_id = _insert_gap(conn)
            filenode = _filenode(conn)

        _upgrade_to(REVISION)
        with engine.begin() as conn:
            _assert_upgraded(conn)
            # No rewrite: the table keeps its file, old rows read 0.
            assert _filenode(conn) == filenode
            assert (
                conn.scalar(
                    text("SELECT epoch FROM public_mcp_usage_events WHERE id = :i"), {"i": old_id}
                )
                == 0
            )
            conn.execute(text("UPDATE public_mcp_usage_retention SET epoch = 5 WHERE id = 1"))
        with engine.begin() as conn:
            new_id = _insert_gap(conn)
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL search_path = ''"))
            bare_id = _insert_gap(conn, table="public.public_mcp_usage_events")
        with engine.begin() as conn:
            epochs = dict(
                conn.execute(
                    text("SELECT id, epoch FROM public_mcp_usage_events WHERE id IN (:a, :b)"),
                    {"a": new_id, "b": bare_id},
                ).all()
            )
        assert epochs == {new_id: 5, bare_id: 5}

        # The downgrade refuses while anything is above epoch 0.
        with pytest.raises(RuntimeError, match="epoch"):
            _downgrade_to(BEFORE)
        with engine.begin() as conn:
            conn.execute(text("UPDATE public_mcp_usage_retention SET epoch = 0 WHERE id = 1"))
        with pytest.raises(RuntimeError, match="epoch"):
            _downgrade_to(BEFORE)
        with engine.begin() as conn:
            _assert_upgraded(conn)
            conn.execute(text("DELETE FROM public_mcp_usage_events WHERE epoch > 0"))

        # An interrupted upgrade: version back at f71, schema in place, and
        # the index left INVALID by a failed concurrent build.
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE pg_index SET indisvalid = false WHERE indexrelid = "
                    "CAST('ix_pmue_epoch_txid_id' AS regclass)"
                )
            )
            assert _index_valid(conn) is False
        with _alembic_at_test_db():
            command.stamp(_get_alembic_config(), BEFORE)
        _upgrade_to(REVISION)
        with engine.begin() as conn:
            _assert_upgraded(conn)
            assert _filenode(conn) == filenode

        _downgrade_to(BEFORE)
        with engine.begin() as conn:
            _assert_downgraded(conn)
            assert conn.scalar(text("SELECT count(*) FROM public_mcp_usage_events")) == 1

        _upgrade_to(REVISION)
        with engine.begin() as conn:
            _assert_upgraded(conn)
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
        finally:
            engine.dispose()


def _upgrade_waits_on_events(conn: Connection) -> bool:
    return bool(
        conn.scalar(
            text(
                "SELECT count(*) FROM pg_locks WHERE NOT granted "
                "AND relation = CAST('public_mcp_usage_events' AS regclass)"
            )
        )
    )


def test_f72_upgrade_takes_events_before_retention() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    errors: list[BaseException] = []

    def upgrade() -> None:
        try:
            _upgrade_to(REVISION)
        except BaseException as exc:  # noqa: BLE001 — reported by the assertion below
            errors.append(exc)

    try:
        _upgrade_to(BEFORE)
        upgrader = threading.Thread(target=upgrade)
        with engine.connect() as reader, engine.connect() as watcher:
            tx = reader.begin()
            # The previous release's page statement, then (below) its stats
            # statement, in one transaction; the purge's DELETE and mark
            # upsert take the same two tables in the same order.
            reader.execute(text("SELECT count(*) FROM public_mcp_usage_events"))
            upgrader.start()
            deadline = time.monotonic() + 4.0
            while not _upgrade_waits_on_events(watcher):
                assert time.monotonic() < deadline, "the upgrade never waited on the events table"
                time.sleep(0.05)
            # Longer than deadlock_timeout (1s): a cycle would be detected now.
            time.sleep(1.5)
            reader.execute(
                text("SELECT purged_through_txid FROM public_mcp_usage_retention WHERE id = 1")
            )
            tx.commit()
        upgrader.join(60)
        assert not upgrader.is_alive()
        assert errors == []
        with engine.begin() as conn:
            _assert_upgraded(conn)
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
        finally:
            engine.dispose()
