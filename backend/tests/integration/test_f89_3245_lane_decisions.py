"""Migration round-trip for f89_3245_lane_decisions (#3245).

1. The upgrade creates ``sleep_lane_decisions`` (its CHECKs, its unique
   memory index, its foreign keys: a deleted memory takes its row with it, a
   deleted report leaves it with a NULL ``judged_report_id``; none on the
   workspace row) and widens
   ``valid_revision_writer`` with ``'sleep'``, appended and validated.
2. A rerun after an interrupted upgrade is a no-op.
3. Downgrade with a ``sleep`` revision refuses before any change (the table
   and the four-value CHECK stay, the stamp stays f89); once the row is gone
   it drops the table and restores the three-value CHECK, validated.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.integration.test_alembic_migrations import (
    _downgrade_to,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

REVISION = "f89_3245_lane_decisions"
BEFORE = "f88_3245_sleep_job_switches"
ACTOR = "f89-migration-test"

_DECISION = (
    "INSERT INTO sleep_lane_decisions "
    "(id, memory_id, workspace_id, context_id, text_digest, p, reason, judged_at, "
    "judged_report_id, state) "
    "VALUES (:id, :m, :ws, :ctx, 'd', 0.9, :reason, now(), :report, :state)"
)


def _writer_check(conn: Any) -> tuple[str, bool]:
    row = conn.execute(
        text(
            "SELECT pg_get_constraintdef(oid), convalidated FROM pg_constraint "
            "WHERE conname = 'valid_revision_writer'"
        )
    ).one()
    return row[0], row[1]


def _foreign_tables(conn: Any) -> dict[str, str]:
    """``column -> referenced table`` of the ledger's foreign keys."""
    rows = conn.execute(
        text(
            "SELECT a.attname, c.confrelid::regclass::text FROM pg_constraint c "
            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
            "WHERE c.conrelid = 'sleep_lane_decisions'::regclass AND c.contype = 'f'"
        )
    ).all()
    return {row[0]: row[1] for row in rows}


def _table_exists(conn: Any) -> bool:
    return (
        conn.execute(text("SELECT to_regclass('public.sleep_lane_decisions')")).scalar_one()
        is not None
    )


def _seed(conn: Any, workspace_id: uuid.UUID, context_id: uuid.UUID) -> uuid.UUID:
    memory_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO workspaces (id, name, owner_user_id, plan_name) "
            "VALUES (:id, :name, :actor, 'free')"
        ),
        {"id": workspace_id, "name": f"f89-{workspace_id.hex[:8]}", "actor": ACTOR},
    )
    conn.execute(
        text(
            "INSERT INTO contexts (id, workspace_id, name, created_by) "
            "VALUES (:id, :ws, :name, :actor)"
        ),
        {"id": context_id, "ws": workspace_id, "name": f"f89-{context_id.hex[:8]}", "actor": ACTOR},
    )
    conn.execute(
        text(
            "INSERT INTO memories (id, user_id, workspace_id, context_id, summary, content, "
            "type, client, embedding_status, importance, confidence, scope, long_term, "
            "source, access_count, version) "
            "VALUES (:id, :actor, :ws, :ctx, 'f89 seed', 'f89 seed', 'fact', 'pytest', "
            "'pending', 0.5, 1.0, 'working', false, 'mcp_remember', 0, 2)"
        ),
        {"id": memory_id, "actor": ACTOR, "ws": workspace_id, "ctx": context_id},
    )
    return memory_id


def _sleep_revision(conn: Any, memory_id: uuid.UUID, context_id: uuid.UUID) -> None:
    conn.execute(
        text(
            "INSERT INTO memory_revisions "
            "(memory_id, context_id, version, kind, writer, actor_user_id, prior) "
            "VALUES (:m, :ctx, 2, 'updated', 'sleep', 'sleep_maintenance', "
            '\'{"type": "preference"}\'::jsonb)'
        ),
        {"m": memory_id, "ctx": context_id},
    )


def test_f89_round_trip() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    workspace_id, context_id = uuid.uuid4(), uuid.uuid4()
    report_id = uuid.uuid4()
    try:
        _upgrade_to(BEFORE)
        with engine.connect() as conn:
            assert not _table_exists(conn)
            assert "'sleep'" not in _writer_check(conn)[0]

        _upgrade_to(REVISION)
        with engine.begin() as conn:
            assert _table_exists(conn)
            # No key on the workspace row: a ledger insert would hold it
            # ``FOR KEY SHARE`` until the Sleep run commits, and every memory
            # create locks it ``FOR UPDATE`` (the quota check).
            assert _foreign_tables(conn) == {
                "memory_id": "memories",
                "context_id": "contexts",
                "judged_report_id": "sleep_reports",
            }
            check, valid = _writer_check(conn)
            assert check.index("'erasure'") < check.index("'sleep'") and valid is True
            memory_id = _seed(conn, workspace_id, context_id)
            conn.execute(
                text("INSERT INTO sleep_reports (id, user_id) VALUES (:id, :u)"),
                {"id": report_id, "u": ACTOR},
            )
            conn.execute(
                text(_DECISION),
                {
                    "id": uuid.uuid4(),
                    "m": memory_id,
                    "ws": workspace_id,
                    "ctx": context_id,
                    "reason": "preference",
                    "report": report_id,
                    "state": "picked",
                },
            )
            _sleep_revision(conn, memory_id, context_id)

        # Each CHECK and the one-row-per-memory index refuse.
        for reason, state, memory in (
            ("not_a_reason", "judged", None),
            ("unclear", "not_a_state", None),
            ("unclear", "judged", memory_id),
        ):
            with engine.connect() as conn:
                target = memory
                if target is None:
                    target = _seed(conn, uuid.uuid4(), uuid.uuid4())
                with pytest.raises(IntegrityError):
                    conn.execute(
                        text(_DECISION),
                        {
                            "id": uuid.uuid4(),
                            "m": target,
                            "ws": workspace_id,
                            "ctx": context_id,
                            "reason": reason,
                            "report": None,
                            "state": state,
                        },
                    )
                conn.rollback()

        # A deleted report leaves the row; its id goes NULL.
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM sleep_reports WHERE id = :id"), {"id": report_id})
            assert (
                conn.execute(
                    text("SELECT judged_report_id FROM sleep_lane_decisions WHERE memory_id = :m"),
                    {"m": memory_id},
                ).scalar_one()
                is None
            )

        # A rerun after an interrupted upgrade keeps the rows.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM sleep_lane_decisions")).scalar_one() >= 1

        # A 'sleep' revision exists: the downgrade refuses and changes nothing.
        with pytest.raises(RuntimeError, match="cannot go below f89_3245_lane_decisions"):
            _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _table_exists(conn)
            assert "'sleep'" in _writer_check(conn)[0]
            assert (
                conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                == REVISION
            )

        # The memory goes: its revision and its ledger row go with it.
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM memories WHERE id = :m"), {"m": memory_id})
            assert (
                conn.execute(
                    text("SELECT count(*) FROM sleep_lane_decisions WHERE memory_id = :m"),
                    {"m": memory_id},
                ).scalar_one()
                == 0
            )
        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert not _table_exists(conn)
            check, valid = _writer_check(conn)
            assert "'sleep'" not in check and "'erasure'" in check and valid is True
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert _table_exists(conn)
            assert _writer_check(conn)[1] is True
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM memories WHERE user_id = :actor"), {"actor": ACTOR})
                conn.execute(
                    text("DELETE FROM contexts WHERE created_by = :actor"), {"actor": ACTOR}
                )
                conn.execute(
                    text("DELETE FROM workspaces WHERE owner_user_id = :actor"), {"actor": ACTOR}
                )
        finally:
            engine.dispose()
