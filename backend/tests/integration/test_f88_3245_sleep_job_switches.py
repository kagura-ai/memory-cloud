"""#3245 (f88): the experimental Sleep job switches and two usage phases.

1. The upgrade adds ``sleep_lane_picker`` and ``sleep_lane_questions``
   (BOOLEAN NOT NULL DEFAULT false) and ``sleep_topic_bundles`` (VARCHAR(10)
   NOT NULL DEFAULT 'off') with the CHECK ``sleep_topic_bundles_check``, and
   widens ``valid_sleep_report_llm_usage_phase`` with ``'lane_select'`` and
   ``'topic_bundle'``; both CHECKs end validated, and the upgrade takes no
   lock on another table: it runs while ``contexts``, ``workspaces``,
   ``users`` and ``sleep_reports`` are held in ``ACCESS EXCLUSIVE`` by another
   transaction.
2. A row that existed reads off; an INSERT that does not name the columns
   (the previous release's code) gets off; the bundle CHECK refuses other
   values; the usage CHECK accepts the two new phases and still refuses an
   unknown one.
3. A rerun after an interrupted upgrade is a no-op. Downgrade with no usage
   row of the new phases drops the columns and restores the previous phase
   CHECK validated; with such a row the row is kept (cost ledger) and the
   restored CHECK stays ``NOT VALID``; the next upgrade validates it again.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.integration.test_alembic_migrations import (
    _downgrade_to,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

REVISION = "f88_3245_sleep_job_switches"
BEFORE = "f87_3245_lane_caps"

_INSERT_CONFIG = (
    "INSERT INTO context_search_configs "
    "(context_id, semantic_weight, bm25_weight, fetch_factor, use_rerank, "
    "embedding_model, embedding_dimensions) "
    "VALUES (:id, 0.6, 0.4, 3, false, 'text-embedding-3-small', 512)"
)
_SELECT = (
    "SELECT sleep_lane_picker, sleep_lane_questions, sleep_topic_bundles "
    "FROM context_search_configs WHERE context_id = :id"
)
_SET_BUNDLES = "UPDATE context_search_configs SET sleep_topic_bundles = :v WHERE context_id = :id"
_CHECKS = (
    "SELECT conname, convalidated FROM pg_constraint "
    "WHERE conname IN ('sleep_topic_bundles_check', 'valid_sleep_report_llm_usage_phase') "
    "ORDER BY conname"
)
_USAGE = (
    "INSERT INTO sleep_report_llm_usage (report_id, phase, provider, model) "
    "VALUES (:id, :phase, 'openai', 'gpt-5-nano')"
)
_COLUMNS = ("sleep_lane_picker", "sleep_lane_questions", "sleep_topic_bundles")


def _columns(conn) -> dict[str, tuple[str, str, str | None]]:
    rows = conn.execute(
        text(
            "SELECT column_name, is_nullable, data_type, column_default "
            "FROM information_schema.columns "
            "WHERE table_name = 'context_search_configs' AND column_name = ANY(:names)"
        ),
        {"names": list(_COLUMNS)},
    ).all()
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


def _phase_check(conn) -> str:
    return conn.execute(
        text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'valid_sleep_report_llm_usage_phase'"
        )
    ).scalar_one()


def _context(conn, workspace_id: uuid.UUID) -> uuid.UUID:
    ctx_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO contexts (id, workspace_id, name, created_by) "
            "VALUES (:id, :ws, :name, 'f88-migration-test')"
        ),
        {"id": ctx_id, "ws": workspace_id, "name": f"f88-{ctx_id.hex[:8]}"},
    )
    return ctx_id


def test_f88_round_trip_switches_and_usage_phases() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    holder = _sync_engine()
    workspace_id = uuid.uuid4()
    report_id = uuid.uuid4()
    try:
        _upgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert "'lane_select'" not in _phase_check(conn)
            conn.execute(
                text(
                    "INSERT INTO workspaces (id, name, owner_user_id, plan_name) "
                    "VALUES (:id, :name, 'f88-migration-test', 'free')"
                ),
                {"id": workspace_id, "name": f"f88-{workspace_id.hex[:8]}"},
            )
            existing = _context(conn, workspace_id)
            conn.execute(text(_INSERT_CONFIG), {"id": existing})
            fresh = _context(conn, workspace_id)
            conn.execute(
                text("INSERT INTO sleep_reports (id, user_id) VALUES (:id, 'f88-migration-test')"),
                {"id": report_id},
            )
            conn.commit()

        with holder.connect() as lock_conn:
            lock_tx = lock_conn.begin()
            lock_conn.execute(
                text(
                    "LOCK TABLE contexts, workspaces, users, sleep_reports IN ACCESS EXCLUSIVE MODE"
                )
            )
            try:
                _upgrade_to(REVISION)
            finally:
                lock_tx.rollback()

        with engine.connect() as conn:
            assert _columns(conn) == {
                "sleep_lane_picker": ("NO", "boolean", "false"),
                "sleep_lane_questions": ("NO", "boolean", "false"),
                "sleep_topic_bundles": ("NO", "character varying", "'off'::character varying"),
            }
            assert conn.execute(text(_CHECKS)).all() == [
                ("sleep_topic_bundles_check", True),
                ("valid_sleep_report_llm_usage_phase", True),
            ]
            assert tuple(conn.execute(text(_SELECT), {"id": existing}).one()) == (
                False,
                False,
                "off",
            )
            # The previous release's INSERT does not name the columns.
            conn.execute(text(_INSERT_CONFIG), {"id": fresh})
            assert tuple(conn.execute(text(_SELECT), {"id": fresh}).one()) == (False, False, "off")
            for value in ("timeline", "qa", "off"):
                conn.execute(text(_SET_BUNDLES), {"v": value, "id": fresh})
            for phase in ("lane_select", "topic_bundle"):
                conn.execute(text(_USAGE), {"id": report_id, "phase": phase})
            conn.commit()

        for statement, params in (
            (_SET_BUNDLES, {"v": "weekly", "id": existing}),
            (_SET_BUNDLES, {"v": "", "id": existing}),
            (_USAGE, {"id": report_id, "phase": "not_a_phase"}),
        ):
            with engine.connect() as conn:
                with pytest.raises(IntegrityError):
                    conn.execute(text(statement), params)
                conn.rollback()

        # A rerun after an interrupted upgrade keeps the stored values.
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE context_search_configs SET sleep_lane_picker = true "
                    "WHERE context_id = :id"
                ),
                {"id": fresh},
            )
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert tuple(conn.execute(text(_SELECT), {"id": fresh}).one()) == (True, False, "off")
            assert [valid for _, valid in conn.execute(text(_CHECKS)).all()] == [True, True]

        # Usage rows of the new phases exist: they are kept, and the
        # restored CHECK stays NOT VALID.
        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert "'lane_select'" not in _phase_check(conn)
            assert conn.execute(text(_CHECKS)).all() == [
                ("valid_sleep_report_llm_usage_phase", False)
            ]
            kept = conn.execute(
                text("SELECT count(*) FROM sleep_report_llm_usage WHERE report_id = :id"),
                {"id": report_id},
            ).scalar_one()
            assert kept == 2, "downgrade must keep usage rows"

        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert [valid for _, valid in conn.execute(text(_CHECKS)).all()] == [True, True]
            conn.execute(
                text("DELETE FROM sleep_report_llm_usage WHERE report_id = :id"), {"id": report_id}
            )
            conn.commit()

        # No such row: the previous CHECK comes back validated.
        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert conn.execute(text(_CHECKS)).all() == [
                ("valid_sleep_report_llm_usage_phase", True)
            ]
            assert "'cluster_labeling'" in _phase_check(conn)
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert set(_columns(conn)) == set(_COLUMNS)
            assert [valid for _, valid in conn.execute(text(_CHECKS)).all()] == [True, True]
    finally:
        try:
            with engine.connect() as conn:
                conn.execute(text("DELETE FROM sleep_reports WHERE id = :id"), {"id": report_id})
                conn.commit()
            _reset_alembic_state()
            _upgrade_to("head")
            with engine.connect() as conn:
                conn.execute(
                    text(
                        "DELETE FROM context_search_configs WHERE context_id IN "
                        "(SELECT id FROM contexts WHERE workspace_id = :ws)"
                    ),
                    {"ws": workspace_id},
                )
                conn.execute(
                    text("DELETE FROM contexts WHERE workspace_id = :ws"), {"ws": workspace_id}
                )
                conn.execute(text("DELETE FROM workspaces WHERE id = :ws"), {"ws": workspace_id})
                conn.commit()
        finally:
            engine.dispose()
            holder.dispose()
