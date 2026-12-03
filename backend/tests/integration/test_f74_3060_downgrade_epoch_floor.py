"""#3060 / #3068: no downgrade below f72 while a usage epoch above 0 is stored.

The downgrade of ``f72_3060_usage_epoch`` refuses while the stored epoch (or
an event's) is above 0. A command that goes below f72 from a later revision
runs the downgrades of ``f74`` and ``f73`` first, and ``f73``'s commits its
work (a commit point, the VALIDATE), so a refusal reached only in f72 left
the user-fact columns dropped and the caller CHECK narrowed under an f73
stamp. The downgrades of f74 and f73 therefore refuse first, before changing
anything, when the command's target is below f72; a target of f72 or above
is still allowed.

Each test starts at f74 (the stage these refusals belong to; later
revisions are applied by the ``finally`` blocks).

1. At f74 with epoch 1: ``downgrade f71``, ``downgrade base`` and the
   relative ``downgrade -3`` refuse; nothing changed (stamp at head, both
   columns, the widened CHECK validated).
2. ``downgrade -2`` (target f72) succeeds; ``upgrade head`` brings back the
   whole schema.
3. Stamped at f73 (an f74 rerun pending): ``downgrade f71`` refuses with
   nothing changed; ``downgrade -1`` and ``downgrade f72_3060_usage_epoch``
   succeed.
4. ``upgrade head`` ends with the correct schema.
5. The same for f70's refusal (a ``page`` feed): from head, f73 or f72,
   ``downgrade f69`` refuses with nothing changed (f72's index drop commits
   too, so f72 checks it first); a target of f70 is allowed.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection

from tests.integration.test_alembic_migrations import (
    _downgrade_to,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

F71 = "f71_3020_supersede_apply_switch"
F72 = "f72_3060_usage_epoch"
F73 = "f73_3068_llm_log_user_fact"
F74 = "f74_3068_user_fact_mark"
# #3095: the chain these tests walk ends at f74. Later revisions (f75 on) sit
# above it and are upgraded by the ``finally`` blocks only, so the relative
# targets (``-1`` .. ``-3``) keep naming the same revisions; the refusal from
# the real head is pinned in tests/integration/test_f75_3095_context_mark_setting.py.


def _current(conn: Connection) -> list[str]:
    return [r[0] for r in conn.execute(text("SELECT version_num FROM alembic_version")).all()]


def _caller_check(conn: Connection) -> tuple[str, bool]:
    row = conn.execute(
        text(
            "SELECT pg_get_constraintdef(oid), convalidated FROM pg_constraint "
            "WHERE conname = 'valid_llm_call_log_caller'"
        )
    ).one()
    return row[0], row[1]


def _mark_columns(conn: Connection) -> set[str]:
    rows = conn.execute(
        text(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'memories' "
            "AND column_name IN ('user_fact', 'user_fact_digest')"
        )
    ).all()
    return {r[0] for r in rows}


def _set_epoch(conn: Connection, epoch: int) -> None:
    conn.execute(
        text("UPDATE public_mcp_usage_retention SET epoch = :e WHERE id = 1"), {"e": epoch}
    )


def _assert_head(conn: Connection) -> None:
    assert _current(conn) == [F74]
    assert _mark_columns(conn) == {"user_fact", "user_fact_digest"}
    check, validated = _caller_check(conn)
    assert "'user_fact_mark'" in check
    assert validated is True


def test_downgrade_below_f72_with_an_epoch_refuses_before_changing_anything() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    try:
        _upgrade_to(F74)
        with engine.begin() as conn:
            _assert_head(conn)
            _set_epoch(conn, 1)

        for target in (F71, "base", "-3"):
            with pytest.raises(RuntimeError, match="epoch above 0"):
                _downgrade_to(target)
            with engine.begin() as conn:
                _assert_head(conn)
                assert conn.scalar(text("SELECT to_regclass('public.ix_pmue_epoch_txid_id')"))

        # A target of f72 does not touch f72: allowed with the epoch above 0.
        _downgrade_to("-2")
        with engine.begin() as conn:
            assert _current(conn) == [F72]
            assert _mark_columns(conn) == set()
            assert "'user_fact_mark'" not in _caller_check(conn)[0]
        _upgrade_to(F74)
        with engine.begin() as conn:
            _assert_head(conn)

        # Stamped at f73 (for instance after an f74 lock timeout).
        _downgrade_to(F73)
        with pytest.raises(RuntimeError, match="epoch above 0"):
            _downgrade_to(F71)
        with engine.begin() as conn:
            assert _current(conn) == [F73]
            check, validated = _caller_check(conn)
            assert "'user_fact_mark'" in check
            assert validated is True
        _downgrade_to("-1")
        with engine.begin() as conn:
            assert _current(conn) == [F72]
            assert "'user_fact_mark'" not in _caller_check(conn)[0]
        _upgrade_to(F73)
        _downgrade_to(F72)
        with engine.begin() as conn:
            assert _current(conn) == [F72]

        _upgrade_to(F74)
        with engine.begin() as conn:
            _assert_head(conn)
    finally:
        try:
            # Drops the schema (and the stored epoch) and builds head again.
            _reset_alembic_state()
            _upgrade_to("head")
        finally:
            engine.dispose()


def test_downgrade_below_f70_with_a_page_feed_refuses_before_changing_anything() -> None:
    """The f70 refusal (a page or review feed, or an installation on record
    schema version 2) is reached from head only after the downgrades of f74,
    f73 and f72; they check it first, so the command changes nothing."""
    from uuid import uuid4

    from sqlalchemy.orm import Session

    from models.sync_feed import SyncFeed
    from tests.integration.test_f70_3055_sync_schema_v2 import _installation

    _reset_alembic_state()
    engine = _sync_engine()
    try:
        _upgrade_to(F74)
        with Session(engine) as db, db.begin():
            ids = _installation(db)
            db.add(
                SyncFeed(id=uuid4(), installation_id=ids["iid"], kind="page", config_hash="1" * 64)
            )

        for stamped in (F74, F73, F72):
            if stamped != F74:
                _downgrade_to(stamped)
            with pytest.raises(RuntimeError, match="page or review feeds"):
                _downgrade_to("f69_3053_usage_rollup")
            with engine.begin() as conn:
                assert _current(conn) == [stamped]
                assert conn.scalar(text("SELECT to_regclass('public.ix_pmue_epoch_txid_id')"))
                if stamped == F74:
                    _assert_head(conn)

        # A target at f70 or above is not refused by it.
        _downgrade_to("f70_3055_sync_schema_v2")
        _upgrade_to(F74)
        with engine.begin() as conn:
            _assert_head(conn)
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
        finally:
            engine.dispose()
