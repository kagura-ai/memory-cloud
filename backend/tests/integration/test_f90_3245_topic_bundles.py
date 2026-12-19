"""#3245 (f90): the Sleep topic bundle tables and their similarity setting.

1. The upgrade creates ``sleep_topic_bundles`` and
   ``sleep_topic_bundle_members`` (empty) and the ``neural_config`` row
   ``sleep_topic_bundle_similarity`` (0.60, float, 0.30-0.95, ``sleep``).
2. A seed is unique, a memory is in at most one bundle, deleting a member
   memory deletes its member row, deleting the seed deletes the bundle and
   its members, and deleting the report leaves the bundle with no report.
3. A rerun is a no-op and keeps an operator's stored value; downgrade drops
   both tables and the row; the next upgrade brings them back.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import uuid

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.integration.test_alembic_migrations import (
    _downgrade_to,
    _get_alembic_config,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

REVISION = "f90_3245_topic_bundles"
# The revision f90 sits on, read from the script: the test does not depend on
# f90 coming straight after f88 (a sibling revision may go in between).
_PARENT = ScriptDirectory.from_config(_get_alembic_config()).get_revision(REVISION)
assert _PARENT is not None and isinstance(_PARENT.down_revision, str)
BEFORE: str = _PARENT.down_revision
ACTOR = "f90-migration-test"

_TABLES = (
    "SELECT table_name FROM information_schema.tables "
    "WHERE table_name IN ('sleep_topic_bundles', 'sleep_topic_bundle_members') "
    "ORDER BY table_name"
)
_CONFIG = (
    "SELECT value, value_type, category, min_value, max_value FROM neural_config "
    "WHERE key = 'sleep_topic_bundle_similarity'"
)
_MEMORY = (
    "INSERT INTO memories (id, user_id, workspace_id, context_id, summary, content, "
    "type, client, embedding_status, importance, confidence, scope, long_term, "
    "source, access_count, version) "
    "VALUES (:id, :actor, :ws, :ctx, 'f90 row', 'f90 row', 'note', 'pytest', "
    "'success', 0.5, 1.0, 'working', false, 'mcp_remember', 0, 1)"
)
_BUNDLE = (
    "INSERT INTO sleep_topic_bundles (id, workspace_id, context_id, seed_memory_id, "
    "member_count, similarity_threshold, report_id, built_at) "
    "VALUES (:id, :ws, :ctx, :seed, 3, 0.6, :report, now())"
)
_MEMBER = (
    "INSERT INTO sleep_topic_bundle_members (bundle_id, memory_id, text_digest, "
    "was_superseded, similarity) VALUES (:b, :m, 'd', false, 0.7)"
)


def _tables(conn) -> list[str]:
    return [row[0] for row in conn.execute(text(_TABLES)).all()]


def _count(conn, table: str, bundle_id: uuid.UUID) -> int:
    column = "id" if table == "sleep_topic_bundles" else "bundle_id"
    return conn.execute(
        text(f"SELECT count(*) FROM {table} WHERE {column} = :b"),  # noqa: S608 — fixed names
        {"b": bundle_id},
    ).scalar_one()


def test_f90_round_trip_bundle_tables_and_setting() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    workspace_id, context_id, report_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    memories = [uuid.uuid4() for _ in range(5)]
    bundle_id, other_bundle = uuid.uuid4(), uuid.uuid4()
    try:
        _upgrade_to(BEFORE)
        with engine.begin() as conn:
            assert _tables(conn) == []
            conn.execute(
                text("DELETE FROM neural_config WHERE key = 'sleep_topic_bundle_similarity'")
            )
            conn.execute(
                text(
                    "INSERT INTO workspaces (id, name, owner_user_id, plan_name) "
                    "VALUES (:id, :name, :actor, 'free')"
                ),
                {"id": workspace_id, "name": f"f90-{workspace_id.hex[:8]}", "actor": ACTOR},
            )
            conn.execute(
                text(
                    "INSERT INTO contexts (id, workspace_id, name, created_by) "
                    "VALUES (:id, :ws, :name, :actor)"
                ),
                {
                    "id": context_id,
                    "ws": workspace_id,
                    "name": f"f90-{context_id.hex[:8]}",
                    "actor": ACTOR,
                },
            )
            for memory_id in memories:
                conn.execute(
                    text(_MEMORY),
                    {"id": memory_id, "actor": ACTOR, "ws": workspace_id, "ctx": context_id},
                )
            conn.execute(
                text("INSERT INTO sleep_reports (id, user_id) VALUES (:id, :actor)"),
                {"id": report_id, "actor": ACTOR},
            )

        _upgrade_to(REVISION)
        with engine.begin() as conn:
            assert _tables(conn) == ["sleep_topic_bundle_members", "sleep_topic_bundles"]
            assert tuple(conn.execute(text(_CONFIG)).one()) == ("0.60", "float", "sleep", 0.3, 0.95)
            params = {"ws": workspace_id, "ctx": context_id, "report": report_id}
            conn.execute(text(_BUNDLE), {**params, "id": bundle_id, "seed": memories[0]})
            for memory_id in memories[:3]:
                conn.execute(text(_MEMBER), {"b": bundle_id, "m": memory_id})
            conn.execute(text(_BUNDLE), {**params, "id": other_bundle, "seed": memories[3]})
            conn.execute(text(_MEMBER), {"b": other_bundle, "m": memories[3]})

        # One bundle per seed; one bundle per memory.
        for statement, values in (
            (_BUNDLE, {"id": uuid.uuid4(), "seed": memories[0]}),
            (_MEMBER, {"b": other_bundle, "m": memories[1]}),
        ):
            with engine.connect() as conn:
                with pytest.raises(IntegrityError):
                    conn.execute(
                        text(statement),
                        {"ws": workspace_id, "ctx": context_id, "report": report_id, **values},
                    )
                conn.rollback()

        with engine.begin() as conn:
            # A member's hard delete takes its member row only.
            conn.execute(text("DELETE FROM memories WHERE id = :m"), {"m": memories[2]})
            assert _count(conn, "sleep_topic_bundle_members", bundle_id) == 2
            assert _count(conn, "sleep_topic_bundles", bundle_id) == 1
            # The report's delete leaves the bundle, without a report.
            conn.execute(text("DELETE FROM sleep_reports WHERE id = :r"), {"r": report_id})
            assert (
                conn.execute(
                    text("SELECT report_id FROM sleep_topic_bundles WHERE id = :b"),
                    {"b": bundle_id},
                ).scalar_one()
                is None
            )
            # The seed's hard delete takes the bundle and its members.
            conn.execute(text("DELETE FROM memories WHERE id = :m"), {"m": memories[0]})
            assert _count(conn, "sleep_topic_bundles", bundle_id) == 0
            assert _count(conn, "sleep_topic_bundle_members", bundle_id) == 0
            # An operator's value survives a rerun.
            conn.execute(
                text(
                    "UPDATE neural_config SET value = '0.75' "
                    "WHERE key = 'sleep_topic_bundle_similarity'"
                )
            )
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert conn.execute(text(_CONFIG)).one()[0] == "0.75"
            assert _count(conn, "sleep_topic_bundles", other_bundle) == 1

        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _tables(conn) == []
            assert conn.execute(text(_CONFIG)).first() is None

        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert _tables(conn) == ["sleep_topic_bundle_members", "sleep_topic_bundles"]
            assert conn.execute(text(_CONFIG)).one()[0] == "0.60"
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM sleep_reports WHERE id = :id"), {"id": report_id})
                conn.execute(
                    text("DELETE FROM memories WHERE workspace_id = :ws"), {"ws": workspace_id}
                )
                conn.execute(
                    text("DELETE FROM contexts WHERE workspace_id = :ws"), {"ws": workspace_id}
                )
                conn.execute(text("DELETE FROM workspaces WHERE id = :ws"), {"ws": workspace_id})
        finally:
            engine.dispose()
